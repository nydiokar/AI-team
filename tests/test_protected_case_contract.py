"""A111 P0 RED contract tests for evidence-bound protected Case closure."""

import hashlib
import json

import pytest

from src.control import db as db_module
from src.control.db import CaseCloseBlocked, MeshDB, ScopeForbiddenError
from src.control.turn_queue import OwnershipConflictError

_OWNER_INPUT = "Determine whether the registered output satisfies the owner requirement."
_CLAIM = "The registered output satisfies the owner requirement."


def test_additive_protected_case_migration_preserves_legacy_cases(tmp_path, monkeypatch):
    path = tmp_path / "legacy-mesh.db"
    get_migrations = db_module._get_migrations
    monkeypatch.setattr(
        db_module,
        "_get_migrations",
        lambda: [(version, sql) for version, sql in get_migrations() if version < 52],
    )
    legacy = MeshDB(str(path))
    case_id = legacy.open_case("legacy objective", "legacy-manager", role="manager")
    legacy_conn = legacy._conn()
    legacy_conn.close()

    monkeypatch.setattr(db_module, "_get_migrations", get_migrations)
    upgraded = MeshDB(str(path))
    row = upgraded.get_flow_run(case_id)
    assert row is not None
    assert row["protected_case"] == 0
    assert row["active_revision"] is None
    assert (
        upgraded._conn()
        .execute(
            "SELECT COUNT(*) FROM case_intakes WHERE case_id=?",
            (case_id,),
        )
        .fetchone()[0]
        == 0
    )
    assert (
        upgraded._conn().execute("SELECT MAX(version) FROM schema_version").fetchone()[0]
        == db_module._CURRENT_VERSION
    )


def _protected_case(db: MeshDB) -> str:
    return db.open_protected_case(
        objective="Determine whether the registered output satisfies the owner requirement.",
        session_id="manager-session",
        owner_input=_OWNER_INPUT,
        source_kind="web",
        source_ref="owner-turn-1",
        actor_identity="operator:web:user-1",
        invocation_id="invoke-1",
        obligations=[
            {
                "obligation_id": "owner-requirement",
                "requirement": "The registered output satisfies the owner requirement.",
                "required": True,
            }
        ],
    )


def _terminal_job(db: MeshDB, case_id: str, job_id: str) -> str:
    result = "registered output for this Case"
    db._conn().execute(
        """
        INSERT INTO jobs (
            id, session_id, node_id, label, started_at, finished_at, status,
            exit_code, tail, created_at, updated_at, launch_case_id
        ) VALUES (?, ?, ?, ?, ?, ?, 'done', 0, ?, ?, ?, ?)
        """,
        (
            job_id,
            None,
            "node-1",
            "evidence job",
            "2026-12-04T00:00:00+00:00",
            "2026-12-04T00:00:01+00:00",
            result,
            "2026-12-04T00:00:00+00:00",
            "2026-12-04T00:00:01+00:00",
            case_id,
        ),
    )
    return db.resolve_case_evidence_ref(case_id, f"job:{job_id}").digest


def _submission(db: MeshDB, case_id: str, *, claim: str = _CLAIM) -> str:
    db._conn().execute(
        """
        INSERT OR IGNORE INTO delegated_assignments (
            assignment_id, case_id, requester_session_id, worker_session_id,
            expected_deliverable, active_turn_id, state, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, 'completed', ?)
        """,
        (
            "assignment-1",
            case_id,
            "manager-session",
            "worker-session",
            "registered output",
            "worker-task-1",
            "2026-12-04T00:00:01+00:00",
        ),
    )
    db._conn().execute(
        "INSERT OR IGNORE INTO assignment_dispositions (turn_id, payload) VALUES (?, ?)",
        ("worker-task-1", json.dumps({"disposition": "completed", "evidence": ["job:job-1"]})),
    )
    return db.submit_case_evidence(
        case_id=case_id,
        submission_id="submission-1",
        obligation_id="owner-requirement",
        revision=1,
        assignment_id="assignment-1",
        task_id="worker-task-1",
        submitter_id="worker-session",
        claims=[{"claim": claim, "evidence_refs": ["job:job-1"]}],
    )


def _acceptance_receipt(db: MeshDB, case_id: str, digest: str) -> str:
    db.record_case_evidence_read(
        case_id=case_id,
        submission_id="submission-1",
        revision=1,
        session_id="reviewer:session-2",
        ref_id="job:job-1",
    )
    return db.record_case_review_receipt(
        case_id=case_id,
        receipt_id="receipt-1",
        submission_id="submission-1",
        revision=1,
        reviewer_id="reviewer:session-2",
        verdict="accept",
        inspected_digests={"job:job-1": digest},
    )


def _case_closure_receipt(db: MeshDB, case_id: str) -> str:
    db.record_case_evidence_read(
        case_id=case_id,
        submission_id="submission-1",
        revision=1,
        session_id="closure-reviewer:session-3",
        ref_id="job:job-1",
    )
    return db.record_case_closure_receipt(
        case_id=case_id,
        receipt_id="case-receipt-1",
        revision=1,
        reviewer_id="closure-reviewer:session-3",
        verdict="accept",
        challenge={
            "expected_outcome": "The owner requirement is met by the registered result.",
            "strongest_mismatch": "The result could be unrelated to the requested requirement.",
            "check_ref": "job:job-1",
            "check_operation": "Inspect the terminal job result against the owner requirement.",
            "check_result": "The registered result directly addresses the requested requirement.",
        },
    )


def test_protected_close_rejects_evidence_less_met_claim(tmp_path):
    db = MeshDB(str(tmp_path / "mesh.db"))
    case_id = _protected_case(db)

    with pytest.raises(CaseCloseBlocked):
        db.close_case(
            case_id,
            criteria_reconciliation=[
                {
                    "criterion": "The registered output satisfies the owner requirement.",
                    "status": "met",
                }
            ],
        )


def test_protected_close_requires_independent_case_receipt(tmp_path):
    db = MeshDB(str(tmp_path / "mesh.db"))
    case_id = _protected_case(db)
    _terminal_job(db, case_id, "job-1")
    _submission(db, case_id)
    db.append_flow_event(
        case_id, "task.dispatched", "manager", entity_type="task", entity_id="task-extra-1"
    )
    db.append_flow_event(
        case_id, "task.dispatched", "manager", entity_type="task", entity_id="task-extra-2"
    )

    with pytest.raises(CaseCloseBlocked):
        db.close_case(case_id)


@pytest.mark.parametrize(
    "claim",
    [
        _CLAIM,
        "No qualifying output was found in the registered artifact.",
    ],
    ids=["positive", "valid-negative"],
)
def test_protected_case_closes_on_one_fresh_independent_receipt(tmp_path, claim):
    db = MeshDB(str(tmp_path / "mesh.db"))
    case_id = _protected_case(db)
    digest = _terminal_job(db, case_id, "job-1")
    _submission(db, case_id, claim=claim)
    _acceptance_receipt(db, case_id, digest)
    _case_closure_receipt(db, case_id)

    assert db.close_case(case_id) is True


def test_protected_case_rejects_author_self_acceptance(tmp_path):
    db = MeshDB(str(tmp_path / "mesh.db"))
    case_id = _protected_case(db)
    digest = _terminal_job(db, case_id, "job-1")
    _submission(db, case_id)

    with pytest.raises(ValueError):
        db.record_case_review_receipt(
            case_id=case_id,
            receipt_id="receipt-1",
            submission_id="submission-1",
            revision=1,
            reviewer_id="worker-session",
            verdict="accept",
            inspected_digests={"job:job-1": digest},
        )


def test_protected_contract_revision_rejects_stale_compare_and_swap(tmp_path):
    db = MeshDB(str(tmp_path / "mesh.db"))
    case_id = _protected_case(db)
    update = {
        "expected_revision": 1,
        "interpretation": "Revised, owner-authorized interpretation.",
        "obligations": [
            {
                "obligation_id": "owner-requirement",
                "requirement": "Revised requirement.",
                "required": True,
            }
        ],
        "actor_identity": "operator:web:user-1",
        "authorization_ref": "operator-capability-1",
    }

    assert db.revise_case_contract(case_id, **update) == 2
    assert db.revise_case_contract(case_id, **update) == 2
    changed = {**update, "interpretation": "Different stale interpretation."}
    with pytest.raises(ValueError):
        db.revise_case_contract(case_id, **changed)
    versions = (
        db._conn()
        .execute(
            "SELECT revision, obligations_json FROM case_contract_revisions WHERE case_id=? ORDER BY revision",
            (case_id,),
        )
        .fetchall()
    )
    assert len(versions) == 2
    assert "The registered output satisfies" in versions[0]["obligations_json"]
    assert "Revised requirement." in versions[1]["obligations_json"]


def test_protected_contract_revision_refuses_live_or_unresolved_worker_assignment(tmp_path):
    db = MeshDB(str(tmp_path / "mesh.db"))
    case_id = _protected_case(db)
    task_id = "worker-turn-1"
    db._conn().execute(
        "INSERT INTO delegated_assignments (assignment_id, case_id, requester_session_id, "
        "worker_session_id, expected_deliverable, active_turn_id, state, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, 'active', ?)",
        (
            task_id,
            case_id,
            "manager-session",
            "worker-session",
            "verified result",
            task_id,
            "2026-12-04T00:00:00+00:00",
        ),
    )

    with pytest.raises(ValueError, match="assignment.*active.*resolve"):
        db.revise_case_contract(
            case_id,
            expected_revision=1,
            interpretation="Clarify the owner request.",
            obligations=[
                {
                    "obligation_id": "owner-goal",
                    "requirement": "Verify the owner request and record the actual evidence.",
                    "required": True,
                }
            ],
            actor_identity="operator:web:user-1",
            authorization_ref="operator-revision-2",
        )

    case = db.get_flow_run(case_id)
    assert case is not None and case["active_revision"] == 1
    assignment = (
        db._conn()
        .execute(
            "SELECT state FROM delegated_assignments WHERE assignment_id=?",
            (task_id,),
        )
        .fetchone()
    )
    assert assignment is not None and assignment["state"] == "active"


def test_protected_case_can_cancel_without_satisfying_obligations(tmp_path):
    db = MeshDB(str(tmp_path / "mesh.db"))
    case_id = _protected_case(db)

    assert db.close_case(case_id, outcome="cancelled", actor="operator:web:user-1") is True
    row = db.get_flow_run(case_id)
    assert row["status"] == "cancelled"
    assert row.get("disposition") in {"cancelled", "abandoned"}


def test_protected_case_recovery_reconstructs_pending_obligation(tmp_path):
    db_path = str(tmp_path / "mesh.db")
    db = MeshDB(db_path)
    case_id = _protected_case(db)
    _terminal_job(db, case_id, "job-1")
    _submission(db, case_id)

    recovered = MeshDB(db_path).get_case_brief(case_id)
    assert recovered["acceptance"]["active_revision"] == 1
    assert recovered["acceptance"]["obligations"][0]["obligation_id"] == "owner-requirement"
    assert recovered["acceptance"]["obligations"][0]["state"] == "awaiting_review"


def test_protected_case_preserves_original_intake_across_revision_and_retry(tmp_path):
    db = MeshDB(str(tmp_path / "mesh.db"))
    case_id = _protected_case(db)
    assert _protected_case(db) == case_id
    original = db.get_case_intake(case_id)
    assert original.owner_input == _OWNER_INPUT
    assert original.owner_digest == hashlib.sha256(_OWNER_INPUT.encode("utf-8")).hexdigest()

    assert (
        db.revise_case_contract(
            case_id,
            expected_revision=1,
            interpretation="Authorized clarification of the owner objective.",
            obligations=[
                {
                    "obligation_id": "owner-requirement",
                    "requirement": "Clarified requirement.",
                    "required": True,
                }
            ],
            actor_identity="operator:web:user-1",
            authorization_ref="operator-capability-1",
        )
        == 2
    )
    revised = db.get_case_intake(case_id)
    assert revised.owner_input == original.owner_input
    assert revised.owner_digest == original.owner_digest
    with pytest.raises(ValueError):
        db.update_flow_run(case_id, objective_lock="silently replaced owner intent")
    with pytest.raises(OwnershipConflictError):
        db.open_protected_case(
            objective="Determine whether the registered output satisfies the owner requirement.",
            session_id="manager-session",
            owner_input=_OWNER_INPUT,
            source_kind="web",
            source_ref="owner-turn-1",
            actor_identity="operator:web:user-1",
            invocation_id="invoke-1",
            obligations=[
                {
                    "obligation_id": "owner-requirement",
                    "requirement": "A different requirement under the same invocation.",
                    "required": True,
                }
            ],
        )


def test_protected_submission_retry_is_idempotent_and_conflicts_on_body_change(tmp_path):
    db = MeshDB(str(tmp_path / "mesh.db"))
    case_id = _protected_case(db)
    _terminal_job(db, case_id, "job-1")

    first = _submission(db, case_id)
    replay = _submission(db, case_id)
    assert replay == first
    with pytest.raises(OwnershipConflictError):
        db.submit_case_evidence(
            case_id=case_id,
            submission_id="submission-1",
            obligation_id="owner-requirement",
            revision=1,
            assignment_id="assignment-1",
            task_id="worker-task-1",
            submitter_id="worker-session",
            claims=[{"claim": "changed request body", "evidence_refs": ["job:job-1"]}],
        )


def test_submission_requires_final_disposition_and_cannot_replace_pending_review(tmp_path):
    db = MeshDB(str(tmp_path / "mesh.db"))
    case_id = _protected_case(db)
    _terminal_job(db, case_id, "job-1")
    _submission(db, case_id)

    with pytest.raises(OwnershipConflictError, match="not accepting"):
        db.submit_case_evidence(
            case_id=case_id,
            submission_id="submission-2",
            obligation_id="owner-requirement",
            revision=1,
            assignment_id="assignment-1",
            task_id="worker-task-1",
            submitter_id="worker-session",
            claims=[{"claim": "replacement", "evidence_refs": ["job:job-1"]}],
        )


def test_rework_receipt_revokes_original_worker_submission_capability(tmp_path):
    db = MeshDB(str(tmp_path / "mesh.db"))
    case_id = _protected_case(db)
    digest = _terminal_job(db, case_id, "job-1")
    _submission(db, case_id)
    token = db.issue_case_capability(
        case_id=case_id,
        session_id="worker-session",
        role="worker",
        actions=["submit"],
        assignment_id="assignment-1",
        revision=1,
    )
    db.record_case_evidence_read(
        case_id=case_id,
        submission_id="submission-1",
        revision=1,
        session_id="reviewer-session",
        ref_id="job:job-1",
    )
    db.record_case_review_receipt(
        case_id=case_id,
        receipt_id="rework-receipt",
        submission_id="submission-1",
        revision=1,
        reviewer_id="reviewer-session",
        verdict="rework_requested",
        inspected_digests={"job:job-1": digest},
        challenge={"reason": "clarify result"},
    )

    with pytest.raises(ScopeForbiddenError):
        db.validate_case_capability(
            token,
            case_id=case_id,
            session_id="worker-session",
            action="submit",
            assignment_id="assignment-1",
            revision=1,
            role="worker",
        )


def test_case_capability_rejects_wrong_case_and_expired_token(tmp_path):
    db = MeshDB(str(tmp_path / "mesh.db"))
    case_id = _protected_case(db)
    other_case_id = db.open_case("legacy case", "other-manager")
    _terminal_job(db, case_id, "job-1")
    _submission(db, case_id)
    token = db.issue_case_capability(
        case_id=case_id,
        session_id="worker-session",
        role="worker",
        actions=["submit"],
        assignment_id="assignment-1",
        revision=1,
        ttl_sec=120,
    )

    with pytest.raises(ScopeForbiddenError):
        db.validate_case_capability(
            token,
            case_id=other_case_id,
            session_id="worker-session",
            action="submit",
            assignment_id="assignment-1",
            revision=1,
        )
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    db._conn().execute(
        "UPDATE case_capabilities SET expires_at='2000-01-01T00:00:00+00:00' WHERE token_hash=?",
        (token_hash,),
    )
    with pytest.raises(ScopeForbiddenError):
        db.validate_case_capability(
            token,
            case_id=case_id,
            session_id="worker-session",
            action="submit",
            assignment_id="assignment-1",
            revision=1,
        )


def test_evidence_replacement_invalidates_previous_review_receipt(tmp_path):
    db = MeshDB(str(tmp_path / "mesh.db"))
    case_id = _protected_case(db)
    digest = _terminal_job(db, case_id, "job-1")
    _submission(db, case_id)
    _acceptance_receipt(db, case_id, digest)
    _case_closure_receipt(db, case_id)
    db._conn().execute("UPDATE jobs SET tail='replacement output' WHERE id='job-1'")

    with pytest.raises(CaseCloseBlocked):
        db.close_case(case_id)


def test_closure_review_rejects_stale_read_for_non_challenge_reference(tmp_path):
    db = MeshDB(str(tmp_path / "mesh.db"))
    case_id = _protected_case(db)
    _terminal_job(db, case_id, "job-1")
    second_digest = _terminal_job(db, case_id, "job-2")
    db._conn().execute(
        "INSERT INTO delegated_assignments (assignment_id, case_id, requester_session_id, "
        "worker_session_id, expected_deliverable, active_turn_id, state, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, 'completed', ?)",
        (
            "assignment-1",
            case_id,
            "manager-session",
            "worker-session",
            "registered output",
            "worker-task-1",
            "2026-12-04T00:00:01+00:00",
        ),
    )
    db._conn().execute(
        "INSERT INTO assignment_dispositions (turn_id, payload) VALUES (?, ?)",
        ("worker-task-1", json.dumps({"disposition": "completed", "evidence": ["job:job-1"]})),
    )
    db._conn().execute(
        "UPDATE assignment_dispositions SET payload=? WHERE turn_id=?",
        (
            json.dumps({"disposition": "completed", "evidence": ["job:job-1", "job:job-2"]}),
            "worker-task-1",
        ),
    )
    db.submit_case_evidence(
        case_id=case_id,
        submission_id="submission-1",
        obligation_id="owner-requirement",
        revision=1,
        assignment_id="assignment-1",
        task_id="worker-task-1",
        submitter_id="worker-session",
        claims=[
            {
                "claim": _CLAIM,
                "evidence_refs": ["job:job-1", "job:job-2"],
            }
        ],
    )
    db.record_case_evidence_read(
        case_id=case_id,
        submission_id="submission-1",
        revision=1,
        session_id="closure-reviewer:session-3",
        ref_id="job:job-1",
    )
    db.record_case_evidence_read(
        case_id=case_id,
        submission_id="submission-1",
        revision=1,
        session_id="closure-reviewer:session-3",
        ref_id="job:job-2",
    )
    db._conn().execute("UPDATE jobs SET tail='replacement output' WHERE id='job-1'")
    replacement_digest = db.resolve_case_evidence_ref(case_id, "job:job-1").digest
    for ref_id in ("job:job-1", "job:job-2"):
        db.record_case_evidence_read(
            case_id=case_id,
            submission_id="submission-1",
            revision=1,
            session_id="reviewer:session-4",
            ref_id=ref_id,
        )
    db.record_case_review_receipt(
        case_id=case_id,
        receipt_id="receipt-1",
        submission_id="submission-1",
        revision=1,
        reviewer_id="reviewer:session-4",
        verdict="accept",
        inspected_digests={"job:job-1": replacement_digest, "job:job-2": second_digest},
    )

    with pytest.raises(ScopeForbiddenError, match="current evidence"):
        db.record_case_closure_receipt(
            case_id=case_id,
            receipt_id="case-receipt-1",
            revision=1,
            reviewer_id="closure-reviewer:session-3",
            verdict="accept",
            challenge={
                "expected_outcome": "The owner requirement is met by the registered result.",
                "strongest_mismatch": "The result could be unrelated to the requested requirement.",
                "check_ref": "job:job-2",
                "check_operation": "Inspect the terminal job result against the owner requirement.",
                "check_result": "The second current result directly addresses the requirement.",
            },
        )


def test_protected_case_terminal_status_cannot_be_written_by_generic_update(tmp_path):
    db = MeshDB(str(tmp_path / "mesh.db"))
    case_id = _protected_case(db)

    with pytest.raises(ValueError, match="close_case"):
        db.update_flow_run(case_id, status="closed")

    assert db.get_flow_run(case_id)["status"] is None


@pytest.mark.parametrize("verdict,closes", [("review.waived", True), ("review.accepted", False)])
def test_protected_close_with_the_assignment_of_a_released_worker(tmp_path, verdict, closes):
    db = MeshDB(str(tmp_path / "mesh.db"))
    case_id = _protected_case(db)
    digest = _terminal_job(db, case_id, "job-1")
    _submission(db, case_id)
    db._conn().execute(
        "INSERT INTO sessions (session_id, backend, repo_path, status, created_at, updated_at) "
        "VALUES ('gone-worker', 'claude', '/tmp', 'closed', '2026-12-04', '2026-12-04')"
    )
    db._conn().execute(
        "INSERT INTO delegated_assignments (assignment_id, case_id, requester_session_id, "
        "worker_session_id, expected_deliverable, active_turn_id, state, updated_at) "
        "VALUES ('a2', ?, 'manager-session', 'gone-worker', 'more', 'a2', 'unresolved', "
        "'2026-12-04')",
        (case_id,),
    )
    # Written directly: record_review refuses an 'accepted' with no report.
    db._conn().execute(
        "INSERT INTO flow_events (flow_run_id, event_type, actor, entity_type, entity_id, "
        "created_at) VALUES (?, ?, 'manager', 'task', 'a2', '2026-12-04')",
        (case_id, verdict),
    )
    _acceptance_receipt(db, case_id, digest)
    _case_closure_receipt(db, case_id)

    if closes:
        assert db.close_case(case_id) is True
    else:
        with pytest.raises(CaseCloseBlocked, match="a2 is unresolved"):
            db.close_case(case_id)
