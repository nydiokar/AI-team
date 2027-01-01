import asyncio
import json
import logging
from datetime import UTC, datetime
from pathlib import Path

import pytest

from src.control.db import MeshDB
from src.control.node_registry import NodeCapabilities, NodeInfo, NodeRegistry
from src.core.interfaces import Session, SessionStatus
from src.orchestrator import TaskOrchestrator
from src.worker.agent import WorkerAgent, _mark_nudge_received
from tests.stage8a_legacy import claim_pre_cutover, enqueue_pre_cutover


def _session(session_id: str, status: SessionStatus = SessionStatus.BUSY) -> Session:
    return Session(
        session_id=session_id,
        backend="claude",
        repo_path="/tmp/repo",
        status=status,
        created_at="2026-01-01T00:00:00",
        updated_at="2026-01-01T00:00:00",
        machine_id="worker-a",
        last_task_id=f"task_{session_id}",
    )


@pytest.mark.asyncio
async def test_nudge_listener_wakes_poll_and_heartbeat_events():
    poll_event = asyncio.Event()
    heartbeat_event = asyncio.Event()

    _mark_nudge_received(poll_event, heartbeat_event)

    assert poll_event.is_set()
    assert heartbeat_event.is_set()


@pytest.mark.asyncio
async def test_heartbeat_wait_returns_immediately_on_nudge_event():
    agent = WorkerAgent.__new__(WorkerAgent)
    agent._shutdown = asyncio.Event()
    agent._heartbeat_now = asyncio.Event()

    agent._heartbeat_now.set()
    await asyncio.wait_for(agent._wait_for_next_heartbeat(), timeout=0.1)


def test_list_stale_busy_sessions_excludes_pending_and_claimed(tmp_path):
    db = MeshDB(str(tmp_path / "mesh.db"))
    stale = _session("stale")
    pending = _session("pending")
    claimed = _session("claimed")
    idle = _session("idle", status=SessionStatus.AWAITING_INPUT)

    for session in (stale, pending, claimed, idle):
        db.upsert_session(session)

    enqueue_pre_cutover(
        db,
        task_id=pending.last_task_id,
        session_id=pending.session_id,
        machine_id=pending.machine_id,
        backend="claude",
        action="resume_session",
        payload={"task_id": pending.last_task_id, "prompt": "pending"},
    )
    enqueue_pre_cutover(
        db,
        task_id=claimed.last_task_id,
        session_id=claimed.session_id,
        machine_id=claimed.machine_id,
        backend="claude",
        action="resume_session",
        payload={"task_id": claimed.last_task_id, "prompt": "claimed"},
    )
    assert claim_pre_cutover(db, claimed.last_task_id, claimed.machine_id)

    rows = db.list_stale_busy_sessions()
    assert [row["session_id"] for row in rows] == ["stale"]


def test_mesh_load_stats_aggregates_live_state_and_stale_busy(tmp_path):
    db = MeshDB(str(tmp_path / "mesh.db"))
    stale = _session("stale")
    db.upsert_session(stale)
    db.upsert_node("worker-a", "100.64.0.1", 9001, ["claude"], 4)
    db.upsert_node("worker-b", "100.64.0.2", 9001, ["claude"], 2)
    db.heartbeat_node(
        "worker-a",
        live_state='{"v":1,"slots_used":2,"slots_total":4,"active_tasks":["t1","t2"]}',
    )

    stats = db.stats()["mesh_load"]

    assert stats["slots_used"] == 2
    assert stats["slots_total"] == 6
    assert stats["slots_available"] == 4
    assert stats["active_tasks"] == 2
    assert stats["nodes_with_live_state"] == 1
    assert stats["nodes_without_live_state"] == 1
    assert stats["stale_busy_sessions"] == 1


def test_gateway_self_node_excluded_from_stats_and_live_nodes(tmp_path):
    """The gateway's hostname self-node (empty backends, no tailscale IP) is a
    liveness-only stub — it must not count as fleet capacity, must not trip the
    'not reporting live state' warning, and must not appear in /api/nodes (which
    feeds the System tab + the machine picker). Real workers are untouched."""
    import socket

    from src.control import control_api
    from src.control.db import _is_gateway_self_node

    host = socket.gethostname()
    db = MeshDB(str(tmp_path / "mesh.db"))
    # Gateway self-node: hostname, empty backends, no tailscale IP, dashboard port.
    db.upsert_node(host, "", 9003, [], 4)
    # A real worker on a distinct node_id.
    db.upsert_node("worker-a", "100.64.0.1", 9001, ["claude"], 4)
    db.heartbeat_node(
        "worker-a",
        live_state='{"v":1,"slots_used":1,"slots_total":4,"active_tasks":["t1"]}',
    )

    # Predicate: matches only the self-node.
    assert _is_gateway_self_node(db.get_node(host)) is True
    assert _is_gateway_self_node(db.get_node("worker-a")) is False

    # stats(): self-node excluded from every operator-facing counter.
    stats = db.stats()
    assert stats["nodes_online"] == 1
    assert stats["nodes_total"] == 1
    assert stats["mesh_load"]["nodes_without_live_state"] == 0
    assert host not in stats["mesh_load"]["stale_live_state_nodes"]

    # _live_nodes() (DB-fallback path — registry empty in-process): self-node gone.
    monkeypatch_db = lambda: db  # noqa: E731 - local shim for _db()
    import src.control.control_api as _ca

    _orig_db = _ca._db
    _ca._db = monkeypatch_db
    try:
        ids = {n["node_id"] for n in control_api._live_nodes()}
    finally:
        _ca._db = _orig_db
    assert host not in ids
    assert "worker-a" in ids


def test_metrics_includes_mesh_load(monkeypatch, tmp_path):
    db = MeshDB(str(tmp_path / "mesh.db"))
    db.upsert_node("worker-a", "100.64.0.1", 9001, ["claude"], 4)
    db.heartbeat_node(
        "worker-a",
        live_state='{"v":1,"slots_used":1,"slots_total":4,"active_tasks":["t1"]}',
    )

    monkeypatch.setattr("src.control.task_server.get_db", lambda: db)

    from src.control.task_server import metrics

    body = metrics()
    assert body["nodes"]["slots_used"] == 1
    assert body["nodes"]["slots_total"] == 4
    assert body["nodes"]["active_tasks"] == 1
    assert body["sessions"]["stale_busy"] == 0
    assert body["history"]["recent"] == []
    assert db.list_mesh_health_samples(limit=10) == []


def _registry_node(node_id: str, *, used=None, total=2) -> NodeInfo:
    node = NodeInfo(
        node_id=node_id,
        tailscale_ip=f"100.64.0.{len(node_id)}",
        api_port=9001,
        capabilities=NodeCapabilities(backends=["claude"], max_concurrent=total),
        status="online",
        last_heartbeat=datetime.now(tz=UTC),
        registered_at=datetime.now(tz=UTC),
    )
    if used is not None:
        node.live_state = {
            "v": 1,
            "slots_used": used,
            "slots_total": total,
            "active_tasks": [f"task_{i}" for i in range(used)],
        }
        node.live_state_updated_at = datetime.now(tz=UTC)
    return node


def test_pick_capable_prefers_fresh_available_slots():
    registry = NodeRegistry()
    full = _registry_node("full", used=2, total=2)
    free = _registry_node("free", used=1, total=3)
    registry._nodes = {"full": full, "free": free}

    assert registry.pick_capable("claude").node_id == "free"


def test_pick_capable_skips_fresh_full_nodes():
    registry = NodeRegistry()
    registry._nodes = {
        "full-a": _registry_node("full-a", used=2, total=2),
        "full-b": _registry_node("full-b", used=1, total=1),
    }

    assert registry.pick_capable("claude") is None


def test_pick_capable_keeps_unknown_live_state_eligible():
    registry = NodeRegistry()
    registry._nodes = {
        "full": _registry_node("full", used=2, total=2),
        "legacy": _registry_node("legacy", used=None, total=2),
    }

    assert registry.pick_capable("claude").node_id == "legacy"


@pytest.mark.asyncio
async def test_preroute_refresh_nudges_capable_nodes(monkeypatch):
    registry = NodeRegistry()
    worker_a = _registry_node("worker-a", used=0, total=2)
    worker_b = _registry_node("worker-b", used=0, total=2)
    registry._nodes = {"worker-a": worker_a, "worker-b": worker_b}
    calls = []

    orchestrator = TaskOrchestrator.__new__(TaskOrchestrator)

    def fake_nudge(node, node_id, db):
        calls.append(node_id)
        node.live_state_updated_at = datetime.now(tz=UTC)
        return True

    from config import config

    monkeypatch.setattr("src.control.db.get_db", lambda: None)
    monkeypatch.setattr(config.mesh, "routing_freshness_wait_sec", 0.5)
    orchestrator._nudge_worker_for_dispatch = fake_nudge

    await orchestrator._refresh_capable_nodes_before_routing(registry, "claude")

    assert sorted(calls) == ["worker-a", "worker-b"]


def test_dispatch_nudge_uses_node_address(monkeypatch):
    calls = []

    class _Node:
        node_id = "worker-a"
        tailscale_ip = "100.64.0.10"
        api_port = 9001

    class _Response:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

    def fake_urlopen(req, timeout):
        calls.append((req.full_url, req.get_method(), timeout))
        return _Response()

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    orchestrator = TaskOrchestrator.__new__(TaskOrchestrator)

    assert orchestrator._nudge_worker_for_dispatch(_Node(), "worker-a", db=None) is True
    assert calls == [("http://100.64.0.10:9001/nudge", "POST", 2)]


def test_dispatch_nudge_falls_back_to_db_node(monkeypatch, tmp_path):
    calls = []
    db = MeshDB(str(tmp_path / "mesh.db"))
    db.upsert_node("worker-a", "100.64.0.11", 9002, ["claude"], 2)

    class _Response:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

    def fake_urlopen(req, timeout):
        calls.append((req.full_url, req.get_method(), timeout))
        return _Response()

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    orchestrator = TaskOrchestrator.__new__(TaskOrchestrator)

    assert orchestrator._nudge_worker_for_dispatch(None, "worker-a", db=db) is True
    assert calls == [("http://100.64.0.11:9002/nudge", "POST", 2)]


@pytest.mark.asyncio
async def test_reconcile_stale_busy_sessions_marks_error(monkeypatch, tmp_path):
    db = MeshDB(str(tmp_path / "mesh.db"))
    stale = _session("stale")
    db.upsert_session(stale)

    saved = []
    events = []
    session_events = []

    class _Store:
        def mutate(self, session_id, edit, *, touch=True):
            edit(stale)
            self.save(stale)
            return stale

        def get(self, session_id):
            return stale if session_id == stale.session_id else None

        def save(self, session):
            saved.append(session)
            db.upsert_session(session)

    async def direct_to_thread(func, *args, **kwargs):
        return func(*args, **kwargs)

    orchestrator = TaskOrchestrator.__new__(TaskOrchestrator)
    orchestrator.active_tasks = {}
    orchestrator.session_store = _Store()
    orchestrator._append_session_event = lambda *args: session_events.append(args)
    orchestrator._emit_event = lambda *args: events.append(args)

    monkeypatch.setattr("src.control.db.get_db", lambda: db)
    monkeypatch.setattr("asyncio.to_thread", direct_to_thread)

    assert await orchestrator._reconcile_stale_busy_sessions_once() == 1
    assert stale.status == SessionStatus.ERROR
    assert "mesh reconciliation" in stale.last_result_summary
    assert saved == [stale]
    assert session_events[0][0] == stale.session_id
    assert events[0][0] == "stale_busy_session_reconciled"


@pytest.mark.asyncio
async def test_reconcile_stale_busy_sessions_recovers_completed_task(monkeypatch, tmp_path):
    db = MeshDB(str(tmp_path / "mesh.db"))
    session = _session("completed")
    db.upsert_session(session)
    enqueue_pre_cutover(
        db,
        task_id=session.last_task_id,
        session_id=session.session_id,
        machine_id=session.machine_id,
        backend="claude",
        action="resume_session",
        payload={"task_id": session.last_task_id, "prompt": "completed"},
    )
    db.complete_task(
        session.last_task_id,
        {
            "success": True,
            "output": "done",
            "errors": [],
            "files_modified": [],
            "execution_time": 1.0,
            "timestamp": "2026-01-01T00:00:01",
        },
    )

    recovered = []

    class _Store:
        def get(self, session_id):
            return session if session_id == session.session_id else None

        def save(self, session):
            raise AssertionError("completed task should go through recovery path")

    async def direct_to_thread(func, *args, **kwargs):
        return func(*args, **kwargs)

    async def recover_completed(sess, row):
        recovered.append((sess.session_id, row["id"]))
        sess.status = SessionStatus.AWAITING_INPUT

    orchestrator = TaskOrchestrator.__new__(TaskOrchestrator)
    orchestrator.active_tasks = {}
    orchestrator.session_store = _Store()
    orchestrator._recover_completed_session = recover_completed

    monkeypatch.setattr("src.control.db.get_db", lambda: db)
    monkeypatch.setattr("asyncio.to_thread", direct_to_thread)

    assert await orchestrator._reconcile_stale_busy_sessions_once() == 1
    assert recovered == [(session.session_id, session.last_task_id)]
    assert session.status == SessionStatus.AWAITING_INPUT


@pytest.mark.asyncio
async def test_reconcile_stale_busy_sessions_skips_gateway_active_task(monkeypatch, tmp_path):
    db = MeshDB(str(tmp_path / "mesh.db"))
    stale = _session("active")
    db.upsert_session(stale)

    class _Store:
        def get(self, session_id):
            return stale if session_id == stale.session_id else None

        def save(self, session):
            raise AssertionError("active in-memory task should not be reconciled")

    async def direct_to_thread(func, *args, **kwargs):
        return func(*args, **kwargs)

    orchestrator = TaskOrchestrator.__new__(TaskOrchestrator)
    orchestrator.active_tasks = {stale.last_task_id: object()}
    orchestrator.session_store = _Store()
    orchestrator._append_session_event = lambda *args: None
    orchestrator._emit_event = lambda *args: None

    monkeypatch.setattr("src.control.db.get_db", lambda: db)
    monkeypatch.setattr("asyncio.to_thread", direct_to_thread)

    assert await orchestrator._reconcile_stale_busy_sessions_once() == 0
    assert stale.status == SessionStatus.BUSY


def _detached_db(tmp_path: Path):
    """A claimed legacy task whose worker's fresh live state dropped it."""
    db = MeshDB(str(tmp_path / "mesh.db"))
    session = _session("detached")
    db.upsert_session(session)
    enqueue_pre_cutover(
        db,
        task_id=session.last_task_id,
        session_id=session.session_id,
        machine_id=session.machine_id,
        backend="claude",
        action="resume_session",
        payload={"task_id": session.last_task_id},
    )
    assert claim_pre_cutover(db, session.last_task_id, session.machine_id)
    db.upsert_node("worker-a", "100.64.0.10", 9001, ["claude"], 2)
    db.heartbeat_node("worker-a", live_state=json.dumps({"v": 1, "active_tasks": ["other_task"]}))
    return db, session


async def _direct_to_thread(func, *args, **kwargs):
    return func(*args, **kwargs)


@pytest.mark.asyncio
async def test_detached_recovery_defers_when_fail_task_did_not_commit(
    monkeypatch, tmp_path, caplog
):
    """A backing-DB failure must not be reported as a recovered task.

    `fail_task` intentionally returns False instead of raising for legacy
    callers. The reconciliation path checks that signal: with no commit, it
    leaves the session BUSY, emits no recovery event and logs a retry signal.
    """
    db, session = _detached_db(tmp_path)

    saved, events, session_events = [], [], []

    class _Store:
        def get(self, session_id):
            return session if session_id == session.session_id else None

        def save(self, s):
            saved.append(s)
            db.upsert_session(s)

    monkeypatch.setattr(db, "fail_task", lambda *a, **k: False)
    monkeypatch.setattr(
        db,
        "list_stale_busy_sessions",
        lambda: [{"session_id": session.session_id, "last_task_id": session.last_task_id}],
    )
    monkeypatch.setattr("src.control.db.get_db", lambda: db)
    monkeypatch.setattr("asyncio.to_thread", _direct_to_thread)

    orchestrator = TaskOrchestrator.__new__(TaskOrchestrator)
    orchestrator.active_tasks = {}
    orchestrator.session_store = _Store()
    orchestrator._append_session_event = lambda *a: session_events.append(a)
    orchestrator._emit_event = lambda *a: events.append(a)

    with caplog.at_level(logging.WARNING):
        assert await orchestrator._reconcile_stale_busy_sessions_once() == 0

    assert session.status == SessionStatus.BUSY
    assert saved == [] and session_events == [] and events == []
    assert any("detached_recovery_deferred" in r.message for r in caplog.records)
    assert not any("detached_task_recovered" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_detached_recovery_reports_recovered_only_after_commit(monkeypatch, tmp_path, caplog):
    """Happy path: a committed fail_task still marks the session ERROR."""
    db, session = _detached_db(tmp_path)

    saved, events, session_events = [], [], []

    class _Store:
        def mutate(self, session_id, edit, *, touch=True):
            edit(session)
            self.save(session)
            return session

        def get(self, session_id):
            return session if session_id == session.session_id else None

        def save(self, s):
            saved.append(s)
            db.upsert_session(s)

    monkeypatch.setattr(
        db,
        "list_stale_busy_sessions",
        lambda: [{"session_id": session.session_id, "last_task_id": session.last_task_id}],
    )
    monkeypatch.setattr("src.control.db.get_db", lambda: db)
    monkeypatch.setattr("asyncio.to_thread", _direct_to_thread)

    orchestrator = TaskOrchestrator.__new__(TaskOrchestrator)
    orchestrator.active_tasks = {}
    orchestrator.session_store = _Store()
    orchestrator._append_session_event = lambda *a: session_events.append(a)
    orchestrator._emit_event = lambda *a: events.append(a)

    with caplog.at_level(logging.WARNING):
        assert await orchestrator._reconcile_stale_busy_sessions_once() == 1

    assert db.get_task(session.last_task_id)["status"] == "failed"
    assert session.status == SessionStatus.ERROR
    assert saved == [session]
    assert events and events[0][0] == "stale_busy_session_reconciled"
    assert any("detached_task_recovered" in r.message for r in caplog.records)
