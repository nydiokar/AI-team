"""One durable outcome, one answer: whoever asks about a turn or a Case gets the same.

The carrier's result enters through the real route; every consumer is read where the
operator meets it: the session, its transcript and timeline, the task and turn lists, the
telemetry turn, the live event, the notification and the history summary."""

import json
from pathlib import Path
from typing import Any

import pytest

from src.backends.claude_driver import _build_salvaged_reply
from src.control import task_server
from src.core import observability
from tests import test_agent_inbox_delivery as inbox
from tests.inbox_seed import seed_finished_child
from tests.test_turn_queue_a84_effects import (  # noqa: F401
    AUTH,
    SID,
    WAUTH,
    _accept_telemetry,
    _Env,
    _make_env,
    _no_cli_spawn,
)

REPLY = "I fixed it and committed abc123."
PARTIAL = '{"type":"result","subtype":"error_during_execution","is_error":true}'
WRAP_UP = PARTIAL[:-1] + ',"stop_reason":"end_turn"}'
SALVAGED: dict[str, Any] = {
    "success": False,
    "output": _build_salvaged_reply("backend_error", REPLY),
    "errors": ["backend returned an error result"],
    "error_class": "backend_error",
    "raw_stdout": WRAP_UP,
}


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Env:
    return _make_env(tmp_path, monkeypatch, chat_id=None)


@pytest.fixture
def live(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    real = observability.emit_event

    def spy(name: str, **fields: Any) -> Any:
        events.append({"event": name, **fields})
        return real(name, **fields)

    monkeypatch.setattr(observability, "emit_event", spy)
    return events


def _get(env: _Env, path: str) -> Any:
    response = env.api.get(path, headers=AUTH)
    assert response.status_code == 200, response.text
    return response.json()


def _answers(env: _Env, tid: str, live: list[dict[str, Any]]) -> dict[str, str]:
    """What each consumer says about the turn, in the words of the durable row."""

    def word(success: Any, cancelled: bool = False) -> str:
        return "completed" if success else ("cancelled" if cancelled else "failed")

    row = env.row(tid)
    session = env.session_row()
    (history,) = json.loads(session["task_history"])
    (message,) = [
        m for m in _get(env, f"/api/sessions/{SID}/messages")["messages"] if m["task_id"] == tid
    ]
    (task,) = [t for t in _get(env, "/api/tasks")["tasks"] if t["id"] == tid]
    items = _get(env, f"/api/sessions/{SID}/timeline")["items"]
    (step,) = [i for i in items if i["kind"] == "task_state" and i["task_id"] == tid]
    (measured,) = [i for i in items if i["kind"] == "turn_event" and i["turn_id"] == tid]
    # Telemetry has its own word for one of them.
    telemetry = {"success": "completed"}
    final = _get(env, f"/api/turns/{tid}")["final_status"]
    (told,) = env.notifier.calls
    (event,) = env.gw._conn().execute("SELECT success FROM task_events WHERE task_id = ?", (tid,))
    last = [e for e in live if e["event"] == "turn_queue_changed" and e["turn_id"] == tid][-1]
    cancelled = row["status"] == "cancelled"
    return {
        "row": row["status"],
        "stored result": word(json.loads(row["result"])["success"], cancelled),
        "history": word(history["success"], cancelled),
        "messages": message["status"],
        "messages.success": word(message["success"], cancelled),
        "tasks": task["status"],
        "timeline": step["status"],
        "turn request": _get(env, f"/api/turn-requests/{tid}")["status"],
        "telemetry": telemetry.get(final, final),
        "timeline.telemetry": telemetry.get(measured["status"], measured["status"]),
        "live event": last["status"],
        "notification": word(told["success"], cancelled),
        "task event": word(event["success"], cancelled),
    }


def _run(env: _Env, result: dict[str, Any], *, cancel: bool = False) -> str:
    tid = env.create("hello", "op-1")
    _accept_telemetry(env, tid)
    env.schedule()
    token = env.claim_start(tid)
    if cancel:
        env.gw.request_turn_cancel(tid)
    body = {"node_id": "worker-a", "claim_token": token, **result}
    response = env.carrier.post(f"/tasks/{tid}/result-managed", headers=WAUTH, json=body)
    assert response.status_code == 200, response.text
    assert response.json()["resolved_status"] == env.row(tid)["status"]
    env.drain()
    return tid


@pytest.mark.parametrize(
    ("result", "cancel", "outcome", "session"),
    [
        ({"success": True, "output": REPLY}, False, "completed", "awaiting_input"),
        ({"success": False, "errors": ["boom"]}, False, "failed", "error"),
        # A bare backend error reported as a success.
        ({"success": True, "output": "Prompt is too long"}, False, "failed", "error"),
        # Refused by the provider: the turn failed, the session is as good as before.
        (
            {"success": False, "errors": ["limit"], "error_class": "usage_limit"},
            False,
            "failed",
            "awaiting_input",
        ),
        # The whole reply is there, only the backend's wrap-up failed.
        (SALVAGED, False, "completed", "awaiting_input"),
        (
            {**SALVAGED, "raw_stdout": "", "error_detail": WRAP_UP},
            False,
            "failed",
            None,
        ),
        # Stopped by the operator: progress before the stop does not make it a success.
        (SALVAGED, True, "cancelled", None),
        ({"success": True, "output": REPLY}, True, "completed", "awaiting_input"),
    ],
    ids=["ok", "failed", "bare-error", "quota", "salvaged", "salvaged-tail", "stopped", "finished"],
)
def test_every_consumer_gives_the_same_turn_outcome(
    env: _Env, live: list[dict[str, Any]], result, cancel, outcome, session
) -> None:
    tid = _run(env, result, cancel=cancel)
    answers = _answers(env, tid, live)
    assert set(answers.values()) == {outcome}, answers
    row = env.session_row()
    if session:
        assert row["status"] == session
        assert _get(env, f"/api/sessions/{SID}")["session"]["status"] == session
        (listed,) = _get(env, "/api/sessions")["sessions"]
        assert listed["status"] == session
    else:
        assert row["status"] != "error"


def test_salvaged_reply_is_whole_and_keeps_its_error(env: _Env, live: list[dict[str, Any]]) -> None:
    tid = _run(env, SALVAGED)
    (message,) = [
        m for m in _get(env, f"/api/sessions/{SID}/messages")["messages"] if m["task_id"] == tid
    ]
    assert REPLY in json.dumps(message)
    assert REPLY in env.session_row()["last_result_summary"]
    assert REPLY in env.notifier.calls[0]["output"]
    stored = json.loads(env.row(tid)["result"])
    assert stored["errors"] == SALVAGED["errors"]
    assert env.row(tid)["error"] is None
    assert env.row(tid)["error_class"] is None


def test_partial_rate_limit_keeps_failure_and_pause(env: _Env) -> None:
    case = env.gw.open_case("objective", SID, role="manager")
    tid = env.create("hello", "op-1")
    env.schedule()
    token = env.claim_start(tid)
    response = env.carrier.post(
        f"/tasks/{tid}/result-managed",
        headers=WAUTH,
        json={
            "node_id": "worker-a",
            "claim_token": token,
            "success": False,
            "output": _build_salvaged_reply("rate_limit", "Let me look at the failing test first."),
            "errors": ["API Error: Rate limit exceeded, too many requests"],
            "error_class": "rate_limit",
            "raw_stdout": PARTIAL,
        },
    )
    assert response.status_code == 200, response.text
    row = env.row(tid)
    assert (row["status"], row["error_class"], row["retry_pause_state"]) == (
        "failed",
        "rate_limit",
        "pending",
    )
    assert row["flow_run_id"] == case


def test_partial_wake_result_redelivers_the_report(tmp_path, monkeypatch) -> None:
    db, orchestrator = inbox._env(tmp_path, monkeypatch)
    case = db.open_case("objective", "sess-1", role="manager")
    seed_finished_child(db, case, "task_a", requester="sess-1")
    inbox._tick(orchestrator)
    inbox._pass(db, orchestrator)
    (wake,) = inbox._wakes(db)
    token = inbox._run(db, wake["id"])
    result = task_server.ManagedResultPayload(
        node_id="worker-a",
        claim_token=token,
        success=False,
        output=_build_salvaged_reply("backend_error", "Let me read the worker's diff first."),
        errors=["tool process crashed"],
        raw_stdout=PARTIAL,
        error_class="backend_error",
    )
    task_server._commit_managed_result(
        db,
        wake["id"],
        token,
        success=False,
        output=result.output,
        errors=result.errors,
        backend_session_id=None,
        error_class=result.error_class,
        envelope=result,
    )
    (message,) = db.pending_for("sess-1").messages
    assert message.about_task_id == "task_a"
    assert message.state == "pending"
    assert message.ready_at is not None
    row = db.get_task(wake["id"])
    assert (row["status"], row["error_class"]) == ("failed", "backend_error")
    assert db.inbox_rounds_used(case) == 0
    with db._write() as conn:
        conn.execute("UPDATE agent_inbox SET next_attempt_at = NULL")
    inbox._tick(orchestrator)
    inbox._pass(db, orchestrator)
    assert [turn["status"] for turn in inbox._wakes(db)] == ["failed", "pending"]


@pytest.mark.parametrize(
    "change",
    [
        {"raw_stdout": "", "error_detail": ""},
        {"output": _build_salvaged_reply("backend_error", "")},
        {"output": _build_salvaged_reply("context_overflow", REPLY)},
        {"output": REPLY},
        {"raw_stdout": PARTIAL},
        *(
            {"error_class": e}
            for e in (
                "rate_limit",
                "usage_limit",
                "upstream_error",
                "auth",
                "context_overflow",
                "cancelled",
            )
        ),
    ],
    ids=[
        "no-wrap-up-error",
        "no-reply",
        "overflow",
        "no-banner",
        "no-stop-reason",
        "rate-limit",
        "usage-limit",
        "upstream",
        "sign-in",
        "context-overflow",
        "cancelled",
    ],
)
def test_near_misses_stay_failed(env: _Env, change: dict[str, Any]) -> None:
    assert env.row(_run(env, {**SALVAGED, **change}))["status"] == "failed"


def _case_answers(env: _Env, case: str) -> dict[str, str]:
    (listed,) = _get(env, "/api/work?limit=50")["cases"]
    detail = _get(env, f"/api/work/{case}")
    return {
        "row": env.gw.get_flow_run(case)["status"] or "",
        "flow": _get(env, f"/api/flows/{case}")["flow"]["status"] or "",
        "work": detail["case"]["status"] or "",
        "work record": detail["record"]["status"] or "",
        "work list": listed["status"] or "",
        "brief": _get(env, f"/api/cases/{case}/brief")["brief"]["status"] or "",
    }


def _bucket(env: _Env) -> str:
    (listed,) = _get(env, "/api/work?limit=50")["cases"]
    return listed["bucket"]


@pytest.mark.parametrize("outcome", ["closed", "cancelled"])
def test_every_consumer_gives_the_same_case_outcome(env: _Env, outcome: str) -> None:
    """A turn that reports success says nothing about its Case (X20, X21)."""
    case = env.gw.open_case("ship", SID, role="manager")
    _run(env, {"success": True, "output": "All done, everything is committed."})
    before = _case_answers(env, case)
    assert set(before.values()) == {""} and _bucket(env) == "active", before
    assert case in {c["flow_run_id"] for c in env.gw.list_open_cases()}

    assert env.gw.close_case(case, outcome=outcome)
    after = _case_answers(env, case)
    assert set(after.values()) == {outcome} and _bucket(env) == "closed", after
    assert case not in {c["flow_run_id"] for c in env.gw.list_open_cases()}
