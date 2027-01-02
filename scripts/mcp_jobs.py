#!/usr/bin/env python3
"""
MCP server — ai-team watched jobs.

Exposes watch_job, job_result, cancel_job, assignment_disposition and whoami.
Claude Code (and OpenCode) load this as a subprocess via stdio transport.
The agent calls it like any built-in tool — no bash scripts, no curl, no guessing.

No env vars or secrets need to be configured externally. This script loads the
project .env at startup (same file the worker process uses) and reads
WORKER_TOKEN, CONTROLLER_URL, and WORKER_NODE_ID from there.
"""

from __future__ import annotations

import functools
import importlib.util
import json
import os
import re
import socket
import sys
import urllib.error
import urllib.request
from pathlib import Path
from types import ModuleType
from typing import Any

# ---------------------------------------------------------------------------
# Bootstrap: load the project .env the same way the worker does
# ---------------------------------------------------------------------------


def _bootstrap() -> None:
    """Load project .env into os.environ before anything else runs."""
    project_root = Path(__file__).resolve().parent.parent
    if str(project_root) not in sys.path:
        sys.path.insert(0, str(project_root))
    ai_team_env = os.environ.get("AI_TEAM_ENV_FILE", "")
    env_path = Path(ai_team_env) if ai_team_env else (project_root / ".env")

    if not env_path.exists():
        print(f"[mcp_jobs] WARNING: .env not found at {env_path}", file=sys.stderr, flush=True)
        return

    try:
        from dotenv import load_dotenv

        load_dotenv(env_path, override=False)
    except ImportError:
        # Fallback: manual parse
        with open(env_path, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, val = line.partition("=")
                key = key.strip()
                val = val.strip().strip('"').strip("'")
                if key and key not in os.environ:
                    os.environ[key] = val


_bootstrap()

# ---------------------------------------------------------------------------
# Tool catalogue
# ---------------------------------------------------------------------------
_MAX_TIMEOUT_SEC = 7 * 86400
_TOOLS = [
    {
        "name": "watch_job",
        # Claude Code defers MCP tools behind a search, and agents then reach for the
        # background option they can see. The other jobs tools only matter after this one.
        "_meta": {"anthropic/alwaysLoad": True},
        "description": (
            "Run a long shell command outside your turn and get its result back. Use it when a "
            "command will probably take more than 5 minutes (image build, CI watch, training, "
            "ETL), or when its result must reach you even if the worker restarts. For shorter "
            "waits, use your own background option."
            "\n\n"
            "The call returns a job ID at once. The command runs exactly once, survives a worker "
            "restart, and wakes this session with its exit code and last output. End your turn or "
            "do other work; do not poll. job_result reads the job (recent output while it runs, "
            "or the result, which also cancels a pending wake-up). cancel_job stops it."
            "\n\n"
            "Commands use the worker's shell: cmd/PowerShell syntax on Windows. Output redirected "
            "to a file is not captured. For a durable assignment, pass turn_id, turn_proof and "
            "operation_id, and record a yield with the job ID before you return."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "command": {
                    "type": "string",
                    "description": "Shell command to run (executed with shell=True on the worker node). Use worker-native syntax.",
                },
                "label": {
                    "type": "string",
                    "description": "Human-readable label shown in the session's Info tab and the terminal session result, e.g. 'Training run epoch 100' or 'Nightly ETL'.",
                },
                "cwd": {
                    "type": "string",
                    "description": "Working directory for the command. Defaults to the current directory.",
                },
                "session_id": {
                    "type": "string",
                    "description": "Gateway session ID for routing the notification. Leave blank; it is set automatically from the environment.",
                },
                "notify_agent": {
                    "type": "boolean",
                    "description": "Whether an unconsumed completion wakes this same session when the job finishes. Defaults to true.",
                    "default": True,
                },
                "turn_id": {
                    "type": "string",
                    "description": "Current controller turn_id for durable delegated work.",
                },
                "turn_proof": {
                    "type": "string",
                    "description": "Current controller assignment tool proof.",
                },
                "operation_id": {
                    "type": "string",
                    "description": "Stable unique identifier for this assignment job. Reuse it on request retry.",
                },
                "expected_runtime_sec": {
                    "type": "integer",
                    "description": "Optional expected runtime in seconds. Helps the gateway decide when a cache heartbeat is worth arming.",
                    "minimum": 0,
                    "maximum": 86400,
                },
                "timeout_sec": {
                    "type": "integer",
                    "description": "Stop the command and everything it started after this many seconds, even while the worker is down. Omit for no limit.",
                    "minimum": 1,
                    "maximum": _MAX_TIMEOUT_SEC,
                },
                "cache_heartbeat": {
                    "type": "string",
                    "description": "Session cache heartbeat policy for this detached job: auto, on, or off. Defaults to auto.",
                    "enum": ["auto", "on", "off"],
                    "default": "auto",
                },
            },
            "required": ["command", "label"],
        },
    },
    {
        "name": "job_result",
        "description": (
            "Read one of your watched jobs. A running job returns its recent output without "
            "consuming the future completion. A terminal result returns exit status and captured tail "
            "and acknowledges it, preventing another unstarted continuation for the same job. "
            "Use this when checking a job or after inspecting its private output artifacts. "
            "Completion is based on process exit; redirected stdout can leave the tail empty. "
            "If a continuation has already started, the request returns an explicit conflict."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {"type": "string", "minLength": 1, "maxLength": 128},
                "turn_id": {
                    "type": "string",
                    "description": "For an assignment job, your current controller turn_id.",
                },
                "turn_proof": {
                    "type": "string",
                    "description": "Current controller assignment tool proof.",
                },
            },
            "required": ["job_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "cancel_job",
        "description": (
            "Stop one of your running watched jobs and every process it started: a polite "
            "request first, a kill after 5 seconds. The job then ends as `cancelled` and "
            "reports back like any other completion. A job that has already ended keeps its "
            "result."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {"type": "string", "minLength": 1, "maxLength": 128},
                "turn_id": {
                    "type": "string",
                    "description": "For an assignment job, your current controller turn_id.",
                },
                "turn_proof": {
                    "type": "string",
                    "description": "Current controller assignment tool proof.",
                },
            },
            "required": ["job_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "assignment_disposition",
        "description": (
            "Checkpoint or report your active delegated assignment. Yield names the detached job "
            "that should wake you. Continue schedules another analysis turn with your checkpoint. "
            "Completed requires findings and evidence references. Failed describes an unrecoverable "
            "failure. Decision_needed states the decision and what it unblocks."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "turn_id": {"type": "string"},
                "turn_proof": {"type": "string"},
                "disposition": {
                    "enum": ["yield", "continue", "completed", "failed", "decision_needed"]
                },
                "summary": {"type": "string", "maxLength": 2048},
                "job_id": {"type": "string"},
                "evidence": {
                    "type": "array",
                    "maxItems": 6,
                    "items": {"type": "string", "maxLength": 500},
                },
                "limitations": {"type": "string", "maxLength": 1000},
                "next_action": {
                    "type": "string",
                    "maxLength": 1000,
                    "description": "Required for failed or decision_needed.",
                },
            },
            "required": ["turn_id", "turn_proof", "disposition", "summary"],
            "additionalProperties": False,
        },
    },
    {
        "name": "whoami",
        "description": (
            "Report YOUR OWN identity (read-only): your gateway session id and node, resolved "
            "from the process environment. This is the id the gateway keys your session on — NOT "
            "the SessionStart/transcript uuid you may see at boot. Takes no arguments: it can only "
            "ever report YOU. Use it so you never have to guess or type your own session id."
        ),
        "inputSchema": {"type": "object", "properties": {}},
    },
]

# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------


@functools.cache
def _agent_credential() -> ModuleType:
    """``src/core/agent_credential.py``, loaded by path. A host may start this server with
    an older Python, which the ``src`` package refuses; that file needs none of it."""
    path = Path(__file__).resolve().parents[1] / "src" / "core" / "agent_credential.py"
    spec = importlib.util.spec_from_file_location("ai_team_agent_credential", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _agent_header() -> dict[str, str]:
    """Names the calling agent next to the carrier's shared token."""
    credential = _agent_credential()
    own = credential.read()
    return {credential.AGENT_HEADER: own} if own else {}


def _post_job(payload: dict[str, Any], path: str = "/jobs") -> dict[str, Any]:
    url = os.environ.get("CONTROLLER_URL", "http://127.0.0.1:9002").rstrip("/")
    token = os.environ.get("WORKER_TOKEN", "")
    if not token:
        raise RuntimeError("WORKER_TOKEN not set — cannot reach task server")
    data = json.dumps(payload).encode()
    req = urllib.request.Request(
        f"{url}{path}",
        data=data,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            **_agent_header(),
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = resp.read(65537)
            if len(body) > 65536:
                raise ValueError("job response too large")
            return json.loads(body)
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"HTTP {e.code}: {e.read(2048).decode(errors='replace')}") from e
    except Exception as e:
        raise RuntimeError(f"Could not reach task server: {e}") from e


# ---------------------------------------------------------------------------
# Tool implementation
# ---------------------------------------------------------------------------

_WINDOWS_SLEEP_RE = re.compile(
    r"(?<![A-Za-z0-9_./-])sleep\s+([0-9]+(?:\.[0-9]+)?)(?![A-Za-z0-9_./-])"
)
_MAX_COMMAND_CHARS = 8000
_MAX_LABEL_CHARS = 160
_MAX_PATH_CHARS = 1000
_MAX_SESSION_ID_CHARS = 128


def _coerce_bool(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() not in {"0", "false", "no", "off"}
    return bool(value)


def _bounded_text(value: Any, name: str, max_chars: int, *, required: bool = True) -> str | None:
    if value is None:
        if required:
            raise ValueError(f"{name} is required")
        return None
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    text = value.strip()
    if required and not text:
        raise ValueError(f"{name} cannot be empty")
    if len(text) > max_chars:
        raise ValueError(f"{name} is too long (max {max_chars} characters)")
    return text or None


def _whoami(args: dict[str, Any]) -> str:
    """Report the CALLER'S OWN identity from the process env — no network, no args.

    Env-only on purpose: a worker's MCP server reaches the task server, not the
    control API, and identity is the universally useful fact here ("what is my own
    session id?"). The id reported is the gateway session id the carrier injected
    (``AI_TEAM_SESSION_ID``/``SESSION_ID``) — the control-plane id, not the
    SessionStart/transcript uuid."""
    sid = (os.environ.get("AI_TEAM_SESSION_ID") or os.environ.get("SESSION_ID") or "").strip()
    node = (os.environ.get("NODE_ID") or os.environ.get("WORKER_NODE_ID") or "").strip()
    if not sid:
        return (
            "whoami: your session identity is not present in this process environment "
            "(AI_TEAM_SESSION_ID/SESSION_ID unset)."
        )
    lines = [
        f"session_id: {sid}",
        "  (this is YOUR gateway session id — the control-plane id, not a transcript uuid.)",
    ]
    if node:
        lines.append(f"node: {node}")
    return "\n".join(lines)


def _is_windows() -> bool:
    return os.name == "nt"


def _normalize_worker_command(command: str) -> str:
    if not _is_windows():
        return command

    def _replace_sleep(match: re.Match[str]) -> str:
        seconds = match.group(1)
        return f'powershell -NoProfile -Command "Start-Sleep -Seconds {seconds}"'

    return _WINDOWS_SLEEP_RE.sub(_replace_sleep, command)


def _watch_job(args: dict[str, Any]) -> str:
    node = os.environ.get("WORKER_NODE_ID") or os.environ.get("NODE_ID") or socket.gethostname()
    session = (
        _bounded_text(args.get("session_id"), "session_id", _MAX_SESSION_ID_CHARS, required=False)
        or os.environ.get("AI_TEAM_SESSION_ID")
        or os.environ.get("SESSION_ID")
        or None
    )
    if session is not None:
        session = _bounded_text(session, "session_id", _MAX_SESSION_ID_CHARS)
    cwd = _bounded_text(args.get("cwd"), "cwd", _MAX_PATH_CHARS, required=False) or os.getcwd()
    command = _normalize_worker_command(
        _bounded_text(args.get("command"), "command", _MAX_COMMAND_CHARS) or ""
    )
    label = _bounded_text(args.get("label"), "label", _MAX_LABEL_CHARS) or ""
    notify_agent = _coerce_bool(args.get("notify_agent"), True)
    expected_runtime_raw = args.get("expected_runtime_sec")
    expected_runtime_sec = None
    if expected_runtime_raw is not None:
        expected_runtime_sec = max(0, min(86400, int(expected_runtime_raw)))
    timeout_sec = args.get("timeout_sec")
    if timeout_sec is not None:
        timeout_sec = int(timeout_sec)
        if not 1 <= timeout_sec <= _MAX_TIMEOUT_SEC:
            raise ValueError(f"timeout_sec must be between 1 and {_MAX_TIMEOUT_SEC}")
    cache_heartbeat = str(args.get("cache_heartbeat") or "auto").strip().lower()
    if cache_heartbeat not in {"auto", "on", "off"}:
        raise ValueError("cache_heartbeat must be auto, on, or off")

    result = _post_job(
        {
            "node_id": node,
            "label": label,
            "command": command,
            "cwd": cwd,
            "session_id": session,
            "notify": True,
            "notify_agent": notify_agent,
            "expected_runtime_sec": expected_runtime_sec,
            "cache_heartbeat": cache_heartbeat,
            **({"timeout_sec": timeout_sec} if timeout_sec is not None else {}),
            **(
                {
                    key: _bounded_text(args.get(key), key, 128)
                    for key in ("turn_id", "turn_proof", "operation_id")
                }
                if args.get("turn_id") or args.get("operation_id")
                else {}
            ),
        }
    )

    job_id = result.get("job_id", "?")
    assignment_id = (result.get("job") or {}).get("assignment_id")
    if assignment_id:
        return (
            f"Registered: {job_id}\nAssignment: {assignment_id}\n"
            f"Launch progress is in the Manager's inbox. Record assignment_disposition "
            f"with disposition='yield' and job_id='{job_id}' before ending this turn."
        )
    return (
        f"Registered: {job_id}\n"
        f"Label:   {label}\n"
        f"Command: {command}\n"
        f"CWD:     {cwd}\n"
        f"Node:    {node}\n"
        f"Session: {session or '(none)'}\n"
        f"Agent follow-up: {'yes' if notify_agent else 'no'}\n"
        f"Cache heartbeat: {cache_heartbeat}\n"
        f"Time limit: {f'{timeout_sec} s' if timeout_sec else 'none'}\n"
        f"\n"
        f"The worker will spawn it now and capture its output.\n"
        f"The operator can watch it in this session's Info tab. When it finishes, the result is posted "
        f"to the session chat; agent follow-up runs when enabled and a session is available."
        f"\nContinue independent work or return control. Call job_result with {job_id} "
        f"when inspecting its result so it cannot trigger another unstarted continuation."
    )


def _assignment_disposition(args: dict[str, Any]) -> str:
    session = os.environ.get("AI_TEAM_SESSION_ID") or os.environ.get("SESSION_ID") or ""
    node = os.environ.get("WORKER_NODE_ID") or os.environ.get("NODE_ID") or socket.gethostname()
    return json.dumps(
        _post_job({**args, "session_id": session, "node_id": node}, "/assignments/disposition")
    )


def _own_job_request(args: dict[str, Any], action: str) -> dict[str, Any]:
    """Post about one of the caller's own jobs, with the caller's identity from the env."""
    job_id = _bounded_text(args.get("job_id"), "job_id", 128) or ""
    if not re.fullmatch(r"[A-Za-z0-9_-]+", job_id):
        raise ValueError("invalid job_id")
    session = os.environ.get("AI_TEAM_SESSION_ID") or os.environ.get("SESSION_ID") or ""
    node = os.environ.get("WORKER_NODE_ID") or os.environ.get("NODE_ID") or socket.gethostname()
    if not session:
        raise ValueError("your session identity is not present; cannot act on a job")
    payload = {"session_id": session, "node_id": node}
    if args.get("turn_id"):
        payload["turn_id"] = _bounded_text(args["turn_id"], "turn_id", 128)
        payload["turn_proof"] = _bounded_text(args.get("turn_proof"), "turn_proof", 128)
    return _post_job(payload, f"/jobs/{job_id}/{action}")


def _job_result(args: dict[str, Any]) -> str:
    return json.dumps(_own_job_request(args, "result"), ensure_ascii=False)


def _cancel_job(args: dict[str, Any]) -> str:
    result = _own_job_request(args, "cancel")
    if result.get("cancel_requested"):
        return (
            f"Stopping {result.get('job_id')}. It ends as `cancelled` once its processes are "
            "gone, and reports back. Call job_result to read and acknowledge that result."
        )
    return f"{result.get('job_id')} had already ended as `{result.get('status')}`."


# ---------------------------------------------------------------------------
# MCP protocol — JSON-RPC 2.0 over stdio
# ---------------------------------------------------------------------------


def _send(obj: dict[str, Any]) -> None:
    print(json.dumps(obj), flush=True)


def _reply(id_: Any, result: Any) -> None:
    _send({"jsonrpc": "2.0", "id": id_, "result": result})


def _reply_error(id_: Any, code: int, message: str) -> None:
    _send({"jsonrpc": "2.0", "id": id_, "error": {"code": code, "message": message}})


def _dispatch(req: dict[str, Any]) -> None:
    method: str = req.get("method", "")
    id_: Any | None = req.get("id")

    if method == "initialize":
        _reply(
            id_,
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "jobs", "version": "1.0.0"},
            },
        )

    elif method in ("notifications/initialized", "notifications/cancelled"):
        pass  # fire-and-forget, no response

    elif method == "tools/list":
        _reply(id_, {"tools": _TOOLS})

    elif method == "tools/call":
        params = req.get("params", {})
        name = params.get("name", "")
        arguments = params.get("arguments", {})

        impl = {
            "watch_job": _watch_job,
            "job_result": _job_result,
            "cancel_job": _cancel_job,
            "whoami": _whoami,
            "assignment_disposition": _assignment_disposition,
        }.get(name)
        if impl is not None:
            try:
                text = impl(arguments)
                _reply(id_, {"content": [{"type": "text", "text": text}]})
            except Exception as exc:
                print(f"[mcp_jobs] {name} failed: {exc}", file=sys.stderr, flush=True)
                _reply(
                    id_,
                    {
                        "content": [{"type": "text", "text": f"Error in {name}: {exc}"}],
                        "isError": True,
                    },
                )
        else:
            _reply_error(id_, -32601, f"Unknown tool: {name!r}")

    else:
        if id_ is not None:  # only reply if it's a request, not a notification
            _reply_error(id_, -32601, f"Unknown method: {method!r}")


def main() -> None:
    print("[mcp_jobs] ready", file=sys.stderr, flush=True)
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            req = json.loads(raw)
            _dispatch(req)
        except json.JSONDecodeError as exc:
            _reply_error(None, -32700, f"Parse error: {exc}")
        except Exception as exc:
            print(f"[mcp_jobs] internal error: {exc}", file=sys.stderr, flush=True)
            _reply_error(None, -32603, f"Internal error: {exc}")


if __name__ == "__main__":
    main()
