"""GUARD-UNKNOWN: a guard whose backing resource fails says so, or refuses.

It never answers with the value that means clear, empty, granted or done. Real
file-backed databases; a renamed table stands in for an unreadable one, a trigger for one
that refuses writes. The static half is scripts/quality/check_guard_unknown.py."""

import asyncio
import errno
import socket
import sqlite3
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from config import config
from src.control import control_api, task_server
from src.control import db as db_mod
from src.control.db import MeshDB
from src.control.node_inspector import InspectError, NodeInspector
from src.control.node_registry import NodeCapabilities, NodeInfo, NodeRegistry
from src.control.turn_queue import BackingStoreError
from src.core import process_utils
from src.core.interfaces import Session, SessionStatus
from src.orchestrator import TaskOrchestrator
from src.services.approval_service import ApprovalService
from tests.commit_faults import CommitFault

NOW = datetime.now(UTC).isoformat()


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> MeshDB:
    db = MeshDB(str(tmp_path / "mesh.db"))
    monkeypatch.setattr(db_mod, "get_db", lambda: db)
    return db


@contextmanager
def _unreadable(db: MeshDB, table: str) -> Iterator[None]:
    with db._write() as conn:
        conn.execute(f"ALTER TABLE {table} RENAME TO {table}_gone")
    try:
        yield
    finally:
        with db._write() as conn:
            conn.execute(f"ALTER TABLE {table}_gone RENAME TO {table}")


@contextmanager
def _refused(db: MeshDB, event: str, table: str) -> Iterator[None]:
    with db._write() as conn:
        conn.execute(
            f"CREATE TRIGGER outage BEFORE {event} ON {table} BEGIN SELECT RAISE(ABORT, 'x'); END"
        )
    try:
        yield
    finally:
        with db._write() as conn:
            conn.execute("DROP TRIGGER outage")


def _session(db: MeshDB, sid: str = "s1", **fields: object) -> None:
    values = {
        "backend": "claude",
        "repo_path": "/repo",
        "status": SessionStatus.IDLE,
        "created_at": NOW,
        "updated_at": NOW,
        "machine_id": "node-a",
    }
    db.upsert_session(Session(session_id=sid, **{**values, **fields}))


# Approval ------------------------------------------------------------------ #
def test_approval_that_was_not_stored_is_not_acknowledged(db: MeshDB) -> None:
    service = ApprovalService(db)
    with _refused(db, "INSERT", "approvals"):
        result = service.request(action="deploy")
    assert (result.ok, result.reason) == (False, "approval_store_unavailable")
    assert service.list() == []


def test_approval_and_its_case_link_are_stored_together(db: MeshDB) -> None:
    """The closure gate finds the approval only through the link."""
    case = db.open_case("ship", "s1", role="manager")
    service = ApprovalService(db)
    with _refused(db, "INSERT", "flow_links"):
        result = service.request(action="deploy", case_id=case)
    assert not result.ok and service.list() == []
    result = service.request(action="deploy", case_id=case)
    assert result.ok and db._case_has_unresolved_approval(case)


def test_decision_that_was_not_stored_stays_open(db: MeshDB) -> None:
    fired: list[str] = []
    service = ApprovalService(db, on_approve=lambda row: fired.append(row["id"]))
    approval_id = service.request(action="deploy").reason
    with _refused(db, "UPDATE", "approvals"):
        result = asyncio.run(service.resolve(approval_id, "approved"))
    assert (result.ok, result.reason) == (False, "approval_store_unavailable")
    assert fired == [] and service.get(approval_id)["status"] == "pending"
    with _unreadable(db, "approvals"):
        result = asyncio.run(service.resolve(approval_id, "approved"))
    assert (result.ok, result.reason) == (False, "approval_store_unavailable")
    assert asyncio.run(service.resolve(approval_id, "approved")).ok and fired == [approval_id]


def test_approved_callback_receives_the_stored_decision(db: MeshDB) -> None:
    fired: list[dict] = []
    service = ApprovalService(db, on_approve=fired.append)
    approval_id = service.request(action="deploy").reason
    assert asyncio.run(service.resolve(approval_id, "approved", "operator")).ok
    (row,) = fired
    assert (row["status"], row["resolved_by"]) == ("approved", "operator")


def test_configured_enrollment_ledger_that_could_not_open_is_unknown(monkeypatch) -> None:
    from src.control.turn_admission import session_enrollment, session_enrollment_sync
    from src.orchestrator import _operator_stop_held

    monkeypatch.setattr(db_mod, "_db_open_failed", True)
    with pytest.raises(BackingStoreError):
        asyncio.run(session_enrollment(None, "s1"))
    with pytest.raises(BackingStoreError):
        session_enrollment_sync(None, "s1")
    assert _operator_stop_held(None, "s1")


def test_closure_gate_refuses_when_approvals_are_unreadable(db: MeshDB) -> None:
    case = db.open_case("ship", "s1", role="manager")
    with _unreadable(db, "approvals"):
        with pytest.raises((BackingStoreError, sqlite3.Error)):
            db._case_has_unresolved_approval(case)
        with pytest.raises(BackingStoreError):
            db.close_case(case)
    assert db.get_flow_run(case)["status"] not in db._CLOSED_STATUSES


def test_answered_approval_is_found_behind_many_newer_ones(db: MeshDB) -> None:
    """The lookup read a page of 200, so an old answer was asked for again."""
    case = db.open_case("ship", "s1", role="manager")
    service = ApprovalService(db)
    payload = {"case_id": case, "generation": 1}
    wanted = service.request(action="act", payload=payload, case_id=case).reason
    with db._write() as conn:
        conn.executemany(
            "INSERT INTO approvals (id, action, status, payload, created_at) "
            "VALUES (?, 'other', 'pending', '{}', '2999-01-01T00:00:00+00:00')",
            [(f"n{i}",) for i in range(250)],
        )
    found = TaskOrchestrator._find_case_generation_approval(
        SimpleNamespace(approval_service=service), "act", case, 1
    )
    assert found is not None and found["id"] == wanted


def test_failed_action_does_not_undo_or_hide_the_decision(db: MeshDB) -> None:
    def action(_row: dict) -> None:
        raise RuntimeError("the node is gone")

    service = ApprovalService(db, on_approve=action)
    approval_id = service.request(action="deploy").reason
    result = asyncio.run(service.resolve(approval_id, "approved"))
    assert (result.ok, result.detail) == (True, "action_failed")
    assert service.get(approval_id)["status"] == "approved"


def test_approval_routes_do_not_answer_for_an_absent_store(
    db: MeshDB, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(control_api, "_dashboard_token", lambda: "test-control-token")
    orch = SimpleNamespace(approval_service=ApprovalService(db), session_service=None)
    client = TestClient(
        control_api.build_control_api(orch),
        headers={"Authorization": "Bearer test-control-token"},
    )
    with _refused(db, "INSERT", "approvals"):
        refused = client.post("/api/approvals", json={"action": "deploy"})
    assert refused.status_code == 503
    assert refused.json()["detail"]["reason"] == "approval_store_unavailable"
    approval_id = client.post("/api/approvals", json={"action": "deploy"}).json()["approval"]["id"]
    url = f"/api/approvals/{approval_id}/resolve"
    assert client.post(url, json={"decision": "approved"}).status_code == 200
    again = client.post(url, json={"decision": "rejected"})
    assert again.status_code == 409
    assert again.json()["detail"] == {
        "ok": False,
        "reason": "already_resolved",
        "detail": "approved",
    }


# Admission and ownership --------------------------------------------------- #
def test_task_queue_failures_are_not_answers(db: MeshDB) -> None:
    with _refused(db, "INSERT", "mesh_tasks"), pytest.raises(BackingStoreError):
        db.enqueue_task("t1", None, "node-a", "claude", "inspect", {})
    db.enqueue_task("t1", None, "node-a", "claude", "inspect", {})
    db.enqueue_task("t1", None, "node-a", "claude", "inspect", {})  # known id: no error
    with _refused(db, "UPDATE", "mesh_tasks"), pytest.raises(BackingStoreError):
        db.claim_task("t1", "node-a")
    assert db.claim_task("t1", "node-a") is True
    assert db.claim_task("t1", "node-b") is False


def test_legacy_claim_is_released_if_the_route_cannot_read_the_task(db, monkeypatch) -> None:
    db.enqueue_task("t1", None, "node-a", "claude", "inspect", {})
    monkeypatch.setattr(task_server, "get_db", lambda: db)
    monkeypatch.setattr(task_server, "_worker_token", lambda: "fixture")
    client = TestClient(task_server.app, headers={"Authorization": "Bearer fixture"})

    def unreadable(_task_id):
        raise sqlite3.OperationalError("task read failed")

    with monkeypatch.context() as patch:
        patch.setattr(db, "get_task", unreadable)
        response = client.post("/tasks/t1/claim", json={"node_id": "node-a"})
    assert response.status_code == 503
    assert db.get_task("t1")["status"] == "pending"
    assert client.post("/tasks/t1/claim", json={"node_id": "node-a"}).status_code == 200


def test_stale_absence_of_enrolled_sessions_is_not_kept(db: MeshDB) -> None:
    """Another process may have enrolled one since the last good read."""
    assert db.refresh_enrollment_presence() is False
    with _unreadable(db, "sessions"):
        assert db.refresh_enrollment_presence() is None
    _session(db)
    db.enroll_session("s1")
    with _unreadable(db, "sessions"):
        assert db.refresh_enrollment_presence() is True


def test_inspection_that_was_not_queued_is_refused(db: MeshDB) -> None:
    inspector = NodeInspector()
    session = SimpleNamespace(session_id="", backend="claude")
    with _refused(db, "INSERT", "mesh_tasks"), pytest.raises(InspectError, match="not queued"):
        asyncio.run(inspector._run_remote(session, "node-a", "git_status", "/repo", {}))


def test_inspection_reads_back_an_enqueue_with_unknown_outcome(db, monkeypatch) -> None:
    from src.control import node_inspector

    _session(db)

    async def finish_task(_node, _db):
        (task,) = db.get_pending_tasks(node_id="node-a")
        db.complete_task(task["id"], result={"inspect": {"branch": "main"}})

    monkeypatch.setattr(node_inspector, "_nudge_worker", finish_task)
    monkeypatch.setattr(node_inspector, "_POLL_INTERVAL_SEC", 0)
    session = SimpleNamespace(session_id="s1", backend="claude")
    with CommitFault(db, "lost"):
        result = asyncio.run(
            NodeInspector()._run_remote(session, "node-a", "git_status", "/repo", {})
        )
    assert result == {"branch": "main"}


def test_unreadable_case_membership_is_not_a_standalone_turn(db: MeshDB) -> None:
    case = db.open_case("ship", "s1", role="manager")
    assert db.find_open_case_for_session("s1") == case
    with _unreadable(db, "flow_links"), pytest.raises(BackingStoreError):
        db.find_open_case_for_session("s1")


def test_unwritten_proactive_turn_is_not_accepted(
    db: MeshDB, monkeypatch: pytest.MonkeyPatch
) -> None:
    _session(db)
    told: list[object] = []
    monkeypatch.setattr(task_server, "get_db", lambda: db)
    monkeypatch.setattr(task_server, "_worker_token", lambda: "test-worker-token")
    monkeypatch.setattr(task_server, "_PROACTIVE_HOOK", lambda *a, **k: told.append(a))
    client = TestClient(task_server.app, headers={"Authorization": "Bearer test-worker-token"})
    body = {"node_id": "node-a", "session_id": "s1", "output": "done"}
    with _refused(db, "INSERT", "mesh_tasks"):
        response = client.post("/sessions/s1/proactive-turn", json=body)
    assert (response.status_code, response.json()["detail"]) == (503, "proactive_turn_not_stored")
    assert len(told) == 1  # the user still hears of it
    assert client.post("/sessions/s1/proactive-turn", json=body).json()["status"] == "accepted"


@pytest.mark.parametrize("success", [True, False])
def test_unwritten_worker_result_is_not_accepted(
    db: MeshDB, monkeypatch: pytest.MonkeyPatch, success: bool
) -> None:
    """The worker forgets a result that was accepted, and repeats one that was not."""
    db.enqueue_task("t1", None, "node-a", "claude", "node_inspect", {})
    assert db.claim_task("t1", "node-a")
    monkeypatch.setattr(task_server, "get_db", lambda: db)
    monkeypatch.setattr(task_server, "_worker_token", lambda: "test-worker-token")
    client = TestClient(task_server.app, headers={"Authorization": "Bearer test-worker-token"})
    body = {"node_id": "node-a", "success": success, "output": "x", "errors": []}
    with _refused(db, "UPDATE", "mesh_tasks"):
        response = client.post("/tasks/t1/result", json=body)
    assert (response.status_code, response.json()["detail"]) == (503, "result_not_stored")
    assert client.post("/tasks/t1/result", json=body).json()["status"] == "accepted"
    assert db.get_task("t1")["status"] == ("completed" if success else "failed")


# Liveness and reapers ------------------------------------------------------ #
def _node(incarnation: str) -> NodeInfo:
    return NodeInfo(
        node_id="node-a",
        tailscale_ip="100.64.0.1",
        api_port=9000,
        capabilities=NodeCapabilities(),
        incarnation_id=incarnation,
    )


def test_restarted_worker_is_not_recorded_before_its_sessions_are_marked_lost(
    db: MeshDB,
) -> None:
    """The next registration looks unchanged, so nothing would mark them any more."""
    _session(db)
    registry = NodeRegistry()
    registry.register(_node("before"))
    with db._write() as conn:
        conn.execute("UPDATE sessions SET driver_type = 'sdk', driver_status = 'live'")
    with _refused(db, "UPDATE", "sessions"), pytest.raises(BackingStoreError):
        registry.register(_node("after"))
    assert db.get_node("node-a")["incarnation_id"] == "before"
    registry.register(_node("after"))
    assert db.get_session("s1")["driver_status"] == "lost"


def test_local_start_retries_registration_after_driver_write_refusal(
    db: MeshDB, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    host = socket.gethostname()
    registry = NodeRegistry()
    monkeypatch.setattr(task_server, "get_registry", lambda: registry)
    monkeypatch.setattr(task_server, "get_db", lambda: db)
    monkeypatch.setattr(config.system, "local_execution_enabled", True)
    monkeypatch.setattr(config.mesh, "node_heartbeat_timeout_sec", 30)
    monkeypatch.delenv("GATEWAY_TURN_SIGNAL_URL", raising=False)
    _session(db, machine_id=host)
    task_server._register_local_node()
    before = db.get_node(host)["incarnation_id"]
    with db._write() as conn:
        conn.execute("UPDATE sessions SET driver_type = 'sdk', driver_status = 'live'")
    with ExitStack() as stack:
        with _refused(db, "UPDATE", "sessions"):
            client = stack.enter_context(TestClient(task_server.app))
            assert client.get("/health").status_code == 200
            assert db.get_node(host)["incarnation_id"] == before
            assert db.get_session("s1")["driver_status"] == "live"
            assert "event=local_node_registration_failed" in caplog.text
        deadline = time.monotonic() + 15
        while db.get_node(host)["incarnation_id"] == before and time.monotonic() < deadline:
            time.sleep(0.05)
        assert db.get_node(host)["incarnation_id"] != before
        assert db.get_session("s1")["driver_status"] == "lost"


def test_register_route_reports_refused_driver_update(
    db: MeshDB, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = NodeRegistry()
    registry.register(_node("before"))
    _session(db)
    with db._write() as conn:
        conn.execute("UPDATE sessions SET driver_type = 'sdk', driver_status = 'live'")
    monkeypatch.setattr(task_server, "get_registry", lambda: registry)
    monkeypatch.setattr(task_server, "_worker_token", lambda: "fixture")
    client = TestClient(task_server.app, raise_server_exceptions=False)
    with _refused(db, "UPDATE", "sessions"):
        response = client.post(
            "/nodes/register",
            headers={"Authorization": "Bearer fixture"},
            json={
                "node_id": "node-a",
                "tailscale_ip": "100.64.0.1",
                "api_port": 9000,
                "incarnation_id": "after",
                "capabilities": {"backends": ["claude"]},
            },
        )
    assert response.status_code == 503
    assert response.json()["detail"]
    assert db.get_node("node-a")["incarnation_id"] == "before"


def test_task_of_an_offline_node_is_reported_failed_only_when_it_is(db: MeshDB) -> None:
    db.enqueue_task("t1", None, "node-a", "claude", "inspect", {})
    assert db.claim_task("t1", "node-a")
    registry = NodeRegistry()
    with _refused(db, "UPDATE", "mesh_tasks"):
        assert registry._fail_offline_tasks("node-a") == []
    assert registry._fail_offline_tasks("node-a") == ["t1"]


@pytest.mark.parametrize(
    ("error", "alive"),
    [(ProcessLookupError(), False), (PermissionError(), True), (OSError(), True)],
)
def test_only_a_missing_process_is_gone(
    monkeypatch: pytest.MonkeyPatch, error: OSError, alive: bool
) -> None:
    def kill(_pid: int, _signal: int) -> None:
        raise error

    monkeypatch.setattr(process_utils, "psutil", None)
    monkeypatch.setattr(process_utils.os, "kill", kill)
    assert process_utils.pid_exists(4242) is alive


def test_process_table_that_cannot_be_read_does_not_free_a_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unreadable(_pid: int) -> bool:
        raise OSError("procfs")

    monkeypatch.setattr(
        process_utils, "psutil", SimpleNamespace(pid_exists=unreadable, Error=RuntimeError)
    )
    assert process_utils.pid_exists(4242) is True


def test_unreadable_quota_state_skips_the_paid_heartbeat() -> None:
    def unreadable() -> None:
        raise sqlite3.OperationalError("disk I/O error")

    orch = TaskOrchestrator()
    orch.quota_coordinator = SimpleNamespace(store=SimpleNamespace(latest_snapshots=lambda: []))
    assert orch._cache_heartbeat_quota_available() is True
    orch.quota_coordinator.store.latest_snapshots = unreadable
    state = orch.quota_window_state("claude")
    assert (state["exhausted"], state["evidence"]) == (False, "unreadable")
    assert orch._cache_heartbeat_quota_available() is False


def test_heartbeat_with_an_unreadable_due_time_is_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    session = Session(
        session_id="s1",
        backend="claude",
        repo_path="/repo",
        status=SessionStatus.AWAITING_INPUT,
        created_at=NOW,
        updated_at=NOW,
        driver_type="sdk",
        driver_status="live",
        backend_session_id="native",
    )
    row = {"id": "hb", "next_due_at": "soon"}
    store = SimpleNamespace(
        refresh_cache_heartbeat_from_recent_evidence=lambda _sid: None,
        get_cache_heartbeat=lambda _hid: row,
        heartbeat_eligible=lambda _sid: True,
    )
    orch = TaskOrchestrator()
    orch.session_store = SimpleNamespace(get=lambda _sid, strict: session)
    orch.quota_coordinator = None
    monkeypatch.setattr(orch, "_cache_heartbeat_blocked_by_case_pause", lambda *_a: False)
    ok, reason, _ = orch._cache_heartbeat_session_eligible(
        store, {"id": "hb", "session_id": "s1"}, managed=True
    )
    assert (ok, reason) == (False, "due_time_unreadable")


def test_refused_close_of_an_idle_worker_is_not_counted(
    db: MeshDB, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = db.create_flow_run("t", "in_progress")
    with db._write() as conn:
        conn.execute("UPDATE flow_runs SET status = 'closed'")
    old = (datetime.now(UTC) - timedelta(hours=2)).isoformat()
    _session(db, case_role="worker", current_case_id=case, created_at=old, updated_at=old)
    monkeypatch.setattr(config.mesh, "warm_worker_idle_ttl_sec", 3600)
    orch = TaskOrchestrator()
    with _refused(db, "UPDATE", "sessions"):
        assert asyncio.run(orch._reap_idle_warm_workers_once()) == 0
    assert db.get_session("s1")["current_case_id"] == case
    assert asyncio.run(orch._reap_idle_warm_workers_once()) == 1


# Access -------------------------------------------------------------------- #
def test_address_that_cannot_be_probed_gets_no_token(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_descriptor(*_a: object, **_k: object) -> None:
        raise OSError(errno.EMFILE, "Too many open files")

    with monkeypatch.context() as patch:
        patch.setattr(control_api.socket, "socket", no_descriptor)
        assert control_api._is_local_address("203.0.113.77")
    # Not remembered: the next request probes again.
    assert not control_api._is_local_address("203.0.113.77")
