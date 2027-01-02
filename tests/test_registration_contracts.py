"""What is declared is also registered where something at runtime looks it up.

Each check returns the names that are declared and missing, so a test can also remove a
registration and see it reported. Tool grants against advertised tools are covered by
``test_claude_driver_manager_tools.py``, quota providers by ``test_quota_provider_coverage.py``.

The last part starts the Manager's MCP server exactly as a carrier does and uses it against
the real control API over a loopback socket: discovery, credential, identity, registration
and the call. No paid agent, no live gateway.
"""

import ast
import importlib
import inspect
import pkgutil
import socket
import sysconfig
import threading
import time
import tomllib
from collections.abc import Generator, Iterator
from pathlib import Path

import anyio
import httpx
import pytest
import uvicorn
from mcp import ClientSession, MCPError, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import TextContent
from starlette.applications import Starlette
from starlette.routing import Match

import src.backends
from config import config, models
from scripts import mcp_jobs, mcp_manager, setup_mcp
from src import mcp_launchers
from src.backends import claude_role_adapter, registry
from src.backends.manager_mcp import manager_server, require_manager_tools
from src.control import agent_sender, control_api, task_server
from src.control.db import get_db
from src.core import roles
from src.core.interfaces import CodingBackend
from src.orchestrator import TaskOrchestrator
from tests.test_control_api_write import _StubOrchestrator

ROOT: Path = Path(__file__).resolve().parents[1]


# --- backends ---------------------------------------------------------------


def _unregistered_backends() -> set[str]:
    declared: set[type] = set()
    for info in pkgutil.iter_modules(src.backends.__path__, "src.backends."):
        module = importlib.import_module(info.name)
        declared |= {
            value
            for value in vars(module).values()
            if inspect.isclass(value)
            and issubclass(value, CodingBackend)
            and value.__module__ == info.name
            and not inspect.isabstract(value)
        }
    registered = {type(backend) for backend in registry.build_backends().values()}
    return {cls.__name__ for cls in declared - registered}


def test_every_backend_class_is_registered() -> None:
    assert _unregistered_backends() == set()


def test_a_backend_class_left_out_of_the_registry_is_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delitem(registry._FACTORIES, "codex")
    assert _unregistered_backends() == {"CodexBackend"}


def _backends_without_model_policy() -> set[str]:
    return set(registry._FACTORIES) - models._STRICT_BACKENDS - models._ADVISORY_BACKENDS


def test_every_backend_says_how_its_model_names_are_checked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without an entry an unknown model name is passed to the CLI unchecked."""
    assert _backends_without_model_policy() == set()
    assert models._STRICT_BACKENDS.isdisjoint(models._ADVISORY_BACKENDS)
    assert set(registry._FACTORIES) >= registry._MANAGER_BACKENDS
    assert set(registry._FACTORIES).isdisjoint(registry.RETIRED_BACKENDS)
    monkeypatch.setattr(models, "_STRICT_BACKENDS", set())
    assert _backends_without_model_policy() == {"claude"}


# --- roles ------------------------------------------------------------------


def _role_problems() -> set[str]:
    documents = {path.stem for path in (ROOT / "docs/harness/roles").glob("*.md")}
    loaded = {
        role.role_id: role.tool_profile
        for name, load in vars(roles).items()
        if name.startswith("load_") and name.endswith("_role")
        for role in [load()]
    }
    problems = {f"no document: {role}" for role in set(roles.ROLE_TOOL_PROFILES) - documents}
    problems |= {f"document without a role: {name}" for name in documents - set(loaded)}
    for role, profile in roles.ROLE_TOOL_PROFILES.items():
        if loaded.get(role) != profile:
            problems.add(f"loader and tool profile differ: {role}")
        if profile not in claude_role_adapter._PROFILE_TOOLS:
            problems.add(f"profile grants nothing: {profile}")
    return problems


def test_every_role_has_a_document_a_loader_and_a_tool_profile() -> None:
    """A role missing from the map silently gets the Worker's tools."""
    assert _role_problems() == set()


def test_missing_role_registrations_are_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(roles.ROLE_TOOL_PROFILES, "auditor", "auditor_v1")
    monkeypatch.delitem(roles.ROLE_TOOL_PROFILES, roles.MANAGER_ROLE_ID)
    monkeypatch.delattr(roles, "load_worker_role")
    assert _role_problems() == {
        "no document: auditor",
        "loader and tool profile differ: auditor",
        "profile grants nothing: auditor_v1",
        "document without a role: worker",
        "loader and tool profile differ: worker",
    }


# --- tools ------------------------------------------------------------------


def test_manager_tools_and_implementations_are_the_same_set() -> None:
    names = [str(tool["name"]) for tool in mcp_manager._TOOLS]
    assert sorted(names) == sorted(mcp_manager._TOOL_IMPLS)


def test_installed_launchers_start_a_server_that_exists(monkeypatch: pytest.MonkeyPatch) -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    started: list[str] = []
    monkeypatch.setattr(mcp_launchers, "_run", started.append)
    launchers = {name: target for name, target in project["scripts"].items() if "-mcp-" in name}
    assert set(launchers) == {setup_mcp.JOBS_LAUNCHER, setup_mcp.MANAGER_LAUNCHER}
    for target in launchers.values():
        module, _, function = target.partition(":")
        getattr(importlib.import_module(module), function)()
    assert sorted(started) == ["mcp_jobs.py", "mcp_manager.py"]
    assert all((ROOT / "scripts" / name).is_file() for name in started)


def _text(node: ast.expr) -> str | None:
    """A path as written, with ``x`` for each value filled in at runtime."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(
            str(part.value) if isinstance(part, ast.Constant) else "x" for part in node.values
        )
    return None


def _manager_requests(source: str) -> Iterator[tuple[str, str]]:
    for call in ast.walk(ast.parse(source)):
        if (
            isinstance(call, ast.Call)
            and isinstance(call.func, ast.Name)
            and call.func.id in {"_api_request", "_dispatch_api_request"}
        ):
            method, path = (_text(arg) for arg in call.args[:2])
            if path is None:  # the retry wrapper hands its own parameters on
                assert ast.unparse(call.args[1]) == "path", ast.unparse(call)
                continue
            assert method is not None, ast.unparse(call)
            yield method, path


def _sender_paths(source: str) -> set[str]:
    texts = [_text(n) for n in ast.walk(ast.parse(source)) if isinstance(n, ast.JoinedStr)]
    return {"/api/" + text.partition("/api/")[2] for text in texts if text and "/api/" in text}


def _served(app: Starlette, method: str, path: str) -> bool:
    scope = {
        "type": "http",
        "method": method,
        "path": path.partition("?")[0],
        "root_path": "",
        "headers": [],
    }
    return any(route.matches(scope)[0] is Match.FULL for route in app.routes)


def test_every_path_a_tool_calls_is_served() -> None:
    app = control_api.build_control_api(_StubOrchestrator())
    manager = set(_manager_requests(Path(mcp_manager.__file__).read_text(encoding="utf-8")))
    assert ("POST", "/api/cases") in manager and len(manager) > 15
    assert {request for request in manager if not _served(app, *request)} == set()
    sender = _sender_paths(Path(agent_sender.__file__).read_text(encoding="utf-8"))
    assert "/api/sessions/x/turn-requests" in sender
    unserved = {p for p in sender if not (_served(app, "GET", p) or _served(app, "POST", p))}
    assert unserved == set()
    assert not _served(app, "POST", "/api/cases/x/retired")
    assert not _served(app, "DELETE", "/api/cases")


def test_every_path_the_jobs_server_calls_is_served(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: set[str] = set()

    def record(_payload: dict[str, object], path: str = "/jobs") -> dict[str, object]:
        asked.add(path)
        return {}

    monkeypatch.setattr(mcp_jobs, "_post_job", record)
    monkeypatch.setattr(mcp_jobs, "_send", lambda _message: None)
    monkeypatch.setenv("AI_TEAM_SESSION_ID", "session")
    arguments = {
        "command": "true",
        "label": "job",
        "job_id": "job",
        "operation_id": "once",
        "turn_id": "turn",
        "turn_proof": "proof",
        "disposition": "completed",
        "findings": "done",
    }
    for tool in mcp_jobs._TOOLS:
        params = {"name": tool["name"], "arguments": arguments}
        mcp_jobs._dispatch({"id": 1, "method": "tools/call", "params": params})
    assert asked == {"/jobs", "/jobs/job/result", "/jobs/job/cancel", "/assignments/disposition"}
    assert {path for path in asked if not _served(task_server.app, "POST", path)} == set()


# --- the same, across the process boundary ----------------------------------

GATEWAY_TOKEN = "gateway-dashboard-token"
MESH_TOKEN = "shared-mesh-token"


def _closed_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.mark.parametrize("server", ["jobs", "manager", "sender"])
async def test_every_advertised_tool_reaches_an_implementation(server: str, tmp_path: Path) -> None:
    """A tool without one answers with the protocol error "Unknown tool"."""
    nowhere = f"http://127.0.0.1:{_closed_port()}"
    definition = manager_server("caller", None)
    parameters = StdioServerParameters(
        command=str(definition["command"]),
        args=[str(ROOT / "scripts" / f"mcp_{server}.py")],
        env={
            "HOME": str(tmp_path),
            "AI_TEAM_ENV_FILE": str(tmp_path / "none"),
            "CONTROLLER_URL": nowhere,
            "DASHBOARD_URL": nowhere,
            "WORKER_TOKEN": "unused",
        },
    )
    with anyio.fail_after(60):
        async with (
            stdio_client(parameters) as (reader, writer),
            ClientSession(reader, writer) as session,
        ):
            await session.initialize()
            tools = (await session.list_tools()).tools
            assert tools
            for tool in tools:
                await session.call_tool(tool.name, {})  # raises on a protocol error
            with pytest.raises(MCPError, match="(?i)unknown tool"):
                await session.call_tool("not_a_tool", {})


class _Gateway(_StubOrchestrator):
    """The stub's session service with the real Case birth."""

    open_case = TaskOrchestrator.open_case
    _set_session_case_affiliation = TaskOrchestrator._set_session_case_affiliation

    def __init__(self) -> None:
        super().__init__()
        self.session_store = self.session_service.store


@pytest.fixture
def gateway(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Generator[tuple[str, str]]:
    """(address, id of a session it knows) of a control API on a loopback port."""
    monkeypatch.setattr(config.mesh, "dashboard_token", GATEWAY_TOKEN)
    monkeypatch.setattr(config.mesh, "worker_token", MESH_TOKEN)
    monkeypatch.setattr(config.mesh, "protected_cases_enabled", False)
    orchestrator = _Gateway()
    created = orchestrator.session_service.create_session(backend="claude", repo_path=str(tmp_path))
    running = uvicorn.Server(
        uvicorn.Config(
            control_api.build_control_api(orchestrator),
            host="127.0.0.1",
            port=0,
            log_level="warning",
        )
    )
    thread = threading.Thread(target=running.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not running.started:
            assert thread.is_alive() and time.monotonic() < deadline, "server did not start"
            time.sleep(0.01)
        port = running.servers[0].sockets[0].getsockname()[1]
        yield f"http://127.0.0.1:{port}", created.session.session_id
    finally:
        running.should_exit = True
        thread.join(10)
        assert not thread.is_alive()


async def _use_manager_server(
    address: str, session_id: str, tokens: dict[str, str], tmp_path: Path
) -> dict[str, tuple[bool, str]]:
    """Start the server from the definition a carrier attaches, then use it as a Manager."""
    definition = manager_server(
        session_id,
        None,
        base_env={
            "HOME": str(tmp_path),
            "AI_TEAM_ENV_FILE": str(tmp_path / "none"),
            "DASHBOARD_URL": address,
            "SESSION_ID": "left over from another session",
            "AI_TEAM_SESSION_ID": "left over from another session",
            **tokens,
        },
    )
    answers: dict[str, tuple[bool, str]] = {}
    with anyio.fail_after(60):
        async with (
            stdio_client(StdioServerParameters.model_validate(definition)) as (reader, writer),
            ClientSession(reader, writer) as session,
        ):
            await session.initialize()
            offered = [tool.name for tool in (await session.list_tools()).tools]
            require_manager_tools(
                roles.MANAGER_ROLE_ID, session_id=session_id, status="connected", tools=offered
            )
            for step, tool, arguments in (
                ("before", "whoami", {}),
                ("other", "open_case", {"objective": "Not mine", "session_id": "another"}),
                ("open", "open_case", {"objective": "Prove it", "completion_criteria": "Seen"}),
                ("after", "whoami", {}),
            ):
                result = await session.call_tool(tool, arguments)
                assert isinstance(result.content[0], TextContent)
                answers[step] = (bool(result.is_error), result.content[0].text)
    return answers


@pytest.mark.parametrize("own", [None, "revoked"], ids=["shared-token", "revoked-credential"])
async def test_manager_server_registers_a_case_as_its_own_session(
    gateway: tuple[str, str], own: str | None, tmp_path: Path
) -> None:
    address, session_id = gateway
    tokens = {"WORKER_TOKEN": MESH_TOKEN}
    if own is not None:
        credential = tmp_path / "credential"
        credential.write_text(own)
        tokens["AI_TEAM_AGENT_CREDENTIAL_FILE"] = str(credential)
    answers = await _use_manager_server(address, session_id, tokens, tmp_path)
    assert f"session_id: {session_id}" in answers["before"][1]
    assert "current_case: (none" in answers["before"][1]
    assert "REFUSED" in answers["other"][1]
    database = get_db()
    assert database is not None
    (case,) = database.list_flow_runs(limit=10)
    assert case["objective_lock"] == "Prove it"
    assert not answers["open"][0] and case["flow_run_id"] in answers["open"][1]
    assert f"current_case: {case['flow_run_id']} (role=manager" in answers["after"][1]


async def test_manager_server_with_a_refused_credential_registers_nothing(
    gateway: tuple[str, str], tmp_path: Path
) -> None:
    address, session_id = gateway
    # The owner's token would be accepted, so it must not be passed on or used.
    tokens = {"DASHBOARD_TOKEN": GATEWAY_TOKEN, "WORKER_TOKEN": "wrong"}
    answers = await _use_manager_server(address, session_id, tokens, tmp_path)
    assert answers["open"][0] and "401" in answers["open"][1]
    assert "could not resolve" in answers["after"][1]
    database = get_db()
    assert database is not None and database.list_flow_runs(limit=10) == []


async def test_dispatch_worker_opens_a_session_from_outside_the_checkout(
    gateway: tuple[str, str], tmp_path: Path
) -> None:
    """The server a session driver spawns: any working directory, and an interpreter that
    has the dependencies but no editable install of this repository (``-S`` skips ``.pth``).
    The real API then has to accept what ``dispatch_worker`` sends to open the worker."""
    address, manager_session = gateway
    definition = manager_server(
        manager_session,
        None,
        base_env={
            "HOME": str(tmp_path),
            "AI_TEAM_ENV_FILE": str(tmp_path / "none"),
            "DASHBOARD_URL": address,
            "WORKER_TOKEN": MESH_TOKEN,
            "PYTHONPATH": sysconfig.get_paths()["purelib"],
        },
    )
    script = str(ROOT / "scripts" / "mcp_manager.py")
    parameters = StdioServerParameters.model_validate(
        {**definition, "args": ["-S", script], "cwd": str(tmp_path)}
    )
    with anyio.fail_after(60):
        async with (
            stdio_client(parameters) as (reader, writer),
            ClientSession(reader, writer) as session,
        ):
            await session.initialize()
            result = await session.call_tool(
                "dispatch_worker",
                {"objective": "Prove it", "cwd": str(tmp_path), "model": "sonnet"},
            )
    assert isinstance(result.content[0], TextContent)
    assert not result.is_error, result.content[0].text
    assert "NEW observable worker session" in result.content[0].text
    headers = {"Authorization": f"Bearer {GATEWAY_TOKEN}"}
    async with httpx.AsyncClient(headers=headers) as api:
        listed = (await api.get(f"{address}/api/sessions")).json()["sessions"]
    (worker,) = [s for s in listed if s["session_id"] != manager_session]
    assert (worker["backend"], worker["model"]) == ("claude", "sonnet")
    assert worker["session_id"] in result.content[0].text
