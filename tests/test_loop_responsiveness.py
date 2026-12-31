"""[A130 E17] A stalled store operation must not stop the event loop."""

import asyncio
import gc
import json
import sqlite3
import threading
import time
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from src.control import control_api
from src.control.turn_queue import TurnAdmission
from tests.inbox_seed import seed_finished_child
from tests.test_agent_inbox_delivery import (  # noqa: F401
    _end,
    _env,
    _fresh_allowance,
    _no_cli_spawn,
)
from tests.test_control_api_write import TOKEN, _StubOrchestrator
from tests.test_ingress_bounds import Body, _call, _session

STALL_SEC = 0.8
MAX_LOOP_STOP_SEC = 0.3


async def _loop_stop(work: Callable[[], Awaitable[Any]]) -> tuple[float, Any]:
    """The longest time the loop did not run while ``work`` was in flight."""
    longest, done = 0.0, False

    async def pulse() -> None:
        nonlocal longest
        last = time.monotonic()
        while not done:
            await asyncio.sleep(0.01)
            now = time.monotonic()
            longest, last = max(longest, now - last), now

    gc.collect()
    gc.disable()  # a collection pause in a long test process is not a stalled loop
    try:
        beat = asyncio.create_task(pulse())
        await asyncio.sleep(0.02)
        try:
            result = await work()
        finally:
            done = True
            await beat
    finally:
        gc.enable()
    return longest, result


def _slow(monkeypatch: pytest.MonkeyPatch, target: Any, name: str) -> list[int]:
    real = getattr(target, name)
    calls: list[int] = []

    def slow(*args: Any, **kwargs: Any) -> Any:
        calls.append(1)
        time.sleep(STALL_SEC)
        return real(*args, **kwargs)

    monkeypatch.setattr(target, name, slow)
    return calls


@pytest.mark.parametrize(
    "path,payload",
    [
        (
            "/api/sessions/{sid}/turn-requests",
            {"operation_id": "11111111-1111-4111-8111-111111111111", "body": "hi"},
        ),
        ("/api/instructions", {"description": "hi", "session_id": "{sid}"}),
        ("/api/sessions/{sid}/compact", {}),
    ],
)
def test_route_session_read_runs_off_the_loop(
    tmp_path, monkeypatch, path: str, payload: dict[str, str]
):
    monkeypatch.setattr(control_api, "_dashboard_token", lambda: TOKEN)
    orch = _StubOrchestrator()
    app = control_api.build_control_api(orch)
    sid = _session(orch, tmp_path)

    async def enrolled(_sid: str) -> bool:
        return True

    async def admitted(*_args: Any, **_kwargs: Any) -> TurnAdmission:
        return TurnAdmission(
            "task-1", status="queued", revision=1, queue_sequence=1, idempotent_replay=False
        )

    monkeypatch.setattr(control_api, "_session_turn_queue_enrolled", enrolled)
    monkeypatch.setattr(control_api, "_submit_managed_instruction", admitted)
    calls = _slow(monkeypatch, orch.session_service.store, "get")
    body = json.dumps(payload).replace("{sid}", sid).encode()

    stopped, (status, out) = asyncio.run(
        _loop_stop(lambda: _call(app, path.format(sid=sid), Body([body])))
    )

    assert calls and status < 500, (status, out)
    assert stopped < MAX_LOOP_STOP_SEC


def test_compaction_session_read_runs_off_the_loop(tmp_path, monkeypatch):
    db, o = _env(tmp_path, monkeypatch)
    calls = _slow(monkeypatch, o.session_store, "get")

    async def work() -> None:
        result = await o.compact_session("missing")
        assert not result.success

    stopped, _ = asyncio.run(_loop_stop(work))
    assert calls and stopped < MAX_LOOP_STOP_SEC


def _dead_manager(tmp_path, monkeypatch):
    db, o = _env(tmp_path, monkeypatch)
    cid = db.open_case("A", "sess-1", role="manager")
    seed_finished_child(db, cid, "task_a", requester="sess-1")
    _end(db, "sess-1", "closed")
    return db, o, cid


@pytest.mark.parametrize(
    "operation",
    [
        "get_flow_run",
        "case_quota_pause",
        "case_manager_session_id",
        "inbox_rounds_used",
        "enqueue_task",
        "claim_task",
        "append_flow_event",
        "complete_task",
        "get_case_brief",
    ],
)
def test_resume_case_store_operation_runs_off_the_loop(tmp_path, monkeypatch, operation):
    db, o, cid = _dead_manager(tmp_path, monkeypatch)
    calls = _slow(monkeypatch, db, operation)

    stopped, out = asyncio.run(_loop_stop(lambda: o.resume_case(cid)))

    assert calls and out["ok"], out
    assert stopped < MAX_LOOP_STOP_SEC


def test_resume_case_waits_for_the_write_lock_off_the_loop(tmp_path, monkeypatch):
    db, o, cid = _dead_manager(tmp_path, monkeypatch)
    other = sqlite3.connect(str(db._path), isolation_level=None, check_same_thread=False)
    other.execute("BEGIN IMMEDIATE")
    release = threading.Timer(STALL_SEC, lambda: other.execute("ROLLBACK"))
    release.start()

    stopped, out = asyncio.run(_loop_stop(lambda: o.resume_case(cid)))

    release.join()
    other.close()
    assert out["ok"], out
    assert stopped < MAX_LOOP_STOP_SEC


def _lease_status(db) -> list[str]:
    rows = db._conn().execute("SELECT status FROM mesh_tasks WHERE action = 'manager_quota_resume'")
    return [row["status"] for row in rows.fetchall()]


@pytest.mark.parametrize("cancel_in", ["claim_task", "effect"])
def test_cancelled_resume_gives_its_lease_back(tmp_path, monkeypatch, cancel_in: str):
    db, o, cid = _dead_manager(tmp_path, monkeypatch)
    entered = threading.Event()
    real_claim = db.claim_task
    real_respawn = o._do_respawn_manager_for_case

    def slow_claim(*args: Any, **kwargs: Any) -> bool:
        claimed = real_claim(*args, **kwargs)
        entered.set()
        time.sleep(0.3)  # cancelled here: the claim is committed, the step not over
        return claimed

    async def stuck_respawn(*_args: Any) -> bool:
        entered.set()
        await asyncio.sleep(30)
        return True

    if cancel_in == "claim_task":
        monkeypatch.setattr(db, "claim_task", slow_claim)
    else:
        monkeypatch.setattr(o, "_do_respawn_manager_for_case", stuck_respawn)

    async def cancelled() -> None:
        resume = asyncio.create_task(o.resume_case(cid))
        assert await asyncio.to_thread(entered.wait, 5)
        resume.cancel()
        with pytest.raises(asyncio.CancelledError):
            await resume

    asyncio.run(cancelled())
    assert _lease_status(db) == ["pending"]

    monkeypatch.setattr(db, "claim_task", real_claim)
    monkeypatch.setattr(o, "_do_respawn_manager_for_case", real_respawn)
    assert asyncio.run(o.resume_case(cid))["ok"]


def test_proposed_mode_is_read_off_the_loop(tmp_path, monkeypatch):
    db, o = _env(tmp_path, monkeypatch)
    cid = db.open_case("A", "sess-1", role="manager")
    db.append_flow_event(
        cid,
        "flow.quota_paused",
        "system",
        payload={"paused_task_id": "t1", "session_id": "sess-1", "provider": "claude"},
    )
    monkeypatch.setattr(o, "quota_window_state", lambda _provider: {"exhausted": False})
    monkeypatch.setattr(o, "_restore_reading_is_usable", lambda *_a: True)
    o.approval_service = None
    calls = _slow(monkeypatch, db, "inbox_rounds_used")

    stopped, _ = asyncio.run(_loop_stop(lambda: o._handle_quota_paused_case(db, cid)))

    assert calls and stopped < MAX_LOOP_STOP_SEC
