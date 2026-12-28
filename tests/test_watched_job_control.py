"""[A127] Controller side of cancel, time limit and live output."""

from __future__ import annotations

import json
import sqlite3
from itertools import permutations
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from config import config
from src.control import db as db_module
from src.control import task_server
from src.control import turn_admission as ta
from src.control.db import MeshDB
from src.control.turn_queue import (
    OwnershipConflictError,
    TurnNotFoundError,
)
from tests.test_turn_queue_4d import _env, _kind, _process
from tests.test_turn_queue_producer1 import _no_cli_spawn  # noqa: F401

OWNER = ("sess-1", "worker-a")
AUTH = {"Authorization": "Bearer control-test"}


@pytest.fixture(autouse=True)
def allowance(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ta, "ALLOWANCE", ta.SharedWaitingAllowance())


def _worker(db: MeshDB, **live_state: Any) -> None:
    """Set what the worker advertises, keeping its turn-queue capability."""
    with db._write() as conn:
        row = conn.execute("SELECT live_state FROM nodes WHERE node_id='worker-a'").fetchone()
        state = {**json.loads(row["live_state"] or "{}"), "job_control": None, **live_state}
        conn.execute(
            "UPDATE nodes SET live_state = ? WHERE node_id = 'worker-a'", (json.dumps(state),)
        )


def _job(db: MeshDB, job_id: str = "job_x", **extra: Any) -> None:
    db.register_job(
        job_id=job_id,
        session_id="sess-1",
        node_id="worker-a",
        label="long build",
        command="make",
        notify_agent=True,
        strict=True,
        **extra,
    )


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[MeshDB, Any]:
    db, orch = _env(tmp_path, monkeypatch)
    _worker(db, job_control=True)
    return db, orch


@pytest.fixture
def server(env, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setattr(task_server, "get_db", lambda: env[0])
    monkeypatch.setattr(config.mesh, "worker_token", "control-test")
    monkeypatch.setattr(task_server, "_nudge_job_node", Mock())
    return TestClient(task_server.app)


def test_cancel_is_a_request_that_the_worker_settles(env, server) -> None:
    db, orch = env
    _job(db)
    body = {"session_id": "sess-1", "node_id": "worker-a"}
    answer = server.post("/jobs/job_x/cancel", headers=AUTH, json=body)
    assert answer.status_code == 200 and answer.json()["cancel_requested"] is True
    task_server._nudge_job_node.assert_called_once_with("worker-a")
    row = db.get_job("job_x")
    assert row["status"] == "running" and row["cancel_requested_at"]
    listed = server.get("/jobs?node_id=worker-a&status=running", headers=AUTH).json()
    assert listed[0]["cancel_requested_at"]
    done = {"node_id": "worker-a", "status": "cancelled", "exit_code": -15, "tail": "bye"}
    assert server.post("/jobs/job_x/done", headers=AUTH, json=done).status_code == 200
    row = db.get_job("job_x")
    assert (row["status"], row["exit_code"], row["tail"]) == ("cancelled", -15, "bye")
    _process(orch, row)
    _process(orch, row)
    assert len(_kind(db, "watched_job")) == 1
    assert "cancelled" in _kind(db, "watched_job")[0]["prompt"]


@pytest.mark.parametrize("identity", [("other", "worker-a"), ("sess-1", "other")])
def test_another_session_cannot_cancel(env, server, identity) -> None:
    db, _ = env
    _job(db)
    body = {"session_id": identity[0], "node_id": identity[1]}
    assert server.post("/jobs/job_x/cancel", headers=AUTH, json=body).status_code == 403
    assert db.get_job("job_x")["cancel_requested_at"] is None


@pytest.mark.parametrize(
    "path,body,status",
    [
        ("/jobs/job_x/cancel", {"session_id": "sess-1"}, 422),
        ("/jobs/job_x/cancel", {"session_id": "sess-1", "node_id": "x" * 50_000}, 413),
        ("/jobs/bad.id/cancel", {"session_id": "sess-1", "node_id": "worker-a"}, 422),
        ("/jobs/job_none/cancel", {"session_id": "sess-1", "node_id": "worker-a"}, 404),
    ],
)
def test_malformed_and_unknown_cancels_are_refused(env, server, path, body, status) -> None:
    assert server.post(path, headers=AUTH, json=body).status_code == status


def test_every_order_of_endings_keeps_the_first_and_wakes_once(tmp_path, monkeypatch) -> None:
    """Exhaustive over the terminal compare-and-set: whoever reports first is the truth."""
    db, orch = _env(tmp_path, monkeypatch)
    _worker(db, job_control=True)
    endings = {
        "done": lambda job: db.complete_job(job, 0, "out"),
        "failed": lambda job: db.fail_job(job, "exit code 1", exit_code=1),
        "lost": lambda job: db.fail_job(job, "gone", status="lost"),
        "cancelled": lambda job: db.fail_job(job, "out", status="cancelled", exit_code=-15),
        "timed_out": lambda job: db.fail_job(job, "out", status="timed_out", exit_code=-15),
    }
    for number, order in enumerate(permutations(endings, 2)):
        job = f"job_{number}"
        _job(db, job)
        db.request_job_cancel(job, owner=OWNER)
        for ending in order:
            endings[ending](job)
        assert db.request_job_cancel(job, owner=OWNER)["cancel_requested"] is False
        assert db.get_job(job)["status"] == order[0]
        _process(orch, db.get_job(job))
        wakes = [w for w in _kind(db, "watched_job") if w["idempotency_key"] == f"watched:{job}"]
        assert len(wakes) == 1


@pytest.mark.parametrize("status", ["cancelled", "timed_out"])
def test_new_endings_reach_every_reader(env, status, monkeypatch) -> None:
    from src.control import transcript
    from src.control.session_timeline import build_session_timeline

    db, _ = env
    _job(db)
    db.fail_job("job_x", "partial output", status=status, exit_code=-15)
    assert db.stage_local_job_completions() == 1
    assert db.pending_job_completions() == ["job_x"]
    assert [j["status"] for j in db.job_completion_page()["jobs"]] == [status]
    monkeypatch.setattr(db_module, "_db_instance", db)
    notices = [
        t for t in transcript.get_transcript(Path("."), Path("."), "sess-1") if t.get("kind")
    ]
    assert status.replace("_", " ") in notices[0]["result"] and notices[0]["success"] is False
    timeline = build_session_timeline(db=db, telemetry_store=None, session_id="sess-1")
    assert [item.status for item in timeline.items if item.kind == "job_state"] == [status]
    result = db.consume_job_result("job_x", *OWNER)
    assert (result["status"], result["consumed"]) == (status, True)


def test_live_output_is_readable_and_consumes_nothing(env, server) -> None:
    db, _ = env
    _job(db)
    probe = {"node_id": "worker-a", "tail": "step 1"}
    assert server.post("/jobs/job_x/probe", headers=AUTH, json=probe).status_code == 200
    server.post("/jobs/job_x/probe", headers=AUTH, json={"node_id": "worker-a"})  # unchanged
    body = {"session_id": "sess-1", "node_id": "worker-a"}
    result = server.post("/jobs/job_x/result", headers=AUTH, json=body).json()
    assert (result["status"], result["tail"], result["consumed"]) == ("running", "step 1", False)
    assert db.get_job_completion("job_x") is None
    huge = {"node_id": "worker-a", "tail": "x" * 8001}
    assert server.post("/jobs/job_x/probe", headers=AUTH, json=huge).status_code == 422


@pytest.mark.parametrize("live_state", [{}, {"job_control": "yes"}])
def test_older_worker_refuses_readably_and_nothing_changes(env, server, live_state) -> None:
    db, _ = env
    _worker(db, **live_state)
    _job(db)
    body = {"session_id": "sess-1", "node_id": "worker-a"}
    answer = server.post("/jobs/job_x/cancel", headers=AUTH, json=body)
    assert answer.status_code == 409
    assert "needs an update and a restart" in answer.json()["detail"]["message"]
    assert db.get_job("job_x")["cancel_requested_at"] is None
    limited = {"node_id": "worker-a", "label": "l", "command": "make", "timeout_sec": 60}
    answer = server.post("/jobs", headers=AUTH, json=limited)
    assert answer.status_code == 409
    assert answer.json()["detail"]["reason"] == "carrier_upgrade_required"
    assert [job["id"] for job in db.list_jobs()] == ["job_x"]


def test_time_limit_is_stored_for_the_worker(env, server) -> None:
    db, _ = env
    body = {"node_id": "worker-a", "label": "l", "command": "make", "timeout_sec": 60}
    job = server.post("/jobs", headers=AUTH, json=body).json()["job"]
    assert job["timeout_sec"] == 60
    for bad in (0, -1, 7 * 86400 + 1):
        answer = server.post("/jobs", headers=AUTH, json={**body, "timeout_sec": bad})
        assert answer.status_code == 422


def test_operator_cancels_any_job_but_not_an_attached_process(env) -> None:
    db, _ = env
    _job(db)
    assert db.request_job_cancel("job_x", owner=None)["cancel_requested"] is True
    first = db.get_job("job_x")["cancel_requested_at"]
    db.request_job_cancel("job_x", owner=None)
    assert db.get_job("job_x")["cancel_requested_at"] == first
    db.register_job("job_att", "worker-a", "attached", attach_pid=4242, strict=True)
    with pytest.raises(OwnershipConflictError):
        db.request_job_cancel("job_att", owner=None)
    with pytest.raises(TurnNotFoundError):
        db.request_job_cancel("job_none", owner=None)


def test_cancel_endpoint_of_the_control_api(env, monkeypatch: pytest.MonkeyPatch) -> None:
    from src.control import control_api
    from src.control.routes import monitoring

    db, orch = env
    _job(db)
    monkeypatch.setattr(control_api, "_db", lambda: db)
    nudge = Mock()
    monkeypatch.setattr(monitoring, "nudge_node_direct", nudge)
    monkeypatch.setattr(config.mesh, "dashboard_token", "operator")
    client = TestClient(control_api.build_control_api(orch))
    assert client.post("/api/jobs/job_x/cancel").status_code == 401
    headers = {"Authorization": "Bearer operator"}
    answer = client.post("/api/jobs/job_x/cancel", headers=headers)
    assert answer.status_code == 200 and answer.json()["cancel_requested"] is True
    nudge.assert_called_once_with("worker-a", db)
    assert client.post("/api/jobs/job_none/cancel", headers=headers).status_code == 404
    monkeypatch.setattr(db, "request_job_cancel", Mock(side_effect=sqlite3.OperationalError))
    assert client.post("/api/jobs/job_x/cancel", headers=headers).status_code == 503


def test_agent_tool_cancels_with_the_callers_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    from scripts import mcp_jobs

    monkeypatch.setenv("AI_TEAM_SESSION_ID", "current")
    monkeypatch.setenv("WORKER_NODE_ID", "worker-a")
    answer = {"job_id": "job_1", "status": "running", "cancel_requested": True}
    post = Mock(return_value=answer)
    monkeypatch.setattr(mcp_jobs, "_post_job", post)
    assert "Stopping job_1" in mcp_jobs._cancel_job({"job_id": "job_1"})
    post.assert_called_once_with(
        {"session_id": "current", "node_id": "worker-a"}, "/jobs/job_1/cancel"
    )
    answer.update(status="done", cancel_requested=False)
    assert "already ended as `done`" in mcp_jobs._cancel_job({"job_id": "job_1"})
    with pytest.raises(ValueError, match="timeout_sec"):
        mcp_jobs._watch_job({"command": "x", "label": "x", "timeout_sec": 0})
