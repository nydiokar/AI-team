"""[#374] A Manager session gets its Case tools from the gateway, and proves it.

HERMETIC: a scripted app-server subprocess stands in for Codex and a scripted client for
the Claude CLI; the worker/task-server/DB round trip is the real one.

  1. No ``manager`` entry in the CLI configuration is needed, on either backend.
  2. A turn that needs the tools is never submitted without them. It stays queued with a
     reason naming carrier, tool and recovery, and recovers without operator action.
  3. A regular session or a worker never gets the Manager surface.
"""

from __future__ import annotations

import asyncio
import json
import threading
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

import src.control.task_server as ts
import src.worker.agent as agent_mod
from src.backends import claude_driver as cd
from src.backends import manager_mcp
from src.backends.claude_code import ClaudeCodeBackend
from src.backends.manager_mcp import ManagerToolsUnavailableError, required_tools
from src.core.turn_liveness import turn_control
from tests import test_a101_block_state as queue_page
from tests import test_codex_managed_turns, test_turn_queue_carrier_integration
from tests.test_codex_managed_turns import own, run_turn, session_compaction
from tests.test_turn_queue_backend_conflict import _Conflict
from tests.test_turn_queue_carrier_integration import (
    _ClientHTTP,
    _FakeBackend,
    _row,
    _run_one,
    _seed_turn,
    _worker,
)

h = test_codex_managed_turns.h  # fixtures
db = test_turn_queue_carrier_integration.db

MANAGER_TOOLS: list[str] = list(required_tools("manager"))
PREFIX = "mcp_servers.manager."


def _manager(harness: Any, native: str = "", role: str | None = "manager") -> Any:
    session = harness.session(native=native)
    session.case_role = role
    return session


def _attached(harness: Any) -> list[dict[str, Any]]:
    """Manager server settings of each thread attach, in order."""
    return [
        {
            name.removeprefix(PREFIX): value
            for name, value in r["params"]["config"].items()
            if name.startswith(PREFIX)
        }
        for r in harness.requests()
        if r["method"] in ("thread/start", "thread/resume")
    ]


def _register_globally(harness: Any, extra: str = "") -> None:
    harness.home.mkdir(exist_ok=True)
    (harness.home / "config.toml").write_text(
        '[mcp_servers.manager]\ncommand = "stale-python"\nargs = ["gone.py"]\n' + extra
    )


# --------------------------------------------------------------------------- #
# Shared definition and check
# --------------------------------------------------------------------------- #
def test_required_tools_are_the_ones_the_server_advertises():
    from scripts import mcp_manager

    advertised = {tool["name"] for tool in mcp_manager._TOOLS}
    assert set(MANAGER_TOOLS) | set(required_tools("worker")) == advertised
    assert "dispatch_worker" in MANAGER_TOOLS
    assert required_tools("worker") == ("submit_case_evidence",)


def test_registered_env_never_supplies_identity_or_authority():
    server = manager_mcp.manager_server(
        "sess-1",
        None,
        base_env={
            "DASHBOARD_URL": "http://gw",
            "SESSION_ID": "other",
            "AI_TEAM_CASE_CAPABILITY": "stale",
            "AI_TEAM_CASE_BIRTH_CAPABILITY": "stale",
        },
    )
    assert server["env"] == {
        "DASHBOARD_URL": "http://gw",
        "SESSION_ID": "sess-1",
        "AI_TEAM_SESSION_ID": "sess-1",
    }


@pytest.mark.parametrize(
    ("status", "tools"),
    [("failed", MANAGER_TOOLS), ("connected", ["get_case"]), ("not_configured", [])],
)
def test_refusal_names_carrier_missing_tool_and_recovery_within_the_row_limit(
    monkeypatch, status, tools
):
    monkeypatch.setenv("WORKER_NODE_ID", "kanebra")
    with pytest.raises(ManagerToolsUnavailableError) as refused:
        manager_mcp.require_manager_tools(
            "manager", session_id="s", status=status, tools=tools, error="x" * 5000
        )
    text = str(refused.value)
    assert text.startswith("manager_tools_unavailable: carrier=kanebra ")
    assert f"status={status}" in text and "recovery:" in text and "retried" in text
    assert len(f"backend_conflict: {text}") <= 500, "blocked_reason is cut at 500"
    if not tools:
        assert "missing=dispatch_worker,list_nodes," in text


# --------------------------------------------------------------------------- #
# Codex
# --------------------------------------------------------------------------- #
def test_codex_manager_needs_no_registration(h):
    h.ctl(mcp_tools=MANAGER_TOOLS)
    result = run_turn(h.backend, _manager(h), "go", own())
    assert result.success, result.errors
    [server] = _attached(h)
    assert server["args"][0].endswith("mcp_manager.py") and server["enabled"] is True
    assert server["env"] == {"SESSION_ID": "sess-1", "AI_TEAM_SESSION_ID": "sess-1"}
    assert "WORKER_TOKEN" in server["env_vars"], "credentials are forwarded by name only"
    assert "enabled_tools" not in server


def test_codex_first_turn_without_tools_is_refused_and_retry_starts_a_new_thread(h):
    h.ctl(mcp_status="failed", mcp_error="MCP startup failed: No such file")
    refused = run_turn(h.backend, _manager(h), "go", own(turn_uuid="uuid-first"))
    assert refused.error_class == "managed_conflict"
    assert refused.errors[0].startswith("manager_tools_unavailable: ")
    assert "No such file" in refused.errors[0]
    assert h.requests("turn/start") == []
    assert len(h.requests("thread/archive")) == 1, "the unused thread is not left running"

    h.ctl(mcp_tools=MANAGER_TOOLS)
    retried = run_turn(h.backend, _manager(h), "go", own(turn_uuid="uuid-first"))
    assert retried.success, retried.errors
    assert len(h.requests("thread/start")) == 2 and h.requests("thread/resume") == []
    assert len(h.requests("turn/start")) == 1


def test_codex_server_that_died_is_noticed_despite_cached_tools_and_restarted(h):
    h.ctl(mcp_tools=MANAGER_TOOLS)
    first = run_turn(h.backend, _manager(h), "one", own())
    native = first.backend_session_id
    h.ctl(mcp_tools=MANAGER_TOOLS, mcp_status="failed")
    refused = run_turn(h.backend, _manager(h, native), "two", own(turn_uuid="uuid-two"))
    assert refused.error_class == "managed_conflict"
    h.ctl(mcp_tools=MANAGER_TOOLS)
    healed = run_turn(h.backend, _manager(h, native), "two", own(turn_uuid="uuid-two"))
    assert healed.success and healed.backend_session_id == native
    assert len(h.requests("thread/resume")) == 1


def test_codex_persisted_session_gains_tools_with_a_case_and_keeps_them_between_cases(h):
    h.ctl(mcp_tools=MANAGER_TOOLS)
    native = run_turn(h.backend, _manager(h, role=None), "chat", own()).backend_session_id
    assert run_turn(h.backend, _manager(h, native), "case", own()).success
    # Closing the Case clears the role; the session opens the next one itself.
    assert run_turn(h.backend, _manager(h, native, role=None), "next", own()).success
    before, after = _attached(h)
    assert before == {} and after["enabled"] is True, "one re-attach, none on Case close"
    # Joining another Case as a worker ends it.
    _register_globally(h)
    assert run_turn(h.backend, _manager(h, native, role="worker"), "work", own()).success
    assert _attached(h)[-1] == {"enabled": False}


@pytest.mark.parametrize("role", [None, "worker"])
def test_codex_registered_server_is_off_for_everyone_else(h, role):
    _register_globally(h)
    assert run_turn(h.backend, _manager(h, role=role), "hi", own()).success
    assert _attached(h) == [{"enabled": False}]
    assert h.requests("mcpServerStatus/list") == []


def test_codex_registered_entry_cannot_break_a_manager(h):
    _register_globally(
        h, 'enabled = false\n[mcp_servers.manager.env]\nDASHBOARD_URL = "http://gw"\n'
    )
    h.ctl(mcp_tools=MANAGER_TOOLS)
    assert run_turn(h.backend, _manager(h), "go", own()).success
    [server] = _attached(h)
    assert server["command"] != "stale-python" and server["enabled"] is True
    assert server["env"]["DASHBOARD_URL"] == "http://gw"


def test_codex_case_worker_gets_the_submission_tool_only(h):
    assert h.backend.provision_case_capability("sess-1", "assignment-token") is True
    assert run_turn(h.backend, _manager(h, role="worker"), "work", own()).success
    [server] = _attached(h)
    assert server["enabled_tools"] == ["submit_case_evidence"]
    assert server["env"]["AI_TEAM_CASE_CAPABILITY"] == "assignment-token"
    assert "AI_TEAM_CASE_BIRTH_CAPABILITY" not in server["env"]


def test_codex_compaction_does_not_depend_on_the_tools(h):
    h.ctl(mcp_tools=MANAGER_TOOLS)
    native = run_turn(h.backend, _manager(h), "go", own()).backend_session_id
    h.ctl(mcp_status="failed")
    assert session_compaction(h.backend, _manager(h, native), own(turn_uuid="uuid-c")).success


# --------------------------------------------------------------------------- #
# Claude
# --------------------------------------------------------------------------- #
class _Client:
    """The two SDK calls the check relies on; reports are consumed in order."""

    def __init__(self, *reports: dict[str, Any] | None) -> None:
        self.reports = list(reports)

    async def get_mcp_status(self) -> dict[str, Any]:
        report = self.reports.pop(0) if len(self.reports) > 1 else self.reports[0]
        return {"mcpServers": [{"name": "manager", **report}] if report else []}


CONNECTED: dict[str, Any] = {
    "status": "connected",
    "tools": [{"name": name} for name in MANAGER_TOOLS],
}


@pytest.fixture
def claude(tmp_path, monkeypatch):
    """A driver whose processes run a real loop on scripted clients, one per boot."""
    monkeypatch.setattr(cd.Path, "home", staticmethod(lambda: tmp_path))
    clients: list[_Client] = []
    booted: list[Any] = []
    sent: list[Any] = []

    def start(self: Any) -> None:
        self._client = clients.pop(0)
        self._loop = asyncio.new_event_loop()
        threading.Thread(target=self._loop.run_forever, daemon=True).start()
        booted.append(self)

    def send(self: Any, message: str, **_: Any) -> Any:
        self._ever_submitted = True
        self.backend_session_id = "native-1"
        sent.append((self, message))
        return cd.TurnOutcome(output="ok", backend_session_id="native-1", raw_ndjson="")

    monkeypatch.setattr(cd._SDKSession, "start", start)
    monkeypatch.setattr(cd._SDKSession, "send", send)
    monkeypatch.setattr(cd._SDKSession, "close", lambda self: setattr(self, "_closed", True))
    monkeypatch.setattr(cd._SDKSession, "process_identity", lambda self: {})
    yield SimpleNamespace(
        driver=cd.ClaudeSDKClientDriver(), clients=clients, booted=booted, sent=sent
    )
    for session in booted:
        session._loop.call_soon_threadsafe(session._loop.stop)


def _claude_turn(claude: Any, message: str, role: str | None = "manager") -> Any:
    session = SimpleNamespace(
        session_id="m1",
        repo_path="/repo",
        case_role=role,
        role_boot=None,
        effort=None,
        backend_session_id="",
        driver_type="",
        driver_status="",
    )
    return claude.driver.send_turn(session, message, turn=turn_control(f"u-{message}"))


def test_claude_manager_needs_no_registration_and_waits_for_startup(claude):
    claude.clients.append(_Client({"status": "pending"}, CONNECTED))
    assert _claude_turn(claude, "go").success
    server = claude.booted[0]._sdk_options().mcp_servers["manager"]
    assert server["args"][0].endswith("mcp_manager.py")
    assert server["env"]["SESSION_ID"] == "m1"


def test_claude_manager_without_tools_is_refused_before_submission(claude):
    claude.clients.append(_Client({"status": "failed", "error": "ENOENT"}))
    refused = _claude_turn(claude, "go")
    assert refused.error_class == "managed_conflict" and claude.sent == []
    assert refused.errors[0].startswith("manager_tools_unavailable: ")
    assert "ENOENT" in refused.errors[0]
    assert len(claude.booted) == 1, "a new process that fails is not respawned in a loop"
    claude.clients.append(_Client(CONNECTED))
    assert _claude_turn(claude, "go").success, "the queued turn recovers by itself"


def test_claude_unanswered_probe_is_a_refusal(claude):
    class _Broken(_Client):
        async def get_mcp_status(self) -> dict[str, Any]:
            raise Exception("Control request timeout: mcp_status")  # what the SDK raises

    claude.clients.append(_Broken(None))
    refused = _claude_turn(claude, "go")
    assert refused.error_class == "managed_conflict" and claude.sent == []
    assert "status=discovery_failed" in refused.errors[0] and "timeout" in refused.errors[0]


def test_claude_live_session_that_became_a_manager_continues_in_a_new_process(claude):
    claude.clients += [_Client(None), _Client(CONNECTED)]
    assert _claude_turn(claude, "chat", role=None).success
    assert "manager" not in (claude.booted[0]._sdk_options().mcp_servers or {})
    assert _claude_turn(claude, "case").success
    assert len(claude.booted) == 2 and claude.booted[1].resume == "native-1"


def test_claude_live_session_with_working_tools_is_not_restarted(claude):
    claude.clients.append(_Client(CONNECTED))
    assert _claude_turn(claude, "chat", role=None).success
    assert _claude_turn(claude, "case").success
    assert len(claude.booted) == 1


def test_claude_backend_hands_case_authority_to_its_driver():
    backend = ClaudeCodeBackend()
    assert backend.provision_case_capability("m1", "secret", birth=True) is True
    assert backend._driver.current_case_capability("m1") == "secret"
    options = cd._SDKSession(
        "m1", "/repo", None, {}, case_capability="secret", manager_access="manager"
    )._sdk_options()
    assert options.mcp_servers["manager"]["env"]["AI_TEAM_CASE_CAPABILITY"] == "secret"


# --------------------------------------------------------------------------- #
# What the operator sees
# --------------------------------------------------------------------------- #
def test_refused_turn_is_kept_visible_and_backed_off(db, tmp_path, monkeypatch):
    class _NoTools(_Conflict):
        async def __call__(self, *a: Any, **k: Any) -> dict[str, Any]:
            reason = "manager_tools_unavailable: carrier=kanebra server=manager status=failed"
            return {**await super().__call__(*a, **k), "errors": [reason]}

    monkeypatch.setattr(agent_mod, "_execute_task", _NoTools())
    worker = _worker(tmp_path, _ClientHTTP(TestClient(ts.app)))
    _seed_turn(db, "t-m", "sess-m")
    for _ in range(3):
        _run_one(worker, "t-m")
    row = _row(db, "t-m")
    assert row["status"] == "queued" and row["blocked_until"]
    assert row["blocked_reason"].startswith("backend_conflict: manager_tools_unavailable: carrier=")


def test_refused_case_authority_is_not_a_silent_loop(db, tmp_path, monkeypatch):
    backend = _FakeBackend()
    monkeypatch.setattr(agent_mod, "_execute_task", backend)
    worker = _worker(tmp_path, _ClientHTTP(TestClient(ts.app)))
    monkeypatch.setattr(worker, "_provision_case_capability", lambda *_a: False)
    _seed_turn(db, "t-a", "sess-a")
    for _ in range(3):
        _run_one(worker, "t-a")
    row = _row(db, "t-a")
    assert row["status"] == "queued" and row["blocked_until"] and backend.rows == []
    assert "case_capability_unavailable: carrier=" in row["blocked_reason"]


@pytest.mark.parametrize(
    "reason", ["manager_tools_unavailable: carrier=k", "case_capability_unavailable: carrier=k"]
)
def test_queue_page_names_the_hold(tmp_path, reason):
    store = queue_page._db(tmp_path)
    turn = queue_page._enqueue(store, flow_run_id=queue_page.CASE)
    with store._write() as conn:
        conn.execute(
            "UPDATE mesh_tasks SET blocked_until='2099-01-01T00:00:00+00:00', blocked_reason=? "
            "WHERE id=?",
            (f"backend_conflict: {reason}", turn),
        )
    assert queue_page._state(store)["pause_reason"] == "manager_tools"


def test_backend_that_cannot_carry_the_tools_is_refused_before_anything_opens():
    from tests.test_manager_role import _orch

    orch = _orch()  # no session service: creating anything would raise
    result = asyncio.run(orch.invoke_manager("ship X", repo_path="/x", backend="opencode-server"))
    assert result["ok"] is False and result["reason"] == "manager_backend_unsupported"
    assert "Claude or Codex" in json.dumps(result)


def test_refused_manager_backend_reaches_the_caller_with_its_explanation(monkeypatch, tmp_path):
    from src.control import control_api
    from tests.test_manager_role import _orch
    from tests.test_protected_case_api import _StubOrchestrator

    stub = _StubOrchestrator()
    stub.invoke_manager = _orch().invoke_manager
    monkeypatch.setattr(control_api, "_dashboard_token", lambda: "tok")
    monkeypatch.setattr(control_api, "_token_accepted", lambda candidate: candidate == "tok")
    response = TestClient(control_api.build_control_api(stub)).post(
        "/api/manager",
        headers={"Authorization": "Bearer tok", "Idempotency-Key": "manager-backend-374"},
        json={"objective": "x", "repo_path": str(tmp_path), "backend": "opencode-server"},
    )
    assert response.status_code == 422, response.text
    assert response.json()["detail"]["reason"] == "manager_backend_unsupported"
    assert "Claude or Codex" in response.json()["detail"]["detail"]
