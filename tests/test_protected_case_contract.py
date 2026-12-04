"""A111 P0 RED contract tests for evidence-bound protected Case closure."""

import hashlib

import pytest

from src.control.db import CaseCloseBlocked, MeshDB


_OWNER_INPUT = "Determine whether the registered output satisfies the owner requirement."
_CLAIM = "The registered output satisfies the owner requirement."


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
            job_id, "worker-session", "node-1", "evidence job", "2026-12-04T00:00:00+00:00",
            "2026-12-04T00:00:01+00:00", result, "2026-12-04T00:00:00+00:00",
            "2026-12-04T00:00:01+00:00", case_id,
        ),
    )
    return hashlib.sha256(result.encode("utf-8")).hexdigest()


def _submission(db: MeshDB, case_id: str, *, claim: str = _CLAIM) -> str:
    db._conn().execute(
        """
        INSERT INTO delegated_assignments (
            assignment_id, case_id, requester_session_id, worker_session_id,
            expected_deliverable, active_turn_id, state, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, 'completed', ?)
        """,
        (
            "assignment-1", case_id, "manager-session", "worker-session",
            "registered output", "worker-task-1", "2026-12-04T00:00:01+00:00",
        ),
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
    return db.record_case_review_receipt(
        case_id=case_id,
        receipt_id="receipt-1",
        submission_id="submission-1",
        revision=1,
        reviewer_id="reviewer:session-2",
        verdict="accept",
        inspected_digests={"job:job-1": digest},
    )


@pytest.mark.xfail(
    strict=True,
    reason="A111 P0: a caller's text-only `met` claim is not evidence for a protected Case",
)
def test_protected_close_rejects_evidence_less_met_claim(tmp_path):
    db = MeshDB(str(tmp_path / "mesh.db"))
    case_id = _protected_case(db)

    with pytest.raises(CaseCloseBlocked):
        db.close_case(
            case_id,
            criteria_reconciliation=[
                {"criterion": "The registered output satisfies the owner requirement.", "status": "met"}
            ],
        )


@pytest.mark.xfail(
    strict=True,
    reason="A111 P0: a submission without an independent current receipt cannot close a Case",
)
def test_protected_close_requires_independent_case_receipt(tmp_path):
    db = MeshDB(str(tmp_path / "mesh.db"))
    case_id = _protected_case(db)
    _terminal_job(db, case_id, "job-1")
    _submission(db, case_id)
    db.append_flow_event(case_id, "task.dispatched", "manager", entity_type="task", entity_id="task-extra-1")
    db.append_flow_event(case_id, "task.dispatched", "manager", entity_type="task", entity_id="task-extra-2")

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
@pytest.mark.xfail(
    strict=True,
    reason="A111 P0: one fresh independent evidence receipt should permit useful first-pass closure",
)
def test_protected_case_closes_on_one_fresh_independent_receipt(tmp_path, claim):
    db = MeshDB(str(tmp_path / "mesh.db"))
    case_id = _protected_case(db)
    digest = _terminal_job(db, case_id, "job-1")
    _submission(db, case_id, claim=claim)
    _acceptance_receipt(db, case_id, digest)

    assert db.close_case(case_id) is True


@pytest.mark.xfail(
    strict=True,
    reason="A111 P0: the submission author cannot be the independent reviewer",
)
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


@pytest.mark.xfail(
    strict=True,
    reason="A111 P0: contract revisions require compare-and-swap against the active revision",
)
def test_protected_contract_revision_rejects_stale_compare_and_swap(tmp_path):
    db = MeshDB(str(tmp_path / "mesh.db"))
    case_id = _protected_case(db)
    update = {
        "expected_revision": 1,
        "interpretation": "Revised, owner-authorized interpretation.",
        "obligations": [
            {"obligation_id": "owner-requirement", "requirement": "Revised requirement.", "required": True}
        ],
        "actor_identity": "operator:web:user-1",
        "authorization_ref": "operator-capability-1",
    }

    assert db.revise_case_contract(case_id, **update) == 2
    with pytest.raises(ValueError):
        db.revise_case_contract(case_id, **update)


@pytest.mark.xfail(
    strict=True,
    reason="A111 P0: explicit cancellation remains available without becoming successful closure",
)
def test_protected_case_can_cancel_without_satisfying_obligations(tmp_path):
    db = MeshDB(str(tmp_path / "mesh.db"))
    case_id = _protected_case(db)

    assert db.close_case(case_id, outcome="cancelled", actor="operator:web:user-1") is True
    row = db.get_flow_run(case_id)
    assert row["status"] == "cancelled"
    assert row.get("disposition") in {"cancelled", "abandoned"}


@pytest.mark.xfail(
    strict=True,
    reason="A111 P0: a fresh DB reader must reconstruct the protected revision and pending obligation",
)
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
