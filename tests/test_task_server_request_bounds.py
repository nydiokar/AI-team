"""#452 B8: raw body caps of the task server's small worker routes, and the size
of the largest result a worker can send."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from src.control import db as db_module
from src.control import node_registry, task_server
from src.worker.managed_result_spool import (
    MAX_ENVELOPE_BYTES,
    ManagedResultSpool,
    OversizeResultError,
)
from tests.test_agent_inbox_delivery import _fresh_allowance, _no_cli_spawn  # noqa: F401
from tests.test_delegated_assignment import Harness
from tests.test_ingress_bounds import Body, _call


@pytest.fixture
def server(tmp_path, monkeypatch) -> db_module.MeshDB:
    db = db_module.MeshDB(str(tmp_path / "mesh.db"))
    monkeypatch.setattr(db_module, "get_db", lambda: db)
    monkeypatch.setattr(task_server, "get_db", lambda: db)
    monkeypatch.setattr(node_registry, "_registry", None)
    monkeypatch.setitem(
        task_server.app.dependency_overrides, task_server._require_auth, lambda: None
    )
    return db


def _post(path: str, body: Body) -> tuple[int, bytes]:
    return asyncio.run(_call(task_server.app, path, body))


def _chunks(data: bytes, size: int = 64 * 1024) -> list[bytes]:
    return [data[i : i + size] for i in range(0, len(data), size)]


def _registration(padding: int = 0) -> bytes:
    return json.dumps(
        {
            "node_id": "n1",
            "incarnation_id": "i1",
            "capabilities": {"backends": ["claude"], "projects_root": "p" * padding},
        }
    ).encode()


@pytest.mark.parametrize(
    "path,cap",
    [
        ("/nodes/register", 256 * 1024),
        ("/tasks/t1/claim", 16 * 1024),
        ("/tasks/t1/release", 16 * 1024),
        ("/nodes/deregister", 16 * 1024),
        ("/nodes/sessions/reconcile", 256 * 1024),
        ("/events/activity", 16 * 1024),
        ("/jobs/j1/start", 256 * 1024),
        ("/jobs/j1/probe", 256 * 1024),
        ("/telemetry/batches", task_server._TELEMETRY_BODY_CAP),
    ],
)
def test_chunked_body_over_the_cap_is_refused(server, path: str, cap: int) -> None:
    body = Body(_chunks(b"x" * (cap + 1)))

    status, reply = _post(path, body)

    assert status == 413 and b"payload_too_large" in reply


@pytest.mark.parametrize("path", ["/nodes/register", "/tasks/t1/claim"])
def test_stalled_body_is_given_up(server, path: str) -> None:
    status, reply = _post(path, Body([b'{"node_id":'], then="stall"))

    assert status == 408 and b"body_read_timeout" in reply


def test_registration_and_claim_of_ordinary_size_still_work(server) -> None:
    # Far above the 1.6 KB of repos and 2.8 KB of models a real node sends.
    status, reply = _post("/nodes/register", Body(_chunks(_registration(200 * 1024))))
    assert status == 200, reply
    server.enqueue_task(
        "t1", session_id=None, machine_id="n1", backend="claude", action="noop", payload={}
    )

    status, reply = _post("/tasks/t1/claim", Body([b'{"node_id": "n1"}']))

    assert status == 200, reply
    assert server.get_task("t1")["claimed_by"] == "n1"


def _envelope(token: str, wire_bytes: int) -> dict[str, Any]:
    """A result envelope that serializes, as the worker posts it, to ``wire_bytes``."""
    envelope = {"node_id": "worker-a", "claim_token": token, "success": True, "output": ""}
    envelope["output"] = "x" * (wire_bytes - len(json.dumps(envelope)))
    return envelope


def test_the_largest_result_a_worker_can_send_is_accepted(tmp_path, monkeypatch) -> None:
    h = Harness(tmp_path, monkeypatch)
    assignment_id = h.dispatch()
    h.finish(h.manager, h.manager_claim)
    token, _tool_args = h.start(assignment_id)
    spool = ManagedResultSpool(str(tmp_path / "carrier"))
    largest = _envelope(token, MAX_ENVELOPE_BYTES)

    spool.commit(assignment_id, token, largest)
    with pytest.raises(OversizeResultError):
        spool.commit(assignment_id, token, _envelope(token, MAX_ENVELOPE_BYTES + 1))
    monkeypatch.setitem(
        task_server.app.dependency_overrides, task_server._require_auth, lambda: None
    )
    status, reply = _post(
        f"/tasks/{assignment_id}/result-managed", Body(_chunks(json.dumps(largest).encode()))
    )

    assert status == 200, reply
    assert h.db.get_task(assignment_id)["status"] == "completed"


def test_three_full_fields_of_text_in_any_script_fit_the_workers_own_limit(tmp_path) -> None:
    """500,000 characters each (the default WORKER_MAX_OUTPUT_CHARS) fit as UTF-8.
    Control characters stay six-byte escapes: such a result is cut, its full copy kept."""
    spool = ManagedResultSpool(str(tmp_path))
    fields = ("output", "raw_stdout", "raw_stderr")

    for index, char in enumerate("xж中😀"):
        spool.commit(f"t{index}", "token", dict.fromkeys(fields, char * 500_000))
    with pytest.raises(OversizeResultError):
        spool.commit("t9", "token", dict.fromkeys(fields, "\x01" * 500_000))
