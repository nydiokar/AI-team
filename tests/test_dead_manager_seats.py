"""A Case whose Manager died gets its own replacement, or one visible escalation.

Real pieces, as in test_agent_inbox_delivery: a file-backed ``MeshDB``, the real
dispatcher tick, managed admission, scheduler pass and claim/complete seams."""

import asyncio
import sqlite3
import time

import pytest

from src import orchestrator as orch_mod
from src.control.turn_queue import BackingStoreError
from src.core.interfaces import SessionStatus
from tests.inbox_seed import seed_finished_child
from tests.test_agent_inbox_delivery import (  # noqa: F401
    _drive_managers,
    _end,
    _env,
    _fresh_allowance,
    _msg_states,
    _no_cli_spawn,
    _rows,
    _tick,
)


class _Notifier:
    def __init__(self) -> None:
        self.errors: list[str] = []

    async def notify_error(self, text: str, *_a: object, **_k: object) -> None:
        self.errors.append(text)

    async def notify_inbox_dead_letter(self, **_k: object) -> None:
        return None


def _escalations(db, cid) -> list[dict]:
    return _rows(
        db,
        "SELECT entity_id FROM flow_events WHERE flow_run_id = ? "
        "AND event_type = 'case.manager_unavailable'",
        cid,
    )


def _next_attempt_due(o) -> None:
    for retry in o.__dict__.get("_respawn_retries", {}).values():
        retry.not_before = 0.0


def _refuse_inserts(db, table: str) -> None:
    """The table refuses every new row, as a schema or disk fault would."""
    with db._write() as conn:
        conn.execute(
            f"CREATE TRIGGER outage BEFORE INSERT ON {table} BEGIN SELECT RAISE(ABORT, 'x'); END"
        )


def _count_attempts(monkeypatch, o) -> list[int]:
    attempts: list[int] = []
    real = o._do_respawn_manager_for_case

    async def counted(*args, **kwargs):
        attempts.append(1)
        return await real(*args, **kwargs)

    monkeypatch.setattr(o, "_do_respawn_manager_for_case", counted)
    return attempts


@pytest.mark.parametrize("how", ["closed", "lost"])
def test_each_case_of_a_dead_manager_gets_its_own_replacement(tmp_path, monkeypatch, how):
    db, o = _env(tmp_path, monkeypatch)
    cases = [db.open_case(name, "sess-1", role="manager") for name in ("A", "B")]
    for n, cid in enumerate(cases):
        seed_finished_child(db, cid, f"task_{n}", requester="sess-1")
    _end(db, "sess-1", how)
    _drive_managers(db, o)

    seats = [db.case_manager_session_id(cid) for cid in cases]
    assert len({"sess-1", *seats}) == 3
    for n, (cid, seat) in enumerate(zip(cases, seats, strict=True)):
        assert db.get_session(seat)["status"] not in ("closed", "cancelled", "error")
        (msg,) = _rows(db, "SELECT * FROM agent_inbox WHERE about_task_id = ?", f"task_{n}")
        assert (msg["recipient_session_id"], msg["case_id"], msg["state"]) == (seat, cid, "acked")
        respawned = _rows(
            db,
            "SELECT entity_id FROM flow_events WHERE flow_run_id = ? "
            "AND event_type = 'case.manager_respawned'",
            cid,
        )
        assert respawned == [{"entity_id": seat}]
        assert _escalations(db, cid) == []
    assert len(_rows(db, "SELECT 1 FROM sessions WHERE continued_from = 'sess-1'")) == 2


@pytest.mark.parametrize("replaced_elsewhere", [False, True])
def test_messages_of_one_case_leave_those_of_another_alone(
    tmp_path, monkeypatch, replaced_elsewhere
):
    """The dead session also asked for work in a Case it does not manage. Placing or
    ending that message must not take along the ones that wait for its own seat."""
    db, o = _env(tmp_path, monkeypatch)
    first, waiting = (db.open_case(name, "sess-1", role="manager") for name in ("A", "B"))
    other = db.open_case("C", "sess-other", role="manager")
    seat = "sess-1"
    if replaced_elsewhere:
        seed_finished_child(db, first, "task_a", requester="sess-1")
    _end(db, "sess-1", "closed")
    if replaced_elsewhere:
        _drive_managers(db, o)
        seat = db.case_manager_session_id(first)
        assert seat != "sess-1"
    _refuse_inserts(db, "sessions")
    seed_finished_child(db, waiting, "task_b", requester="sess-1")
    seed_finished_child(db, other, "task_c", requester="sess-1")
    _tick(o)
    held = {
        r["about_task_id"]: (r["recipient_session_id"], r["state"])
        for r in _rows(db, "SELECT * FROM agent_inbox WHERE about_task_id != 'task_a'")
    }
    assert held["task_b"] == ("sess-1", "pending")
    assert held["task_c"][0] == seat
    assert (held["task_c"][1] == "dead") is not replaced_elsewhere


def test_message_without_a_case_waits_for_the_replacement(tmp_path, monkeypatch):
    """It names no Case, so nothing but the dead Manager's own seat can place it."""
    db, o = _env(tmp_path, monkeypatch)
    cid = db.open_case("A", "sess-1", role="manager")
    seed_finished_child(db, cid, "task_a", requester="sess-1")
    seed_finished_child(db, None, "task_free", requester="sess-1")
    _end(db, "sess-1", "closed")
    _refuse_inserts(db, "sessions")
    _tick(o)
    assert _msg_states(db) == {"task_a": "pending", "task_free": "pending"}
    with db._write() as conn:
        conn.execute("DROP TRIGGER outage")
    _drive_managers(db, o)
    assert _msg_states(db) == {"task_a": "acked", "task_free": "acked"}
    seat = db.case_manager_session_id(cid)
    assert {r["recipient_session_id"] for r in _rows(db, "SELECT * FROM agent_inbox")} == {seat}


@pytest.mark.parametrize("approval", ["0", "1"])
def test_respawn_that_never_succeeds_escalates_once_and_keeps_the_messages(
    tmp_path, monkeypatch, approval
):
    db, o = _env(tmp_path, monkeypatch)
    o.notifier = _Notifier()
    cid = db.open_case("A", "sess-1", role="manager")
    seed_finished_child(db, cid, "task_a", requester="sess-1")
    _end(db, "sess-1", "closed")
    if approval == "1":
        monkeypatch.setenv("CASE_RESPAWN_REQUIRES_APPROVAL", "1")
        o.approval_service = None
        _tick(o)
        (request,) = db.list_approvals(status="pending")
        # Decided while no gateway was there to act on it.
        assert db.resolve_approval(request["id"], "approved", "operator")
    _refuse_inserts(db, "sessions")
    attempts = _count_attempts(monkeypatch, o)

    for tick in range(1, 4):
        _tick(o)
        assert len(attempts) == tick  # one attempt per tick, with or without approval
    assert len(_escalations(db, cid)) == 1
    for _ in range(20):
        _tick(o)
    assert len(attempts) == 3  # paused, not hammering the database
    for _ in range(5):
        _next_attempt_due(o)
        _tick(o)
    assert len(attempts) == 8  # still tried, ever less often
    assert _escalations(db, cid) == [{"entity_id": "sess-1"}]
    assert len(o.notifier.errors) == 1 and cid in o.notifier.errors[0]
    assert _msg_states(db) == {"task_a": "pending"}

    # The cause goes away: no operator action is needed.
    with db._write() as conn:
        conn.execute("DROP TRIGGER outage")
    _next_attempt_due(o)
    _drive_managers(db, o)
    assert db.case_manager_session_id(cid) != "sess-1"
    assert _msg_states(db) == {"task_a": "acked"}


def test_pause_between_attempts_doubles_up_to_half_an_hour(tmp_path, monkeypatch):
    db, o = _env(tmp_path, monkeypatch)
    o.notifier = _Notifier()
    cid = db.open_case("A", "sess-1", role="manager")
    seed_finished_child(db, cid, "task_a", requester="sess-1")
    _end(db, "sess-1", "closed")
    _refuse_inserts(db, "sessions")
    pauses = []
    for _ in range(10):
        _next_attempt_due(o)
        started = time.monotonic()
        _tick(o)
        (retry,) = o._respawn_retries.values()
        pauses.append(max(0, round((retry.not_before - started) / 60)))
    assert pauses == [0, 0, 1, 2, 4, 8, 16, 30, 30, 30]


def test_refused_respawn_escalates_at_once_and_keeps_the_messages(tmp_path, monkeypatch):
    """No carrier can host the replacement: that is an answer, not a transient failure."""
    db, o = _env(tmp_path, monkeypatch)
    o.notifier = _Notifier()
    cid = db.open_case("A", "sess-1", role="manager")
    seed_finished_child(db, cid, "task_a", requester="sess-1")
    _end(db, "sess-1", "closed")

    async def refused(*_a, **_k):
        return False

    monkeypatch.setattr(o, "_respawn_manager_managed", refused)
    for _ in range(4):
        _next_attempt_due(o)
        _tick(o)
    assert _escalations(db, cid) == [{"entity_id": "sess-1"}]
    assert len(o.notifier.errors) == 1
    assert _msg_states(db) == {"task_a": "pending"}


def test_escalation_that_was_not_recorded_is_repeated(tmp_path, monkeypatch):
    db, o = _env(tmp_path, monkeypatch)
    o.notifier = _Notifier()
    cid = db.open_case("A", "sess-1", role="manager")
    seed_finished_child(db, cid, "task_a", requester="sess-1")
    _end(db, "sess-1", "closed")

    async def refused(*_a, **_k):
        return False

    def full(*_a, **_k):
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(o, "_respawn_manager_managed", refused)
    with monkeypatch.context() as patch:
        patch.setattr(db, "append_flow_event", full)
        _tick(o)
    assert (_escalations(db, cid), o.notifier.errors) == ([], [])
    _next_attempt_due(o)
    _tick(o)
    assert len(_escalations(db, cid)) == 1 and len(o.notifier.errors) == 1


def test_replacement_that_died_before_its_first_round_is_escalated(tmp_path, monkeypatch):
    """Its respawn token is complete, which used to read as "being handled" for ever."""
    db, o = _env(tmp_path, monkeypatch)
    o.notifier = _Notifier()
    cid = db.open_case("A", "sess-1", role="manager")
    seed_finished_child(db, cid, "task_a", requester="sess-1")
    _end(db, "sess-1", "closed")
    _tick(o)
    replacement = db.case_manager_session_id(cid)
    assert replacement != "sess-1"
    _end(db, replacement, "closed")
    for _ in range(3):
        _next_attempt_due(o)
        _tick(o)
    assert _escalations(db, cid) == [{"entity_id": replacement}]
    assert _msg_states(db) == {"task_a": "pending"}
    assert len(_rows(db, "SELECT 1 FROM sessions WHERE continued_from = 'sess-1'")) == 1


@pytest.mark.parametrize("fault", ["lookup", "request"])
def test_unreadable_or_unstored_approval_does_not_replace_the_manager(tmp_path, monkeypatch, fault):
    db, o = _env(tmp_path, monkeypatch)
    o.notifier = _Notifier()
    monkeypatch.setenv("CASE_RESPAWN_REQUIRES_APPROVAL", "1")
    o.approval_service = None
    cid = db.open_case("A", "sess-1", role="manager")
    seed_finished_child(db, cid, "task_a", requester="sess-1")
    _end(db, "sess-1", "closed")
    attempts = _count_attempts(monkeypatch, o)
    table = {"lookup": "approvals", "request": None}[fault]
    with db._write() as conn:
        if table:
            conn.execute("ALTER TABLE approvals RENAME TO approvals_gone")
    if fault == "request":
        _refuse_inserts(db, "approvals")
    _tick(o)
    assert attempts == [] and db.case_manager_session_id(cid) == "sess-1"
    assert _msg_states(db) == {"task_a": "pending"}

    with db._write() as conn:
        conn.execute(
            "ALTER TABLE approvals_gone RENAME TO approvals" if table else "DROP TRIGGER outage"
        )
    _tick(o)
    assert len(db.list_approvals(status="pending")) == 1 and attempts == []


def test_failed_pause_check_delivers_nothing(tmp_path, monkeypatch):
    db, o = _env(tmp_path, monkeypatch)
    cid = db.open_case("A", "sess-1", role="manager")
    seed_finished_child(db, cid, "task_a", requester="sess-1")

    async def unreadable(*_a, **_k):
        raise sqlite3.OperationalError("disk I/O error")

    with monkeypatch.context() as patch:
        patch.setattr(o, "_handle_transient_paused_case", unreadable)
        _tick(o)
    assert _msg_states(db) == {"task_a": "pending"}
    _tick(o)
    assert _msg_states(db) == {"task_a": "delivered"}


def test_slow_respawn_write_does_not_stop_the_event_loop(tmp_path, monkeypatch):
    db, o = _env(tmp_path, monkeypatch)
    cid = db.open_case("A", "sess-1", role="manager")
    seed_finished_child(db, cid, "task_a", requester="sess-1")
    _end(db, "sess-1", "closed")

    def slow(**_k):
        time.sleep(1.0)
        raise BackingStoreError("still locked")

    monkeypatch.setattr(o.session_service, "create_session", slow)

    async def scenario() -> float:
        longest, stop = 0.0, False

        async def pulse() -> None:
            nonlocal longest
            last = time.monotonic()
            while not stop:
                await asyncio.sleep(0.01)
                now = time.monotonic()
                longest, last = max(longest, now - last), now

        beat = asyncio.create_task(pulse())
        await o._wake_dispatcher_tick_once()
        stop = True
        await beat
        return longest

    assert asyncio.run(scenario()) < 0.7
    assert _msg_states(db) == {"task_a": "pending"}


def test_retry_schedule_is_bounded(tmp_path, monkeypatch):
    db, o = _env(tmp_path, monkeypatch)
    monkeypatch.setattr(orch_mod, "_RESPAWN_RETRIES_MAX", 2)

    async def refused(*_a, **_k):
        return False

    monkeypatch.setattr(o, "_handle_dead_manager_session", refused)
    o.notifier = _Notifier()
    for n in range(5):
        asyncio.run(o._respawn_dead_seat(db, db.open_case(f"C{n}", f"s{n}"), 1, f"s{n}"))
    assert [sid for _case, sid in o._respawn_retries] == ["s3", "s4"]


def test_stale_session_file_does_not_replace_a_living_manager(tmp_path, monkeypatch):
    """The JSON file still says "closed"; the database, which knows better, is unreadable."""
    db, o = _env(tmp_path, monkeypatch)
    cid = db.open_case("A", "sess-1", role="manager")
    seed_finished_child(db, cid, "task_a", requester="sess-1")
    stale = o.session_store.get("sess-1")
    stale.status = SessionStatus.CLOSED
    attempts = _count_attempts(monkeypatch, o)
    with monkeypatch.context() as patch:
        patch.setattr("src.control.db.get_db", lambda: None)
        o.session_store.save(stale)  # as written while the database was away
        assert o.session_store.get("sess-1").status == SessionStatus.CLOSED
    with db._write() as conn:
        conn.execute("ALTER TABLE sessions RENAME TO sessions_gone")
    with pytest.raises((BackingStoreError, sqlite3.Error)):
        asyncio.run(o._deliver_inbox(db, "sess-1", cid))
    with db._write() as conn:
        conn.execute("ALTER TABLE sessions_gone RENAME TO sessions")
    assert attempts == []
    assert _msg_states(db) == {"task_a": "pending"}
    assert db.case_manager_session_id(cid) == "sess-1"


def test_failed_escalation_notice_does_not_repeat_the_escalation(tmp_path, monkeypatch):
    db, o = _env(tmp_path, monkeypatch)
    cid = db.open_case("A", "sess-1", role="manager")
    seed_finished_child(db, cid, "task_a", requester="sess-1")
    _end(db, "sess-1", "closed")
    tried: list[str] = []

    class _Down(_Notifier):
        async def notify_error(self, text: str, *_a: object, **_k: object) -> None:
            tried.append(text)
            raise RuntimeError("telegram is down")

    async def refused(*_a, **_k):
        return False

    o.notifier = _Down()
    monkeypatch.setattr(o, "_respawn_manager_managed", refused)
    for _ in range(3):
        _next_attempt_due(o)
        _tick(o)
    assert _escalations(db, cid) == [{"entity_id": "sess-1"}] and len(tried) == 1
    assert _msg_states(db) == {"task_a": "pending"}
