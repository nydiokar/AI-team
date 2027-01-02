"""App runs (#475) from a waiting run to its end: claim, settling, retry, timeouts,
free slots and retention. Route, database, scheduler and worker are real; only the
engine behind the worker's run helper is fake.
"""

from __future__ import annotations

import ast
import asyncio
import json
import logging
import re
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from src.control import app_keys, control_api, turn_scheduler
from src.control import db as db_module
from src.control import turn_queue as tq
from src.control.app_run_output import served_model_matches, valid_output
from src.control.app_run_settle import NodeSilence, clear_expired_app_runs, settle_app_runs
from src.core.app_run import AppRunResult
from src.services.session_service import SessionService
from src.worker.app_runs import _Reply, app_result
from tests.test_access_levels import NODE, _activate, _claude_worker, _gateway, _work
from tests.test_app_runs import OWNER, _key, _register

OUT = "SECRET-OUTPUT"
SCHEMA = {
    "type": "object",
    "properties": {"answer": {"type": "string"}},
    "required": ["answer"],
    "additionalProperties": False,
}


class Engine:
    """Stands for the run helper process: what the worker asked it, what it answers."""

    def __init__(self) -> None:
        self.seen: list[Any] = []
        self.reply = self.ok()

    def ok(self, output: Any = OUT, model: str = "claude-sonnet-5-6") -> _Reply:
        return _Reply(
            app_run=AppRunResult(output=output, model_used=model),
            usage={"input_tokens": 7, "output_tokens": 3},
        )

    async def run(self, invocation: Any, *, on_process: Any = None) -> dict[str, Any]:
        self.seen.append(invocation.request)
        return app_result(self.reply.error, reply=self.reply, started=time.monotonic())

    def cancel(self, turn_uuid: str) -> bool:
        return True


@pytest.fixture
def g(tmp_path, monkeypatch):
    db, o = _gateway(tmp_path, monkeypatch)
    worker, http = _claude_worker(tmp_path)
    engine = Engine()
    worker._app_runs = engine
    o.session_service = SessionService(o.session_store)
    monkeypatch.setattr(control_api, "_dashboard_token", lambda: OWNER)
    monkeypatch.setattr(control_api, "_explicit_dashboard_token", lambda: OWNER)
    now = [time.time()]
    return SimpleNamespace(
        now=now,
        silence=NodeSilence(clock=lambda: now[0]),
        db=db,
        o=o,
        store=o.session_store,
        tmp=tmp_path,
        worker=worker,
        http=http,
        engine=engine,
        api=TestClient(control_api.build_control_api(o)),
        key=_key(db),
    )


def _post(g: Any, name: str = "k1", auth: dict[str, str] | None = None, **over: Any) -> str:
    body = {
        "engine": {"backend": "claude", "model": "sonnet"},
        "instructions": "SECRET-INSTRUCTIONS",
        "input": [{"type": "text", "text": "SECRET-INPUT"}],
        **over,
    }
    response = g.api.post(
        "/api/runs", json=body, headers={**(auth or g.key), "Idempotency-Key": name}
    )
    assert response.status_code == 202, response.text
    return response.json()["run_id"]


def _get(g: Any, run_id: str, auth: dict[str, str] | None = None) -> dict[str, Any]:
    response = g.api.get(f"/api/runs/{run_id}", headers=auth or g.key)
    assert response.status_code == 200, response.text
    return response.json()


def _attempts(g: Any, run_id: str) -> list[sqlite3.Row]:
    return (
        g.db._conn()
        .execute(
            "SELECT * FROM inference_run_attempts WHERE run_id = ? ORDER BY attempt", (run_id,)
        )
        .fetchall()
    )


def _turn(g: Any, run_id: str) -> dict[str, Any]:
    return g.db.get_task(_attempts(g, run_id)[-1]["task_id"])


def _settle(g: Any, queue_timeout_sec: int = 3600) -> int:
    return settle_app_runs(g.db, g.store, g.silence, queue_timeout_sec=queue_timeout_sec)


def _watch(g: Any, seconds: int, step: int = 30) -> int:
    """Passes over ``seconds`` of the gateway's clock; how many runs changed."""
    changed = _settle(g)
    for _ in range(0, seconds, step):
        g.now[0] += step
        changed += _settle(g)
    return changed


def _sql(g: Any, statement: str, *args: Any) -> None:
    g.db._conn().execute(statement, args)


def _ago(**delta: float) -> str:
    return (datetime.now(UTC) - timedelta(**delta)).isoformat()


def _claim(g: Any, run_id: str) -> dict[str, Any]:
    """Claim the run's current turn through the real route."""
    task_id = _attempts(g, run_id)[-1]["task_id"]
    response = g.http.post(
        f"/tasks/{task_id}/claim-managed",
        {
            "node_id": NODE,
            "carrier_kind": "worker_daemon",
            "incarnation_id": g.worker._incarnation_id,
            "queue_protocols": [1],
        },
    )
    return response


def _start(g: Any, run_id: str) -> str:
    """Activate, claim and start the run's turn; its claim token."""
    _activate(g.db, g.o)
    claim = _claim(g, run_id)
    token = claim["claim_token"]
    g.db.start_turn(claim["task"]["id"], token, g.worker._incarnation_id)
    return token


def _report(g: Any, run_id: str, token: str, envelope: dict[str, Any], attempt: int = -1) -> Any:
    task_id = _attempts(g, run_id)[attempt]["task_id"]
    return g.http.post(
        f"/tasks/{task_id}/result-managed",
        {"node_id": NODE, "claim_token": token, **envelope},
    )


def _envelope(g: Any, reply: _Reply | None = None) -> dict[str, Any]:
    reply = reply or g.engine.ok()
    return app_result(reply.error, reply=reply)


def _run(g: Any, run_id: str) -> None:
    _activate(g.db, g.o)
    _work(g.worker, _attempts(g, run_id)[-1]["task_id"])


def _person(g: Any, node_id: str = NODE) -> str:
    """One ordinary queued turn of a person on a node; its task id."""
    sid = (
        SessionService(g.store)
        .create_session(backend="claude", repo_path="/tmp/repo", node_id=node_id)
        .session.session_id
    )
    return asyncio.run(
        g.o.submit_instruction(
            description="hello", session_id=sid, cwd="/tmp/repo", source="web_session"
        )
    )


def _wait_result(g: Any, run_id: str) -> dict[str, Any]:
    response = g.api.get(f"/api/runs/{run_id}?wait=5", headers=g.key)
    assert response.status_code == 200, response.text
    return response.json()


# --------------------------------------------------------------------------- #
# The whole path
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "reply,expected",
    [
        pytest.param(None, ("completed", None, {"answer": "yes"}), id="success"),
        pytest.param({"answer": 5}, ("failed", "invalid_output", None), id="invalid-output"),
        pytest.param("error", ("failed", "engine_error", None), id="engine-error"),
    ],
)
def test_a_run_goes_from_post_to_its_end(g, reply, expected):
    if reply == "error":
        g.engine.reply = _Reply(error="engine_error", reason="rate_limit")
    else:
        g.engine.reply = g.engine.ok(reply or {"answer": "yes"})
    run_id = _post(g, output_schema=SCHEMA)
    assert _get(g, run_id)["status"] == "queued"
    _run(g, run_id)

    (request,) = g.engine.seen
    assert (request.run_id, request.attempt) == (run_id, 1)
    assert request.instructions == "SECRET-INSTRUCTIONS"
    assert request.text == ("SECRET-INPUT",)
    assert request.output_schema == SCHEMA
    # The turn has ended, the output is not checked yet and is not shown.
    unsettled = _get(g, run_id)
    assert (unsettled["status"], unsettled["output"], unsettled["model_used"]) == (
        "running",
        None,
        None,
    )

    assert _settle(g) == 1
    got = _wait_result(g, run_id)
    assert (got["status"], got["error_code"], got["output"]) == expected
    assert got["attempts"][0]["outcome"] == (expected[1] or "completed")
    session = g.db.get_session(_attempts(g, run_id)[0]["session_id"])
    assert (session["status"], session["last_user_message"] or "") == ("closed", "")
    assert _settle(g) == 0
    if expected[0] == "completed":
        assert got["usage"] == {"input_tokens": 7, "output_tokens": 3}
        assert got["model_used"] == "claude-sonnet-5-6"
    else:
        stored = g.db._conn().execute("SELECT output FROM inference_runs").fetchone()[0]
        assert stored is None


def test_a_repeated_claim_gets_the_same_content(g):
    run_id = _post(g)
    _activate(g.db, g.o)
    first, second = _claim(g, run_id), _claim(g, run_id)
    assert first["task"]["payload"]["app_run"] == second["task"]["payload"]["app_run"]
    assert first["task"]["payload"]["app_run"]["instructions"] == "SECRET-INSTRUCTIONS"


def test_content_and_output_stay_in_the_run_row(g, caplog):
    caplog.set_level(logging.DEBUG)
    g.engine.reply = g.engine.ok({"answer": OUT})
    run_id = _post(g, output_schema={**SCHEMA, "title": "SECRET-SCHEMA"})
    secrets = ("SECRET-INSTRUCTIONS", "SECRET-INPUT", "SECRET-SCHEMA", OUT)

    def leaked() -> list[str]:
        found: list[str] = []
        conn = g.db._conn()
        for (table,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'"):
            for row in conn.execute(f'SELECT * FROM "{table}"').fetchall():
                for name in row.keys():
                    if table == "inference_runs" and name in ("content", "output"):
                        continue
                    if any(s in str(row[name]) for s in secrets):
                        found.append(f"{table}.{name}")
        for path in Path(g.tmp).rglob("*"):
            # The database is searched by column above; the spool is the worker's.
            if path.is_file() and ".db" not in path.name:
                data = path.read_bytes()
                found += [str(path) for s in secrets if s.encode() in data]
        found += [f"log: {s}" for s in secrets if s in caplog.text]
        return found

    assert leaked() == []
    _run(g, run_id)
    # The poll view of a pending turn and the task the worker was offered had none.
    assert leaked() == []
    _settle(g)
    asyncio.run(g.o._drain_managed_turn_effects_once(g.db))
    assert leaked() == []
    assert _turn(g, run_id)["effects_state"] == "done"
    assert _get(g, run_id)["output"] == {"answer": OUT}


def test_a_poll_view_of_a_pending_run_has_no_content(g):
    run_id = _post(g)
    _activate(g.db, g.o)
    offered = asyncio.run(g.worker._fetch_pending())
    assert [t["id"] for t in offered] == [_attempts(g, run_id)[0]["task_id"]]
    assert "SECRET" not in json.dumps(offered)


# --------------------------------------------------------------------------- #
# Settling
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "worker_code,reason,code",
    [
        ("policy_not_enforced", "unknown", "policy_not_enforced"),
        ("invalid_output", "unknown", "invalid_output"),
        ("engine_error", "auth", "engine_error"),
        ("engine_error", "usage_limit", "engine_error"),
        ("engine_error", "rate_limit", "engine_error"),
        ("engine_error", "upstream_error", "engine_error"),
        ("engine_error", "invalid_request", "engine_error"),
        ("engine_error", "cli_missing", "engine_error"),
        ("engine_error", "unknown", "engine_error"),
        ("timed_out", "unknown", "timed_out"),
        ("access_unavailable", "unknown", "access_unavailable"),
        ("invalid_task_payload", "unknown", "engine_error"),
        ("something_new", "unknown", "engine_error"),
    ],
)
def test_every_worker_error_is_a_stable_code_and_final(g, worker_code, reason, code):
    run_id = _post(g)
    token = _start(g, run_id)
    envelope = {
        **app_result(worker_code, reply=_Reply(error=worker_code, reason=reason)),
        # Nothing of this may be kept.
        "output": OUT,
        "raw_stdout": OUT,
        "error_detail": OUT,
        "files_modified": [OUT],
        "app_run": {"output": OUT, "model_used": "claude-sonnet-5-6"},
    }
    _report(g, run_id, token, envelope)
    _settle(g)
    got = _get(g, run_id)
    assert (got["status"], got["error_code"], got["output"]) == ("failed", code, None)
    assert len(got["attempts"]) == 1
    turn = _turn(g, run_id)
    assert OUT not in json.dumps(turn, default=str)
    assert g.db._conn().execute("SELECT output FROM inference_runs").fetchone()[0] is None


def test_a_success_without_a_run_result_is_an_engine_error(g):
    run_id = _post(g)
    token = _start(g, run_id)
    _report(g, run_id, token, {"success": True, "output": OUT})
    _settle(g)
    got = _get(g, run_id)
    assert (got["status"], got["error_code"]) == ("failed", "engine_error")
    assert OUT not in json.dumps(_turn(g, run_id), default=str)


def test_an_ordinary_turn_takes_no_run_result(g):
    task_id = _person(g)
    _activate(g.db, g.o)
    claim = g.db.claim_turn(task_id, NODE, "worker_daemon", g.worker._incarnation_id)
    g.db.start_turn(task_id, str(claim), g.worker._incarnation_id)
    with pytest.raises(tq.MalformedTurnError):
        g.db.complete_turn(
            task_id, str(claim), {}, app_run=AppRunResult(output="x", model_used="m")
        )
    assert g.db.get_task(task_id)["status"] == "running"
    assert g.db.complete_turn(task_id, str(claim), {"success": True}).status == "completed"


@pytest.mark.parametrize(
    "reply,code",
    [
        pytest.param({"model": "claude-opus-5-6"}, "policy_not_enforced", id="other-model"),
        pytest.param({"output": "x" * (1024 * 1024 + 1)}, "invalid_output", id="too-large"),
        pytest.param({"output": {"not": "text"}}, "invalid_output", id="no-schema-not-text"),
    ],
)
def test_an_output_that_does_not_match_the_request_is_dropped(g, reply, code):
    g.engine.reply = g.engine.ok(**reply)
    run_id = _post(g)
    _run(g, run_id)
    _settle(g)
    got = _get(g, run_id)
    assert (got["status"], got["error_code"], got["output"]) == ("failed", code, None)


def test_the_served_model_rule():
    assert served_model_matches("claude", "sonnet", "claude-sonnet-5-6")
    assert served_model_matches("claude", "sonnet", "sonnet")
    assert not served_model_matches("claude", "sonnet", "claude-opus-5-6")
    assert not served_model_matches("claude", "sonnet", "claude-sonnetx-1")
    assert served_model_matches("codex", "gpt-6-luna", "gpt-6-luna")
    assert not served_model_matches("codex", "gpt-6-luna", "gpt-6-luna-mini")


def test_unique_items_keeps_the_schema_meaning():
    schema = {"type": "array", "uniqueItems": True}
    assert valid_output('[1, true, "1", {"a": 1}, [1]]', schema)
    assert not valid_output("[1, 1.0]", schema)
    assert not valid_output('[{"a": 1, "b": 2}, {"b": 2, "a": 1}]', schema)


def _worst_cases() -> list[tuple[str, dict[str, Any], Any]]:
    """Admissible schemas with the most work per output byte we could build."""
    big = "x" * 1_000_000
    keys = {f"k{i}": 0 for i in range(60_000)}
    ints = list(range(150_000))
    wrong = {"type": "integer"}
    fan = {"anyOf": [{"$ref": "#/definitions/a"}] * 40}
    return [
        ("anyOf on a large string", {"anyOf": [wrong] * 2400}, big),
        ("oneOf on a large string", {"oneOf": [wrong] * 2400}, big),
        ("false branches", {"anyOf": [False] * 4900}, big),
        (
            "extra keys per branch",
            {"anyOf": [{"additionalProperties": False}] * 2000},
            keys,
        ),
        (
            "ref fan-out per item",
            {"definitions": {"a": {"anyOf": [wrong] * 60}}, "items": fan},
            ints,
        ),
        ("uniqueItems", {"uniqueItems": True}, [{"a": i} for i in range(70_000)]),
        ("enum per item", {"items": {"enum": list(range(-9000, 0))}}, [-1] * 300_000),
        (
            "costly pattern on long strings",
            {"items": {"pattern": r"(?:\w?){200}[!?]x"}},
            ["\u00e9" * 10_000] * 17,
        ),
        (
            "patterns per item",
            {"items": {"allOf": [{"pattern": f"b{i}"} for i in range(32)]}},
            ["x"] * 250_000,
        ),
    ]


@pytest.mark.parametrize("name,schema,output", _worst_cases(), ids=lambda v: str(v)[:30])
def test_validation_of_the_worst_admissible_case_is_bounded(name, schema, output):
    from src.control.app_runs import MAX_OUTPUT_BYTES, _check_schema

    _check_schema(schema, strict=False)
    stored = json.dumps(output, separators=(",", ":"))
    assert len(stored) <= MAX_OUTPUT_BYTES, name
    started = time.monotonic()
    valid_output(stored, schema)
    # The deadline is 2 s; one keyword call and the parsing come on top.
    assert time.monotonic() - started < 5, name


@pytest.mark.parametrize("statement", ["UPDATE ON inference_runs", "UPDATE ON sessions"])
def test_settling_repeats_safely_after_a_failure_at_any_write(g, statement):
    run_id = _post(g)
    _run(g, run_id)
    _sql(g, f"CREATE TRIGGER crash BEFORE {statement} BEGIN SELECT RAISE(ABORT, 'crash'); END")
    assert _settle(g) == 0
    assert _attempts(g, run_id)[0]["ended_at"] is None
    _sql(g, "DROP TRIGGER crash")
    assert _settle(g) == 1
    assert _get(g, run_id)["output"] == OUT


def test_the_effects_consumer_does_nothing_else_for_a_run(g, monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(g.o, "_notify_managed_turn", lambda *a: calls.append("notify"))
    monkeypatch.setattr(g.db, "project_turn_session", lambda *a, **k: calls.append("history"))
    run_id = _post(g)
    _run(g, run_id)
    asyncio.run(g.o._drain_managed_turn_effects_once(g.db))
    assert calls == []
    assert _turn(g, run_id)["effects_state"] == "done"
    assert asyncio.run(g.o._app_run_pass(g.db)) == 1
    assert _get(g, run_id)["status"] == "completed"


# --------------------------------------------------------------------------- #
# Every ending is final
# --------------------------------------------------------------------------- #
def _withdraw(g: Any, run_id: str) -> None:
    g.db.withdraw_turn(_turn(g, run_id)["id"], actor="operator")


def _close(g: Any, run_id: str) -> None:
    g.db.close_session_turns(_attempts(g, run_id)[0]["session_id"])


def _turn_gone(g: Any, run_id: str) -> None:
    _sql(g, "DELETE FROM mesh_tasks WHERE id = ?", _attempts(g, run_id)[0]["task_id"])


def _node_gone(g: Any, run_id: str) -> None:
    _sql(g, "UPDATE nodes SET status = 'offline'")
    _activate(g.db, g.o)


def _refused_at_claim(g: Any, run_id: str) -> None:
    _activate(g.db, g.o)
    _sql(g, "UPDATE nodes SET app_runs = 0")
    with pytest.raises(Exception):
        _claim(g, run_id)


def _too_old(g: Any, run_id: str) -> None:
    _sql(g, "UPDATE inference_run_attempts SET created_at = ?", _ago(seconds=3700))


def _too_old_pending(g: Any, run_id: str) -> None:
    _activate(g.db, g.o)
    _too_old(g, run_id)


@pytest.mark.parametrize(
    "end,status,code,turn_status",
    [
        (_withdraw, "cancelled", None, "withdrawn"),
        (_close, "cancelled", None, "withdrawn"),
        (_turn_gone, "failed", "engine_error", None),
        (_node_gone, "failed", "access_unavailable", "withdrawn"),
        (_refused_at_claim, "failed", "access_unavailable", "withdrawn"),
        (_too_old, "failed", "timed_out", "withdrawn"),
        (_too_old_pending, "failed", "timed_out", "cancelled"),
    ],
)
def test_however_the_turn_ends_the_run_ends(g, end, status, code, turn_status):
    run_id = _post(g)
    end(g, run_id)
    _settle(g)
    got = _wait_result(g, run_id)
    assert (got["status"], got["error_code"]) == (status, code)
    turn = _turn(g, run_id)
    assert (turn and turn["status"]) == turn_status
    assert g.db.app_run_counts() == []


def test_a_running_turn_has_no_time_limit(g):
    run_id = _post(g)
    _start(g, run_id)
    _too_old(g, run_id)
    _sql(g, "UPDATE mesh_tasks SET claimed_at = ?", _ago(days=2))
    assert _settle(g) == 0
    assert _get(g, run_id)["status"] == "running"
    assert [(c.waiting, c.running) for c in g.db.app_run_counts()] == [(0, 1)]


def test_an_open_wait_returns_when_the_run_is_settled(g):
    run_id = _post(g)
    _run(g, run_id)
    with ThreadPoolExecutor(1) as pool:
        started = time.monotonic()
        waiting = pool.submit(g.api.get, f"/api/runs/{run_id}?wait=30", headers=g.key)
        time.sleep(0.3)
        assert not waiting.done()
        assert asyncio.run(g.o._app_run_pass(g.db)) == 1
        turn_scheduler.notify_turn_queue_changed()
        assert waiting.result(timeout=10).json()["status"] == "completed"
    assert time.monotonic() - started < 10


# --------------------------------------------------------------------------- #
# Retry and cancel
# --------------------------------------------------------------------------- #
def _lose_by_recovery(g: Any, run_id: str, token: str) -> None:
    assert g.db.enter_recovery(_attempts(g, run_id)[-1]["task_id"], token, "restart")


def _lose_by_report(g: Any, run_id: str, token: str) -> None:
    _report(g, run_id, token, app_result("recovery_required"))


def _lose_by_silent_node(g: Any, run_id: str, token: str) -> None:
    _register(g.db, "worker-b", max_concurrent=2)
    _sql(g, "UPDATE mesh_tasks SET claimed_at = ? WHERE claim_token = ?", _ago(seconds=400), token)
    _sql(g, "UPDATE nodes SET last_heartbeat = ? WHERE node_id = ?", _ago(seconds=400), NODE)


@pytest.mark.parametrize("lose", [_lose_by_recovery, _lose_by_report, _lose_by_silent_node])
def test_a_lost_outcome_is_tried_once_more_in_a_new_session(g, lose):
    run_id = _post(g)
    token = _start(g, run_id)
    lose(g, run_id, token)
    if lose is _lose_by_silent_node:
        assert _watch(g, 60) == 0  # not yet watched for long enough
        assert _watch(g, 90) == 1
    else:
        assert _settle(g) == 1
    first, second = _attempts(g, run_id)
    assert (first["outcome"], second["attempt"], second["ended_at"]) == ("lost", 2, None)
    assert first["session_id"] != second["session_id"]
    assert g.db.get_session(first["session_id"])["status"] == "closed"
    assert g.db.get_task(first["task_id"])["status"] == "failed"
    assert g.db.get_task(second["task_id"])["status"] == "queued"
    if lose is _lose_by_silent_node:
        assert second["node_id"] == "worker-b"
    assert _get(g, run_id)["status"] == "queued"

    # The old attempt reports late: nothing changes.
    before = [dict(r) for r in _attempts(g, run_id)]
    _report(g, run_id, token, _envelope(g, g.engine.ok("LATE")), attempt=0)
    assert [dict(r) for r in _attempts(g, run_id)] == before
    assert g.db._conn().execute("SELECT output FROM inference_runs").fetchone()[0] is None
    assert _settle(g) == 0


@pytest.mark.parametrize("offline", [False, True], ids=["stale", "marked-offline"])
def test_after_an_outage_a_working_run_keeps_its_answer(g, offline):
    """Gateway down or host asleep: every heartbeat looks old on the first pass."""
    run_id = _post(g)
    token = _start(g, run_id)
    _sql(g, "UPDATE mesh_tasks SET claimed_at = ?", _ago(seconds=400))
    _sql(g, "UPDATE nodes SET last_heartbeat = ?", _ago(seconds=360))
    if offline:
        _sql(g, "UPDATE nodes SET status = 'offline'")
    assert _settle(g) == 0
    assert _get(g, run_id)["status"] == "running"
    _sql(g, "UPDATE nodes SET last_heartbeat = ?, status = 'online'", _ago(seconds=0))
    assert _watch(g, 180) == 0
    _report(g, run_id, token, _envelope(g))
    _settle(g)
    assert (_get(g, run_id)["status"], len(_attempts(g, run_id))) == ("completed", 1)


def test_a_pause_between_passes_restarts_the_watch_on_a_silent_node(g):
    run_id = _post(g)
    token = _start(g, run_id)
    _lose_by_silent_node(g, run_id, token)
    assert _watch(g, 60) == 0
    g.now[0] += 3600  # the host slept
    assert _watch(g, 60) == 0
    assert _watch(g, 60) == 1
    assert len(_attempts(g, run_id)) == 2


def test_turns_parked_for_the_owner_take_no_run_slot(g):
    _sql(g, "UPDATE nodes SET max_concurrent = 2")
    parked = [_person(g) for _ in range(2)]
    _activate(g.db, g.o)
    for task_id in parked:
        _sql(g, "UPDATE mesh_tasks SET status = 'recovery_required' WHERE id = ?", task_id)
    run_id = _post(g)
    _activate(g.db, g.o)
    assert _turn(g, run_id)["status"] == "pending"


@pytest.mark.parametrize("change", [("model", "opus"), ("effort", "max")], ids=lambda c: c[0])
def test_the_model_and_effort_of_a_runs_session_are_fixed(g, change, monkeypatch):
    monkeypatch.setattr(control_api, "_dashboard_token", lambda: OWNER)
    monkeypatch.setattr(control_api, "_explicit_dashboard_token", lambda: OWNER)
    name, value = change
    run_id = _post(g)
    session_id = _attempts(g, run_id)[0]["session_id"]
    before = g.db.get_session(session_id)
    response = g.api.post(
        f"/api/sessions/{session_id}/{name}",
        json={name: value},
        headers={"Authorization": f"Bearer {OWNER}"},
    )
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["reason"] == "app_run_session"
    service = SessionService(g.store)
    refused = (service.set_model if name == "model" else service.set_effort)(session_id, value)
    assert (refused.ok, refused.reason) == (False, "app_run_session")
    after = g.db.get_session(session_id)
    assert (after["model"], after["effort"]) == (before["model"], before["effort"])


@pytest.mark.parametrize("size", [500, 50_000])
def test_cleared_content_is_gone_from_the_database_files(g, size):
    runs = [_post(g, f"r{i}", instructions=f"-{i}" + f"LEFT{i}x" * (size // 6)) for i in range(6)]
    for run_id in runs:
        _run(g, run_id)
        _settle(g)
    _sql(g, "UPDATE inference_runs SET completed_at = ?", _ago(days=31))
    assert clear_expired_app_runs(g.db, g.store) == len(runs)
    g.db.checkpoint_wal("TRUNCATE")
    raw = b"".join(path.read_bytes() for path in g.tmp.rglob("*.db*"))
    assert [i for i in range(6) if f"LEFT{i}xLEFT{i}x".encode() in raw] == []


def test_every_write_of_a_run_row_zeroes_what_it_frees():
    tree = ast.parse(Path(db_module.__file__).read_text(encoding="utf-8"))
    write = re.compile(r"\s*(INSERT[\w ]* INTO|UPDATE|DELETE FROM) inference_runs\b")

    def writes(node: ast.AST) -> set[int]:
        return {
            call.lineno
            for call in ast.walk(node)
            if isinstance(call, ast.Call)
            and call.args
            and isinstance(call.args[0], ast.Constant)
            and isinstance(call.args[0].value, str)
            and write.match(call.args[0].value)
        }

    wiped: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.With) and any(
            ast.unparse(item.context_expr) == "_wiping(conn)" for item in node.items
        ):
            wiped |= writes(node)
    assert writes(tree) - wiped == set()
    assert len(wiped) >= 8


def test_one_run_that_fails_to_settle_does_not_stop_the_others(g, monkeypatch):
    other = _key(g.db, "other")
    _sql(g, "UPDATE nodes SET max_concurrent = 5")
    broken = _post(g, "a")
    finished = _post(g, "b", other)
    _start(g, broken)
    token = _start(g, finished)
    _sql(
        g,
        "UPDATE mesh_tasks SET status = 'recovery_required' WHERE id = ?",
        _attempts(g, broken)[0]["task_id"],
    )
    _report(g, finished, token, _envelope(g))

    def fail(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("store")

    monkeypatch.setattr(g.store, "insert_on", fail)
    _settle(g)
    assert g.db.get_app_run("other", finished).status == "completed"
    assert g.db.get_app_run("digest", broken).status in ("queued", "running")


def _revoke(g: Any) -> None:
    assert g.db.revoke_app_key(app_keys.key_id_of(g.key["Authorization"].split()[1]))


def _ended(g: Any, run_id: str) -> tuple[str, str | None, int]:
    record = g.db.get_app_run("digest", run_id)
    return record.status, record.error_code, len(record.attempts)


@pytest.mark.parametrize("activated", [False, True], ids=["queued", "pending"])
def test_a_revoked_keys_waiting_run_ends_without_running(g, activated):
    run_id = _post(g)
    if activated:
        _activate(g.db, g.o)
    _revoke(g)
    if activated:
        with pytest.raises(Exception):
            _claim(g, run_id)
    _settle(g)
    assert _ended(g, run_id) == ("failed", "access_unavailable", 1)
    assert g.engine.seen == []


def test_a_claim_after_the_revocation_is_refused(g):
    run_id = _post(g)
    _activate(g.db, g.o)
    _revoke(g)
    with pytest.raises(Exception):
        _claim(g, run_id)
    assert _turn(g, run_id)["status"] == "withdrawn"


def test_a_revoked_keys_lost_run_is_not_retried(g):
    run_id = _post(g)
    token = _start(g, run_id)
    _revoke(g)
    _lose_by_recovery(g, run_id, token)
    _settle(g)
    assert _ended(g, run_id) == ("failed", "access_unavailable", 1)


def test_a_working_run_of_a_revoked_key_finishes(g):
    run_id = _post(g)
    token = _start(g, run_id)
    _revoke(g)
    assert _settle(g) == 0
    _report(g, run_id, token, _envelope(g))
    _settle(g)
    assert _ended(g, run_id) == ("completed", None, 1)


def test_a_result_that_arrives_before_the_retry_is_the_result(g):
    run_id = _post(g)
    token = _start(g, run_id)
    _lose_by_recovery(g, run_id, token)
    _report(g, run_id, token, _envelope(g))
    _settle(g)
    assert (_get(g, run_id)["status"], len(_attempts(g, run_id))) == ("completed", 1)


def test_a_result_between_the_read_and_the_retry_wins(g):
    run_id = _post(g)
    token = _start(g, run_id)
    _lose_by_recovery(g, run_id, token)
    (found,) = g.db.app_run_candidates(3600, 10)
    _report(g, run_id, token, _envelope(g))
    assert g.db.retry_app_run(found, lambda conn, node: "never") is False
    assert g.db.finish_app_run(found, "failed", "node_lost") is False
    assert len(_attempts(g, run_id)) == 1


def test_a_second_loss_ends_as_node_lost_and_keeps_both_usages(g):
    run_id = _post(g)
    for attempt in (1, 2):
        token = _start(g, run_id)
        reply = _Reply(error="recovery_required", usage={"input_tokens": attempt})
        _report(g, run_id, token, app_result("recovery_required", reply=reply))
        _settle(g)
    got = _get(g, run_id)
    assert (got["status"], got["error_code"]) == ("failed", "node_lost")
    assert [a["outcome"] for a in got["attempts"]] == ["lost", "node_lost"]
    assert got["usage"] == {"input_tokens": 3}


def test_a_retry_with_no_node_left_ends_as_node_lost(g):
    run_id = _post(g)
    token = _start(g, run_id)
    _lose_by_recovery(g, run_id, token)
    _sql(g, "UPDATE nodes SET app_runs = 0")
    _settle(g)
    got = _get(g, run_id)
    assert (got["status"], got["error_code"], len(got["attempts"])) == ("failed", "node_lost", 1)


@pytest.mark.parametrize("table", ["sessions", "mesh_tasks", "inference_run_attempts"])
def test_a_retry_that_fails_halfway_leaves_the_first_attempt(g, table):
    run_id = _post(g)
    token = _start(g, run_id)
    _lose_by_recovery(g, run_id, token)
    _sql(g, f"CREATE TRIGGER crash BEFORE INSERT ON {table} BEGIN SELECT RAISE(ABORT, 'x'); END")
    _settle(g)
    (only,) = _attempts(g, run_id)
    assert only["ended_at"] is None
    assert g.db.get_task(only["task_id"])["status"] == "recovery_required"
    _sql(g, "DROP TRIGGER crash")
    _settle(g)
    assert len(_attempts(g, run_id)) == 2


# --------------------------------------------------------------------------- #
# Placement
# --------------------------------------------------------------------------- #
# Sorts before the worker's node, so a tie goes to it.
FIRST = "Atlas"


def _node_of(g: Any, run_id: str) -> str:
    return _attempts(g, run_id)[-1]["node_id"]


def _leaves(g: Any, node_id: str) -> None:
    _sql(g, "UPDATE nodes SET status = 'offline' WHERE node_id = ?", node_id)
    _activate(g.db, g.o)


def _sleeps(g: Any, node_id: str) -> None:
    """Still marked online, but its heartbeat is old."""
    _sql(g, "UPDATE nodes SET last_heartbeat = ? WHERE node_id = ?", _ago(seconds=200), node_id)
    _activate(g.db, g.o)


def _sleeps_with_the_turn_pending(g: Any, node_id: str) -> None:
    _activate(g.db, g.o)
    _sleeps(g, node_id)  # this pass takes the turn back from the silent node
    _sql(g, "UPDATE mesh_tasks SET blocked_until = NULL")
    _activate(g.db, g.o)


def _stops_taking_runs(g: Any, node_id: str) -> None:
    """The node registers without runs after the turn was activated for it."""
    _activate(g.db, g.o)
    _sql(g, "UPDATE nodes SET app_runs = 0 WHERE node_id = ?", node_id)
    task_id = g.db._conn().execute("SELECT task_id FROM inference_run_attempts").fetchone()[0]
    incarnation = (
        g.db._conn()
        .execute("SELECT incarnation_id FROM nodes WHERE node_id = ?", (node_id,))
        .fetchone()[0]
    )
    with pytest.raises(tq.AccessUnavailableError):
        g.db.claim_turn(task_id, node_id, "worker_daemon", incarnation)


@pytest.mark.parametrize(
    "leave",
    [_leaves, _sleeps, _sleeps_with_the_turn_pending, _stops_taking_runs],
    ids=["offline", "asleep", "asleep-while-pending", "claim"],
)
def test_a_run_whose_node_leaves_before_the_claim_runs_on_another(g, leave):
    _register(g.db, FIRST)
    run_id = _post(g)
    assert _node_of(g, run_id) == FIRST
    leave(g, FIRST)
    assert _settle(g) == 1
    assert (_get(g, run_id)["status"], _node_of(g, run_id)) == ("queued", NODE)
    _run(g, run_id)
    _settle(g)
    got = _get(g, run_id)
    assert (got["status"], got["error_code"], got["output"]) == ("completed", None, OUT)
    assert len(got["attempts"]) == 2


def test_a_second_node_that_leaves_ends_the_run_as_access_unavailable(g):
    _register(g.db, FIRST)
    run_id = _post(g)
    _leaves(g, FIRST)
    _settle(g)
    _leaves(g, NODE)
    _settle(g)
    assert _ended(g, run_id) == ("failed", "access_unavailable", 2)


def test_a_revoked_key_gets_no_second_node(g):
    _register(g.db, FIRST)
    run_id = _post(g)
    _leaves(g, FIRST)
    _revoke(g)
    _settle(g)
    assert _ended(g, run_id) == ("failed", "access_unavailable", 1)
    assert g.engine.seen == []


def test_a_cancel_wins_over_the_second_node(g):
    _register(g.db, FIRST)
    run_id = _post(g)
    _leaves(g, FIRST)
    # Requested after the turn was withdrawn, before the run is settled.
    _sql(g, "UPDATE inference_runs SET cancel_requested_at = ?", _ago(seconds=1))
    _settle(g)
    assert _ended(g, run_id) == ("cancelled", None, 1)


def test_a_node_full_of_peoples_turns_is_passed_over(g):
    _register(g.db, "zzz-server")
    _sql(g, "UPDATE nodes SET max_concurrent = 1 WHERE node_id = ?", NODE)
    _person(g)
    assert _activate(g.db, g.o).activated == 1
    assert _node_of(g, _post(g)) == "zzz-server"


def test_a_run_is_admitted_when_every_node_is_full(g):
    _register(g.db, "zzz-server", max_concurrent=1)
    _sql(g, "UPDATE nodes SET max_concurrent = 1")
    for node in (NODE, "zzz-server"):
        _person(g, node)
    assert _activate(g.db, g.o).activated == 2
    run_id = _post(g)
    assert (_get(g, run_id)["status"], _node_of(g, run_id)) == ("queued", NODE)


def _cancel(g: Any, run_id: str) -> str:
    response = g.api.post(f"/api/runs/{run_id}/cancel", headers=g.key)
    assert response.status_code == 200, response.text
    return response.json()["status"]


@pytest.mark.parametrize("outcome", ["lost", "success", "cancelled"])
def test_a_cancelled_run_never_completes_and_is_not_retried(g, outcome):
    run_id = _post(g)
    token = _start(g, run_id)
    assert _cancel(g, run_id) == "running"
    if outcome == "lost":
        _lose_by_recovery(g, run_id, token)
    elif outcome == "success":
        _report(g, run_id, token, _envelope(g))
    else:
        _report(g, run_id, token, app_result("cancelled"))
    _settle(g)
    got = _get(g, run_id)
    assert (got["status"], got["output"], len(got["attempts"])) == ("cancelled", None, 1)
    assert _cancel(g, run_id) == "cancelled"


def test_a_cancel_after_the_turn_completed_changes_nothing(g):
    run_id = _post(g)
    _run(g, run_id)
    _cancel(g, run_id)
    _settle(g)
    assert _get(g, run_id)["status"] == "completed"
    assert _cancel(g, run_id) == "completed"


def test_a_worker_that_stops_by_itself_is_a_lost_outcome(g):
    run_id = _post(g)
    token = _start(g, run_id)
    _report(g, run_id, token, app_result("cancelled"))
    _settle(g)
    assert len(_attempts(g, run_id)) == 2


# --------------------------------------------------------------------------- #
# Waiting room and free slots
# --------------------------------------------------------------------------- #
def _statuses(g: Any, run_ids: list[str]) -> list[str]:
    return [_turn(g, r)["status"] for r in run_ids]


def _many(g: Any, count: int, auth: dict[str, str] | None = None, prefix: str = "k") -> list[str]:
    return [_post(g, f"{prefix}{i}", auth=auth) for i in range(count)]


def test_a_full_run_queue_does_not_stop_a_person(g, monkeypatch):
    from config import config
    from src.control import app_runs

    monkeypatch.setattr(config.system, "max_queue_size", 1)
    monkeypatch.setattr(app_runs, "MAX_WAITING_RUNS_PER_APP", 30)
    key = _key(g.db, "bulk", max_parallel=10)
    runs = _many(g, 30, auth=key)
    person = _person(g)  # one of people's room, although 30 runs wait
    _activate(g.db, g.o)
    assert g.db.get_task(person)["status"] == "pending"
    # Two slots: one for the person, one for a run.
    assert _statuses(g, runs).count("pending") == 1
    assert g.db.managed_waiting_totals()["count"] == 1


def test_a_person_waiting_takes_nothing_from_the_run_queue(g, monkeypatch):
    from config import config
    from src.control import app_runs

    monkeypatch.setattr(config.system, "max_queue_size", 2)
    monkeypatch.setattr(app_runs, "MAX_WAITING_RUNS", 2)
    _person(g)
    _person(g)
    _many(g, 2)


def test_many_waiting_runs_leave_a_person_in_the_next_pass(g):
    key = _key(g.db, "bulk", max_parallel=50)
    _sql(g, "UPDATE nodes SET max_concurrent = 100")
    _many(g, 30, auth=key)
    person = _person(g)
    heads = g.db.select_eligible_turn_heads(25)
    assert heads[0]["id"] == person and len(heads) == 25


def test_one_apps_queue_does_not_keep_another_app_waiting(g):
    first = _many(g, 6, auth=_key(g.db, "bulk", max_parallel=10))
    other = _post(g, "other")
    _register(g.db, NODE, max_concurrent=5, incarnation_id=g.worker._incarnation_id)
    heads = g.db.select_eligible_turn_heads(2)
    assert [h["id"] for h in heads] == [_turn(g, first[0])["id"], _turn(g, other)["id"]]


def test_a_run_waits_for_a_slot_and_a_finished_turn_frees_it(g):
    first, second = _many(g, 2)
    result = _activate(g.db, g.o)
    assert (result.activated, _statuses(g, [first, second])) == (1, ["pending", "queued"])
    # Not selected while it does not fit, so no pass spins on it.
    assert g.db.select_eligible_turn_heads(25) == []
    assert _turn(g, second)["blocked_until"] is None
    _work(g.worker, _turn(g, first)["id"])
    assert _activate(g.db, g.o).activated == 1
    assert _turn(g, second)["status"] == "pending"


@pytest.mark.parametrize("limit", ["node", "app"])
def test_two_activations_at_once_cannot_pass_a_limit(g, limit):
    parallel = 5 if limit == "node" else 1
    slots = 2 if limit == "node" else 5
    key = _key(g.db, "bulk", max_parallel=parallel)
    runs = _many(g, 2, auth=key)
    _sql(g, "UPDATE nodes SET max_concurrent = ?", slots)
    barrier = threading.Barrier(2)
    turns = [_turn(g, r) for r in runs]
    outcomes: list[str] = []

    def activate(turn: dict[str, Any]) -> None:
        config_revision = g.db.get_session(turn["session_id"])["config_revision"]
        barrier.wait()
        outcomes.append(
            g.db.activate_prepared_turn(
                turn["id"],
                expected_revision=turn["revision"],
                expected_config_revision=config_revision,
                action="create_session",
                payload={},
                machine_id=NODE,
            )
        )

    threads = [threading.Thread(target=activate, args=(t,)) for t in turns]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(outcomes) == ["activated", "ineligible"]


# --------------------------------------------------------------------------- #
# Retention
# --------------------------------------------------------------------------- #
def _clear(g: Any, days: int) -> int:
    return clear_expired_app_runs(g.db, g.store, now=datetime.now(UTC) + timedelta(days=days))


def test_an_old_run_keeps_its_status_and_usage_only(g):
    run_id = _post(g)
    _run(g, run_id)
    _settle(g)
    waiting = _post(g, "waiting")
    session_id = _attempts(g, run_id)[0]["session_id"]
    mirror = list(Path(g.tmp).rglob(f"{session_id}.json"))
    before = _get(g, run_id)

    assert _clear(g, 29) == 0
    assert _clear(g, 31) == 1
    assert _clear(g, 31) == 0

    got = _get(g, run_id)
    assert got == {**before, "output": None, "updated_at": got["updated_at"]}
    assert got["usage"] and got["model_used"]
    conn = g.db._conn()
    assert g.db.get_session(session_id) is None
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM mesh_tasks WHERE session_id = ?", (session_id,)
        ).fetchone()[0]
        == 0
    )
    assert [p for p in mirror if p.exists()] == []
    row = conn.execute(
        "SELECT content, output FROM inference_runs WHERE run_id = ?", (run_id,)
    ).fetchone()
    assert (row["content"], row["output"]) == (None, None)
    # The key still answers, and a run that has not ended is left alone.
    assert _post(g) == run_id
    assert _get(g, waiting)["status"] == "queued"
    assert _turn(g, waiting)["status"] == "queued"


def test_retention_clears_a_bounded_number_per_pass(g):
    for name in ("a", "b", "c"):
        run_id = _post(g, name)
        _cancel(g, run_id)
    assert (
        clear_expired_app_runs(g.db, g.store, now=datetime.now(UTC) + timedelta(days=31), limit=2)
        == 2
    )


# --------------------------------------------------------------------------- #
# Cost
# --------------------------------------------------------------------------- #
CLAUDE_USAGE = {
    "input_tokens": 1_000,
    "output_tokens": 500,
    "cache_read_input_tokens": 10_000,
    "cache_creation_input_tokens": 2_000,
}
CODEX_USAGE = {
    "input_tokens": 1_000_000,
    "cached_input_tokens": 400_000,
    "output_tokens": 100_000,
    "reasoning_output_tokens": 50_000,
}


def _done(g: Any, name: str, usage: dict[str, int] | None) -> str:
    g.engine.reply = g.engine.ok()
    g.engine.reply.usage = usage
    run_id = _post(g, name)
    _run(g, run_id)
    _settle(g)
    assert _get(g, run_id)["status"] == "completed"
    return run_id


def _app_summary(g: Any) -> dict[str, Any]:
    response = g.api.get("/api/app-runs/counts", headers={"Authorization": f"Bearer {OWNER}"})
    assert response.status_code == 200, response.text
    (app,) = response.json()["apps"]
    return app


def _cost(g: Any) -> tuple[float | None, int]:
    app = _app_summary(g)
    return app["estimated_cost_usd_30d"], app["unpriced_runs_30d"]


def test_the_cost_of_claude_runs_counts_cache_writes_and_reads(g):
    _done(g, "a", CLAUDE_USAGE)
    _done(g, "b", CLAUDE_USAGE)
    # sonnet per million: input 3, output 15, cache write 3.75, cache read 0.30
    assert _cost(g) == (pytest.approx(0.042), 0)
    app = _app_summary(g)
    assert (app["app"], app["waiting"], app["running"]) == ("digest", 0, 0)


def test_codex_cached_input_is_not_counted_twice(g):
    run_id = _done(g, "a", CODEX_USAGE)
    _sql(
        g,
        "UPDATE inference_runs SET backend = 'codex', model_used = 'gpt-6-luna' WHERE run_id = ?",
        run_id,
    )
    # 600,000 at 0.10, 400,000 cached at 0.01, 100,000 output at 0.50 per million
    assert _cost(g) == (pytest.approx(0.114), 0)


def test_a_run_without_a_price_or_usage_is_counted_and_never_costs_zero(g):
    run_id = _done(g, "unknown", CLAUDE_USAGE)
    _sql(g, "UPDATE inference_runs SET model_used = 'mystery-1' WHERE run_id = ?", run_id)
    _done(g, "silent", None)
    _done(g, "partial", {"input_tokens": 5})
    assert _cost(g) == (None, 3)
    _done(g, "priced", CLAUDE_USAGE)
    assert _cost(g) == (pytest.approx(0.021), 3)


def test_a_lost_attempts_usage_is_in_the_cost_of_the_failed_run(g):
    run_id = _post(g)
    for _attempt in (1, 2):
        token = _start(g, run_id)
        reply = _Reply(error="recovery_required", usage=CLAUDE_USAGE)
        _report(g, run_id, token, app_result("recovery_required", reply=reply))
        _settle(g)
    # No served model is kept for a failed run: the requested one is priced.
    assert (_get(g, run_id)["status"], _cost(g)) == ("failed", (pytest.approx(0.042), 0))


def test_an_open_run_has_no_cost_and_an_old_one_leaves_the_sum(g):
    run_id = _done(g, "a", CLAUDE_USAGE)
    _post(g, "open")
    assert _clear(g, 31) == 1
    assert _cost(g) == (pytest.approx(0.021), 0)
    assert _app_summary(g)["waiting"] == 1
    _sql(g, "UPDATE inference_runs SET completed_at = ? WHERE run_id = ?", _ago(days=31), run_id)
    assert _cost(g) == (None, 0)
