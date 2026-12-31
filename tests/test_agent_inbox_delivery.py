"""A104 Gate 3 — delivery through the agent inbox: ONE read (``pending_for``) for
the wake producer AND the activation check, a bounded delivery state machine,
never-run turns traceless, no state from truncated windows.

Real pieces (the H3 managed harness): a file-backed ``MeshDB`` as ``get_db()``,
the REAL Wake-Dispatcher tick, REAL managed admission + lineage, the REAL
scheduler pass (activation-time revalidation), the REAL claim/start/complete
seams. No backend/CLI (autouse spawn guard).

IR01 the 2026-10-09 incident end to end: a Manager-own turn, operator messages, a
     worker finish, >500 Case events, >1,000 session rows ⇒ exactly ONE wake that
     presents only the worker task, zero withdrawals, zero self-addressed rows, and
     the latest reply is in the chat window.
"""

import asyncio
import json
import sqlite3

import pytest

from src.control import turn_admission as ta
from src.control.turn_queue import BackingStoreError
from src.core.interfaces import Session
from src.core.interfaces import SessionStatus as SS
from src.services import session_store
from tests.test_turn_queue_4b import _pass, _run, _wire
from tests.test_turn_queue_producer1 import (  # noqa: F401
    NOW,
    _no_cli_spawn,
    _setup,
    _submit,
)


@pytest.fixture(autouse=True)
def _fresh_allowance(monkeypatch):
    monkeypatch.setattr(ta, "ALLOWANCE", ta.SharedWaitingAllowance())


def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("CASE_RESPAWN_REQUIRES_APPROVAL", "0")
    db, o = _setup(tmp_path, monkeypatch)
    _wire(o)
    s = o.session_store.get("sess-1")
    s.status = SS.AWAITING_INPUT
    o.session_store.save(s)
    return db, o


def _add_session(db, sid, *, status=SS.IDLE):
    db.upsert_session(
        Session(
            session_id=sid,
            backend="claude",
            repo_path="/tmp/repo",
            status=status,
            created_at=NOW,
            updated_at=NOW,
            machine_id="worker-a",
        )
    )
    db.enroll_session(sid)


def _complete(db, tid, *, status="completed"):
    tok = _run(db, tid)
    assert db.complete_turn(
        tid, tok, {"success": status == "completed", "output": "ok"}, status=status
    )


def _finish(db, o, tid, *, status="completed"):
    _pass(db, o)
    _complete(db, tid, status=status)


def _tick(o):
    return asyncio.run(o._wake_dispatcher_tick_once())


def _rows(db, sql, *a):
    return [dict(r) for r in db._conn().execute(sql, a).fetchall()]


def _wakes(db):
    return _rows(
        db,
        "SELECT * FROM mesh_tasks WHERE queue_protocol = 1 AND turn_kind = 'continuation' "
        "ORDER BY queue_sequence",
    )


def _drive(db, o, rounds=8):
    """Run the dispatcher like production: tick, activate, run whatever the
    scheduler activated, repeat. Returns the wakes that RAN."""
    ran = []
    for _ in range(rounds):
        _tick(o)
        _pass(db, o)
        for w in _wakes(db):
            if w["status"] == "pending":
                _complete(db, w["id"])
                ran.append(w["id"])
    return ran


def _bulk_noise(db, cid, *, events=520, session_rows=1050):
    """>500 Case events (old junk first) and >1,000 Manager-session rows."""
    with db._write() as conn:
        conn.executemany(
            "INSERT INTO flow_events (flow_run_id, event_type, actor, entity_type, entity_id, "
            "payload_json, created_at) VALUES (?, 'task.attached', 'system', 'task', ?, '{}', ?)",
            [
                (cid, f"junk-{i}", f"2026-10-09T00:{i // 60:02d}:{i % 60:02d}+00:00")
                for i in range(events)
            ],
        )
        conn.executemany(
            "INSERT INTO mesh_tasks (id, session_id, machine_id, backend, action, payload, prompt, status, "
            "created_at, updated_at, completed_at, queue_protocol, turn_source, turn_kind, reply_text) "
            "VALUES (?, 'sess-1', 'worker-a', 'claude', 'resume_session', '{}', ?, 'completed', ?, ?, ?, "
            "0, 'human', 'instruction', 'old reply')",
            [
                (
                    f"old-{i}",
                    f"old prompt {i}",
                    f"2026-01-01T00:00:{i % 60:02d}.{i:06d}+00:00",
                    "2026-01-01T00:00:00+00:00",
                    "2026-01-01T00:00:00+00:00",
                )
                for i in range(session_rows)
            ],
        )


# IR01 ---------------------------------------------------------------------- #
def test_IR01_incident_2026_10_09_wakes_exactly_once_with_only_the_worker(tmp_path, monkeypatch):
    db, o = _env(tmp_path, monkeypatch)
    _add_session(db, "w-1")
    cid = db.open_case("gpu-enable", "sess-1", role="manager")
    # 1. The Manager's own boot turn.
    boot = _submit(o, description="boot", source="manager_invoke", operation_id="boot")
    _finish(db, o, boot)
    # 2. An operator message; DURING it the Manager dispatches the worker (an
    #    un-redeployed mcp_manager: no requester id on the wire).
    op1 = _submit(o, description="operator: enable the gpu", operation_id="op-1")
    _pass(db, o)
    tok = _run(db, op1)
    child = _submit(
        o,
        description="worker: do gpu-enable",
        session_id="w-1",
        source="automation_session",
        join_case_id=cid,
        operation_id="d-1",
    )
    assert db.complete_turn(op1, tok, {"success": True, "output": "dispatched"}, status="completed")
    # 3. History far past every oldest-N window.
    _bulk_noise(db, cid)
    # 4. The worker finishes; then the operator interleaves another message.
    _finish(db, o, child)
    op2 = _submit(o, description="operator: status?", operation_id="op-2")
    _finish(db, o, op2)

    ran = _drive(db, o)

    wakes = _wakes(db)
    assert len(wakes) == 1, [(w["id"], w["status"]) for w in wakes]
    (wake,) = wakes
    assert wake["status"] == "completed" and ran == [wake["id"]]
    assert str(child) in wake["prompt"]
    for t in (boot, op1, op2):
        assert str(t) not in wake["prompt"]
    assert _rows(db, "SELECT id FROM mesh_tasks WHERE status = 'withdrawn'") == []
    inbox = _rows(db, "SELECT * FROM agent_inbox")
    assert [(m["about_task_id"], m["recipient_session_id"], m["state"]) for m in inbox] == [
        (str(child), "sess-1", "acked")
    ]
    assert not [m for m in inbox if m["recipient_session_id"] == m["sender_session_id"]]
    assert db.pending_for("sess-1").messages == []
    # The chat window holds the latest reply (newest window, not the oldest 1,000).
    turns = db.get_session_turns("sess-1", limit=1000)
    assert turns[-1]["task_id"] == wake["id"]
    assert str(op2) in {t["task_id"] for t in turns}
    assert json  # (json kept for payload assertions in later scenarios)


# --------------------------------------------------------------------------- #
# Gate 3 scenario matrix — every scenario asserts pending_for AND wakes admitted
# --------------------------------------------------------------------------- #
from src.control import agent_inbox as ib  # noqa: E402
from tests.inbox_seed import finish_child, seed_child, seed_finished_child  # noqa: E402


def _case(db, sid="sess-1"):
    return db.open_case("ship X", sid, role="manager")


def _msg_states(db):
    return {
        r["about_task_id"]: r["state"]
        for r in _rows(db, "SELECT about_task_id, state FROM agent_inbox")
    }


def _admitted(db):
    return len(_wakes(db))


def _withdrawn(db):
    return [w for w in _wakes(db) if w["status"] == "withdrawn"]


def _close(o, sid):
    s = o.session_store.get(sid)
    s.status = SS.CLOSED
    o.session_store.save(s)


def _expire_backoff(db):
    with db._write() as conn:
        conn.execute(
            "UPDATE agent_inbox SET next_attempt_at = '1970-01-01T00:00:00+00:00' "
            "WHERE state = 'pending'"
        )


def test_M01_idle_recipient_is_woken_once_and_acked(tmp_path, monkeypatch):
    db, o = _env(tmp_path, monkeypatch)
    cid = _case(db)
    seed_finished_child(db, cid, "task_w1", requester="sess-1")
    assert [m.about_task_id for m in db.pending_for("sess-1").messages] == ["task_w1"]
    ran = _drive(db, o)
    assert _admitted(db) == 1 and len(ran) == 1
    assert _msg_states(db) == {"task_w1": "acked"}
    assert db.pending_for("sess-1").messages == []
    assert _drive(db, o) == [] and _admitted(db) == 1  # nothing re-admits


def test_M02_busy_recipient_gets_one_wake_queued_behind_the_operator_turn(tmp_path, monkeypatch):
    db, o = _env(tmp_path, monkeypatch)
    cid = _case(db)
    op = _submit(o, description="operator: long task", operation_id="op-1")
    _pass(db, o)
    op_tok = _run(db, op)  # the recipient is busy
    seed_finished_child(db, cid, "task_w1", requester="sess-1")
    for _ in range(4):
        _tick(o)
        _pass(db, o)
    assert _admitted(db) == 1  # admitted once, queued behind, never interrupts
    (wake,) = _wakes(db)
    assert wake["status"] == "queued"
    assert db.pending_for("sess-1").carried_by(wake["id"])
    assert db.complete_turn(op, op_tok, {"success": True, "output": "ok"}, status="completed")
    ran = _drive(db, o)
    assert ran == [wake["id"]] and _admitted(db) == 1 and _withdrawn(db) == []
    assert _msg_states(db) == {"task_w1": "acked"}


def _drive_managers(db, o, rounds=8):
    """``_drive``, and the respawn turns run too: a wake waits behind them."""
    for _ in range(rounds):
        _tick(o)
        _pass(db, o)
        for turn in _rows(
            db,
            "SELECT id FROM mesh_tasks WHERE queue_protocol = 1 AND status = 'pending' "
            "AND turn_kind IN ('continuation', 'respawn')",
        ):
            _complete(db, turn["id"])


def _continue(o, sid):
    """A user fork, made the way every surface makes one."""
    result = o.session_service.create_session(
        backend="claude",
        repo_path="/tmp/repo",
        node_id="worker-a",
        bind_chat=False,
        continued_from=sid,
    )
    assert result.ok
    assert o.session_store.get(result.session.session_id).continued_from == sid
    return result.session.session_id


def _end(db, sid, how):
    status, driver = {"closed": ("closed", "live"), "lost": ("error", "lost")}[how]
    with db._write() as conn:
        conn.execute(
            "UPDATE sessions SET status = ?, driver_status = ? WHERE session_id = ?",
            (status, driver, sid),
        )


@pytest.mark.parametrize("dead", ["closed", "lost"])
@pytest.mark.parametrize("fork", [None, "open", "closed"])
def test_M03_dead_manager_is_respawned_whether_or_not_it_was_forked(
    tmp_path, monkeypatch, dead, fork
):
    """#435: a fork continues a conversation, it does not take over the Manager's work.
    The respawn takes over, also for messages that belong to no Case."""
    from tests.inbox_seed import seed_finished_child

    db, o = _env(tmp_path, monkeypatch)
    cid = _case(db)
    seed_finished_child(db, cid, "task_w1", requester="sess-1")
    seed_finished_child(db, None, "task_solo", requester="sess-1")
    forked = _continue(o, "sess-1") if fork else None
    if fork == "closed":
        _close(o, forked)
    _end(db, "sess-1", dead)

    _drive_managers(db, o)

    replacement = db.case_manager_session_id(cid)
    assert replacement not in ("sess-1", forked)
    assert db.get_session(replacement)["continued_from"] == "sess-1"
    assert _rows(
        db, "SELECT about_task_id, recipient_session_id, state FROM agent_inbox ORDER BY 1"
    ) == [
        {"about_task_id": t, "recipient_session_id": replacement, "state": "acked"}
        for t in ("task_solo", "task_w1")
    ]
    assert {w["session_id"] for w in _wakes(db)} == {replacement}


def test_M03_messages_follow_several_respawns_past_forks(tmp_path, monkeypatch):
    from tests.inbox_seed import seed_finished_child

    db, o = _env(tmp_path, monkeypatch)
    cid = _case(db)
    managers = ["sess-1"]
    for round_ in range(3):
        _continue(o, managers[-1])
        seed_finished_child(db, cid, f"task_{round_}", requester=managers[-1])
        _end(db, managers[-1], "closed")
        _drive_managers(db, o)
        managers.append(db.case_manager_session_id(cid))
        _continue(o, managers[-2])  # newer than the replacement
    assert len(set(managers)) == 4
    # A late message for the first Manager reaches the one that holds the seat now.
    seed_finished_child(db, None, "task_late", requester="sess-1")
    _drive_managers(db, o)
    (late,) = _rows(db, "SELECT * FROM agent_inbox WHERE about_task_id = 'task_late'")
    assert (late["recipient_session_id"], late["state"]) == (managers[-1], "acked")
    assert db.inbox_successor("sess-1") == managers[-1]
    assert db.inbox_successor(managers[-1]) is None


def test_replacement_counts_only_for_the_manager_it_replaced(tmp_path, monkeypatch):
    db, o = _env(tmp_path, monkeypatch)
    child = _continue(o, "sess-1")
    cid = _case(db, child)
    for dead, successor in (("other", None), ("sess-1", child)):
        db.append_flow_event(
            cid,
            "case.manager_respawned",
            "system",
            entity_type="session",
            entity_id=child,
            payload={"dead_session_id": dead},
        )
        assert db.inbox_successor("sess-1") == successor


@pytest.mark.parametrize("step", ["session", "link"])
@pytest.mark.parametrize("approval", ["0", "1"])
def test_respawn_that_could_not_be_stored_keeps_the_messages(tmp_path, monkeypatch, step, approval):
    """#435: a database failure during the respawn says nothing about the Case. The
    messages wait, and the next tick finishes the respawn."""
    from tests.inbox_seed import seed_finished_child

    db, o = _env(tmp_path, monkeypatch)
    cid = _case(db)
    seed_finished_child(db, cid, "task_w1", requester="sess-1")
    _end(db, "sess-1", "closed")
    if approval == "1":
        monkeypatch.setenv("CASE_RESPAWN_REQUIRES_APPROVAL", "1")
        o.approval_service = None
        _tick(o)
        (request,) = db.list_approvals(status="pending")
    table = {"session": "sessions", "link": "flow_links"}[step]
    with db._write() as conn:
        conn.execute(
            f"CREATE TRIGGER outage BEFORE INSERT ON {table} BEGIN SELECT RAISE(ABORT, 'x'); END"
        )
    if approval == "1":
        assert asyncio.run(o.approval_service.resolve(request["id"], "approved")).ok
    _tick(o)
    assert _msg_states(db) == {"task_w1": "pending"}
    assert db.case_manager_session_id(cid) == "sess-1"

    with db._write() as conn:
        conn.execute("DROP TRIGGER outage")
        # Ticks follow each other here at once, not 30 s apart: the lease of the attempt
        # that failed half way has run out by the next one.
        conn.execute("UPDATE mesh_tasks SET lineage_lease_until = '1970-01-01T00:00:00+00:00'")
    _drive_managers(db, o)
    replacement = db.case_manager_session_id(cid)
    assert replacement != "sess-1"
    assert _msg_states(db) == {"task_w1": "acked"}
    assert len(_rows(db, "SELECT 1 FROM sessions WHERE continued_from = 'sess-1'")) == 1


def test_M03b_dead_recipient_without_successor_dies_with_one_alert(tmp_path, monkeypatch):
    db, o = _env(tmp_path, monkeypatch)
    _add_session(db, "w-1")
    cid = _case(db)
    # A worker asked another worker; the asking worker is gone, no successor.
    seed_finished_child(db, cid, "task_w2", requester="w-1")
    _close(o, "w-1")
    alerts = []

    class _N:
        async def notify_inbox_dead_letter(self, **kw):
            alerts.append(kw)

    o.notifier = _N()
    for _ in range(4):
        _tick(o)
    assert _admitted(db) == 0
    (row,) = _rows(db, "SELECT state, last_error, alerted_at FROM agent_inbox")
    assert (row["state"], row["last_error"]) == ("dead", "recipient_gone") and row["alerted_at"]
    assert len(alerts) == 1 and alerts[0]["reason"] == "recipient_gone"
    assert db.pending_for("w-1").messages == []


def test_M04_gateway_restart_mid_delivery_never_double_delivers(tmp_path, monkeypatch):
    from tests.test_turn_queue_4c import _fresh

    db, o = _env(tmp_path, monkeypatch)
    cid = _case(db)
    seed_finished_child(db, cid, "task_w1", requester="sess-1")
    _tick(o)  # admitted + claimed (delivered)
    assert _admitted(db) == 1
    o2 = _fresh(o, monkeypatch)  # a new gateway process, same DB
    for _ in range(3):
        _tick(o2)
    assert _admitted(db) == 1  # in flight ⇒ no second wake
    ran = _drive(db, o2)
    assert len(ran) == 1 and _admitted(db) == 1
    assert _msg_states(db) == {"task_w1": "acked"}


def test_M05_two_workers_under_ALL_arrive_in_one_wake(tmp_path, monkeypatch):
    db, o = _env(tmp_path, monkeypatch)
    cid = _case(db)
    seed_child(db, cid, "task_a", requester="sess-1", token="ta")
    seed_child(db, cid, "task_b", requester="sess-1", token="tb")
    db.arm_wait_group(cid, "batch", "ALL", ["task_a", "task_b"])
    finish_child(db, "task_a", token="ta")
    for _ in range(3):
        _tick(o)
    assert _admitted(db) == 0
    view = db.pending_for("sess-1")
    assert [(m.about_task_id, m.held) for m in view.messages] == [("task_a", True)]
    assert view.outstanding_task_ids == ["task_b"]
    finish_child(db, "task_b", token="tb")
    ran = _drive(db, o)
    assert _admitted(db) == 1 and len(ran) == 1
    (wake,) = _wakes(db)
    assert "task_a" in wake["prompt"] and "task_b" in wake["prompt"]
    assert _msg_states(db) == {"task_a": "acked", "task_b": "acked"}


def test_M06_out_of_band_tagged_review_acks_without_a_wake(tmp_path, monkeypatch):
    db, o = _env(tmp_path, monkeypatch)
    cid = _case(db)
    seed_finished_child(db, cid, "task_w1", requester="sess-1")
    assert o.record_review(cid, verdict="accepted", task_id="task_w1")["ok"]
    assert _drive(db, o) == [] and _admitted(db) == 0
    assert _msg_states(db) == {"task_w1": "acked"}
    assert db.pending_for("sess-1").messages == []


def test_M06b_review_while_the_wake_is_queued_withdraws_it_once_and_never_readmits(
    tmp_path, monkeypatch
):
    db, o = _env(tmp_path, monkeypatch)
    cid = _case(db)
    op = _submit(o, description="operator: busy", operation_id="op-1")
    _pass(db, o)
    op_tok = _run(db, op)
    seed_finished_child(db, cid, "task_w1", requester="sess-1")
    _tick(o)
    assert _admitted(db) == 1
    assert o.record_review(cid, verdict="accepted", task_id="task_w1")["ok"]
    assert db.complete_turn(op, op_tok, {"success": True, "output": "ok"}, status="completed")
    _drive(db, o)
    assert _admitted(db) == 1 and len(_withdrawn(db)) == 1  # the activation check saw it consumed
    assert _msg_states(db) == {"task_w1": "acked"}


def test_M07_operator_message_interleaving_before_the_wake_keeps_one_wake(tmp_path, monkeypatch):
    db, o = _env(tmp_path, monkeypatch)
    cid = _case(db)
    seed_finished_child(db, cid, "task_w1", requester="sess-1")
    op = _submit(o, description="operator: quick question", operation_id="op-1")  # queued first
    _tick(o)  # wake queued behind the operator turn
    _pass(db, o)
    _complete(db, op)
    ran = _drive(db, o)
    assert _admitted(db) == 1 and len(ran) == 1 and _withdrawn(db) == []
    turns = [t["task_id"] for t in db.get_session_turns("sess-1")]
    assert turns.index(str(op)) < turns.index(ran[0])
    assert _msg_states(db) == {"task_w1": "acked"}


def test_M08_case_closed_with_pending_messages_kills_them_without_a_wake(tmp_path, monkeypatch):
    db, o = _env(tmp_path, monkeypatch)
    cid = _case(db)
    seed_finished_child(db, cid, "task_w1", requester="sess-1")
    assert o.close_case(cid, actor="operator", force=True)["closed"]
    assert _drive(db, o) == [] and _admitted(db) == 0
    (row,) = _rows(db, "SELECT state, last_error, alerted_at FROM agent_inbox")
    assert (row["state"], row["last_error"]) == ("dead", "case_closed")
    assert row["alerted_at"]  # deliberate close ⇒ no operator alert
    assert db.pending_for("sess-1").messages == []


def test_M09_rebound_recipient_messages_follow_the_rebind_record(tmp_path, monkeypatch):
    db, o = _env(tmp_path, monkeypatch)
    cid = _case(db)
    seed_finished_child(db, cid, "task_w1", requester="sess-1")
    db.upsert_session(
        Session(
            session_id="sess-9",
            backend="claude",
            repo_path="/tmp/repo",
            status=SS.AWAITING_INPUT,
            created_at=NOW,
            updated_at=NOW,
            machine_id="worker-a",
        )
    )
    db.enroll_session("sess-9")
    db.create_flow_link(cid, "session", "sess-9", "manager", created_by="system")  # rebind
    assert db.pending_for("sess-1").messages == []
    assert [m.about_task_id for m in db.pending_for("sess-9").messages] == ["task_w1"]
    ran = _drive(db, o)
    assert _admitted(db) == 1 and _wakes(db)[0]["session_id"] == "sess-9" and len(ran) == 1


def test_M10_wake_withdrawn_N_times_is_admitted_exactly_N_times_then_dead_and_alerted(
    tmp_path, monkeypatch
):
    db, o = _env(tmp_path, monkeypatch)
    cid = _case(db)
    op = _submit(o, description="operator: hold the session", operation_id="op-1")
    _pass(db, o)
    _run(db, op)  # keeps every wake queued
    alerts = []

    class _N:
        async def notify_inbox_dead_letter(self, **kw):
            alerts.append(kw)

    o.notifier = _N()
    seed_finished_child(db, cid, "task_w1", requester="sess-1")
    for attempt in range(1, ib.MAX_ATTEMPTS + 3):
        _expire_backoff(db)
        _tick(o)
        queued = [w for w in _wakes(db) if w["status"] == "queued"]
        if queued:
            (w,) = queued
            assert db.withdraw_turn(w["id"], actor="operator:test")
    assert _admitted(db) == ib.MAX_ATTEMPTS
    assert len(_withdrawn(db)) == ib.MAX_ATTEMPTS
    (row,) = _rows(db, "SELECT state, last_error, attempts FROM agent_inbox")
    assert (row["state"], row["last_error"], row["attempts"]) == (
        "dead",
        "attempts_exhausted",
        ib.MAX_ATTEMPTS,
    )
    assert len(alerts) == 1 and alerts[0]["reason"] == "attempts_exhausted"
    assert db.pending_for("sess-1").messages == []


def test_M11_backoff_holds_redelivery(tmp_path, monkeypatch):
    db, o = _env(tmp_path, monkeypatch)
    cid = _case(db)
    seed_finished_child(db, cid, "task_w1", requester="sess-1")
    _tick(o)
    (w,) = _wakes(db)
    assert db.withdraw_turn(w["id"], actor="operator:test")
    for _ in range(3):
        _tick(o)
    assert _admitted(db) == 1  # backoff (30 s) not elapsed
    (m,) = db.pending_for("sess-1").messages
    assert m.state == "pending" and m.attempts == 1 and m.ready_at > ib.now_iso()


def test_M12_producer_and_activation_read_the_same_function(tmp_path, monkeypatch):
    """The wake producer AND the activation check call ``agent_inbox.pending_for``
    — one function, so they cannot disagree (the 2026-10-09 root cause)."""
    db, o = _env(tmp_path, monkeypatch)
    cid = _case(db)
    seed_finished_child(db, cid, "task_w1", requester="sess-1")
    phase = {"now": ""}
    calls = []
    real = ib.pending_for

    def spy(conn, recipient, **kw):
        calls.append(phase["now"])
        return real(conn, recipient, **kw)

    monkeypatch.setattr(ib, "pending_for", spy)
    phase["now"] = "producer"  # only the wake producer runs in a tick
    _tick(o)
    assert _admitted(db) == 1
    phase["now"] = "activation"  # only the activation check runs in a pass
    _pass(db, o)
    assert "producer" in calls and "activation" in calls
    (w,) = _wakes(db)
    assert w["status"] == "pending"  # activated: both read the same, non-empty answer


def test_M13_worker_to_worker_wake_reaches_the_requesting_worker(tmp_path, monkeypatch):
    db, o = _env(tmp_path, monkeypatch)
    _add_session(db, "w-1", status=SS.AWAITING_INPUT)
    s = o.session_store.get("w-1")
    s.status = SS.AWAITING_INPUT
    o.session_store.save(s)
    cid = _case(db)
    seed_finished_child(db, cid, "task_w2", requester="w-1")
    ran = _drive(db, o)
    assert len(ran) == 1 and _wakes(db)[0]["session_id"] == "w-1"
    assert db.pending_for("sess-1").messages == []


def test_M14_pre_inbox_token_wake_is_superseded_and_never_rearmed(tmp_path, monkeypatch):
    """A legacy cont: token wake queued at deploy time is withdrawn at activation
    ('superseded_by_inbox') and never re-armed — the unbounded re-arm path is
    gone. The token + its linked queued wake are written directly, shaped as the
    deleted A82 producer wrote them (A104 Phase 5: no finalizer discharges the
    token any more — production has none left; it stays inert)."""
    from src.control.db import (
        CONTINUATION_ACTION,
        CONTINUATION_MACHINE_SENTINEL,
        continuation_task_id,
        producer_turn_id,
    )

    db, o = _env(tmp_path, monkeypatch)
    cid = _case(db)
    cont_id = continuation_task_id(cid, 1)
    db.enqueue_task(
        cont_id,
        session_id=None,
        machine_id=CONTINUATION_MACHINE_SENTINEL,
        backend="claude",
        action=CONTINUATION_ACTION,
        payload={
            "case_id": cid,
            "generation": 1,
            "session_id": "sess-1",
            "presented_task_ids": ["w1"],
        },
    )
    turn_id = producer_turn_id(cont_id, "sess-1", 1)
    db.enqueue_turn(
        turn_id,
        "sess-1",
        "claude",
        "resume_session",
        {"prompt": "legacy wake"},
        operation_id=f"{cont_id}#1",
        turn_source="system",
        turn_kind="continuation",
        idempotency_scope="automation:sess-1:continuation",
        flow_run_id=cid,
        machine_id="worker-a",
        producer_token=cont_id,
        producer_meta={
            "token_id": cont_id,
            "turn_id": turn_id,
            "attempt": 1,
            "case_id": cid,
            "generation": 1,
            "presented_task_ids": ["w1"],
        },
    )
    assert db.continuation_token_for_turn(turn_id)["id"] == cont_id
    assert _admitted(db) == 1
    # the activation check names the reason (the scheduler only logs it)
    assert asyncio.run(o._managed_turn_obsolete(db.get_task(turn_id))) == "superseded_by_inbox"
    for _ in range(3):
        _tick(o)
        _pass(db, o)
    (w,) = _wakes(db)
    assert w["id"] == turn_id and w["status"] == "withdrawn" and _admitted(db) == 1
    tok = db.get_task(cont_id)
    assert tok["status"] == "claimed" and tok["producer_turn_id"] == turn_id  # never re-armed
    assert db._conn().execute("SELECT COUNT(*) FROM agent_inbox").fetchone()[0] == 0


def test_M15_pause_handlers_run_for_every_open_case_even_with_an_empty_inbox(tmp_path, monkeypatch):
    """The quota / transient pause handlers are time-based (they propose/drive the
    resume themselves) — they must keep running for every open Case each tick,
    not only for Cases whose inbox holds something; a paused Case gets no wake."""
    db, o = _env(tmp_path, monkeypatch)
    quiet = _case(db)  # nothing in its inbox
    busy = db.open_case("other", "sess-1", role="manager")
    seed_finished_child(db, busy, "task_w1", requester="sess-1")
    seen = []

    async def quota(db_, cid):
        seen.append(cid)
        return cid == busy  # the Case with mail is quota-paused

    async def transient(db_, cid):
        return False

    monkeypatch.setattr(o, "_handle_quota_paused_case", quota)
    monkeypatch.setattr(o, "_handle_transient_paused_case", transient)
    _tick(o)
    assert quiet in seen and busy in seen
    assert _admitted(db) == 0  # paused ⇒ no wake
    assert [m.state for m in db.pending_for("sess-1").messages] == ["pending"]


def test_M16_retry_of_a_failed_wake_carries_its_messages_no_second_wake(tmp_path, monkeypatch):
    import types

    db, o = _env(tmp_path, monkeypatch)
    cid = _case(db)
    seed_finished_child(db, cid, "task_w1", requester="sess-1")
    _tick(o)
    _pass(db, o)
    (wake,) = _wakes(db)
    assert wake["status"] == "pending", wake["status"]
    _complete(db, wake["id"], status="failed")  # e.g. a usage-limit failure
    (m,) = db.pending_for("sess-1").messages
    assert m.state == "pending" and m.attempts == 1
    # The A82 recovery producer admits retry R of the failed wake.
    monkeypatch.setattr(
        db, "retry_decision", lambda sid, parent: types.SimpleNamespace(action="retry")
    )
    r = db.enqueue_turn(
        "rturn-1",
        "sess-1",
        "claude",
        "resume_session",
        {"task": {}},
        body="retry",
        operation_id="retry-1",
        turn_source="system",
        turn_kind="retry",
        idempotency_scope="automation:sess-1:retry",
        admission_hash="h-retry",
        parent_task_id=wake["id"],
        flow_run_id=cid,
        machine_id="worker-a",
    )
    (m,) = db.pending_for("sess-1").messages
    assert m.state == "delivered" and m.delivery_turn_id == str(r) and m.attempts == 2
    _expire_backoff(db)
    for _ in range(3):
        _tick(o)
    assert _admitted(db) == 1  # no second wake beside R
    with db._write() as conn:  # R activates (its token/pause are
        conn.execute("UPDATE mesh_tasks SET status = 'pending' WHERE id = ?", (str(r),))  # A82's)
    _complete(db, str(r))
    assert _msg_states(db) == {"task_w1": "acked"}


def test_agent_inbox_view_session_keyed(tmp_path, monkeypatch):
    """orchestrator.agent_inbox_view keys the SAME pending_for read on a session
    (the GET /api/agent/inbox seam behind the whoami/check_inbox MCP tools): a
    finished requested child shows as resolved, a still-running one as pending; an
    unknown session is clean; an empty session id is refused."""
    from tests.inbox_seed import seed_child, seed_finished_child

    db, o = _env(tmp_path, monkeypatch)
    cid = _case(db)
    seed_finished_child(db, cid, "task_done", requester="sess-1")
    seed_child(db, cid, "task_running", requester="sess-1", status="running")

    view = o.agent_inbox_view("sess-1")
    assert view["ok"] is True
    assert [r["task_id"] for r in view["resolved"]] == ["task_done"]
    assert [p["task_id"] for p in view["pending"]] == ["task_running"]

    assert o.agent_inbox_view("nobody")["resolved"] == []
    assert o.agent_inbox_view("")["ok"] is False


def test_unreadable_recipient_keeps_its_messages_and_its_manager(tmp_path, monkeypatch):
    """#435: a failed session read is not a dead recipient. Nothing is killed or
    respawned, and the next tick delivers."""
    db, o = _env(tmp_path, monkeypatch)
    cid = db.open_case("goal", "sess-1", role="manager")
    _add_session(db, "w-1")
    boot = _submit(o, description="boot", source="manager_invoke", operation_id="boot")
    _pass(db, o)
    tok = _run(db, boot)
    child = _submit(
        o,
        description="worker: do it",
        session_id="w-1",
        source="automation_session",
        join_case_id=cid,
        operation_id="d-1",
    )
    assert db.complete_turn(boot, tok, {"success": True, "output": "ok"}, status="completed")
    _finish(db, o, child)
    waiting = _rows(db, "SELECT * FROM agent_inbox WHERE recipient_session_id = 'sess-1'")
    assert waiting
    copy = o.session_store.get("sess-1")
    read = db.get_session

    def unreadable(session_id):
        if session_id == "sess-1":
            raise sqlite3.OperationalError("disk I/O error")
        return read(session_id)

    real_get = o.session_store.get
    monkeypatch.setattr(db, "get_session", unreadable)
    (session_store._SESSIONS_DIR / "sess-1.json").unlink(missing_ok=True)
    _tick(o)
    assert _rows(db, "SELECT * FROM agent_inbox WHERE recipient_session_id = 'sess-1'") == waiting
    assert db.case_manager_session_id(cid) == "sess-1"

    monkeypatch.setattr(db, "get_session", read)
    assert real_get("sess-1").session_id == copy.session_id
    _tick(o)
    assert len(_wakes(db)) == 1


def test_unreadable_worker_keeps_its_messages(tmp_path, monkeypatch):
    """#435: no respawn stands between a worker's messages and ``recipient_gone``."""
    from tests.inbox_seed import seed_finished_child

    db, o = _env(tmp_path, monkeypatch)
    _add_session(db, "w-1")
    seed_finished_child(db, _case(db), "task_w2", requester="w-1")

    def unreadable(_session_id):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(db, "get_session", unreadable)
    _tick(o)
    assert _msg_states(db) == {"task_w2": "pending"}


def test_turn_for_an_unreadable_session_stays_queued(tmp_path, monkeypatch):
    """#435: without its session a turn would lose its node pin and conversation."""
    db, o = _env(tmp_path, monkeypatch)
    turn = _submit(o, description="hello", operation_id="op-1")
    read = db.get_session

    def unreadable(_session_id):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(db, "get_session", unreadable)
    (session_store._SESSIONS_DIR / "sess-1.json").unlink(missing_ok=True)
    _pass(db, o)
    row = db.get_task(turn)
    assert row["status"] == "queued"
    assert "BackingStoreError" in row["blocked_reason"]  # not "no carrier for this session"
    with pytest.raises(BackingStoreError):
        _submit(o, description="second", operation_id="op-2")
    monkeypatch.setattr(db, "get_session", read)
