"""A111 protected Case HTTP boundary tests over a real isolated MeshDB."""

from __future__ import annotations

import json
from types import SimpleNamespace

from fastapi.testclient import TestClient

from src.control import control_api
from src.control.db import MeshDB
from src.core import SessionStatus
from src.orchestrator import TaskOrchestrator
from src.services.session_service import SessionService
from src.services.session_store import SessionStore


class _StubOrchestrator:
    def __init__(self) -> None:
        self.session_service = SessionService(
            SessionStore(), repo_path_validator=lambda _path: None
        )


def _protected_submission(db: MeshDB) -> tuple[str, str, str]:
    case_id: str = db.open_protected_case(
        objective="Check the requested result",
        session_id="manager-session",
        owner_input="Check the requested result exactly",
        source_kind="web",
        source_ref="request-17",
        actor_identity="operator:web:abc123",
        invocation_id="invoke-17",
        obligations=[
            {
                "obligation_id": "owner-objective",
                "requirement": "Check the requested result exactly",
            }
        ],
    )
    result: str = "verified result body"
    db._conn().execute(
        "INSERT INTO jobs (id, session_id, node_id, label, started_at, finished_at, status, "
        "exit_code, tail, created_at, updated_at, launch_case_id) "
        "VALUES (?, NULL, ?, ?, ?, ?, 'done', 0, ?, ?, ?, ?)",
        (
            "job-17",
            "node-1",
            "verification",
            "2026-12-04T00:00:00+00:00",
            "2026-12-04T00:00:01+00:00",
            result,
            "2026-12-04T00:00:00+00:00",
            "2026-12-04T00:00:01+00:00",
            case_id,
        ),
    )
    db._conn().execute(
        "INSERT INTO delegated_assignments (assignment_id, case_id, requester_session_id, "
        "worker_session_id, expected_deliverable, active_turn_id, state, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, 'completed', ?)",
        (
            "assignment-17",
            case_id,
            "manager-session",
            "worker-session",
            "verified result",
            "task-17",
            "2026-12-04T00:00:01+00:00",
        ),
    )
    db._conn().execute(
        "INSERT INTO assignment_dispositions (turn_id, payload) VALUES (?, ?)",
        ("task-17", json.dumps({"disposition": "completed", "evidence": ["job:job-17"]})),
    )
    submission_id: str = db.submit_case_evidence(
        case_id=case_id,
        submission_id="submission-17",
        obligation_id="owner-objective",
        revision=1,
        assignment_id="assignment-17",
        task_id="task-17",
        submitter_id="worker-session",
        claims=[{"claim": "The owner request is addressed", "evidence_refs": ["job:job-17"]}],
    )
    db.create_flow_link(
        case_id, "session", "reviewer-session", role="reviewer", created_by="controller"
    )
    return case_id, submission_id, result


def test_case_evidence_api_requires_scoped_reviewer_and_records_read(monkeypatch, tmp_path):
    import src.control.db as db_module

    db: MeshDB = MeshDB(str(tmp_path / "mesh.db"))
    case_id, submission_id, expected_content = _protected_submission(db)
    token: str = db.issue_case_capability(
        case_id=case_id,
        session_id="reviewer-session",
        role="reviewer",
        actions=["read", "read_evidence", "review"],
        principal_id="reviewer:reviewer-session",
        submission_id=submission_id,
        revision=1,
        ttl_sec=300,
    )
    monkeypatch.setattr(db_module, "get_db", lambda: db)
    monkeypatch.setattr(control_api, "_dashboard_token", lambda: "dashboard-token")
    monkeypatch.setattr(control_api, "_worker_token", lambda: "worker-token")
    monkeypatch.setattr(control_api, "_explicit_dashboard_token", lambda: "dashboard-token")
    monkeypatch.setattr(
        control_api,
        "_token_accepted",
        lambda candidate: candidate in {"dashboard-token", "worker-token"},
    )
    client: TestClient = TestClient(control_api.build_control_api(_StubOrchestrator()))
    headers: dict[str, str] = {
        "Authorization": f"AITeamCase {token}",
        "X-AI-Team-Session-ID": "reviewer-session",
    }

    response = client.get(
        f"/api/cases/{case_id}/submissions/{submission_id}/evidence/job%3Ajob-17?revision=1",
        headers=headers,
    )

    assert response.status_code == 200, response.text
    payload: dict[str, object] = response.json()
    assert json.loads(str(payload["content"]))["tail"] == expected_content
    assert payload["digest"] == db.resolve_case_evidence_ref(case_id, "job:job-17").digest
    assert (
        db._conn()
        .execute(
            "SELECT 1 FROM case_evidence_reads WHERE case_id=? AND submission_id=? "
            "AND session_id=? AND ref_id=?",
            (case_id, submission_id, "reviewer-session", "job:job-17"),
        )
        .fetchone()
        is not None
    )

    forged_session = client.get(
        f"/api/cases/{case_id}/submissions/{submission_id}/evidence/job%3Ajob-17?revision=1",
        headers={**headers, "X-AI-Team-Session-ID": "worker-session"},
    )
    worker_bearer = client.get(
        f"/api/cases/{case_id}/submissions/{submission_id}/evidence/job%3Ajob-17?revision=1",
        headers={"Authorization": "Bearer worker-token"},
    )
    assert forged_session.status_code == 403
    assert worker_bearer.status_code == 403


def test_protected_manager_cache_checks_credential_and_binds_body_digest(monkeypatch, tmp_path):
    from config import config as app_config
    from src.control.turn_queue import OwnershipConflictError

    orchestrator = _StubOrchestrator()
    calls: list[dict[str, object]] = []

    async def invoke_manager(**kwargs):
        calls.append(kwargs)
        if kwargs["objective"] != "first owner objective":
            raise OwnershipConflictError(
                "protected Case invocation was replayed with different input"
            )
        return {"ok": True, "case_id": "case-secret", "task_id": "task-secret"}

    orchestrator.invoke_manager = invoke_manager
    monkeypatch.setattr(app_config.mesh, "protected_cases_enabled", True)
    monkeypatch.setattr(control_api, "_dashboard_token", lambda: "dashboard-token")
    monkeypatch.setattr(control_api, "_worker_token", lambda: "worker-token")
    monkeypatch.setattr(control_api, "_explicit_dashboard_token", lambda: "dashboard-token")
    monkeypatch.setattr(
        control_api,
        "_token_accepted",
        lambda candidate: candidate in {"dashboard-token", "worker-token"},
    )
    monkeypatch.setattr(
        control_api,
        "_is_explicit_dashboard_credential",
        lambda candidate: candidate == "Bearer dashboard-token",
    )
    client: TestClient = TestClient(control_api.build_control_api(orchestrator))
    headers: dict[str, str] = {
        "Authorization": "Bearer dashboard-token",
        "Idempotency-Key": "manager-cache-a111",
    }
    body: dict[str, str] = {
        "objective": "first owner objective",
        "repo_path": str(tmp_path),
    }

    first = client.post("/api/manager", headers=headers, json=body)
    replay_without_dashboard_credential = client.post(
        "/api/manager",
        headers={**headers, "Authorization": "Bearer worker-token"},
        json=body,
    )
    changed_body = client.post(
        "/api/manager",
        headers=headers,
        json={**body, "objective": "changed owner objective"},
    )

    assert first.status_code == 200
    assert replay_without_dashboard_credential.status_code == 403
    assert "case-secret" not in replay_without_dashboard_credential.text
    assert changed_body.status_code == 409
    assert len(calls) == 2


def test_protected_close_accepts_one_dispatch_without_legacy_activity_gate(monkeypatch, tmp_path):
    import src.control.db as db_module

    db: MeshDB = MeshDB(str(tmp_path / "mesh.db"))
    case_id, submission_id, _ = _protected_submission(db)
    evidence_ref: str = "job:job-17"
    evidence_digest: str = db.resolve_case_evidence_ref(case_id, evidence_ref).digest
    db.append_flow_event(
        case_id,
        "task.dispatched",
        "manager",
        entity_type="task",
        entity_id="task-17",
    )
    db.record_case_evidence_read(
        case_id=case_id,
        submission_id=submission_id,
        revision=1,
        session_id="reviewer:task-review",
        ref_id=evidence_ref,
    )
    db.record_case_review_receipt(
        case_id=case_id,
        receipt_id="task-review-17",
        submission_id=submission_id,
        revision=1,
        reviewer_id="reviewer:task-review",
        verdict="accept",
        inspected_digests={evidence_ref: evidence_digest},
    )
    db.record_case_evidence_read(
        case_id=case_id,
        submission_id=submission_id,
        revision=1,
        session_id="reviewer:case-review",
        ref_id=evidence_ref,
    )
    db.record_case_closure_receipt(
        case_id=case_id,
        receipt_id="case-review-17",
        revision=1,
        reviewer_id="reviewer:case-review",
        verdict="accept",
        challenge={
            "expected_outcome": "The owner request is addressed by this result.",
            "strongest_mismatch": "The registered output might not address the owner request.",
            "check_ref": evidence_ref,
            "check_operation": "Inspect the terminal job result against the owner request.",
            "check_result": "The registered output addresses the requested result.",
        },
    )
    manager_token: str = db.issue_case_capability(
        case_id=case_id,
        session_id="manager-session",
        role="manager",
        actions=["close"],
        principal_id="manager:manager-session",
        ttl_sec=300,
    )
    monkeypatch.setattr(db_module, "get_db", lambda: db)
    monkeypatch.setattr(control_api, "_dashboard_token", lambda: "dashboard-token")
    monkeypatch.setattr(control_api, "_worker_token", lambda: "worker-token")
    monkeypatch.setattr(control_api, "_explicit_dashboard_token", lambda: "dashboard-token")
    monkeypatch.setattr(
        control_api,
        "_token_accepted",
        lambda candidate: candidate in {"dashboard-token", "worker-token"},
    )
    monkeypatch.setenv("MANAGER_ADVANCEMENT_GATE", "1")

    orchestrator = TaskOrchestrator.__new__(TaskOrchestrator)
    orchestrator.session_service = SessionService(
        SessionStore(), repo_path_validator=lambda _path: None
    )
    orchestrator.session_store = orchestrator.session_service.store
    client: TestClient = TestClient(control_api.build_control_api(orchestrator))
    response = client.post(
        f"/api/cases/{case_id}/close",
        headers={
            "Authorization": f"AITeamCase {manager_token}",
            "X-AI-Team-Session-ID": "manager-session",
        },
        json={
            "outcome": "closed",
            "continuation_plan": "Close this completed outcome; no extra worker dispatch is needed.",
        },
    )

    assert response.status_code == 200, response.text
    assert response.json() == {"ok": True, "closed": True, "reason": None}
    assert db.get_flow_run(case_id)["status"] == "closed"
    detail = client.get(f"/api/work/{case_id}", headers={"Authorization": "Bearer dashboard-token"})
    assert detail.status_code == 200, detail.text
    assert detail.json()["record"]["disposition"] == "objective_satisfied"
    assert (
        len(
            [
                event
                for event in db.list_flow_events(case_id)
                if event["event_type"] == "task.dispatched"
            ]
        )
        == 1
    )


def test_protected_manager_cannot_cancel_objective_through_close_capability(monkeypatch, tmp_path):
    import src.control.db as db_module

    db: MeshDB = MeshDB(str(tmp_path / "mesh.db"))
    case_id, _, _ = _protected_submission(db)
    manager_token: str = db.issue_case_capability(
        case_id=case_id,
        session_id="manager-session",
        role="manager",
        actions=["close"],
        principal_id="manager:manager-session",
        ttl_sec=300,
    )
    monkeypatch.setattr(db_module, "get_db", lambda: db)
    monkeypatch.setattr(control_api, "_dashboard_token", lambda: "dashboard-token")
    monkeypatch.setattr(control_api, "_worker_token", lambda: "worker-token")
    monkeypatch.setattr(control_api, "_explicit_dashboard_token", lambda: "dashboard-token")
    monkeypatch.setattr(
        control_api,
        "_token_accepted",
        lambda candidate: candidate in {"dashboard-token", "worker-token"},
    )
    orchestrator = _StubOrchestrator()
    orchestrator.close_case = lambda case_id, **kwargs: {
        "ok": True,
        "closed": db.close_case(case_id, outcome=kwargs["outcome"], actor=kwargs["actor"]),
        "reason": None,
    }
    client: TestClient = TestClient(control_api.build_control_api(orchestrator))

    response = client.post(
        f"/api/cases/{case_id}/close",
        headers={
            "Authorization": f"AITeamCase {manager_token}",
            "X-AI-Team-Session-ID": "manager-session",
        },
        json={"outcome": "cancelled", "continuation_plan": "cancel this objective"},
    )

    assert response.status_code == 403, response.text
    assert db.get_flow_run(case_id)["status"] is None

    operator_response = client.post(
        f"/api/cases/{case_id}/operator-close",
        headers={"Authorization": "Bearer dashboard-token"},
        json={"reason": "Owner withdrew the objective"},
    )
    assert operator_response.status_code == 200, operator_response.text
    assert operator_response.json() == {"ok": True, "closed": True, "reason": None}
    assert db.get_flow_run(case_id)["status"] == "cancelled"
    assert any(
        event["event_type"] == "case.operator_cancelled" for event in db.list_flow_events(case_id)
    )


def test_orphan_sweep_reports_cancellation_and_requires_operator_scope_for_protected_cases(
    monkeypatch, tmp_path
) -> None:
    import src.control.db as db_module

    db: MeshDB = MeshDB(str(tmp_path / "mesh.db"))
    protected_id, _, _ = _protected_submission(db)
    legacy_id: str = db.open_case("legacy orphan", "legacy-manager", role="manager")
    monkeypatch.setattr(db_module, "get_db", lambda: db)
    monkeypatch.setattr(control_api, "_dashboard_token", lambda: "dashboard-token")
    monkeypatch.setattr(control_api, "_worker_token", lambda: "worker-token")
    monkeypatch.setattr(control_api, "_explicit_dashboard_token", lambda: "dashboard-token")
    monkeypatch.setattr(
        control_api,
        "_token_accepted",
        lambda candidate: candidate in {"dashboard-token", "worker-token"},
    )
    orchestrator = TaskOrchestrator.__new__(TaskOrchestrator)
    orchestrator.session_store = SimpleNamespace(
        get=lambda _sid, strict=False: SimpleNamespace(status=SessionStatus.CLOSED)
    )
    with TestClient(control_api.build_control_api(orchestrator)) as client:
        legacy_sweep = client.post(
            "/api/cases/orphans/sweep", headers={"Authorization": "Bearer worker-token"}, json={}
        )
        assert legacy_sweep.status_code == 200, legacy_sweep.text
        assert [row["case_id"] for row in legacy_sweep.json()["cleaned"]] == [legacy_id]
        assert db.get_flow_run(legacy_id)["status"] == "cancelled"
        assert db.get_flow_run(protected_id)["status"] is None

        operator_sweep = client.post(
            "/api/cases/orphans/sweep", headers={"Authorization": "Bearer dashboard-token"}, json={}
        )
        assert operator_sweep.status_code == 200, operator_sweep.text
        assert [row["case_id"] for row in operator_sweep.json()["cleaned"]] == [protected_id]
        assert db.get_flow_run(protected_id)["disposition"] == "cancelled"
        events = db.list_flow_events(protected_id)
        cancellation = next(event for event in events if event["to_state"] == "cancelled")
        assert cancellation["actor"].startswith("operator:web:")
