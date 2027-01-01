"""Replay of the A130 recovery (Case 1a78fe95, 2026-12-31) on the real pieces.

What happened: a Manager stopped on a usage limit, the owner approved a fresh one,
and the two messages the owner then sent to the session they had open were accepted
and never delivered to anybody. Workers refused by the same limit had their one
recovery turn spent a second later, against the same spent window.

Real pieces, as in test_agent_inbox_delivery: a file-backed ``MeshDB``, the real
dispatcher tick, admission, scheduler pass and claim/complete seams. No backend runs.
"""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from src.core.session_reason import SessionReason, derive_session_reasons
from tests.test_agent_inbox_delivery import (  # noqa: F401
    _case,
    _complete,
    _env,
    _fresh_allowance,
    _no_cli_spawn,
    _pass,
    _rows,
    _run,
    _submit,
    _tick,
)
from tests.test_delegated_assignment import Harness

OLD = "sess-1"


@pytest.fixture
def h(tmp_path, monkeypatch) -> Harness:
    return Harness(tmp_path, monkeypatch)


def _limit_text(reset: datetime) -> str:
    """The provider's own words, as stored on the refused turns of the incident."""
    local = reset.astimezone(ZoneInfo("Europe/Vilnius"))
    return f"You've hit your 5-hour limit · resets {local:%-I:%M%p} (Europe/Vilnius)".replace(
        "AM", "am"
    ).replace("PM", "pm")


def _pause(db, cid: str) -> None:
    db.append_flow_event(
        cid,
        "flow.quota_paused",
        "system",
        entity_type="task",
        entity_id="paused-turn",
        payload={"session_id": OLD, "paused_task_id": "paused-turn", "provider": "claude"},
    )


def _replace(db, o, cid: str) -> str:
    out = asyncio.run(o.resume_case(cid, mode="fresh_manager", actor="operator_approval"))
    assert out["ok"], out
    return out["session_id"]


def _human(db, tid: str) -> dict:
    (row,) = _rows(db, "SELECT * FROM mesh_tasks WHERE id = ?", str(tid))
    return row


def _drive_all(db, o, rounds: int = 6) -> list[tuple[str, str]]:
    """Run whatever the scheduler activates; (session, turn) in execution order."""
    ran: list[tuple[str, str]] = []
    for _ in range(rounds):
        _tick(o)
        _pass(db, o)
        for turn in _rows(
            db,
            "SELECT id, session_id FROM mesh_tasks WHERE queue_protocol = 1 AND status = 'pending'",
        ):
            _complete(db, turn["id"])
            ran.append((turn["session_id"], turn["id"]))
    return ran


def _assert_one_manager(db, cid: str, new: str) -> None:
    assert db.case_manager_session_id(cid) == new
    events = _rows(
        db,
        "SELECT entity_id FROM flow_events WHERE flow_run_id = ? "
        "AND event_type = 'case.manager_respawned'",
        cid,
    )
    assert events == [{"entity_id": new}]


@pytest.mark.parametrize("sent", ["while_paused", "after_replacement"])
def test_owner_message_reaches_the_manager_that_holds_the_case(tmp_path, monkeypatch, sent):
    db, o = _env(tmp_path, monkeypatch)
    cid = _case(db)
    _pause(db, cid)
    if sent == "while_paused":
        msg = _submit(o, description="owner: resume A130", operation_id="op-1")
    new = _replace(db, o, cid)
    if sent == "after_replacement":
        msg = _submit(o, description="owner: resume A130", operation_id="op-1")

    row = _human(db, msg)
    assert (row["session_id"], row["status"]) == (new, "queued")  # at once, not next tick
    assert (row["prompt"], row["turn_source"], row["flow_run_id"]) == (
        "owner: resume A130",
        "human",
        cid,
    )
    ran = _drive_all(db, o)
    assert [turn for turn in ran if turn[1] == str(msg)] == [(new, str(msg))]  # exactly once
    assert [session for session, _ in ran if session == OLD] == []
    assert _human(db, msg)["status"] == "completed"
    assert db.list_turn_requests(OLD)["count"] == 0
    _assert_one_manager(db, cid, new)
    audit = _rows(
        db, "SELECT actor, change_kind FROM mesh_turn_revisions WHERE task_id = ?", str(msg)
    )
    assert audit == [{"actor": f"case_rebind:{OLD}", "change_kind": "readdress"}]


def test_owner_messages_keep_their_order_behind_the_boot_turn(tmp_path, monkeypatch):
    db, o = _env(tmp_path, monkeypatch)
    cid = _case(db)
    _pause(db, cid)
    first = _submit(o, description="first", operation_id="op-1")
    second = _submit(o, description="second", operation_id="op-2")
    new = _replace(db, o, cid)
    third = _submit(o, description="third", operation_id="op-3")
    ran = [turn for session, turn in _drive_all(db, o) if session == new]
    assert ran[1:] == [str(first), str(second), str(third)]
    assert _human(db, ran[0])["turn_kind"] == "respawn"


def test_resending_the_same_operation_does_not_run_it_twice(tmp_path, monkeypatch):
    """A client that lost the answer repeats the request against the old session."""
    db, o = _env(tmp_path, monkeypatch)
    cid = _case(db)
    _pause(db, cid)
    msg = _submit(o, description="once", operation_id="op-1")
    new = _replace(db, o, cid)
    again = _submit(o, description="once", operation_id="op-1")
    assert str(again) == str(msg) and again.idempotent_replay
    assert [t for _, t in _drive_all(db, o)].count(str(msg)) == 1
    replay = _submit(o, description="once", operation_id="op-1")
    assert str(replay) == str(msg) and _human(db, msg)["session_id"] == new
    assert len(_rows(db, "SELECT id FROM mesh_tasks WHERE turn_source = 'human'")) == 1


def test_a_message_stranded_before_this_fix_is_carried_over_by_the_tick(tmp_path, monkeypatch):
    db, o = _env(tmp_path, monkeypatch)
    cid = _case(db)
    _pause(db, cid)
    new = _replace(db, o, cid)
    msg = _submit(o, description="stranded", operation_id="op-1")
    with db._write() as conn:  # where the old code left it
        conn.execute(
            "UPDATE mesh_tasks SET session_id = ?, queue_sequence = 99, "
            "blocked_reason = 'case_manager_rebound' WHERE id = ?",
            (OLD, str(msg)),
        )
    assert (new, str(msg)) in _drive_all(db, o)


def test_a_running_or_finished_turn_and_other_cases_stay_where_they_are(tmp_path, monkeypatch):
    db, o = _env(tmp_path, monkeypatch)
    cid = _case(db)
    done = _submit(o, description="done", operation_id="op-0")
    _pass(db, o)
    _complete(db, str(done))
    _pause(db, cid)
    withdrawn = _submit(o, description="never mind", operation_id="op-1")
    db.withdraw_turn(str(withdrawn), actor="operator")
    new = _replace(db, o, cid)
    assert {_human(db, t)["session_id"] for t in (done, withdrawn)} == {OLD}
    assert [s for s, t in _drive_all(db, o) if t in (str(done), str(withdrawn))] == []
    _assert_one_manager(db, cid, new)


def test_a_closed_replacement_does_not_take_the_message(tmp_path, monkeypatch):
    """Nobody could run it there. It stays visible on the seat until one can."""
    db, o = _env(tmp_path, monkeypatch)
    cid = _case(db)
    _pause(db, cid)
    new = _replace(db, o, cid)
    with db._write() as conn:
        conn.execute("UPDATE sessions SET status = 'closed' WHERE session_id = ?", (new,))
    msg = _submit(o, description="anyone?", operation_id="op-1")
    assert _human(db, msg)["session_id"] == OLD
    assert db.list_turn_requests(OLD)["pause_reason"] == "manager_rebound"


# --------------------------------------------------------------------------- #
# A worker refused by a usage limit
# --------------------------------------------------------------------------- #
def _refuse(h, task_id: str, token: str, text: str, error_class: str = "usage_limit") -> None:
    assert h.db.complete_turn(
        task_id,
        token,
        {"success": False, "output": text, "errors": [text]},
        status="failed",
        error=text,
        error_class=error_class,
    )


def _worker_wakes(h) -> list[dict]:
    return _rows(
        h.db,
        "SELECT * FROM mesh_tasks WHERE session_id = 'worker' AND turn_kind = 'continuation' "
        "ORDER BY queue_sequence",
    )


def _recovery(h) -> dict:
    (row,) = _rows(
        h.db, "SELECT * FROM agent_inbox WHERE kind = 'assignment_continue' ORDER BY created_at"
    )
    return row


def _refused_worker(h, text: str, error_class: str = "usage_limit") -> str:
    assignment_id = h.dispatch()
    h.finish(h.manager, h.manager_claim)
    token, _ = h.start(assignment_id)
    _refuse(h, assignment_id, token, text, error_class)
    return assignment_id


def test_recovery_of_a_refused_worker_waits_for_the_reset(h):
    reset = (datetime.now(UTC) + timedelta(hours=3)).replace(second=0, microsecond=0)
    assignment_id = _refused_worker(h, _limit_text(reset))
    for _ in range(3):
        _tick(h.orchestrator)
    assert _worker_wakes(h) == []  # the incident spent the one recovery here, in a second
    assert datetime.fromisoformat(_recovery(h)["next_attempt_at"]) == reset
    # The Manager hears of it at once: another provider may be free.
    assert h.db.assignment_for_turn(assignment_id)["issue"] == "worker_turn_failed"
    (note,) = _rows(h.db, "SELECT state FROM agent_inbox WHERE kind = 'assignment_progress'")
    assert note["state"] == "delivered"

    with h.db._write() as conn:  # the window reopens
        conn.execute(
            "UPDATE agent_inbox SET next_attempt_at = ? WHERE kind = 'assignment_continue'",
            ((datetime.now(UTC) - timedelta(seconds=1)).isoformat(),),
        )
    _tick(h.orchestrator)
    (wake,) = _worker_wakes(h)
    assert wake["assignment_id"] == assignment_id


def test_a_manager_can_resume_a_waiting_worker_at_once(h):
    reset = datetime.now(UTC) + timedelta(hours=3)
    assignment_id = _refused_worker(h, _limit_text(reset))
    h.db.resume_assignment(h.case_id, assignment_id, OLD)
    _tick(h.orchestrator)
    (wake,) = _worker_wakes(h)
    assert wake["assignment_id"] == assignment_id


def test_a_limit_without_a_reset_time_waits_longer_than_one_window(h):
    before = datetime.now(UTC)
    _refused_worker(h, "You’ve hit your usage limit. Upgrade to Pro or try again later")
    _tick(h.orchestrator)
    assert _worker_wakes(h) == []
    due = datetime.fromisoformat(_recovery(h)["next_attempt_at"])
    assert timedelta(hours=5) < due - before < timedelta(hours=6)


@pytest.mark.parametrize("error_class", ["upstream_error", "rate_limit", ""])
def test_other_failures_still_recover_at_once(h, error_class):
    _refused_worker(h, "backend interrupted", error_class)
    _tick(h.orchestrator)
    assert len(_worker_wakes(h)) == 1


def test_a_released_worker_is_not_woken_to_settle_superseded_work(h):
    """A130 reopened three released workers and ran ten turns in them, only to record
    that other workers had done their work. #462 lets the Manager waive instead."""
    reset = datetime.now(UTC) + timedelta(hours=3)
    assignment_id = _refused_worker(h, _limit_text(reset))
    with h.db._write() as conn:
        conn.execute("UPDATE sessions SET status = 'closed' WHERE session_id = 'worker'")
        conn.execute(
            "UPDATE agent_inbox SET next_attempt_at = NULL WHERE kind = 'assignment_continue'"
        )
    for _ in range(3):
        _tick(h.orchestrator)
    assert _worker_wakes(h) == []
    assert h.db.assignment_for_turn(assignment_id)["state"] == "unresolved"


# --------------------------------------------------------------------------- #
# What the owner sees
# --------------------------------------------------------------------------- #
def _reason(db, o, sid: str) -> SessionReason | None:
    session = o.session_store.get(sid)
    return derive_session_reasons(db, [session])[sid]


def test_the_session_list_says_who_has_to_act(tmp_path, monkeypatch):
    db, o = _env(tmp_path, monkeypatch)
    cid = _case(db)
    db.set_session_case(OLD, cid, "manager")  # as opening a Case does
    _pause(db, cid)
    assert _reason(db, o, OLD) == SessionReason("paused_quota", "high")
    db.create_approval(
        "appr-1",
        session_id=OLD,
        action="case_resume",
        risk="medium",
        reversible=True,
        requested_by="system",
        flow_run_id=cid,
    )
    assert _reason(db, o, OLD) == SessionReason("paused_quota", "high", "decision_needed")
    new = _replace(db, o, cid)
    assert _reason(db, o, OLD) == SessionReason("manager_replaced", "high", new)
    assert _reason(db, o, new).kind != "manager_replaced"
    assert o.case_resume_state(cid)["manager_session_id"] == new  # the panel's link


@pytest.mark.parametrize("paused,reason", [(True, "quota_pause"), (False, "manager_session_dead")])
def test_the_record_names_why_the_manager_was_replaced(tmp_path, monkeypatch, paused, reason):
    db, o = _env(tmp_path, monkeypatch)
    cid = _case(db)
    if paused:
        _pause(db, cid)
    _replace(db, o, cid)
    (event,) = _rows(
        db, "SELECT payload_json FROM flow_events WHERE event_type = 'case.manager_respawned'"
    )
    assert json.loads(event["payload_json"])["reason"] == reason


def test_the_worker_node_receives_the_message_for_the_new_session(h):
    """The whole path: owner's HTTP request to the old window, carrier's claim."""
    h.finish(h.manager, h.manager_claim)
    _pause(h.db, h.case_id)
    new = _replace(h.db, h.orchestrator, h.case_id)
    (boot,) = _rows(h.db, "SELECT id FROM mesh_tasks WHERE turn_kind = 'respawn'")
    token, _ = h.start(boot["id"])
    sent = h.gateway.post(
        f"/api/sessions/{OLD}/turn-requests",
        json={"body": "owner: resume A130", "operation_id": "op-1"},
        headers=h.auth,
    )
    assert sent.status_code == 202, sent.text
    h.finish(boot["id"], token)
    _pass(h.db, h.orchestrator)
    turn_id = sent.json()["turn_id"]
    grant = h.post(
        f"/tasks/{turn_id}/claim-managed",
        {"node_id": "worker-a", "carrier_kind": "worker_daemon", "incarnation_id": "inc-1"},
    )
    session = grant["task"]["payload"]["session"]
    assert (session["session_id"], session["case_role"]) == (new, "manager")
    assert grant["task"]["payload"]["prompt"] == "owner: resume A130"
