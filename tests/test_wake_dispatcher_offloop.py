"""#452 B1 — a Wake-Dispatcher pass keeps the event loop running while another
connection holds the SQLite write lock, and the check-then-write sequences that
now run in threads stay atomic.

Real orchestrator, real file-backed ``MeshDB``, no backend/CLI.
"""

import asyncio
import json
import sqlite3
import threading
import time
from datetime import UTC, datetime, timedelta

import pytest

from src.control import turn_admission as ta
from src.control.db import transient_resume_task_id
from src.core.interfaces import SessionStatus as SS
from tests.inbox_seed import seed_finished_child
from tests.test_agent_inbox_delivery import _env, _finish, _pass, _rows, _tick, _wakes
from tests.test_turn_queue_producer1 import _no_cli_spawn  # noqa: F401

LOCK_HELD_SEC: float = 1.5
MAX_GAP_SEC: float = 0.7


@pytest.fixture(autouse=True)
def _fresh_allowance(monkeypatch):
    monkeypatch.setattr(ta, "ALLOWANCE", ta.SharedWaitingAllowance())


def _case(db, round_cap: int = 5) -> str:
    return db.open_case(
        "ship X",
        "sess-1",
        role="manager",
        completion_criteria=json.dumps({"round_cap": round_cap}),
    )


def _iso(delta_sec: float) -> str:
    return (datetime.now(UTC) + timedelta(seconds=delta_sec)).isoformat()


def _events(db, case_id: str, event_type: str) -> list[dict]:
    return _rows(
        db,
        "SELECT * FROM flow_events WHERE flow_run_id = ? AND event_type = ?",
        case_id,
        event_type,
    )


def _pause_quota(db, case_id: str) -> None:
    db.append_flow_event(
        case_id,
        "flow.quota_paused",
        "system",
        payload={"session_id": "sess-1", "paused_task_id": "t-paused", "reset_at": _iso(-60)},
    )


def _pause_transient(db, case_id: str) -> None:
    db.append_flow_event(
        case_id,
        "flow.transient_paused",
        "system",
        payload={
            "session_id": "sess-1",
            "paused_task_id": "t-paused",
            "attempt": 1,
            "retry_at": _iso(-60),
        },
    )


def _mark_failed_manager_turn(db, case_id: str, error_class: str) -> None:
    """A failed managed Manager turn waiting for the Case-pause recorder."""
    with db._write() as conn:
        conn.execute(
            "INSERT INTO mesh_tasks (id, session_id, backend, action, payload, prompt, status, "
            "queue_protocol, flow_run_id, error_class, error, retry_pause_state, created_at, "
            "updated_at, completed_at) VALUES ('t-failed', 'sess-1', 'claude', 'resume_session', "
            "?, 'go', 'failed', 1, ?, ?, 'refused', 'pending', ?, ?, ?)",
            (
                json.dumps({"metadata": {"flow_run_id": case_id}}),
                case_id,
                error_class,
                _iso(0),
                _iso(0),
                _iso(0),
            ),
        )


def _stop(db) -> None:
    with db._write() as conn:
        conn.execute(
            "UPDATE sessions SET status = 'cancelled', turn_queue_hold = 'operator_stop' "
            "WHERE session_id = 'sess-1'"
        )


def _run_under_write_lock(db, coroutine_factory) -> float:
    """Run the coroutine while a foreign connection holds the write lock; returns
    the longest time the event loop did not run."""
    holder = sqlite3.connect(db._path, isolation_level=None, check_same_thread=False)
    holder.execute("BEGIN IMMEDIATE")
    release = threading.Timer(LOCK_HELD_SEC, lambda: holder.execute("ROLLBACK"))

    async def run() -> float:
        gaps: list[float] = [0.0]
        done = asyncio.Event()

        async def ticker() -> None:
            last = time.monotonic()
            while not done.is_set():
                await asyncio.sleep(0.02)
                now = time.monotonic()
                gaps.append(now - last)
                last = now

        beat = asyncio.create_task(ticker())
        await asyncio.sleep(0.05)
        try:
            await coroutine_factory()
        finally:
            done.set()
            await beat
        return max(gaps)

    release.start()
    try:
        return asyncio.run(run())
    finally:
        release.join()
        holder.close()


# --- the loop keeps running --------------------------------------------------


@pytest.mark.parametrize(
    ("error_class", "event"),
    [("usage_limit", "flow.quota_paused"), ("upstream_error", "flow.transient_paused")],
)
def test_pause_recording_does_not_stall_the_loop(tmp_path, monkeypatch, error_class, event):
    db, o = _env(tmp_path, monkeypatch)
    cid = _case(db)
    _mark_failed_manager_turn(db, cid, error_class)

    gap = _run_under_write_lock(db, lambda: o._reconcile_managed_recovery(db))

    assert len(_events(db, cid, event)) == 1
    assert gap < MAX_GAP_SEC


def test_declined_quota_pause_does_not_stall_the_loop(tmp_path, monkeypatch):
    db, o = _env(tmp_path, monkeypatch)
    o.approval_service = None
    cid = _case(db)
    _pause_quota(db, cid)
    monkeypatch.setattr(
        o, "_find_case_pause_approval", lambda *_a: {"id": "ap-1", "status": "rejected"}
    )

    gap = _run_under_write_lock(db, lambda: o._handle_quota_paused_case(db, cid))

    assert len(_events(db, cid, "flow.quota_pause_declined")) == 1
    assert gap < MAX_GAP_SEC


def test_transient_pause_close_does_not_stall_the_loop(tmp_path, monkeypatch):
    db, o = _env(tmp_path, monkeypatch)
    cid = _case(db)
    _pause_transient(db, cid)
    session = o.session_store.get("sess-1")
    session.status = SS.CLOSED
    o.session_store.save(session)

    gap = _run_under_write_lock(db, lambda: o._handle_transient_paused_case(db, cid))

    assert len(_events(db, cid, "flow.transient_resumed")) == 1
    assert gap < MAX_GAP_SEC


def test_inbox_delivery_at_the_round_cap_does_not_stall_the_loop(tmp_path, monkeypatch):
    db, o = _env(tmp_path, monkeypatch)
    cid = _case(db, round_cap=1)
    seed_finished_child(db, cid, "child-1", requester="sess-1")
    _tick(o)
    _finish(db, o, _wakes(db)[0]["id"])
    seed_finished_child(db, cid, "child-2", requester="sess-1")

    gap = _run_under_write_lock(db, lambda: o._deliver_inbox(db, "sess-1", cid))

    assert len(_events(db, cid, "flow.interrupted")) == 1
    assert gap < MAX_GAP_SEC


# --- competing changes at the new awaits -------------------------------------


def test_two_ticks_escalate_the_round_cap_once(tmp_path, monkeypatch):
    db, o = _env(tmp_path, monkeypatch)
    cid = _case(db)
    calls: list[str] = []

    async def escalate(case_id: str, *_a) -> None:
        calls.append(case_id)

    monkeypatch.setattr(o, "_escalate_case_continuation_cap", escalate)

    async def both() -> None:
        await asyncio.gather(
            o._escalate_round_cap_once(db, cid, 1, 2), o._escalate_round_cap_once(db, cid, 1, 2)
        )

    asyncio.run(both())

    assert calls == [cid]
    assert len(_events(db, cid, "flow.interrupted")) == 1


@pytest.mark.parametrize(
    ("error_class", "read", "event"),
    [
        ("usage_limit", "case_quota_pause", "flow.quota_paused"),
        ("upstream_error", "transient_pause", "flow.transient_paused"),
    ],
)
def test_two_recorders_open_one_pause(tmp_path, monkeypatch, error_class, read, event):
    """The legacy result path records on the loop while the tick records in a
    thread: both pass "no open pause" unless check and append are one transaction."""
    db, o = _env(tmp_path, monkeypatch)
    cid = _case(db)
    _mark_failed_manager_turn(db, cid, error_class)
    original = getattr(db, read)

    def slow_read(case_id: str):
        found = original(case_id)
        time.sleep(0.2)
        return found

    monkeypatch.setattr(db, read, slow_read)

    async def both() -> None:
        await asyncio.gather(o._reconcile_managed_recovery(db), o._reconcile_managed_recovery(db))

    asyncio.run(both())

    assert len(_events(db, cid, event)) == 1


def test_rebind_during_pause_recording_writes_no_pause(tmp_path, monkeypatch):
    db, o = _env(tmp_path, monkeypatch)
    cid = _case(db)
    _mark_failed_manager_turn(db, cid, "usage_limit")
    window = o.quota_window_state

    def rebind_then_read(provider: str = "claude"):
        db.create_flow_link(cid, "session", "sess-new", "manager", created_by="operator")
        return window(provider)

    monkeypatch.setattr(o, "quota_window_state", rebind_then_read)

    asyncio.run(o._reconcile_managed_recovery(db))

    assert _events(db, cid, "flow.quota_paused") == []


def test_quota_pause_resumed_meanwhile_is_not_declined(tmp_path, monkeypatch):
    db, o = _env(tmp_path, monkeypatch)
    o.approval_service = None
    cid = _case(db)
    _pause_quota(db, cid)

    def resumed_then_rejected(*_a) -> dict:
        db.append_flow_event(cid, "flow.quota_resumed", "operator", payload={})
        return {"id": "ap-1", "status": "rejected"}

    monkeypatch.setattr(o, "_find_case_pause_approval", resumed_then_rejected)

    asyncio.run(o._handle_quota_paused_case(db, cid))

    assert _events(db, cid, "flow.quota_pause_declined") == []


def test_transient_pause_closed_meanwhile_is_not_closed_again(tmp_path, monkeypatch):
    db, o = _env(tmp_path, monkeypatch)
    cid = _case(db)
    _pause_transient(db, cid)

    def respawned_then_gone(*_a, **_kw) -> None:
        db.append_flow_event(cid, "case.manager_respawned", "system", payload={})

    monkeypatch.setattr(o.session_store, "get", respawned_then_gone)

    asyncio.run(o._handle_transient_paused_case(db, cid))

    assert _events(db, cid, "flow.transient_resumed") == []


def test_stop_between_session_read_and_hold_read_holds_the_wake(tmp_path, monkeypatch):
    db, o = _env(tmp_path, monkeypatch)
    cid = _case(db)
    seed_finished_child(db, cid, "child-1", requester="sess-1")
    get = o.session_store.get

    def read_then_stop(session_id: str, **kw):
        session = get(session_id, **kw)
        _stop(db)
        return session

    monkeypatch.setattr(o.session_store, "get", read_then_stop)

    assert asyncio.run(o._deliver_inbox(db, "sess-1", cid)) == 0
    assert _wakes(db) == []


@pytest.mark.parametrize("change", ["operator_stop", "case_close"])
def test_change_after_the_gates_never_runs_the_wake(tmp_path, monkeypatch, change):
    """Past the last gate, the admission and activation transactions decide."""
    db, o = _env(tmp_path, monkeypatch)
    cid = _case(db)
    seed_finished_child(db, cid, "child-1", requester="sess-1")
    enrollment = ta.session_enrollment

    async def change_then_check(database, session_id: str) -> bool:
        if change == "operator_stop":
            _stop(database)
        else:
            database.close_case(cid, actor="operator", force=True)
        return await enrollment(database, session_id)

    monkeypatch.setattr(ta, "session_enrollment", change_then_check)

    asyncio.run(o._deliver_inbox(db, "sess-1", cid))
    _pass(db, o)

    assert [w for w in _wakes(db) if w["status"] in ("pending", "claimed", "running")] == []


# --- failed delivery and replaced pauses -------------------------------------


def test_failed_retry_delivery_releases_the_lease_and_keeps_the_case_paused(tmp_path, monkeypatch):
    db, o = _env(tmp_path, monkeypatch)
    cid = _case(db)
    _pause_transient(db, cid)
    seed_finished_child(db, cid, "child-1", requester="sess-1")
    attempts: list[str] = []

    async def legacy(*_a) -> bool:
        return False

    async def fail(**kw) -> str:
        attempts.append(kw["session_id"])
        raise RuntimeError("delivery refused")

    monkeypatch.setattr(ta, "session_enrollment", legacy)
    monkeypatch.setattr(o, "submit_instruction", fail)

    assert _tick(o) == 0

    assert attempts == ["sess-1"]
    lease = db.get_task(transient_resume_task_id(cid, "t-paused", 1))
    assert (lease["status"], lease["claimed_by"]) == ("pending", None)
    assert db.transient_pause(cid) is not None
    assert _events(db, cid, "flow.transient_resumed") == []
    assert _wakes(db) == []


def test_quota_pause_replaced_meanwhile_stays_open_and_owns_the_case(tmp_path, monkeypatch):
    db, o = _env(tmp_path, monkeypatch)
    o.approval_service = None
    cid = _case(db)
    _pause_quota(db, cid)
    old = db.case_quota_pause(cid)["event_id"]

    def replaced_then_rejected(*_a) -> dict:
        db.append_flow_event(cid, "flow.quota_resumed", "operator", payload={})
        _pause_quota(db, cid)
        return {"id": "ap-1", "status": "rejected"}

    monkeypatch.setattr(o, "_find_case_pause_approval", replaced_then_rejected)

    assert asyncio.run(o._handle_quota_paused_case(db, cid)) is True
    assert db.case_quota_pause(cid)["event_id"] != old
    assert _events(db, cid, "flow.quota_pause_declined") == []


def test_transient_pause_replaced_meanwhile_stays_open_and_owns_the_case(tmp_path, monkeypatch):
    db, o = _env(tmp_path, monkeypatch)
    cid = _case(db)
    _pause_transient(db, cid)
    old = db.transient_pause(cid)["event_id"]

    def replaced_then_gone(*_a, **_kw) -> None:
        db.append_flow_event(cid, "case.manager_respawned", "system", payload={})
        _pause_transient(db, cid)

    monkeypatch.setattr(o.session_store, "get", replaced_then_gone)

    assert asyncio.run(o._handle_transient_paused_case(db, cid)) is True
    assert db.transient_pause(cid)["event_id"] != old
    assert _events(db, cid, "flow.transient_resumed") == []
