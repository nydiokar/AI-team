#!/usr/bin/env python3
"""
MCP server — ai-team scoped agent sender (A82 Stage 5).

Exposes the shared tool list (``agent_sender.TOOLS``):

  * discover_peers(after) -> GET /api/agent/peers
  * request_capacity(...) / capacity_status(operation_id)
        -> /api/agent/capacity-requests
  * send_instruction(target_session_id, body, operation_id)
        -> POST /api/sessions/{target}/turn-requests  (managed admission)

Authenticated ONLY by the per-session sender capability the owning carrier
placed in THIS process's environment (``AI_TEAM_SENDER_CAPABILITY``), sent as
``Authorization: AITeamSender <capability>``. Unlike ``mcp_manager.py`` this
server deliberately does NOT load the project ``.env`` and has NO
DASHBOARD_TOKEN/WORKER_TOKEN fallback: a shared admin/worker bearer is never
an agent identity. No capability ⇒ the tool reports "not provisioned".

Same stdio JSON-RPC conventions as ``mcp_manager.py``; the request/validation
logic is shared with the Claude in-process server (``src/control/agent_sender``).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

# Repo root importable regardless of the launching interpreter / cwd (same
# reason as mcp_manager._bootstrap) — but NO .env loading here.
_ROOT = str(Path(__file__).resolve().parent.parent)
# First, even when it is already listed later: an inherited PYTHONPATH can name
# another checkout, and this adapter must run the code it was launched from.
if sys.path[0] != _ROOT:
    sys.path.insert(0, _ROOT)

from src.control import agent_sender  # noqa: E402


def _send(obj: dict[str, Any]) -> None:
    print(json.dumps(obj), flush=True)


def _reply_error(id_: Any, code: int, message: str) -> None:
    _send({"jsonrpc": "2.0", "id": id_, "error": {"code": code, "message": message}})


def _call_tool(name: str, arguments: dict[str, Any], _meta: Any) -> tuple[bool, str]:
    capability, base_url = agent_sender.stdio_capability()
    return agent_sender.call_tool(name, capability, base_url, arguments)


def _dispatch(req: dict[str, Any]) -> None:
    reply = agent_sender.rpc_reply(req, _call_tool, "2024-11-05")
    if reply is not None:
        _send(reply)


def main() -> None:
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        if len(raw) > 256 * 1024:
            _reply_error(None, -32600, "request too large")
            continue
        try:
            req = json.loads(raw)
            if isinstance(req, dict):
                _dispatch(req)
            else:
                _reply_error(None, -32600, "invalid request")
        except json.JSONDecodeError as exc:
            _reply_error(None, -32700, f"Parse error: {exc.msg}")
        except Exception as exc:  # noqa: BLE001 — never crash the stdio loop
            _reply_error(None, -32603, f"Internal error: {type(exc).__name__}")


if __name__ == "__main__":
    main()
