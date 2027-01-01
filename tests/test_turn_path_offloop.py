"""#452 B3a — the live per-turn path keeps its store work off the event loop, and
a change made between a read and the write that depends on it wins.

Real orchestrator, real file-backed ``MeshDB``, real gateway telemetry sink, no
backend/CLI.
"""

import asyncio
import sqlite3
import threading
import time
from datetime import UTC, datetime, timedelta

import pytest

from config import config
from src.control import turn_admission as ta
from src.control import turn_scheduler as ts
from src.control.telemetry_sink import DatabaseTelemetrySink
from src.control.telemetry_store import TelemetryStore
from src.control.turn_queue import BackingStoreError, OwnershipConflictError
from tests.test_turn_queue_4d import _env as _base_env
from tests.test_turn_queue_4d import _fresh_allowance, _job, _kind  # noqa: F401
from tests.test_turn_queue_producer1 import (  # noqa: F401
    _managed_rows,
    _no_cli_spawn,
    _register_carrier,
    _submit,
)
from tests.test_wake_dispatcher_offloop import (
    LOCK_HELD_SEC,
    MAX_GAP_SEC,
    _run_under_write_lock,
)


def _env(tmp_path, monkeypatch):
    """The 4d harness with the gateway's real telemetry, controller-only as deployed."""
    monkeypatch.setattr(config.system, "local_execution_enabled", False)
    db, o = _base_env(tmp_path, monkeypatch)
    del o._emit_turn_telemetry
    o._telemetry_sink = DatabaseTelemetrySink(TelemetryStore(db))
    return db, o


def _session_turn(o, operation_id: str = "op-1"):
    return o.submit_instruction(
        description="please do the thing",
        session_id="sess-1",
        cwd="/tmp/repo",
        source="web_session",
        operation_id=operation_id,
    )


async def _scheduler_pass(db, o) -> None:
    await ts.run_scheduler_pass(
        db,
        o._prepare_managed_turn,
        allowance=ta.SharedWaitingAllowance(),
        recover_lineage=o._recover_managed_lineage,
        void_lineage=o._void_withdrawn_lineage_async,
    )


def _gap_with_lock_after_commit(db, monkeypatch, coroutine_factory) -> float:
    """Take the write lock right after the admission's last transaction, so the
    work that follows the commit meets it. Returns the longest loop stall."""
    real = db.finalize_turn_lineage
    holder = sqlite3.connect(db._path, isolation_level=None, check_same_thread=False)
    timers: list[threading.Timer] = []

    def finalize_then_lock(*args, **kwargs):
        result = real(*args, **kwargs)
        holder.execute("BEGIN IMMEDIATE")
        timers.append(threading.Timer(LOCK_HELD_SEC, lambda: holder.execute("ROLLBACK")))
        timers[-1].start()
        return result

    monkeypatch.setattr(db, "finalize_turn_lineage", finalize_then_lock)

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

    try:
        return asyncio.run(run())
    finally:
        for timer in timers:
            timer.join()
        holder.close()
        assert timers, "the lock was never taken"


def _db_use_on_loop(db, monkeypatch, coroutine_factory) -> list[str]:
    """Names of the threads-with-a-running-loop that touched the database."""
    real = db._conn
    seen: list[str] = []

    def conn():
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            seen.append(threading.current_thread().name)
        return real()

    with monkeypatch.context() as patched:
        patched.setattr(db, "_conn", conn)
        asyncio.run(coroutine_factory())
    return seen


def _sql(db, statement: str) -> None:
    with db._write() as conn:
        conn.execute(statement)


def _after_route(o, monkeypatch, change) -> None:
    """Run ``change`` once, after admission has read the session and its carrier."""
    real = o._managed_admission_carrier
    done: list[bool] = []

    def route(session, backend):
        result = real(session, backend)
        if not done:
            done.append(True)
            change()
        return result

    monkeypatch.setattr(o, "_managed_admission_carrier", route)


# --- the loop keeps running --------------------------------------------------


def test_producer_admission_does_not_stall_the_loop(tmp_path, monkeypatch):
    db, o = _env(tmp_path, monkeypatch)

    gap = _gap_with_lock_after_commit(db, monkeypatch, lambda: o._process_terminal_job(_job()))

    assert len(_kind(db, "watched_job")) == 1
    assert gap < MAX_GAP_SEC


def test_session_turn_admission_does_not_stall_the_loop(tmp_path, monkeypatch):
    db, o = _env(tmp_path, monkeypatch)

    gap = _gap_with_lock_after_commit(db, monkeypatch, lambda: _session_turn(o))

    assert len(_managed_rows(db)) == 1
    assert gap < MAX_GAP_SEC


def test_proactive_turn_does_not_stall_the_loop(tmp_path, monkeypatch):
    db, o = _env(tmp_path, monkeypatch)

    gap = _run_under_write_lock(
        db, lambda: o._notify_proactive_turn("sess-1", "pro-1", "done on my own", "native-2")
    )

    assert db.get_session("sess-1")["backend_session_id"] == "native-2"
    assert o.notifier.calls == ["pro-1"]
    assert gap < MAX_GAP_SEC


# --- paths that only read: the read runs off the loop -------------------------


def test_admission_and_activation_do_not_touch_the_database_on_the_loop(tmp_path, monkeypatch):
    db, o = _env(tmp_path, monkeypatch)
    # a lost driver makes activation build the restart context too
    _sql(db, "UPDATE sessions SET driver_status = 'lost' WHERE session_id = 'sess-1'")

    assert _db_use_on_loop(db, monkeypatch, lambda: _session_turn(o)) == []
    assert _db_use_on_loop(db, monkeypatch, lambda: _scheduler_pass(db, o)) == []
    assert _managed_rows(db)[0]["status"] == "pending"


def test_staged_file_delivery_and_enrollment_do_not_touch_the_database_on_the_loop(
    tmp_path, monkeypatch
):
    db, o = _env(tmp_path, monkeypatch)

    def deliver():
        return o.submit_instruction(
            description="file",
            session_id="sess-1",
            cwd="/tmp/repo",
            source="web_session",
            extra_metadata={
                "task_type": "fetch_staged_file",
                "staged_file": {"file_id": "f1", "filename": "a.txt"},
            },
        )

    assert _db_use_on_loop(db, monkeypatch, deliver) == []
    assert db.get_task("fetch-staged-f1")["machine_id"] == "worker-a"
    assert _db_use_on_loop(db, monkeypatch, lambda: o.enroll_session_turn_queue("sess-1")) == []


# --- a change made while a turn is being admitted wins ------------------------


@pytest.mark.parametrize("producer", ["session", "job"])
def test_close_between_the_read_and_admission_admits_nothing(tmp_path, monkeypatch, producer):
    db, o = _env(tmp_path, monkeypatch)
    _after_route(
        o,
        monkeypatch,
        lambda: _sql(db, "UPDATE sessions SET status = 'closed' WHERE session_id = 'sess-1'"),
    )

    if producer == "session":
        with pytest.raises(OwnershipConflictError):
            asyncio.run(_session_turn(o))
    else:
        asyncio.run(o._process_terminal_job(_job()))

    assert _managed_rows(db) == []


def test_operator_stop_between_the_read_and_admission_gives_no_runnable_turn(tmp_path, monkeypatch):
    db, o = _env(tmp_path, monkeypatch)
    _after_route(
        o,
        monkeypatch,
        lambda: _sql(
            db,
            "UPDATE sessions SET status = 'cancelled', turn_queue_hold = 'operator_stop' "
            "WHERE session_id = 'sess-1'",
        ),
    )

    asyncio.run(o._process_terminal_job(_job()))
    asyncio.run(_scheduler_pass(db, o))

    assert [r["status"] for r in _managed_rows(db)] in ([], ["queued"])
    assert db.get_session("sess-1")["turn_queue_hold"] == "operator_stop"


def test_repin_between_the_read_and_activation_is_applied(tmp_path, monkeypatch):
    db, o = _env(tmp_path, monkeypatch)
    _register_carrier(db, "worker-b")
    _after_route(
        o,
        monkeypatch,
        lambda: _sql(db, "UPDATE sessions SET machine_id = 'worker-b' WHERE session_id = 'sess-1'"),
    )

    asyncio.run(_session_turn(o))
    assert _managed_rows(db)[0]["machine_id"] == "worker-a"  # admitted on the old pin
    asyncio.run(_scheduler_pass(db, o))

    assert _managed_rows(db)[0]["machine_id"] == "worker-b"


def test_concurrent_replays_of_one_operation_admit_one_turn(tmp_path, monkeypatch):
    db, o = _env(tmp_path, monkeypatch)

    async def both():
        return await asyncio.gather(_session_turn(o), _session_turn(o))

    first, second = asyncio.run(both())

    assert str(first) == str(second)
    assert len(_managed_rows(db)) == 1


def test_sequential_admissions_keep_their_order(tmp_path, monkeypatch):
    db, o = _env(tmp_path, monkeypatch)

    async def two() -> list[str]:
        return [str(await _session_turn(o, "op-1")), str(await _session_turn(o, "op-2"))]

    assert asyncio.run(two()) == [r["id"] for r in _managed_rows(db)]


# --- the proactive write -----------------------------------------------------


def _proactive(o, task_id: str = "pro-1", native: str = "native-2") -> None:
    asyncio.run(o._notify_proactive_turn("sess-1", task_id, "done on my own", native))


def test_turn_that_finishes_during_a_proactive_write_is_not_overwritten(tmp_path, monkeypatch):
    db, o = _env(tmp_path, monkeypatch)
    real = o.session_store.mutate

    def finish_turn_first(session) -> None:
        session.backend_session_id = "native-newer"
        session.last_task_id = "turn-9"
        session.last_result_summary = session.last_summary = "the turn's reply"
        session.task_history.append({"task_id": "turn-9", "result_summary": "the turn's reply"})

    def mutate(session_id, edit, **kwargs):
        real(session_id, finish_turn_first)
        return real(session_id, edit, **kwargs)

    monkeypatch.setattr(o.session_store, "mutate", mutate)

    _proactive(o)

    stored = o.session_store.get("sess-1")
    assert stored.backend_session_id == "native-newer"
    assert stored.last_result_summary == stored.last_summary == "the turn's reply"
    assert [e["task_id"] for e in stored.task_history] == ["turn-9", "pro-1"]


def test_successive_proactive_turns_each_advance_the_session(tmp_path, monkeypatch):
    db, o = _env(tmp_path, monkeypatch)

    _proactive(o, "pro-1", "native-2")
    _proactive(o, "pro-2", "native-3")
    _proactive(o, "pro-2", "native-3")  # reported again

    stored = o.session_store.get("sess-1")
    assert stored.backend_session_id == "native-3"
    assert [e["task_id"] for e in stored.task_history] == ["pro-1", "pro-2"]


def _refuse_writes(db, monkeypatch):
    """The store refuses every session write until the returned call."""
    outage = monkeypatch.context()
    patched = outage.__enter__()

    def refuse(session_id, change):
        raise BackingStoreError("database is locked", session_id=session_id)

    patched.setattr(db, "write_session", refuse)
    return lambda: outage.__exit__(None, None, None)


def test_refused_proactive_write_is_stored_when_the_store_recovers(tmp_path, monkeypatch):
    db, o = _env(tmp_path, monkeypatch)
    recover = _refuse_writes(db, monkeypatch)

    _proactive(o)

    assert o.notifier.calls == ["pro-1"]
    assert db.get_session("sess-1")["backend_session_id"] == "native-1"
    recover()
    assert o.session_store.reconcile_pending() == 1
    stored = o.session_store.get("sess-1")
    assert db.get_session("sess-1")["backend_session_id"] == "native-2"
    assert stored.last_result_summary == "done on my own"
    assert [e["task_id"] for e in stored.task_history] == ["pro-1"]
    assert o.session_store.reconcile_pending() == 0


def test_turn_finished_before_the_replay_keeps_its_native_id_and_summary(tmp_path, monkeypatch):
    db, o = _env(tmp_path, monkeypatch)
    recover = _refuse_writes(db, monkeypatch)
    _proactive(o)
    recover()
    finished_at = (datetime.now(UTC) + timedelta(seconds=1)).isoformat()
    _sql(
        db,
        "UPDATE sessions SET backend_session_id = 'native-newer', last_task_id = 'turn-9', "
        "last_result_summary = 'the reply', last_summary = 'the reply', "
        f"updated_at = '{finished_at}' WHERE session_id = 'sess-1'",
    )

    o.session_store.reconcile_pending()

    stored = o.session_store.get("sess-1")
    assert stored.backend_session_id == "native-newer"
    assert stored.last_result_summary == stored.last_summary == "the reply"
    assert [e["task_id"] for e in stored.task_history] == ["pro-1"]
