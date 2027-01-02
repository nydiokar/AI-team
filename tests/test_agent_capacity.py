"""[A115 / #383] An agent asks for a new agent; the gateway decides and allocates.

Real pieces: the control API with its real auth, a file-backed ``MeshDB``, the real
task-server claim that mints the session credential, and the real orchestrator sweep,
session store and managed admission. Only model execution is simulated.
"""

import asyncio
import json
from typing import Any

import pytest

from src.control import agent_capacity as capacity
from src.control import agent_sender, control_api
from src.control.turn_queue import BackingStoreError, OutcomeUnknownError
from tests.test_turn_queue_producer1 import _no_cli_spawn  # noqa: F401 — autouse guard
from tests.test_turn_queue_sender import (
    ADMIN,
    OUT,
    SOLO,
    WORKER,
    WRK,
    _cap,
    _claim,
    _mk_world,
    _raw_sql,
    _send,
    _turn,
)

URL = "/api/agent/capacity-requests"
ASK = {
    "operation_id": "need-help",
    "objective": "Review the parser change",
    "backend": "claude",
    "model": "haiku",
}


@pytest.fixture
def w(tmp_path, monkeypatch):
    from src.services import session_store

    monkeypatch.setattr(session_store, "_SESSIONS_DIR", tmp_path / "sessions")
    monkeypatch.setattr(control_api, "_explicit_dashboard_token", lambda: ADMIN)
    for name in ("MAX_OPEN", "MAX_OPEN_PER_SOURCE", "AUTO_MODELS", "AUTO_MAX_USD"):
        monkeypatch.delenv(f"AGENT_CAPACITY_{name}", raising=False)
    world = _mk_world(tmp_path, monkeypatch)
    world.orch.running = False
    _raw_sql(
        world,
        "UPDATE nodes SET model_capabilities = ?, repos = ?",
        json.dumps({"claude": [{"name": "haiku"}, {"name": "sonnet"}]}),
        json.dumps([{"name": "other", "path": "/srv/other"}]),
    )
    world.cap = _cap(world, "solo-t1", SOLO)
    return world


def _ask(w: Any, cap: str | None = None, **changes: Any):
    return w.api.post(
        URL,
        json={**ASK, **changes},
        headers={"Authorization": f"AITeamSender {cap or w.cap}"},
    )


def _status(w: Any, op: str = "need-help", cap: str | None = None):
    return w.api.get(
        URL,
        params={"operation_id": op},
        headers={"Authorization": f"AITeamSender {cap or w.cap}"},
    )


def _decide(w: Any, request_id: str, decision: str, token: str = ADMIN):
    return w.api.post(
        f"/api/approvals/{request_id}/resolve",
        json={"decision": decision, "resolved_by": "op"},
        headers={"Authorization": f"Bearer {token}"},
    )


def _sweep(w: Any) -> int:
    from src.services.capacity_allocation import carry_out_decisions

    return asyncio.run(carry_out_decisions(w.orch, w.db))


def _capacity_turns(w: Any) -> list[dict[str, Any]]:
    rows = w.db._conn().execute("SELECT * FROM mesh_tasks WHERE turn_kind = 'capacity'")
    return [dict(r) for r in rows]


def _finish(w: Any, turn_id: str, output: str) -> None:
    assert w.db.activate_turn(turn_id)
    token = _claim(w, turn_id).json()["claim_token"]
    w.task.post(
        f"/tasks/{turn_id}/start-managed",
        json={"node_id": w.node, "claim_token": token, "incarnation_id": "inc-1"},
        headers={"Authorization": f"Bearer {WORKER}"},
    )
    w.db.complete_turn(turn_id, token, {"output": output})


def _wake_prompt(w: Any) -> dict[str, Any]:
    assert asyncio.run(w.orch._deliver_inbox(w.db, SOLO, None)) == 1
    row = w.db._conn().execute(
        "SELECT * FROM mesh_tasks WHERE session_id = ? AND turn_kind = 'continuation'", (SOLO,)
    )
    return dict(row.fetchone())


def test_standalone_agent_gets_approved_capacity_and_its_reply(w):
    asked = _ask(w)
    assert asked.status_code == 202, asked.text
    receipt = asked.json()
    assert receipt["state"] == "awaiting_approval" and receipt["session_id"] is None
    assert _sweep(w) == 0 and _capacity_turns(w) == []  # nothing runs undecided

    assert _decide(w, receipt["request_id"], "approved").status_code == 200
    assert _status(w).json()["state"] == "allocating"
    assert _sweep(w) == 1
    status = _status(w).json()
    assert status["state"] == "admitted" and status["turn_status"] == "queued"

    session = w.db.get_session(status["session_id"])
    assert (session["model"], session["machine_id"], session["repo_path"]) == (
        "haiku",
        w.node,
        "/tmp/repo",
    )
    assert session["current_case_id"] is None and session["turn_queue_enrolled"] == 1
    turn = w.db.get_task(status["turn_id"])
    assert turn["flow_run_id"] is None and turn["sender_session_id"] == SOLO
    assert w.db.existing_task_lineage(status["turn_id"]) is None
    assert turn["mesh_depth"] == 1 and ASK["objective"] in turn["prompt"]

    _finish(w, status["turn_id"], "the parser change is sound")
    wake = _wake_prompt(w)
    assert "the parser change is sound" in wake["prompt"]
    assert wake["mesh_depth"] == 1  # a reply cannot reset the delegation chain
    assert _status(w).json()["turn_status"] == "completed"
    assert _sweep(w) == 0 and len(_capacity_turns(w)) == 1


def test_new_agent_is_an_ordinary_peer(w):
    request_id = _ask(w).json()["request_id"]
    _decide(w, request_id, "approved")
    _sweep(w)
    session_id = _status(w).json()["session_id"]
    assert _send(w, w.cap, session_id, op="follow-up").status_code == 202


@pytest.mark.parametrize("decision", ["rejected", "expired"])
def test_refusal_reaches_the_requester_once(w, decision):
    receipt = _ask(w).json()
    if decision == "rejected":
        _decide(w, receipt["request_id"], "rejected")
    else:
        _raw_sql(w, "UPDATE approvals SET expires_at = '2026-01-01T00:00:00+00:00'")
    assert _sweep(w) == 0
    status = _status(w).json()
    assert status["state"] == ("refused" if decision == "rejected" else "expired")
    assert status["reason"] and _capacity_turns(w) == []
    assert w.db.get_session(capacity.allocated_session_id(receipt["request_id"])) is None
    wake = _wake_prompt(w)
    assert "need-help" in wake["prompt"] and status["reason"] in wake["prompt"]
    _sweep(w)
    assert asyncio.run(w.orch._deliver_inbox(w.db, SOLO, None)) == 0


def test_refusal_wakes_at_the_depth_it_was_asked_from(w):
    _raw_sql(w, "UPDATE mesh_tasks SET mesh_depth = 3 WHERE id = 'solo-t1'")
    _decide(w, _ask(w).json()["request_id"], "rejected")
    _sweep(w)
    assert _wake_prompt(w)["mesh_depth"] == 3


def test_crash_between_session_creation_and_admission_resumes_once(w, monkeypatch):
    receipt = _ask(w, effort="low").json()
    _decide(w, receipt["request_id"], "approved")
    admit = w.orch.admit_capacity_turn

    async def crash(**_kw: Any) -> str:
        raise BackingStoreError("gateway lost the database")

    monkeypatch.setattr(w.orch, "admit_capacity_turn", crash)
    assert _sweep(w) == 0
    session_id = capacity.allocated_session_id(receipt["request_id"])
    assert w.db.get_session(session_id) is not None and _capacity_turns(w) == []
    assert _status(w).json()["state"] == "allocating"
    # The same crash can also hit inside creation, before the model was stored.
    _raw_sql(w, "UPDATE sessions SET model = NULL, effort = NULL WHERE session_id = ?", session_id)

    monkeypatch.setattr(w.orch, "admit_capacity_turn", admit)
    assert _sweep(w) == 1
    session = w.db.get_session(session_id)
    assert (session["model"], session["effort"]) == ("haiku", "low")
    assert [t["session_id"] for t in _capacity_turns(w)] == [session_id]
    created = w.db._conn().execute("SELECT COUNT(*) FROM sessions WHERE model = 'haiku'")
    assert created.fetchone()[0] == 1


def test_failure_after_the_turn_committed_does_not_undo_it(w, monkeypatch):
    receipt = _ask(w).json()
    _decide(w, receipt["request_id"], "approved")
    admit = w.orch.admit_capacity_turn

    async def commit_then_fail(**kw: Any) -> str:
        await admit(**kw)
        raise RuntimeError("telemetry failed")

    monkeypatch.setattr(w.orch, "admit_capacity_turn", commit_then_fail)
    _sweep(w)
    status = _status(w).json()
    assert status["state"] == "admitted"
    assert w.db.get_session(status["session_id"])["status"] != "closed"


@pytest.mark.parametrize("error", [BackingStoreError, OutcomeUnknownError])
def test_lost_session_write_is_not_admitted(w, monkeypatch, error):
    """Work must not start on a session the database does not hold."""
    receipt = _ask(w).json()
    _decide(w, receipt["request_id"], "approved")

    def refused(session_id: str, _change: Any) -> bool:
        raise error("session commit failed", session_id=session_id)

    monkeypatch.setattr(w.db, "write_session", refused)
    assert _sweep(w) == 0 and _capacity_turns(w) == []
    assert _status(w).json()["state"] == "allocating"  # an outage is retried, not refused
    monkeypatch.undo()


def test_allocation_gives_up_visibly_and_closes_the_session(w, monkeypatch):
    receipt = _ask(w).json()
    _decide(w, receipt["request_id"], "approved")

    async def down(**_kw: Any) -> str:
        raise BackingStoreError("still down")

    monkeypatch.setattr(w.orch, "admit_capacity_turn", down)
    for _ in range(capacity.MAX_ALLOCATION_ATTEMPTS):
        assert _status(w).json()["state"] == "allocating"
        _sweep(w)
    assert _status(w).json()["state"] == "failed"
    session_id = capacity.allocated_session_id(receipt["request_id"])
    assert w.db.get_session(session_id)["status"] == "closed"
    assert "still down" in _wake_prompt(w)["prompt"]


def test_closed_requester_gets_no_agent(w):
    receipt = _ask(w).json()
    _decide(w, receipt["request_id"], "approved")
    _raw_sql(w, "UPDATE sessions SET status = 'closed' WHERE session_id = ?", SOLO)
    assert _sweep(w) == 0 and _capacity_turns(w) == []
    assert w.db.get_session(capacity.allocated_session_id(receipt["request_id"])) is None
    assert _sweep(w) == 0 and w.db.capacity_effects() == []


def test_retry_returns_the_first_decision_and_a_changed_request_conflicts(w):
    first = _ask(w).json()
    _raw_sql(w, "UPDATE nodes SET status = 'offline'")  # a replay is not requalified
    again = _ask(w).json()
    assert again["idempotent_replay"] and again["request_id"] == first["request_id"]
    assert _ask(w, objective="something else").status_code == 409
    rows = w.db._conn().execute("SELECT COUNT(*) FROM approvals").fetchone()[0]
    assert rows == 1


def test_only_the_operator_credential_decides(w):
    request_id = _ask(w).json()["request_id"]
    refused = _decide(w, request_id, "approved", token=WORKER)
    assert refused.status_code == 403
    assert w.api.post(
        f"/api/approvals/{request_id}/resolve",
        json={"decision": "approved", "resolved_by": "me"},
        headers={"Authorization": f"AITeamSender {w.cap}"},
    ).status_code in (401, 403)
    assert _status(w).json()["state"] == "awaiting_approval"


def test_requests_need_a_session_credential_and_are_private(w):
    assert w.api.post(URL, json=ASK).status_code == 401
    assert w.api.post(URL, content=b"garbage").status_code == 401  # auth before parsing
    bearer = {"Authorization": f"Bearer {ADMIN}"}
    assert w.api.post(URL, json=ASK, headers=bearer).status_code == 401
    _ask(w)
    other = _cap(w, "wrk-t1", WRK)
    assert _status(w, cap=other).status_code == 404
    assert _status(w, op="unknown").status_code == 404


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"model": "gpt-expensive"}, 422),  # not advertised by the carrier
        ({"effort": "galactic"}, 422),
        ({"backend": "codex"}, 503),  # carrier did not register it as managed
        ({"node_id": "nowhere"}, 503),
        ({"repo_path": "/etc"}, 422),  # not a repository the carrier advertises
        ({"objective": "x" * (17 * 1024)}, 422),
        ({"case_id": "sneaky"}, 422),  # never an enrollment side door
        ({"session_id": "chosen"}, 422),
    ],
)
def test_unqualified_requests_are_refused_before_anyone_is_asked(w, changes, code):
    assert _ask(w, **changes).status_code == code
    assert w.db._conn().execute("SELECT COUNT(*) FROM approvals").fetchone()[0] == 0


def test_an_advertised_repository_may_be_chosen(w):
    receipt = _ask(w, repo_path="/srv/other").json()
    _decide(w, receipt["request_id"], "approved")
    _sweep(w)
    assert w.db.get_session(_status(w).json()["session_id"])["repo_path"] == "/srv/other"


def test_open_capacity_and_depth_are_bounded(w, monkeypatch):
    ids = [_ask(w, operation_id=f"op-{i}").json()["request_id"] for i in range(2)]
    assert _ask(w, operation_id="op-2").status_code == 429
    # A decision alone frees nothing; closing the agent it brought in does.
    _decide(w, ids[0], "approved")
    _sweep(w)
    assert _ask(w, operation_id="op-2").status_code == 429
    session_id = _status(w, op="op-0").json()["session_id"]
    _raw_sql(w, "UPDATE sessions SET status = 'closed' WHERE session_id = ?", session_id)
    assert _ask(w, operation_id="op-2").status_code == 202

    monkeypatch.setenv("AGENT_CAPACITY_MAX_OPEN", "2")
    assert _ask(w, _cap(w, "wrk-t1", WRK)).status_code == 429  # fleet-wide
    monkeypatch.delenv("AGENT_CAPACITY_MAX_OPEN")
    _raw_sql(w, "UPDATE mesh_tasks SET mesh_depth = 4 WHERE id = 'wrk-t1'")
    _raw_sql(w, "UPDATE approvals SET created_at = created_at")
    cap = _cap(w, "out-t1", OUT)
    _raw_sql(w, "UPDATE mesh_tasks SET mesh_depth = 4 WHERE id = 'out-t1'")
    assert _ask(w, cap).status_code == 403


def test_a_session_that_is_not_running_a_turn_cannot_ask(w):
    _raw_sql(w, "UPDATE mesh_tasks SET status = 'completed' WHERE id = 'solo-t1'")
    assert _ask(w).status_code == 403


def test_autonomous_approval_needs_flag_model_and_a_proven_ceiling(w, monkeypatch):
    from src.services import capacity_allocation

    spend: list[float | None] = [0.0]
    monkeypatch.setattr(capacity_allocation, "recent_spend_usd", lambda _db: spend[0])
    monkeypatch.setenv("AGENT_CAPACITY_MAX_OPEN_PER_SOURCE", "9")
    monkeypatch.setenv("AGENT_CAPACITY_MAX_OPEN", "9")
    monkeypatch.setenv("AGENT_CAPACITY_AUTO_MODELS", "claude/haiku")
    monkeypatch.setenv("AGENT_CAPACITY_AUTO_MAX_USD", "1")

    def state(op: str, **changes: Any) -> str:
        return _ask(w, operation_id=op, **changes).json()["state"]

    assert state("flag-off") == "awaiting_approval"
    monkeypatch.setenv("AGENT_CAPACITY_AUTO_APPROVE", "1")
    assert state("other-model", model="sonnet") == "awaiting_approval"
    spend[0] = 1.0
    assert state("spent") == "awaiting_approval"
    spend[0] = None
    assert state("unpriced") == "awaiting_approval"
    spend[0] = 0.5
    assert state("ok") == "allocating"
    assert _sweep(w) == 1
    assert _status(w, op="ok").json()["decided_by"] == "policy:auto"


def test_spend_counts_only_agent_requested_sessions_and_admits_unknown_prices(w):
    from src.services.capacity_allocation import recent_spend_usd

    receipt = _ask(w).json()
    session_id = capacity.allocated_session_id(receipt["request_id"])

    def usage(turn: str, sid: str, model: str) -> None:
        now = capacity.day_ago()[:10] + "T23:59:59+00:00"
        _raw_sql(
            w,
            "INSERT INTO llm_turns (turn_id, task_id, session_id, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?)",
            turn,
            turn,
            sid,
            now,
            now,
        )
        _raw_sql(
            w,
            "INSERT INTO llm_invocations (invocation_id, turn_id, attempt, spawn_reason, action, "
            "node_id, backend, status) VALUES (?, ?, 1, 'initial', 'turn', 'n', 'claude', 'success')",
            f"i-{turn}",
            turn,
        )
        _raw_sql(
            w,
            "INSERT INTO llm_model_requests (model_request_id, invocation_id, turn_id, sequence, "
            "model, input_tokens, usage_granularity, usage_coverage) "
            "VALUES (?, ?, ?, 1, ?, 1000000, 'request', 'complete')",
            f"r-{turn}",
            f"i-{turn}",
            turn,
            model,
        )

    assert recent_spend_usd(w.db) == 0.0
    usage("t-other", SOLO, "haiku")
    assert recent_spend_usd(w.db) == 0.0
    usage("t-cap", session_id, "haiku")
    assert recent_spend_usd(w.db) == pytest.approx(1.0)
    usage("t-unknown", session_id, "mystery-model")
    assert recent_spend_usd(w.db) is None


def test_a_capacity_turn_cannot_be_admitted_without_its_approval(w):
    from src.control.turn_queue import ScopeForbiddenError

    receipt = _ask(w).json()
    with pytest.raises(ScopeForbiddenError):
        w.db.enqueue_turn(
            session_id=WRK,
            body="x",
            turn_source="system",
            turn_kind="capacity",
            operation_id=receipt["request_id"],
            requester_session_id=SOLO,
        )
    assert _capacity_turns(w) == []


def test_agent_tools_carry_the_request_end_to_end(w, monkeypatch):
    def via_api(req: Any, _timeout: float) -> tuple[int, bytes]:
        path = req.full_url.removeprefix("http://gw")
        resp = w.api.request(
            req.get_method(), path, content=req.data, headers=dict(req.header_items())
        )
        return resp.status_code, resp.content

    monkeypatch.setattr(agent_sender, "_http_response", via_api)
    ok, text = agent_sender.call_tool("request_capacity", w.cap, "http://gw", ASK)
    assert ok and json.loads(text)["state"] == "awaiting_approval"
    ok, text = agent_sender.call_tool(
        "capacity_status", w.cap, "http://gw", {"operation_id": "need-help"}
    )
    assert ok and json.loads(text)["operation_id"] == "need-help"
    ok, text = agent_sender.call_tool(
        "request_capacity", w.cap, "http://gw", {**ASK, "operation_id": "b", "model": "nope"}
    )
    assert not ok and "haiku" in text  # the refusal names what is available
    assert not agent_sender.call_tool("request_capacity", None, "http://gw", ASK)[0]


def test_live_sweep_runs_from_the_wake_dispatcher(w):
    _decide(w, _ask(w).json()["request_id"], "approved")
    _turn(w.db, "unrelated", OUT, w.node)
    asyncio.run(w.orch._wake_dispatcher_tick_once())
    assert _status(w).json()["state"] == "admitted"


def test_model_the_gateway_catalog_lacks_is_refused_before_storing(w):
    """A carrier may advertise a newer name; the gateway could not run it (#475)."""
    _raw_sql(
        w,
        "UPDATE nodes SET model_capabilities = ?",
        json.dumps({"claude": [{"name": "claude-sonnet-5-6"}]}),
    )

    refused = _ask(w, model="claude-sonnet-5-6")

    assert refused.status_code == 422
    detail = refused.json()["detail"]
    assert detail["reason"] == "unknown_model"
    assert "sonnet, opus, haiku, fable" in detail["message"]
    assert w.db._conn().execute("SELECT COUNT(*) FROM approvals").fetchone()[0] == 0
    assert _status(w).status_code == 404
