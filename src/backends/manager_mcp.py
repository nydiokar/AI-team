"""Gateway-owned Manager MCP server, shared by the backends that can run a Manager.

The carrier builds the server definition itself and attaches it per session, so a
Manager never depends on a ``manager`` entry in the operator's CLI configuration. The
access a session gets follows its Case role: the Manager surface, the single
assignment tool of a Worker holding a claim capability, or nothing.

A backend must call :func:`require_manager_tools` with what the CLI reports about the
live connection before it submits a turn that relies on the server.
"""

from __future__ import annotations

import logging
import os
import socket
import sys
from collections.abc import Collection, Mapping

from src.backends.claude_role_adapter import CASE_SUBMISSION_TOOL_NAME, manager_tool_names
from src.control.turn_queue import OwnershipConflictError
from src.core.agent_credential import OWNER_ENV_NAME, session_env
from src.core.process_utils import WORKER_NODE_ENV
from src.core.roles import MANAGER_ROLE_ID, WORKER_ROLE_ID
from src.mcp_launchers import _scripts_dir

logger = logging.getLogger(__name__)

MANAGER_SERVER_NAME = "manager"
# How long the CLI may take to start the server, and how long we wait for its answer.
STARTUP_TIMEOUT_SEC = 20
DISCOVERY_TIMEOUT_SEC = 30.0
# Read by ``mcp_manager`` to reach the control API. A CLI that does not pass its own
# environment to MCP servers must forward these by name, never by value.
FORWARDED_ENV: tuple[str, ...] = (
    "AI_TEAM_ENV_FILE",
    "CONTROLLER_URL",
    "DASHBOARD_URL",
    "DASHBOARD_PORT",
    "WORKER_TOKEN",
)
_TOOL_PREFIX = f"mcp__{MANAGER_SERVER_NAME}__"
_MAX_NAMED_TOOLS = 3
_MAX_ERROR_CHARS = 120


class ManagerToolsUnavailableError(OwnershipConflictError):
    """The session's Manager MCP server is not usable. Raised before the prompt is
    submitted, so the turn returns to the queue with this reason on it."""

    code = "manager_tools_unavailable"


def manager_access(case_role: str | None, *, has_capability: bool, birth: bool) -> str | None:
    """Which surface a session gets: ``manager``, ``worker`` (submission only) or None."""
    if case_role == MANAGER_ROLE_ID or (has_capability and birth):
        return MANAGER_ROLE_ID
    return WORKER_ROLE_ID if has_capability else None


def required_tools(access: str) -> tuple[str, ...]:
    """Bare tool names the server must offer for ``access``."""
    names = manager_tool_names() if access == MANAGER_ROLE_ID else [CASE_SUBMISSION_TOOL_NAME]
    return tuple(name.removeprefix(_TOOL_PREFIX) for name in names)


def manager_server(
    session_id: str,
    capability: str | None,
    *,
    birth: bool = False,
    base_env: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """Stdio definition for one session. ``base_env`` is the operator's own ``manager``
    entry, if any: its settings are kept, its identity and authority never are."""
    env: dict[str, str] = {str(key): str(value) for key, value in (base_env or {}).items()}
    for key in ("AI_TEAM_CASE_CAPABILITY", "AI_TEAM_CASE_BIRTH_CAPABILITY", OWNER_ENV_NAME):
        env.pop(key, None)
    env.update({"SESSION_ID": session_id, "AI_TEAM_SESSION_ID": session_id})
    env.update(session_env(session_id))
    if capability:
        env["AI_TEAM_CASE_CAPABILITY"] = capability
        if birth:
            env["AI_TEAM_CASE_BIRTH_CAPABILITY"] = capability
    return {
        "command": sys.executable,
        "args": [str(_scripts_dir() / "mcp_manager.py")],
        "env": env,
    }


def require_manager_tools(
    access: str,
    *,
    session_id: str,
    status: str,
    tools: Collection[str],
    error: str = "",
) -> None:
    """Raise unless the server is connected AND offers every tool ``access`` needs.

    Both are checked: Codex keeps listing the cached tools of a server that died."""
    missing: list[str] = [name for name in required_tools(access) if name not in tools]
    if status == "connected" and not missing:
        return
    missing.sort(key=lambda name: name != "dispatch_worker")  # the one operators know
    carrier: str = os.environ.get(WORKER_NODE_ENV) or socket.gethostname()
    named: str = ",".join(missing[:_MAX_NAMED_TOOLS]) or "none"
    if len(missing) > _MAX_NAMED_TOOLS:
        named += f",+{len(missing) - _MAX_NAMED_TOOLS} more"
    detail: str = " ".join(error.split())[:_MAX_ERROR_CHARS]
    logger.warning(
        "event=manager_tools_unavailable session_id=%s carrier=%s access=%s status=%s missing=%s",
        session_id,
        carrier,
        access,
        status,
        named,
    )
    raise ManagerToolsUnavailableError(
        f"{ManagerToolsUnavailableError.code}: carrier={carrier} server={MANAGER_SERVER_NAME} "
        f"status={status} missing={named}"
        + (f" error={detail}" if detail else "")
        + "; recovery: check on that carrier that scripts/mcp_manager.py starts with the worker's "
        "Python and that the agent CLI is up to date. The turn is kept and retried."
    )
