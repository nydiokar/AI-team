"""#452 B2 — the heartbeat pass, both reapers and startup recovery keep the event
loop running while another connection holds the SQLite write lock, and the
check-then-write sequences that now run in threads do not act on stale reads.

Real orchestrator, real file-backed ``MeshDB``, no backend/CLI.
"""

import asyncio
import threading
from datetime import UTC, datetime, timedelta

from config import config
from src.core.interfaces import SessionStatus as SS
from tests.test_turn_queue_4d import (
    _arm_heartbeat,
    _fresh_allowance,  # noqa: F401
    _hb_rows,
    _lease,
    _make_due,
    _restart,
)
from tests.test_turn_queue_4d import _env as _hb_env
from tests.test_turn_queue_producer1 import _no_cli_spawn, _submit  # noqa: F401
from tests.test_wake_dispatcher_offloop import MAX_GAP_SEC, _env, _run_under_write_lock

OLD: str = (datetime.now(UTC) - timedelta(hours=5)).isoformat()


def _busy(o, task_id: str) -> None:
    s = o.session_store.get("sess-1")
    s.status = SS.BUSY
    s.last_task_id = task_id
    o.session_store.save(s)


class _Notifier:
    async def notify_error(self, *args, **kwargs) -> None:
        return None


def _idle_worker(db, o) -> None:
    s = o.session_store.get("sess-1")
    s.status = SS.AWAITING_INPUT
    o.session_store.save(s)
    with db._write() as conn:  # save() does not own the Case columns
        conn.execute(
            "UPDATE sessions SET case_role = 'worker', updated_at = ? WHERE session_id = 'sess-1'",
            (OLD,),
        )


def _status(db) -> str:
    return db.get_session("sess-1")["status"]


# --- the loop keeps running --------------------------------------------------


def test_heartbeat_pass_does_not_stall_the_loop(tmp_path, monkeypatch):
    db, o = _hb_env(tmp_path, monkeypatch)
    _arm_heartbeat(db)

    gap = _run_under_write_lock(db, lambda: o._process_due_cache_heartbeats(db))

    assert len(_hb_rows(db)) == 1
    assert gap < MAX_GAP_SEC


def test_stale_busy_pass_does_not_stall_the_loop(tmp_path, monkeypatch):
    db, o = _env(tmp_path, monkeypatch)
    _busy(o, "gone")

    gap = _run_under_write_lock(db, o._reconcile_stale_busy_sessions_once)

    assert _status(db) == "error"
    assert gap < MAX_GAP_SEC


def test_idle_reap_does_not_stall_the_loop(tmp_path, monkeypatch):
    monkeypatch.setattr(config.mesh, "warm_worker_idle_ttl_sec", 3600)
    db, o = _env(tmp_path, monkeypatch)
    _idle_worker(db, o)

    gap = _run_under_write_lock(db, o._reap_idle_warm_workers_once)

    assert _status(db) == "closed"
    assert gap < MAX_GAP_SEC


def test_startup_recovery_does_not_stall_the_loop(tmp_path, monkeypatch):
    db, o = _env(tmp_path, monkeypatch)
    _busy(o, "gone")
    o.notifier = _Notifier()

    gap = _run_under_write_lock(db, o._recover_stale_busy_sessions)

    assert _status(db) == "error"
    assert gap < MAX_GAP_SEC


# --- a change made while the pass runs wins ----------------------------------


def _during_task_read(db, monkeypatch, change) -> None:
    """Run ``change`` once, after the pass has read the session and before it writes."""
    real = db.get_task
    done: list[bool] = []

    def get_task(task_id):
        if not done:
            done.append(True)
            change()
        return real(task_id)

    monkeypatch.setattr(db, "get_task", get_task)


def test_session_that_finishes_during_the_pass_is_not_marked_error(tmp_path, monkeypatch):
    db, o = _env(tmp_path, monkeypatch)
    _busy(o, "gone")

    def finish() -> None:
        s = o.session_store.get("sess-1")
        s.status = SS.AWAITING_INPUT
        o.session_store.save(s)

    _during_task_read(db, monkeypatch, finish)

    assert asyncio.run(o._reconcile_stale_busy_sessions_once()) == 0
    assert _status(db) == "awaiting_input"


def test_session_that_starts_another_turn_during_the_pass_is_not_marked_error(
    tmp_path, monkeypatch
):
    db, o = _env(tmp_path, monkeypatch)
    _busy(o, "gone")
    _during_task_read(db, monkeypatch, lambda: _busy(o, "newer"))

    assert asyncio.run(o._reconcile_stale_busy_sessions_once()) == 0
    assert _status(db) == "busy"


def test_turn_that_registers_here_during_the_pass_is_not_marked_error(tmp_path, monkeypatch):
    db, o = _env(tmp_path, monkeypatch)
    _busy(o, "gone")
    _during_task_read(db, monkeypatch, lambda: o.active_tasks.update(gone=object()))

    assert asyncio.run(o._reconcile_stale_busy_sessions_once()) == 0
    assert _status(db) == "busy"


def test_worker_that_gets_a_turn_before_the_close_is_not_reaped(tmp_path, monkeypatch):
    """The turn is admitted after the reaper's checks and before the close writes."""
    monkeypatch.setattr(config.mesh, "warm_worker_idle_ttl_sec", 3600)
    db, o = _env(tmp_path, monkeypatch)
    _idle_worker(db, o)
    real = db.close_session_turns
    admitted: list[str] = []

    def close_session_turns(*args, **kwargs):
        # Its own thread and loop: the close may run on the loop thread.
        submit = threading.Thread(
            target=lambda: admitted.append(str(_submit(o, operation_id="late-op")))
        )
        submit.start()
        submit.join()
        return real(*args, **kwargs)

    monkeypatch.setattr(db, "close_session_turns", close_session_turns)

    assert asyncio.run(o._reap_idle_warm_workers_once()) == 0
    assert _status(db) != "closed"
    assert db.get_task(admitted[0])["status"] == "queued"


def test_two_concurrent_heartbeat_passes_send_one_beat(tmp_path, monkeypatch):
    db, o = _hb_env(tmp_path, monkeypatch)
    hb_id = _arm_heartbeat(db)
    other = _restart(o)

    async def both() -> list[int]:
        return await asyncio.gather(
            o._process_due_cache_heartbeats(db), other._process_due_cache_heartbeats(db)
        )

    assert sum(asyncio.run(both())) == 1
    _make_due(db, hb_id)  # the same slot, ticked again
    assert asyncio.run(o._process_due_cache_heartbeats(db)) == 0
    assert len(_hb_rows(db)) == 1


def test_operator_stop_before_the_submit_sends_no_beat(tmp_path, monkeypatch):
    db, o = _hb_env(tmp_path, monkeypatch)
    _arm_heartbeat(db)
    real = o._admit_managed_cache_heartbeat

    async def stop_then_admit(*args):
        with db._write() as conn:
            conn.execute(
                "UPDATE sessions SET status = 'cancelled', turn_queue_hold = 'operator_stop' "
                "WHERE session_id = 'sess-1'"
            )
        return await real(*args)

    o._admit_managed_cache_heartbeat = stop_then_admit

    assert asyncio.run(o._process_due_cache_heartbeats(db)) == 0
    assert _hb_rows(db) == []
    lease = _lease(db)
    assert lease is None or lease["status"] != "claimed"
