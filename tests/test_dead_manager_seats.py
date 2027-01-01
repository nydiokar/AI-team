"""A Case whose Manager died gets its own replacement, or one visible escalation.

Real pieces, as in test_agent_inbox_delivery: a file-backed ``MeshDB``, the real
dispatcher tick, managed admission, scheduler pass and claim/complete seams."""

import asyncio
import json
import sqlite3
import time

import pytest

from src import orchestrator as orch_mod
from src.control.turn_queue import BackingStoreError
from src.core.interfaces import SessionStatus
from tests.commit_faults import CommitFault
from tests.inbox_seed import seed_finished_child
from tests.test_agent_inbox_delivery import (  # noqa: F401
    _drive_managers,
    _end,
    _env,
    _fresh_allowance,
    _msg_states,
    _no_cli_spawn,
    _pass,
    _rows,
    _run,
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
        patch.setattr(db, "record_manager_unavailable", full)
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
    admissions = []
    admit = o._admit_managed_recovery_turn

    async def tracked_admission(*args, **kwargs):
        admissions.append(kwargs["session_id"])
        return await admit(*args, **kwargs)

    monkeypatch.setattr(o, "_admit_managed_recovery_turn", tracked_admission)
    for _ in range(3):
        _next_attempt_due(o)
        _tick(o)
    assert _escalations(db, cid) == [{"entity_id": replacement}]
    assert _msg_states(db) == {"task_a": "pending"}
    assert len(_rows(db, "SELECT 1 FROM sessions WHERE continued_from = 'sess-1'")) == 1
    assert admissions == []


def test_awaits_seat_counts_delivery_only_while_case_is_open(tmp_path, monkeypatch):
    db, o = _env(tmp_path, monkeypatch)
    cid = db.open_case("A", "sess-1", role="manager")
    seed_finished_child(db, cid, "task_a", requester="sess-1")
    _tick(o)
    (message,) = db.pending_for("sess-1", case_id=cid).messages
    assert message.state == "delivered"
    assert db.inbox_awaits_seat_respawn("sess-1")
    db.update_flow_run(cid, status="closed")
    assert not db.inbox_awaits_seat_respawn("sess-1")


def test_escalation_is_durable_and_follows_the_current_dead_seat(tmp_path, monkeypatch):
    db, o = _env(tmp_path, monkeypatch)
    o.notifier = _Notifier()
    cid = db.open_case("A", "sess-1", role="manager")
    _end(db, "sess-1", "closed")
    for _ in range(2):
        assert asyncio.run(o._escalate_headless_case(db, cid, "sess-1"))
    assert _escalations(db, cid) == [{"entity_id": "sess-1"}]
    assert len(o.notifier.errors) == 1
    assert asyncio.run(o._do_respawn_manager_for_case(db, cid, 1, "sess-1"))
    replacement = db.case_manager_session_id(cid)
    _end(db, replacement, "closed")
    for _ in range(2):
        assert asyncio.run(o._escalate_headless_case(db, cid, replacement))
    assert _escalations(db, cid) == [{"entity_id": "sess-1"}, {"entity_id": replacement}]
    assert len(o.notifier.errors) == 2


def test_approval_clears_an_existing_respawn_retry_pause(tmp_path, monkeypatch):
    db, o = _env(tmp_path, monkeypatch)
    o.notifier = _Notifier()
    monkeypatch.setenv("CASE_RESPAWN_REQUIRES_APPROVAL", "1")
    o.approval_service = None
    cid = db.open_case("A", "sess-1", role="manager")
    seed_finished_child(db, cid, "task_a", requester="sess-1")
    _end(db, "sess-1", "closed")
    _tick(o)
    (approval,) = db.list_approvals(status="pending")
    with db._write() as conn:
        conn.execute("ALTER TABLE approvals RENAME TO unavailable_approvals")
    for _ in range(3):
        _tick(o)
    assert o._respawn_retries[(cid, "sess-1")].not_before > time.monotonic()
    with db._write() as conn:
        conn.execute("ALTER TABLE unavailable_approvals RENAME TO approvals")
    assert asyncio.run(o.approval_service.resolve(approval["id"], "approved")).ok
    assert db.case_manager_session_id(cid) != "sess-1"
    assert (cid, "sess-1") not in o._respawn_retries


@pytest.mark.parametrize("finalized", [True, False])
def test_operator_can_resume_after_replacement_completes_boot_and_dies(
    tmp_path, monkeypatch, finalized
):
    db, o = _env(tmp_path, monkeypatch)
    o.notifier = _Notifier()
    cid = db.open_case("A", "sess-1", role="manager")
    seed_finished_child(db, cid, "task_a", requester="sess-1")
    _end(db, "sess-1", "closed")
    _tick(o)
    first = db.case_manager_session_id(cid)
    _pass(db, o)
    (boot,) = _rows(db, "SELECT id FROM mesh_tasks WHERE turn_kind = 'respawn'")
    token = _run(db, boot["id"])
    db.complete_turn(boot["id"], token, {"success": True, "output": "ready"}, status="completed")
    if finalized:
        asyncio.run(o._reconcile_managed_recovery(db))
    _end(db, first, "closed")
    assert db.inbox_rounds_used(cid) == 0

    async def resume_twice():
        return await asyncio.gather(
            o.resume_case(cid, mode="fresh_manager"),
            o.resume_case(cid, mode="fresh_manager"),
        )

    outcomes = asyncio.run(resume_twice())
    resumed = [out for out in outcomes if out["ok"]]
    assert len(resumed) == 1, outcomes
    sid = resumed[0]["session_id"]
    assert sid == db.case_manager_session_id(cid) and sid not in ("sess-1", first)
    assert db.get_session(sid)["status"] == "idle"
    assert db.get_session(first)["status"] == "closed"
    assert db.get_session("sess-1")["status"] == "closed"
    assert len(_rows(db, "SELECT 1 FROM sessions WHERE continued_from = ?", first)) == 1
    assert db.pending_for(sid, case_id=cid).messages[0].about_task_id == "task_a"
    _pass(db, o)
    assert _rows(
        db, "SELECT status FROM mesh_tasks WHERE turn_kind='respawn' AND session_id=?", sid
    ) == [{"status": "pending"}]


def test_closed_case_during_respawn_closes_the_unused_session(tmp_path, monkeypatch):
    db, o = _env(tmp_path, monkeypatch)
    o.notifier = _Notifier()
    cid = db.open_case("A", "sess-1", role="manager")
    seed_finished_child(db, cid, "task_a", requester="sess-1")
    _end(db, "sess-1", "closed")
    record = db.record_respawn_link

    def close_then_record(*args, **kwargs):
        db.update_flow_run(cid, status="closed")
        return record(*args, **kwargs)

    monkeypatch.setattr(db, "record_respawn_link", close_then_record)
    _tick(o)
    _pass(db, o)
    assert db.case_manager_session_id(cid) == "sess-1"
    assert _escalations(db, cid) == []
    assert o.notifier.errors == []
    assert _rows(db, "SELECT status FROM sessions WHERE session_id != 'sess-1'") == [
        {"status": "closed"}
    ]
    assert _rows(db, "SELECT status FROM mesh_tasks WHERE turn_kind = 'respawn'") == [
        {"status": "withdrawn"}
    ]


@pytest.mark.parametrize("fault", ["statement", "commit"])
def test_closing_the_unused_session_is_all_or_nothing(tmp_path, monkeypatch, fault):
    """The close shares the transaction that found the Case closed: a fault anywhere in it
    leaves the session and its queued turn as they were, and the next try closes both."""
    db, o = _env(tmp_path, monkeypatch)
    o.notifier = _Notifier()
    cid = db.open_case("A", "sess-1", role="manager")
    seed_finished_child(db, cid, "task_a", requester="sess-1")
    _end(db, "sess-1", "closed")
    record = db.record_respawn_link
    bind: list = []

    def close_then_fail(*args, **kwargs):
        db.update_flow_run(cid, status="closed")
        bind.append((args, kwargs))
        if fault == "statement":  # after the session row was already updated
            _refuse_inserts(db, "mesh_turn_revisions")
            return record(*args, **kwargs)
        with CommitFault(db, "refused"):
            return record(*args, **kwargs)

    monkeypatch.setattr(db, "record_respawn_link", close_then_fail)
    _tick(o)

    def state() -> list[str]:
        (session,) = _rows(db, "SELECT status FROM sessions WHERE session_id != 'sess-1'")
        (turn,) = _rows(db, "SELECT status FROM mesh_tasks WHERE turn_kind = 'respawn'")
        return [session["status"], turn["status"]]

    assert len(bind) == 1
    assert state() == ["idle", "queued"]
    if fault == "statement":
        with db._write() as conn:
            conn.execute("DROP TRIGGER outage")
    args, kwargs = bind[0]
    assert record(*args, **kwargs) is None
    assert state() == ["closed", "withdrawn"]


@pytest.mark.parametrize("decision", ["expired", "pending", "rejected"])
def test_respawn_approval_disposition_keeps_reports_and_allows_resume(
    tmp_path, monkeypatch, decision
):
    db, o = _env(tmp_path, monkeypatch)
    o.notifier = _Notifier()
    monkeypatch.setenv("CASE_RESPAWN_REQUIRES_APPROVAL", "1")
    o.approval_service = None
    cid = db.open_case("A", "sess-1", role="manager")
    seed_finished_child(db, cid, "task_a", requester="sess-1")
    _end(db, "sess-1", "closed")
    _tick(o)
    (approval,) = db.list_approvals()
    if decision == "expired":
        with db._write() as conn:
            conn.execute(
                "UPDATE approvals SET expires_at = '1970-01-01T00:00:00+00:00' WHERE id = ?",
                (approval["id"],),
            )
        assert db.expire_stale_approvals() == 1
    elif decision == "rejected":
        assert db.resolve_approval(approval["id"], "rejected", "operator")

    for _ in range(5):
        _next_attempt_due(o)
        _tick(o)
    # Lose the in-memory retry history. The notice must still be deduplicated.
    o.__dict__.pop("_respawn_retries", None)
    _tick(o)
    assert _escalations(db, cid) == ([{"entity_id": "sess-1"}] if decision == "expired" else [])
    assert len(o.notifier.errors) == int(decision == "expired")
    assert [(row["id"], row["status"]) for row in db.list_approvals()] == [
        (approval["id"], decision)
    ]
    assert db.case_manager_session_id(cid) == "sess-1"
    (waiting,) = db.pending_for("sess-1", case_id=cid).messages
    assert waiting.state == "pending" and waiting.about_task_id == "task_a"

    result = asyncio.run(o.resume_case(cid, mode="fresh_manager"))
    assert result["ok"], result
    sid = result["session_id"]
    assert sid != "sess-1" and sid == db.case_manager_session_id(cid)
    assert db.get_session(sid)["status"] == "idle"
    (waiting,) = db.pending_for(sid, case_id=cid).messages
    assert waiting.state == "pending" and waiting.about_task_id == "task_a"


def test_bad_stored_brief_counts_as_a_failed_approval_attempt(tmp_path, monkeypatch):
    db, o = _env(tmp_path, monkeypatch)
    o.notifier = _Notifier()
    monkeypatch.setenv("CASE_RESPAWN_REQUIRES_APPROVAL", "1")
    o.approval_service = None
    cid = db.open_case("A", "sess-1", role="manager")
    seed_finished_child(db, cid, "task_a", requester="sess-1")
    _end(db, "sess-1", "closed")

    def bad_json(_case):
        raise ValueError("unreadable stored JSON")

    monkeypatch.setattr(db, "get_case_brief", bad_json)
    for _ in range(2):
        _tick(o)
        assert _escalations(db, cid) == []
    _tick(o)
    assert _escalations(db, cid) == [{"entity_id": "sess-1"}]
    assert len(o.notifier.errors) == 1
    assert db.pending_for("sess-1", case_id=cid).messages[0].state == "pending"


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


def _replacement_that_hit_its_quota_on_boot(tmp_path, monkeypatch):
    """A dead Manager was replaced; the replacement lives, but its first turn was refused
    for quota. That spends the round's respawn token and pauses the Case."""
    db, o = _env(tmp_path, monkeypatch)
    o.notifier = _Notifier()
    cid = db.open_case("A", "sess-1", role="manager")
    seed_finished_child(db, cid, "task_a", requester="sess-1")
    _end(db, "sess-1", "closed")
    _tick(o)
    first = db.case_manager_session_id(cid)
    _pass(db, o)
    (boot,) = _rows(db, "SELECT id FROM mesh_tasks WHERE turn_kind = 'respawn'")
    token = _run(db, boot["id"])
    db.complete_turn(
        boot["id"],
        token,
        {"success": False, "output": ""},
        status="failed",
        error="limit",
        error_class="rate_limit",
    )
    asyncio.run(o._reconcile_managed_recovery(db))
    assert db.case_quota_pause(cid) is not None
    assert _msg_states(db) == {"task_a": "pending"}
    return db, o, cid, first


def _finish_resume_and_deliver(db, o, cid, first):
    """Run the one admitted resume turn to its end, then let the report reach the seat."""
    _pass(db, o)
    (turn,) = _rows(db, "SELECT id, session_id FROM mesh_tasks WHERE turn_kind = 'retry'")
    assert turn["session_id"] == first
    token = _run(db, turn["id"])
    db.complete_turn(turn["id"], token, {"success": True, "output": "ok"}, status="completed")
    asyncio.run(o._reconcile_managed_recovery(db))
    assert db.case_quota_pause(cid) is None
    _tick(o)
    _pass(db, o)
    (message,) = _rows(db, "SELECT recipient_session_id, state FROM agent_inbox")
    assert message["recipient_session_id"] == first and message["state"] != "pending"
    assert db.case_manager_session_id(cid) == first
    assert len(_rows(db, "SELECT 1 FROM sessions WHERE session_id != 'sess-1'")) == 1
    assert _escalations(db, cid) == []


@pytest.mark.parametrize("actor", ["approval_recovery", "operator", "quota_restore_auto"])
def test_default_resume_continues_a_replacement_that_hit_its_quota(tmp_path, monkeypatch, actor):
    db, o, cid, first = _replacement_that_hit_its_quota_on_boot(tmp_path, monkeypatch)

    async def twice():
        return await asyncio.gather(
            o.resume_case(cid, actor=actor), o.resume_case(cid, actor=actor)
        )

    outcomes = asyncio.run(twice())
    again = asyncio.run(o.resume_case(cid, actor=actor))
    resumed = [out for out in outcomes if out["ok"]]
    assert resumed, outcomes
    assert {(out["mode"], out["session_id"]) for out in resumed} == {("in_place", first)}
    assert (again["ok"], again["reason"]) == (False, "resume_in_flight")
    _finish_resume_and_deliver(db, o, cid, first)


def test_auto_resume_continues_a_replacement_that_hit_its_quota(tmp_path, monkeypatch):
    db, o, cid, first = _replacement_that_hit_its_quota_on_boot(tmp_path, monkeypatch)
    monkeypatch.setenv("CASE_QUOTA_RESUME_AUTO", "1")
    monkeypatch.setenv("CASE_QUOTA_RESUME_AUTO_MAX_USD", "0")
    monkeypatch.setattr(o, "quota_window_state", lambda _provider: {"exhausted": False})
    monkeypatch.setattr(o, "_restore_reading_is_usable", lambda *_a: True)
    o.approval_service = None
    for _ in range(2):
        _tick(o)
    _finish_resume_and_deliver(db, o, cid, first)


@pytest.mark.parametrize(
    "actor,reason", [("operator", "manager_busy"), ("approval_recovery", "respawn_failed")]
)
def test_explicit_fresh_manager_still_refuses_a_live_replacement(
    tmp_path, monkeypatch, actor, reason
):
    db, o, cid, first = _replacement_that_hit_its_quota_on_boot(tmp_path, monkeypatch)
    out = asyncio.run(o.resume_case(cid, mode="fresh_manager", actor=actor))
    assert (out["ok"], out["reason"]) == (False, reason)
    assert db.case_manager_session_id(cid) == first
    assert db.case_quota_pause(cid) is not None
    # An approval stored with that mode is such a caller. Its refusal leaves the lease
    # token pending, and the next default resume (the tick's) continues over it.
    again = asyncio.run(o.resume_case(cid, actor="approval_recovery"))
    assert (again["ok"], again["mode"]) == (True, "in_place"), again
    _finish_resume_and_deliver(db, o, cid, first)


def test_manager_that_came_back_is_not_replaced_by_an_operator_resume(tmp_path, monkeypatch):
    """The operator respawn is keyed on the dead seat (a negative generation). The link
    transaction must refuse it when that seat is alive again by then."""
    db, o, cid, first = _replacement_that_hit_its_quota_on_boot(tmp_path, monkeypatch)
    _end(db, first, "closed")
    record = db.record_respawn_link

    def revive_then_record(*args, **kwargs):
        assert kwargs["generation"] < 0
        with db._write() as conn:
            conn.execute(
                "UPDATE sessions SET status = 'awaiting_input', driver_status = 'live' "
                "WHERE session_id = ?",
                (first,),
            )
        return record(*args, **kwargs)

    monkeypatch.setattr(db, "record_respawn_link", revive_then_record)
    out = asyncio.run(o.resume_case(cid, mode="fresh_manager", actor="operator"))

    assert not out["ok"], out
    assert db.case_manager_session_id(cid) == first


@pytest.mark.parametrize(
    ("seat", "recommended"),
    [("replacement", "in_place"), ("dead", "fresh_manager"), ("unspent", "fresh_manager")],
)
def test_estimate_and_proposal_recommend_the_mode_a_resume_accepts(
    tmp_path, monkeypatch, seat, recommended
):
    """The panel sends ``recommended_mode`` and an approval stores it, both as an explicit
    mode: for a live replacement whose round is spent it has to be ``in_place``."""
    if seat == "unspent":
        db, o = _env(tmp_path, monkeypatch)
        o.notifier = _Notifier()
        cid = db.open_case("A", "sess-1", role="manager")
        db.append_flow_event(
            cid,
            "flow.quota_paused",
            "system",
            payload={"paused_task_id": "t1", "session_id": "sess-1", "provider": "claude"},
        )
    else:
        db, o, cid, first = _replacement_that_hit_its_quota_on_boot(tmp_path, monkeypatch)
        if seat == "dead":
            _end(db, first, "closed")
    monkeypatch.setattr(o, "quota_window_state", lambda _provider: {"exhausted": False})
    monkeypatch.setattr(o, "_restore_reading_is_usable", lambda *_a: True)
    o.approval_service = None

    assert o.case_resume_state(cid)["recommended_mode"] == recommended
    _tick(o)
    (approval,) = db.list_approvals()
    assert json.loads(approval["payload"])["mode"] == recommended

    if seat == "replacement":  # approving it, or pressing the highlighted button, works
        assert asyncio.run(o.approval_service.resolve(approval["id"], "approved")).ok
        _finish_resume_and_deliver(db, o, cid, first)
