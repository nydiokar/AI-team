"""[A115 / #384] Mesh identity of sessions sharing one OpenCode server.

The broker, its socket, the peer check, the backend's turn registry, the control API's
credential check and managed admission are real. OpenCode itself is stood in for by an
MCP client that stamps calls the way 2.6.7 was observed to on 2026-12-27.
"""

import http.client
import json
import os
import subprocess
import sys
import threading
from typing import Any
from urllib.parse import urlsplit

import pytest

from src.backends import opencode_mesh
from src.backends.opencode import OpenCodeServerBackend, _ManagedTurn
from src.backends.opencode_v2 import SESSION_RULES
from src.control import agent_sender
from src.control.turn_queue import OwnershipConflictError
from src.core.interfaces import Session, SessionStatus
from tests.test_turn_queue_producer1 import _no_cli_spawn  # noqa: F401 — autouse guard
from tests.test_turn_queue_sender import OUT, SOLO, WRK, _agent_rows, _cap, _mk_world


class _Alive:
    def __init__(self, pid: int) -> None:
        self.pid = pid

    def poll(self) -> None:
        return None


@pytest.fixture
def backend(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENCODE_V2_DATA_HOME", str(tmp_path / "oc"))
    monkeypatch.setenv("DASHBOARD_URL", "http://gw")
    made = OpenCodeServerBackend()
    made._procs["store"] = _Alive(os.getpid())  # this test process plays the server
    yield made
    made._mesh_tools.stop()


def _run(backend: Any, session_id: str, native_id: str, phase: str = "submitted") -> _ManagedTurn:
    entry = _ManagedTurn(
        turn_uuid=f"uuid-{native_id}", session_id=session_id, oc_session_id=native_id, phase=phase
    )
    backend._managed[entry.turn_uuid] = entry
    return entry


def _rpc(url: str, body: Any, path: str | None = None) -> tuple[int, Any]:
    at = urlsplit(url)
    conn = http.client.HTTPConnection(at.hostname, at.port, timeout=10)
    try:
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        conn.request("POST", path or at.path, raw, {"Content-Type": "application/json"})
        reply = conn.getresponse()
        text = reply.read()
        return reply.status, json.loads(text) if text else None
    finally:
        conn.close()


def _tool(url: str, native_id: str | None, name: str, args: dict[str, Any]) -> tuple[bool, str]:
    params: dict[str, Any] = {"name": name, "arguments": args}
    if native_id is not None:
        params["_meta"] = {"ai.opencode/sessionID": native_id, "progressToken": 1}
    status, reply = _rpc(url, {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": params})
    assert status == 200
    return not reply["result"]["isError"], reply["result"]["content"][0]["text"]


def _send_args(op: str, target: str = OUT, body: str = "hi") -> dict[str, str]:
    return {"target_session_id": target, "body": body, "operation_id": op}


def test_neighbours_on_one_server_each_act_as_themselves(tmp_path, monkeypatch, backend):
    w = _mk_world(tmp_path, monkeypatch)

    def via_api(req: Any, _timeout: float) -> tuple[int, bytes]:
        resp = w.api.request(
            req.get_method(),
            req.full_url.removeprefix("http://gw"),
            content=req.data,
            headers=dict(req.header_items()),
        )
        return resp.status_code, resp.content

    monkeypatch.setattr(agent_sender, "_http_response", via_api)
    assert backend.provision_sender_capability(SOLO, _cap(w, "solo-t", SOLO))
    assert backend.provision_sender_capability(WRK, _cap(w, "wrk-t", WRK))
    _run(backend, SOLO, "ses_solo")
    _run(backend, WRK, "ses_wrk")
    url = backend._mesh_tools.start()

    ok, page = _tool(url, "ses_solo", "discover_peers", {})
    assert ok and SOLO not in {p["session_id"] for p in json.loads(page)["peers"]}
    ok, page = _tool(url, "ses_wrk", "discover_peers", {})
    assert ok and WRK not in {p["session_id"] for p in json.loads(page)["peers"]}
    assert _tool(url, "ses_solo", "send_instruction", _send_args("a"))[0]
    assert _tool(url, "ses_wrk", "send_instruction", _send_args("a"))[0]
    assert [r["sender_session_id"] for r in _agent_rows(w.db, OUT)] == [SOLO, WRK]

    # The model controls arguments, never the stamp.
    forged = {**_send_args("b"), "_meta": {"ai.opencode/sessionID": "ses_wrk"}}
    assert not _tool(url, "ses_solo", "send_instruction", forged)[0]
    assert len(_agent_rows(w.db, OUT)) == 2


@pytest.fixture
def calls(monkeypatch):
    seen: list[str | None] = []

    def record(_name: str, credential: str | None, _url: str, _args: Any) -> tuple[bool, str]:
        seen.append(credential)
        return True, "ok"

    monkeypatch.setattr(agent_sender, "call_tool", record)
    return seen


def test_identity_follows_the_active_turn_only(backend, calls):
    url = backend._mesh_tools.start()
    backend.provision_sender_capability("gw-1", "cred-1")
    backend.provision_sender_capability("gw-2", "cred-2")
    turn = _run(backend, "gw-1", "ses_1")
    assert _tool(url, "ses_1", "discover_peers", {})[0] and calls == ["cred-1"]

    for unknown in (None, "", "ses_2", "ses_child", "gw-1"):
        assert not _tool(url, unknown, "discover_peers", {})[0], unknown
    for phase in ("reserved", "held"):
        turn.phase = phase
        assert not _tool(url, "ses_1", "discover_peers", {})[0], phase
    assert calls == ["cred-1"]

    # Resumed as a new turn of the same native session, after a rotation.
    backend._managed.clear()
    assert not _tool(url, "ses_1", "discover_peers", {})[0]
    backend.provision_sender_capability("gw-1", "cred-1b")
    _run(backend, "gw-1", "ses_1")
    assert _tool(url, "ses_1", "discover_peers", {})[0] and calls[-1] == "cred-1b"

    backend.provision_sender_capability("gw-1", None)
    assert not _tool(url, "ses_1", "discover_peers", {})[0]


def test_closing_a_session_drops_its_credential(backend, calls):
    backend.provision_sender_capability("gw-1", "cred-1")
    _run(backend, "gw-1", "ses_1")
    backend.close(
        Session(
            session_id="gw-1",
            backend="opencode-server",
            repo_path="/tmp",
            status=SessionStatus.IDLE,
            created_at="",
            updated_at="",
        )
    )
    assert not _tool(backend._mesh_tools.start(), "ses_1", "discover_peers", {})[0]


def test_only_the_opencode_server_process_may_call(backend, calls):
    """A shell started by one session cannot claim its neighbour's native id."""
    url = backend._mesh_tools.start()
    backend.provision_sender_capability("gw-1", "cred-1")
    _run(backend, "gw-1", "ses_1")
    call = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": "discover_peers",
            "arguments": {},
            "_meta": {"ai.opencode/sessionID": "ses_1"},
        },
    }
    script = (
        "import sys, urllib.request, urllib.error\n"
        "req = urllib.request.Request(sys.argv[1], data=sys.argv[2].encode())\n"
        "try:\n    print(urllib.request.urlopen(req, timeout=10).status)\n"
        "except urllib.error.HTTPError as e:\n    print(e.code)\n"
    )
    child = subprocess.run(
        [sys.executable, "-c", script, url, json.dumps(call)],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    assert child.stdout.strip() == "403" and calls == []
    assert _tool(url, "ses_1", "discover_peers", {})[0]


def test_nothing_secret_reaches_the_shared_server(backend, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", "/nonexistent/share")
    backend.provision_sender_capability("gw-1", "cred-secret")
    env = {"OPENCODE_CONFIG_CONTENT": json.dumps({"mcp": {"servers": {"mine": {"type": "local"}}}})}
    with backend._native_launch_options(env):
        pass
    assert "cred-secret" not in json.dumps(env)
    servers = json.loads(env["OPENCODE_CONFIG_CONTENT"])["mcp"]["servers"]
    assert set(servers) == {"mine", "ai_team_sender"}  # the operator's config survives
    assert "headers" not in servers["ai_team_sender"]
    assert servers["ai_team_sender"]["url"].startswith("http://127.0.0.1:")


def test_malformed_and_excess_requests_are_bounded(backend, monkeypatch):
    url = backend._mesh_tools.start()
    assert _rpc(url, b"not json")[0] == 400
    assert _rpc(url, [1])[0] == 400
    assert _rpc(url, b"x" * (opencode_mesh.MAX_BODY_BYTES + 1))[0] == 413
    assert _rpc(url, {}, path="/other")[0] == 404
    assert _rpc(url, {"jsonrpc": "2.0", "method": "notifications/initialized"})[0] == 202
    listed = _rpc(url, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})[1]["result"]["tools"]
    assert [t["name"] for t in listed] == [t.name for t in agent_sender.TOOLS]
    unknown = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "rm"}}
    assert _rpc(url, unknown)[1]["error"]["code"] == -32601

    backend.provision_sender_capability("gw-1", "cred-1")
    _run(backend, "gw-1", "ses_1")
    release, entered = threading.Event(), threading.Semaphore(0)

    def slow(*_a: Any) -> tuple[bool, str]:
        entered.release()
        release.wait(20)
        return True, "ok"

    monkeypatch.setattr(agent_sender, "call_tool", slow)
    threads = [
        threading.Thread(target=_tool, args=(url, "ses_1", "discover_peers", {}))
        for _ in range(opencode_mesh.MAX_CONCURRENT_CALLS)
    ]
    for t in threads:
        t.start()
    for _ in threads:
        assert entered.acquire(timeout=20)
    ok, text = _tool(url, "ses_1", "discover_peers", {})
    release.set()
    for t in threads:
        t.join(20)
    assert not ok and "too many" in text


def test_the_endpoint_survives_a_server_restart(backend, calls):
    first = backend._mesh_tools.start()
    assert backend._mesh_tools.start() == first
    backend._mesh_tools.stop()
    backend.provision_sender_capability("gw-1", "cred-1")
    _run(backend, "gw-1", "ses_1")
    assert _tool(backend._mesh_tools.start(), "ses_1", "discover_peers", {})[0]


# OpenCode 2.6.7 offers every session built-in tools that act on any other one. ------ #


class _Native:
    """The native routes a turn's preparation uses, with scripted MCP statuses."""

    def __init__(self, statuses: list[str], patch_error: str | None = None) -> None:
        self.statuses, self.patch_error = statuses, patch_error
        self.patched: list[Any] = []

    def __call__(self, _key: str, method: str, path: str, body: Any = None, **_: Any) -> Any:
        if method == "PATCH":
            self.patched.append((path, body))
            return ({}, self.patch_error)
        if path.startswith("/api/mcp?"):
            status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
            servers = [{"name": "jobs", "status": {"status": "connected"}}]
            servers.append({"name": "ai_team_sender", "status": {"status": status}})
            return ({"data": servers}, None)
        assert path.endswith("/inbox")
        return ({"data": []}, None)


def _prepare(backend: Any, native: _Native, monkeypatch: Any, rules: Any = None) -> None:
    monkeypatch.setattr(backend, "_http", native)
    monkeypatch.setattr(backend, "_MESH_READY_SEC", 1.0)
    entry = _run(backend, SOLO, "ses_a", "reserved")
    entry.repo_path, entry.target_rules = "/repo", rules
    session = Session(
        session_id=SOLO,
        backend="opencode-server",
        repo_path="/repo",
        status=SessionStatus.IDLE,
        created_at="",
        updated_at="",
    )
    monkeypatch.setattr(backend, "_native_model", lambda _s: None)
    backend._prepare_native_turn(entry, session)


def test_no_turn_runs_with_tools_that_reach_a_neighbour(backend, monkeypatch):
    denied = {r["action"] for r in SESSION_RULES if r["effect"] == "deny"}
    assert {"opencode_session_prompt", "automation_update", "opencode_session_create"} <= denied

    native = _Native(["connected"])
    _prepare(backend, native, monkeypatch)  # also a session older than the rules
    assert native.patched == [("/api/session/ses_a", {"permissions": SESSION_RULES})]

    native = _Native(["connected"])
    _prepare(backend, native, monkeypatch, rules=SESSION_RULES)
    assert native.patched == []

    with pytest.raises(OwnershipConflictError):  # never run without them
        _prepare(backend, _Native(["connected"], "HTTP 500 x"), monkeypatch)


def test_a_turn_waits_for_its_mesh_tools_but_never_depends_on_them(backend, monkeypatch):
    native = _Native(["pending", "pending", "connected"])
    _prepare(backend, native, monkeypatch, rules=SESSION_RULES)
    assert native.statuses == ["connected"]
    _prepare(backend, _Native(["failed"]), monkeypatch, rules=SESSION_RULES)
    _prepare(backend, _Native(["pending"]), monkeypatch, rules=SESSION_RULES)  # times out


def test_mesh_tools_answer_while_another_server_is_starting(backend, calls):
    backend.provision_sender_capability(SOLO, "cred")
    _run(backend, SOLO, "ses_a")
    url = backend._mesh_tools.start()
    with backend._lock:  # held for a whole server start
        assert _tool(url, "ses_a", "discover_peers", {})[0]
