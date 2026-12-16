"""Claim-time protected authority stays bound to the canonical managed turn."""

from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from src.backends.codex_native import CodexBackend
from src.control import control_api, task_server
from src.control import db as db_module
from src.control.db import MeshDB
from src.core.interfaces import Session, SessionStatus
from src.orchestrator import TaskOrchestrator
from src.services.session_service import SessionService
from src.services.session_store import SessionStore
from src.worker.agent import WorkerAgent

NOW = datetime.now(UTC).isoformat()


def _session(db: MeshDB, session_id: str, *, machine_id: str = "worker-a") -> None:
    db.upsert_session(
        Session(
            session_id=session_id,
            backend="claude",
            repo_path="/tmp/repo",
            status=SessionStatus.IDLE,
            created_at=NOW,
            updated_at=NOW,
            machine_id=machine_id,
        )
    )
    db.enroll_session(session_id)


def _claimed_worker_turn(
    db: MeshDB,
    *,
    revise_before_assignment: bool = False,
) -> tuple[str, str, str]:
    _session(db, "manager-session")
    _session(db, "worker-session")
    case_id: str = db.open_protected_case(
        objective="Verify owner request",
        session_id="manager-session",
        owner_input="Verify owner request exactly",
        source_kind="api",
        source_ref="request-1",
        actor_identity="operator:api:test",
        invocation_id="invoke-1",
        obligations=[
            {"obligation_id": "owner-goal", "requirement": "Verify owner request exactly"}
        ],
    )
    if revise_before_assignment:
        db.revise_case_contract(
            case_id,
            expected_revision=1,
            interpretation="The owner expects a complete verification, not only a local check.",
            obligations=[
                {
                    "obligation_id": "owner-goal",
                    "requirement": "Verify the owner request and record the actual evidence.",
                    "required": True,
                }
            ],
            completion_criteria=["Evidence is checked against the owner requirement."],
            actor_identity="operator:web:user-1",
            authorization_ref="operator-revision-2",
        )
    db._conn().execute(
        "UPDATE sessions SET current_case_id=?, case_role='manager' WHERE session_id='manager-session'",
        (case_id,),
    )
    db.create_flow_link(
        case_id, "session", "worker-session", role="worker", created_by="controller"
    )
    db._conn().execute(
        "UPDATE sessions SET current_case_id=?, case_role='worker' WHERE session_id='worker-session'",
        (case_id,),
    )
    db.upsert_node(
        node_id="worker-a",
        tailscale_ip="",
        api_port=9001,
        backends=["claude"],
        max_concurrent=1,
        managed_backends=["claude"],
        incarnation_id="inc-1",
    )
    task_id = str(
        db.enqueue_turn(
            task_id="worker-turn-1",
            session_id="worker-session",
            backend="claude",
            body="Work on the obligation",
            expected_deliverable="Verified result and evidence",
            requester_session_id="manager-session",
            flow_run_id=case_id,
            machine_id="worker-a",
            require_enrolled=True,
        )
    )
    db._conn().execute("UPDATE mesh_tasks SET status='pending' WHERE id=?", (task_id,))
    claim = db.claim_turn(task_id, "worker-a", "worker_daemon", "inc-1")
    return case_id, task_id, str(claim)


def test_managed_claim_mints_and_renews_assignment_bound_case_capability(tmp_path, monkeypatch):
    db = MeshDB(str(tmp_path / "mesh.db"))
    case_id, task_id, _claim_token = _claimed_worker_turn(db)
    monkeypatch.setattr(db_module, "get_db", lambda: db)
    monkeypatch.setattr(task_server, "get_db", lambda: db)
    monkeypatch.setattr(task_server, "_registered_managed_backends", lambda _node: ["claude"])
    monkeypatch.setattr(task_server, "_emit_managed_change", lambda *_args: None)

    first = task_server.claim_managed(
        task_id,
        task_server.ManagedClaimPayload(
            node_id="worker-a",
            carrier_kind="worker_daemon",
            incarnation_id="inc-1",
        ),
    )
    grant = first["case_capability"]
    assert grant["token"]
    assert grant["capability_id"]
    assert grant["token"] not in str(first["task"]["payload"])
    capability = db.validate_case_capability(
        grant["token"],
        case_id=case_id,
        session_id="worker-session",
        action="submit",
        assignment_id=task_id,
        revision=1,
        role="worker",
    )
    assert capability.capability_id == grant["capability_id"]
    stored_hash = (
        db._conn()
        .execute(
            "SELECT token_hash FROM case_capabilities WHERE capability_id=?",
            (grant["capability_id"],),
        )
        .fetchone()[0]
    )
    assert stored_hash == hashlib.sha256(grant["token"].encode()).hexdigest()
    assert grant["token"] not in stored_hash

    replay = task_server.claim_managed(
        task_id,
        task_server.ManagedClaimPayload(
            node_id="worker-a",
            carrier_kind="worker_daemon",
            incarnation_id="inc-1",
            case_capability_id=grant["capability_id"],
        ),
    )
    assert replay["case_capability"] == {"capability_id": grant["capability_id"]}
    assert (
        db._conn()
        .execute(
            "SELECT COUNT(*) FROM case_capabilities WHERE session_id='worker-session' AND revoked_at IS NULL"
        )
        .fetchone()[0]
        == 1
    )


def test_manager_claim_gets_current_manager_scope_only(tmp_path, monkeypatch):
    db = MeshDB(str(tmp_path / "mesh.db"))
    case_id, _worker_task, _worker_claim = _claimed_worker_turn(db)
    manager_task = str(
        db.enqueue_turn(
            task_id="manager-turn-1",
            session_id="manager-session",
            backend="claude",
            body="Review the Case",
            flow_run_id=case_id,
            machine_id="worker-a",
            require_enrolled=True,
        )
    )
    db._conn().execute("UPDATE mesh_tasks SET status='pending' WHERE id=?", (manager_task,))
    db.claim_turn(manager_task, "worker-a", "worker_daemon", "inc-1")
    monkeypatch.setattr(task_server, "get_db", lambda: db)
    monkeypatch.setattr(task_server, "_registered_managed_backends", lambda _node: ["claude"])
    monkeypatch.setattr(task_server, "_emit_managed_change", lambda *_args: None)

    response = task_server.claim_managed(
        manager_task,
        task_server.ManagedClaimPayload(
            node_id="worker-a",
            carrier_kind="worker_daemon",
            incarnation_id="inc-1",
        ),
    )
    grant = response["case_capability"]
    assert grant["token"]
    manager_capability = db.validate_case_capability(
        grant["token"],
        case_id=case_id,
        session_id="manager-session",
        action="close",
        role="manager",
    )
    assert "dispatch" in manager_capability.actions
    assert manager_capability.assignment_id is None
    from src.control.turn_queue import ScopeForbiddenError

    with pytest.raises(ScopeForbiddenError):
        db.validate_case_capability(
            grant["token"],
            case_id=case_id,
            session_id="manager-session",
            action="submit",
            role="manager",
        )

    db.create_flow_link(
        case_id, "session", "replacement-manager", role="manager", created_by="controller"
    )
    with pytest.raises(ScopeForbiddenError):
        db.validate_case_capability(
            grant["token"],
            case_id=case_id,
            session_id="manager-session",
            action="close",
            role="manager",
        )


def _claimed_owner_revision_turn(
    db: MeshDB,
    *,
    case_actor: str = "telegram:42",
    task_actor: str = "telegram:42",
) -> tuple[str, str]:
    _session(db, "manager-session")
    case_id: str = db.open_protected_case(
        objective="Investigate the owner request",
        session_id="manager-session",
        owner_input="Investigate the owner request exactly",
        source_kind="telegram",
        source_ref="telegram-message-17",
        actor_identity=case_actor,
        invocation_id="telegram-invoke-17",
        obligations=[
            {"obligation_id": "owner-goal", "requirement": "Investigate the owner request exactly"}
        ],
    )
    db._conn().execute(
        "UPDATE sessions SET current_case_id=?, case_role='manager' WHERE session_id='manager-session'",
        (case_id,),
    )
    db.upsert_node(
        node_id="worker-a",
        tailscale_ip="",
        api_port=9001,
        backends=["claude"],
        max_concurrent=1,
        managed_backends=["claude"],
        incarnation_id="inc-1",
    )
    task_id: str = str(
        db.enqueue_turn(
            task_id="telegram-revision-turn",
            session_id="manager-session",
            backend="claude",
            body="Clarify the owner request",
            flow_run_id=case_id,
            machine_id="worker-a",
            actor_identity=task_actor,
            turn_source="human",
            require_enrolled=True,
        )
    )
    db._conn().execute("UPDATE mesh_tasks SET status='pending' WHERE id=?", (task_id,))
    claim_token: str = str(db.claim_turn(task_id, "worker-a", "worker_daemon", "inc-1"))
    grant = db.issue_case_capability_for_claim(task_id, claim_token, "worker-a", "inc-1")
    assert grant is not None and grant.token
    return case_id, grant.token


def test_trusted_telegram_owner_turn_can_revise_its_case_contract(tmp_path, monkeypatch):
    from config import config as app_config

    db = MeshDB(str(tmp_path / "mesh.db"))
    case_id, token = _claimed_owner_revision_turn(db)
    monkeypatch.setattr(db_module, "get_db", lambda: db)
    monkeypatch.setattr(control_api, "_dashboard_token", lambda: "dashboard-token")
    monkeypatch.setattr(control_api, "_worker_token", lambda: "worker-token")
    monkeypatch.setattr(control_api, "_explicit_dashboard_token", lambda: "dashboard-token")
    monkeypatch.setattr(
        control_api,
        "_token_accepted",
        lambda candidate: candidate in {"dashboard-token", "worker-token"},
    )
    monkeypatch.setattr(app_config.mesh, "protected_cases_enabled", True)
    client = TestClient(
        control_api.build_control_api(
            type(
                "Orchestrator",
                (),
                {
                    "session_service": SessionService(
                        SessionStore(), repo_path_validator=lambda _path: None
                    ),
                },
            )()
        )
    )

    path = f"/api/cases/{case_id}/contract"
    headers = {
        "Authorization": f"AITeamCase {token}",
        "X-AI-Team-Session-ID": "manager-session",
        "Idempotency-Key": "owner-revision-17",
    }
    body = {
        "expected_revision": 1,
        "interpretation": "Clarify the Telegram owner's intended scope.",
        "obligations": [
            {
                "obligation_id": "owner-goal",
                "requirement": "Investigate the owner request and preserve its full scope.",
            }
        ],
    }

    response = client.post(path, headers=headers, json=body)

    assert response.status_code == 200, response.text
    assert response.json()["revision"] == 2
    replay = client.post(path, headers=headers, json=body)
    assert replay.status_code == 200, replay.text
    assert replay.json()["revision"] == 2
    revision = (
        db._conn()
        .execute(
            "SELECT creator_identity, authorization_ref FROM case_contract_revisions "
            "WHERE case_id=? AND revision=2",
            (case_id,),
        )
        .fetchone()
    )
    assert revision["creator_identity"] == "telegram:42"
    assert revision["authorization_ref"].startswith("owner-turn:")


def test_owner_turn_contract_revision_requires_original_actor_identity(tmp_path, monkeypatch):
    from config import config as app_config

    db = MeshDB(str(tmp_path / "mesh.db"))
    case_id, token = _claimed_owner_revision_turn(db, task_actor="telegram:99")
    monkeypatch.setattr(db_module, "get_db", lambda: db)
    monkeypatch.setattr(control_api, "_dashboard_token", lambda: "dashboard-token")
    monkeypatch.setattr(control_api, "_worker_token", lambda: "worker-token")
    monkeypatch.setattr(control_api, "_explicit_dashboard_token", lambda: "dashboard-token")
    monkeypatch.setattr(
        control_api,
        "_token_accepted",
        lambda candidate: candidate in {"dashboard-token", "worker-token"},
    )
    monkeypatch.setattr(app_config.mesh, "protected_cases_enabled", True)
    client = TestClient(
        control_api.build_control_api(
            type(
                "Orchestrator",
                (),
                {
                    "session_service": SessionService(
                        SessionStore(), repo_path_validator=lambda _path: None
                    ),
                },
            )()
        )
    )

    response = client.post(
        f"/api/cases/{case_id}/contract",
        headers={
            "Authorization": f"AITeamCase {token}",
            "X-AI-Team-Session-ID": "manager-session",
            "Idempotency-Key": "wrong-owner-revision",
        },
        json={
            "expected_revision": 1,
            "interpretation": "Attempted scope change.",
            "obligations": [
                {"obligation_id": "owner-goal", "requirement": "Attempted scope change."}
            ],
        },
    )

    assert response.status_code == 403, response.text
    assert (
        db._conn()
        .execute(
            "SELECT COUNT(*) FROM case_contract_revisions WHERE case_id=?",
            (case_id,),
        )
        .fetchone()[0]
        == 1
    )


def test_prepared_protected_worker_turn_inherits_full_current_owner_contract(tmp_path, monkeypatch):
    db = MeshDB(str(tmp_path / "mesh.db"))
    case_id, task_id, _claim_token = _claimed_worker_turn(db, revise_before_assignment=True)
    monkeypatch.setattr(db_module, "get_db", lambda: db)
    row = db.get_task(task_id)
    assert row is not None
    orchestrator = TaskOrchestrator.__new__(TaskOrchestrator)
    orchestrator.session_store = SessionStore()
    orchestrator._compact_injected_ids = set()

    async def no_op(_value):
        return None

    orchestrator._managed_turn_obsolete = no_op
    orchestrator._maybe_inject_restart_recovery_context = no_op
    orchestrator._maybe_inject_compact_context = no_op
    orchestrator._managed_carrier_assignment = lambda _session, _backend: "worker-a"
    orchestrator._mesh_dispatch_payload = lambda task, _sid, _session, _host: (
        "execute",
        {"prompt": task.prompt},
    )

    prepared = asyncio.run(orchestrator._prepare_managed_turn({}, row))
    prompt = str(prepared.payload["prompt"])
    marker = "Controller-issued protected Case context (JSON):\n"
    assert marker in prompt
    context = json.loads(prompt.split(marker, 1)[1].splitlines()[0])
    assert context["case_id"] == case_id
    assert context["owner_input"] == "Verify owner request exactly"
    assert context["owner_digest"] == hashlib.sha256(b"Verify owner request exactly").hexdigest()
    assert context["contract_revision"] == 2
    assert context["criteria"] == ["Evidence is checked against the owner requirement."]
    assert (
        context["interpretation"]
        == "The owner expects a complete verification, not only a local check."
    )
    assert context["obligations"] == [
        {
            "obligation_id": "owner-goal",
            "requirement": "Verify the owner request and record the actual evidence.",
            "required": True,
        }
    ]


def test_worker_provisions_case_capability_only_in_backend_memory():
    class Backend:
        def __init__(self) -> None:
            self.provisioned: list[tuple[str, str | None, bool]] = []

        def provision_case_capability(
            self,
            session_id: str,
            token: str | None,
            *,
            birth: bool = False,
        ) -> bool:
            self.provisioned.append((session_id, token, birth))
            return True

    agent = WorkerAgent.__new__(WorkerAgent)
    backend = Backend()
    agent._backends = {"claude": backend}
    grant = {"capability_id": "cap-1", "token": "raw-secret"}

    assert agent._provision_case_capability("worker-session", "claude", grant)
    assert agent._held_case_capability_id("worker-session") == "cap-1"
    assert agent._provision_case_capability(
        "worker-session",
        "claude",
        {"capability_id": "cap-1"},
    )
    assert backend.provisioned == [
        ("worker-session", "raw-secret", False),
        ("worker-session", "raw-secret", False),
    ]
    assert agent._provision_case_capability("worker-session", "claude", None)
    assert agent._held_case_capability_id("worker-session") == "cap-1"
    assert backend.provisioned[-1] == ("worker-session", "raw-secret", False)


def test_worker_does_not_cache_case_capability_the_backend_rejected():
    class Backend:
        def provision_case_capability(
            self, _session_id: str, _token: str | None, *, birth: bool = False
        ) -> bool:
            return False

    agent = WorkerAgent.__new__(WorkerAgent)
    agent._backends = {"claude": Backend()}

    assert not agent._provision_case_capability(
        "manager-session",
        "claude",
        {"capability_id": "cap-rejected", "token": "raw-secret"},
    )
    assert agent._held_case_capability_id("manager-session") is None


def test_claimed_worker_capability_submits_only_final_assignment_evidence(tmp_path, monkeypatch):
    db = MeshDB(str(tmp_path / "mesh.db"))
    case_id, task_id, _claim_token = _claimed_worker_turn(db)
    monkeypatch.setattr(db_module, "get_db", lambda: db)
    monkeypatch.setattr(task_server, "get_db", lambda: db)
    monkeypatch.setattr(task_server, "_registered_managed_backends", lambda _node: ["claude"])
    monkeypatch.setattr(task_server, "_emit_managed_change", lambda *_args: None)
    claim = task_server.claim_managed(
        task_id,
        task_server.ManagedClaimPayload(
            node_id="worker-a",
            carrier_kind="worker_daemon",
            incarnation_id="inc-1",
        ),
    )
    grant = claim["case_capability"]
    assert grant["token"]

    class StubOrchestrator:
        session_service = SessionService(SessionStore(), repo_path_validator=lambda _path: None)

    monkeypatch.setattr(control_api, "_dashboard_token", lambda: "dashboard-token")
    monkeypatch.setattr(control_api, "_worker_token", lambda: "worker-token")
    monkeypatch.setattr(control_api, "_explicit_dashboard_token", lambda: "dashboard-token")
    monkeypatch.setattr(
        control_api,
        "_token_accepted",
        lambda candidate: candidate in {"dashboard-token", "worker-token"},
    )
    client = TestClient(control_api.build_control_api(StubOrchestrator()))
    headers = {
        "Authorization": f"AITeamCase {grant['token']}",
        "X-AI-Team-Session-ID": "worker-session",
    }
    body = {
        "obligation_id": "owner-goal",
        "task_id": task_id,
        "claims": [
            {"claim": "The owner request is addressed", "evidence_refs": ["job:job-claim-1"]}
        ],
    }
    path = f"/api/cases/{case_id}/submissions"
    early = client.post(
        path, headers={**headers, "Idempotency-Key": "submission-claim-1"}, json=body
    )
    assert early.status_code == 403

    db._conn().execute(
        "INSERT INTO jobs (id, session_id, node_id, label, started_at, finished_at, status, exit_code, "
        "tail, created_at, updated_at, launch_case_id, assignment_id) "
        "VALUES (?, ?, ?, ?, ?, ?, 'done', 0, ?, ?, ?, ?, ?)",
        (
            "job-claim-1",
            "worker-session",
            "worker-a",
            "verified result",
            NOW,
            NOW,
            "verified output",
            NOW,
            NOW,
            case_id,
            task_id,
        ),
    )
    db._conn().execute(
        "UPDATE delegated_assignments SET state='completed' WHERE assignment_id=?",
        (task_id,),
    )
    db._conn().execute(
        "INSERT INTO assignment_dispositions (turn_id, payload) VALUES (?, ?)",
        (task_id, '{"disposition":"completed","evidence":["job:job-claim-1"]}'),
    )
    accepted = client.post(
        path,
        headers={**headers, "Idempotency-Key": "submission-claim-1"},
        json=body,
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["submission_id"] == "submission-claim-1"
    replay = client.post(
        path,
        headers={**headers, "Idempotency-Key": "submission-claim-1"},
        json=body,
    )
    assert replay.status_code == 200
    replacement = client.post(
        path,
        headers={**headers, "Idempotency-Key": "submission-claim-2"},
        json={**body, "claims": [{"claim": "replacement", "evidence_refs": ["job:job-claim-1"]}]},
    )
    assert replacement.status_code == 409


def test_live_assignment_blocks_contract_revision_and_keeps_claim_at_prepared_revision(tmp_path):
    db = MeshDB(str(tmp_path / "mesh.db"))
    case_id, task_id, claim_token = _claimed_worker_turn(db)

    with pytest.raises(ValueError, match="assignment.*active.*resolve"):
        db.revise_case_contract(
            case_id,
            expected_revision=1,
            interpretation="Attempt to revise while the worker is in flight.",
            obligations=[
                {
                    "obligation_id": "owner-goal",
                    "requirement": "Verify the owner request and record the actual evidence.",
                }
            ],
            actor_identity="operator:web:user-1",
            authorization_ref="operator-revision-while-active",
        )

    grant = db.issue_case_capability_for_claim(task_id, claim_token, "worker-a", "inc-1")
    assert grant is not None and grant.token
    capability = db.validate_case_capability(
        grant.token,
        case_id=case_id,
        session_id="worker-session",
        action="submit",
        assignment_id=task_id,
        revision=1,
        role="worker",
    )
    assert capability.revision == 1
    assert db.get_flow_run(case_id)["active_revision"] == 1


def test_final_disposition_does_not_allow_revision_until_worker_turn_settles(tmp_path):
    from src.control.delegated_assignment import Disposition, turn_proof

    db = MeshDB(str(tmp_path / "mesh.db"))
    case_id, task_id, claim_token = _claimed_worker_turn(db)
    db._conn().execute("UPDATE mesh_tasks SET status='running' WHERE id=?", (task_id,))
    db.record_assignment_disposition(
        Disposition(
            session_id="worker-session",
            node_id="worker-a",
            turn_id=task_id,
            turn_proof=turn_proof(claim_token),
            disposition="completed",
            summary="The worker finished its report.",
            evidence=["job:job-1"],
        )
    )

    assignment = (
        db._conn()
        .execute(
            "SELECT state FROM delegated_assignments WHERE assignment_id=?",
            (task_id,),
        )
        .fetchone()
    )
    task = db.get_task(task_id)
    assert assignment is not None and assignment["state"] == "completed"
    assert task is not None and task["status"] == "running"
    with pytest.raises(ValueError, match="running worker turn.*resolve"):
        db.revise_case_contract(
            case_id,
            expected_revision=1,
            interpretation="Attempt to revise before the worker turn settles.",
            obligations=[
                {
                    "obligation_id": "owner-goal",
                    "requirement": "Verify the owner request and record the actual evidence.",
                }
            ],
            actor_identity="operator:web:user-1",
            authorization_ref="operator-revision-before-settlement",
        )
    assert db.get_flow_run(case_id)["active_revision"] == 1


def test_codex_thread_rebinds_after_case_capability_rotation():
    backend = CodexBackend()
    backend._sender_tokens["manager-session"] = "sender-token"
    backend._sender_attached["native-thread"] = "sender-token"
    backend._case_capabilities["manager-session"] = "new-case-token"
    backend._case_attached["native-thread"] = ("old-case-token", False)

    assert backend._thread_mcp_config_changed("native-thread", "manager-session") is True


def test_codex_thread_rebinds_when_birth_authority_is_consumed():
    backend = CodexBackend()
    backend._case_capabilities["manager-session"] = "case-token"
    backend._case_capability_births.discard("manager-session")
    backend._case_attached["native-thread"] = ("case-token", True)

    assert backend._thread_mcp_config_changed("native-thread", "manager-session") is True


def test_codex_birth_capability_is_scoped_to_its_manager_thread(tmp_path, monkeypatch):
    root = tmp_path / "codex"
    root.mkdir()
    (root / "config.toml").write_text(
        '[mcp_servers.manager]\ncommand = "python"\nargs = ["mcp_manager.py"]\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("CODEX_HOME", str(root))
    backend = CodexBackend()
    backend._case_capabilities["manager-session"] = "birth-secret"
    backend._case_capability_births.add("manager-session")

    config = backend._thread_config("manager-session")

    env = config["mcp_servers.manager.env"]
    assert env["AI_TEAM_SESSION_ID"] == "manager-session"
    assert env["AI_TEAM_CASE_CAPABILITY"] == "birth-secret"
    assert env["AI_TEAM_CASE_BIRTH_CAPABILITY"] == "birth-secret"


def test_trusted_manager_claim_births_protected_case_on_existing_session(tmp_path, monkeypatch):
    from config import config as app_config

    db = MeshDB(str(tmp_path / "mesh.db"))
    _session(db, "manager-session")
    db._conn().execute(
        "UPDATE sessions SET case_role='manager' WHERE session_id='manager-session'",
    )
    db.upsert_node(
        node_id="worker-a",
        tailscale_ip="",
        api_port=9001,
        backends=["claude"],
        max_concurrent=1,
        managed_backends=["claude"],
        incarnation_id="inc-1",
    )
    owner_input = "Please investigate the existing report without narrowing its scope."
    task_id = str(
        db.enqueue_turn(
            task_id="owner-turn-1",
            session_id="manager-session",
            backend="claude",
            body=owner_input,
            machine_id="worker-a",
            actor_identity="telegram:42",
            turn_source="human",
            require_enrolled=True,
        )
    )
    db._conn().execute("UPDATE mesh_tasks SET status='pending' WHERE id=?", (task_id,))
    claim_token = str(db.claim_turn(task_id, "worker-a", "worker_daemon", "inc-1"))
    grant = db.issue_case_capability_for_claim(
        task_id,
        claim_token,
        "worker-a",
        "inc-1",
    )
    assert grant is not None and grant.birth is True and grant.token

    monkeypatch.setattr(db_module, "get_db", lambda: db)
    monkeypatch.setattr(control_api, "_dashboard_token", lambda: "dashboard-token")
    monkeypatch.setattr(control_api, "_worker_token", lambda: "worker-token")
    monkeypatch.setattr(control_api, "_explicit_dashboard_token", lambda: "dashboard-token")
    monkeypatch.setattr(
        control_api, "_token_accepted", lambda candidate: candidate == "worker-token"
    )
    monkeypatch.setattr(app_config.mesh, "protected_cases_enabled", True)

    class Orchestrator:
        session_service = SessionService(SessionStore(), repo_path_validator=lambda _path: None)

    client = TestClient(control_api.build_control_api(Orchestrator()))

    response = client.post(
        "/api/cases",
        headers={
            "Authorization": f"AITeamCaseBirth {grant.token}",
            "X-AI-Team-Session-ID": "manager-session",
        },
        json={
            "objective": "Investigate and report the existing issue",
            "session_id": "manager-session",
        },
    )

    assert response.status_code == 200, response.text
    case_id = response.json()["case_id"]
    case = db.get_flow_run(case_id)
    assert case["protected_case"] == 1
    intake = db.get_case_intake(case_id)
    assert intake.owner_input == owner_input
    assert intake.source_task_id == task_id
    assert (
        db.validate_case_capability(
            grant.token,
            case_id=case_id,
            session_id="manager-session",
            action="dispatch",
            role="manager",
        ).capability_id
        == grant.capability_id
    )

    renewed = db.issue_case_capability_for_claim(
        task_id,
        claim_token,
        "worker-a",
        "inc-1",
        presented_capability_id=grant.capability_id,
    )
    assert renewed is not None and renewed.birth is False and renewed.token is None
