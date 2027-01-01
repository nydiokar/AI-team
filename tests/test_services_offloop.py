"""#452 B3b — approvals, web push, remote inspection and their routes keep store
work off the event loop.

Real services, routes and file-backed ``MeshDB``; no backend/CLI, no network.
"""

import asyncio
import time
from types import SimpleNamespace

import httpx
import pytest

from config import config
from src.control import control_api, node_inspector
from src.control.db import MeshDB
from src.control.node_inspector import InspectError, NodeInspector
from src.core.interfaces import Session
from src.core.interfaces import SessionStatus as SS
from src.services.approval_service import ApprovalService
from src.services.push_service import PushService
from src.services.session_store import SessionStore
from tests.test_push_notifications import _push_cfg
from tests.test_turn_path_offloop import _db_use_on_loop, _gap_with_lock_after_commit
from tests.test_wake_dispatcher_offloop import MAX_GAP_SEC, _run_under_write_lock

TOKEN: str = "test-token"


@pytest.fixture
def db(tmp_path, monkeypatch):
    database = MeshDB(str(tmp_path / "mesh.db"))
    monkeypatch.setattr("src.control.db.get_db", lambda: database)
    monkeypatch.setattr(control_api, "_db", lambda: database)
    monkeypatch.setattr(control_api, "_dashboard_token", lambda: TOKEN)
    monkeypatch.setattr(config.mesh, "enabled", True)
    yield database
    database.close()


def _approval(db, **kwargs) -> str:
    case_id = db.create_flow_run("task-1", "in_progress")
    db.create_approval(
        approval_id="appr-1",
        action="deploy",
        session_id="s1",
        payload={"case_id": case_id},
        **kwargs,
    )
    return "appr-1"


def _session() -> Session:
    return Session(
        session_id="s1",
        backend="claude",
        repo_path="/on/worker/repo",
        status=SS.IDLE,
        created_at="2026-09-25T12:00:00+00:00",
        updated_at="2026-09-25T12:00:00+00:00",
        machine_id="worker-1",
    )


def _node(db) -> None:
    db.upsert_node("worker-1", "", 9001, ["claude"], 2, status="online")


def _call(orchestrator, path: str, body: dict):
    app = control_api.build_control_api(orchestrator)  # built once, before any loop

    async def post() -> httpx.Response:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.post(path, json=body, headers={"Authorization": f"Bearer {TOKEN}"})

    return post


# --- approvals ---------------------------------------------------------------


def test_resolve_does_not_stall_the_loop(db):
    approval_id = _approval(db)
    service = ApprovalService(db)

    gap = _run_under_write_lock(db, lambda: service.resolve(approval_id, "approved", "me"))

    assert db.get_approval(approval_id)["status"] == "approved"
    assert gap < MAX_GAP_SEC


def test_resolve_route_does_not_touch_the_database_on_the_loop(db, monkeypatch):
    approval_id = _approval(db)
    post = _call(
        SimpleNamespace(), f"/api/approvals/{approval_id}/resolve", {"decision": "approved"}
    )

    assert _db_use_on_loop(db, monkeypatch, post) == []
    assert db.get_approval(approval_id)["status"] == "approved"


def test_concurrent_resolves_give_one_winner_and_one_callback(db):
    approval_id = _approval(db)
    fired: list[str] = []
    service = ApprovalService(db, on_approve=lambda row: fired.append(row["id"]))

    async def both():
        return await asyncio.gather(
            service.resolve(approval_id, "approved", "a"),
            service.resolve(approval_id, "approved", "b"),
        )

    results = asyncio.run(both())

    assert sorted((r.ok, r.reason, r.detail) for r in results) == [
        (False, "already_resolved", "approved"),
        (True, "", ""),
    ]
    assert fired == [approval_id]


def test_dropped_resolve_request_still_runs_the_approved_action(db, monkeypatch):
    approval_id = _approval(db)
    fired: list[str] = []
    service = ApprovalService(db, on_approve=lambda row: fired.append(row["id"]))
    orchestrator = SimpleNamespace(approval_service=service)
    real = db.resolve_approval

    async def run() -> None:
        loop = asyncio.get_running_loop()
        post = _call(
            orchestrator, f"/api/approvals/{approval_id}/resolve", {"decision": "approved"}
        )
        request = asyncio.ensure_future(post())

        def decide_then_drop(*args, **kwargs):
            decided = real(*args, **kwargs)
            loop.call_soon_threadsafe(request.cancel)
            return decided

        monkeypatch.setattr(db, "resolve_approval", decide_then_drop)
        with pytest.raises(asyncio.CancelledError):
            await request
        for _ in range(100):
            if fired:
                return
            await asyncio.sleep(0.02)

    asyncio.run(run())

    assert fired == [approval_id]


# --- web push ----------------------------------------------------------------


def test_fanout_failure_writes_do_not_stall_the_loop(db):
    for name in ("gone", "broken", "slow"):
        db.upsert_push_subscription(f"https://e/{name}", "p", "a")
    service = PushService(_push_cfg(), db)
    service.available = lambda: (True, None)
    service._cfg.push.send_timeout_sec = 0.1

    def send(sub, data) -> None:
        if sub["endpoint"].endswith("/slow"):
            time.sleep(0.3)
            return
        error = RuntimeError("refused")
        if sub["endpoint"].endswith("/gone"):
            error.response = SimpleNamespace(status_code=410)
        raise error

    service._send_blocking = send

    gap = _run_under_write_lock(db, lambda: service.fanout({"title": "t"}))

    rows = {r["endpoint"]: r for r in db.list_push_subscriptions(enabled_only=True)}
    assert sorted(rows) == ["https://e/broken", "https://e/slow"]
    assert rows["https://e/broken"]["last_error"] == "RuntimeError:"
    assert rows["https://e/slow"]["last_error"] == "timeout"
    assert gap < MAX_GAP_SEC


def test_subscribe_route_does_not_stall_the_loop(db):
    post = _call(
        SimpleNamespace(),
        "/api/push/subscribe",
        {"endpoint": "https://e/1", "keys": {"p256dh": "p", "auth": "a"}},
    )

    gap = _run_under_write_lock(db, post)

    assert [r["endpoint"] for r in db.list_push_subscriptions()] == ["https://e/1"]
    assert gap < MAX_GAP_SEC


# --- remote inspection -------------------------------------------------------


def test_inspection_session_mirror_does_not_stall_the_loop(db, monkeypatch):
    _node(db)
    monkeypatch.setattr(node_inspector, "_INSPECT_TIMEOUT_SEC", 0)

    async def inspect() -> None:
        with pytest.raises(InspectError):
            await NodeInspector().run(_session(), "list_dirs")

    gap = _run_under_write_lock(db, inspect)

    assert db.get_session("s1") is not None
    assert gap < MAX_GAP_SEC


def test_inspection_timeout_write_does_not_stall_the_loop(db, monkeypatch):
    _node(db)
    db.upsert_session(_session())
    monkeypatch.setattr(node_inspector, "_INSPECT_TIMEOUT_SEC", 0)

    async def inspect() -> None:
        with pytest.raises(InspectError):
            await NodeInspector().run(_session(), "list_dirs")

    gap = _gap_with_lock_after_commit(db, monkeypatch, inspect, method="enqueue_task")

    assert [t["status"] for t in db.list_tasks()] == ["failed"]
    assert gap < MAX_GAP_SEC


def test_result_arriving_as_the_inspection_times_out_is_kept(db, monkeypatch):
    _node(db)
    monkeypatch.setattr(node_inspector, "_INSPECT_TIMEOUT_SEC", 0)
    real = db.get_task

    def read_then_complete(task_id):
        row = real(task_id)
        db.complete_task(task_id, {"success": True, "inspect": {"dirs": ["src"]}})
        return row

    monkeypatch.setattr(db, "get_task", read_then_complete)

    with pytest.raises(InspectError):
        asyncio.run(NodeInspector().run(_session(), "list_dirs"))

    task = db.list_tasks()[0]
    assert task["status"] == "completed"
    assert "src" in str(task["result"])


def test_inspect_route_does_not_touch_the_database_on_the_loop(db, monkeypatch):
    _node(db)
    db.upsert_session(_session())
    monkeypatch.setattr(node_inspector, "_INSPECT_TIMEOUT_SEC", 0)
    orchestrator = SimpleNamespace(session_service=SimpleNamespace(store=SessionStore()))
    post = _call(orchestrator, "/api/sessions/s1/inspect", {"op": "list_dirs"})

    assert _db_use_on_loop(db, monkeypatch, post) == []
    assert [t["action"] for t in db.list_tasks()] == ["inspect"]
