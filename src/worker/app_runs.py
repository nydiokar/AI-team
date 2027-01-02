"""Private, one-process execution of a claimed app run."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import sys
import time
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, cast
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, ValidationError

from src.core import agent_credential
from src.core.access import AccessError, AccessPolicy, parse_access
from src.core.app_run import ENGINE_ENDED_MARKER, AppRunRequest, AppRunResult
from src.core.interfaces import Session, SessionStatus
from src.core.process_utils import (
    WORKER_NODE_ENV,
    process_gone_proof,
    process_identity,
    reap_stale_worker_children,
    terminate_process_tree,
)
from src.core.turn_liveness import TurnControl, TurnLimits, turn_limits
from src.worker.managed_result_spool import MAX_ENVELOPE_BYTES

_REQUEST_BYTES = 4 * 1024 * 1024
_RESULT_BYTES = MAX_ENVELOPE_BYTES - 64 * 1024  # reserve room for managed result metadata
_APP_NODE = "AI_TEAM_APP_RUN_NODE"
# After its engine has ended, how long the helper may take to reply and exit. A run
# whose engine still works has no such limit.
_HELPER_EXIT_GRACE_SEC = 60.0
_ERROR_CODES = frozenset(
    {
        "policy_not_enforced",
        "invalid_output",
        "engine_error",
        "timed_out",
        "recovery_required",
        "cancelled",
    }
)
_REPO = Path(__file__).resolve().parents[2]
_EngineReason = Literal[
    "auth",
    "usage_limit",
    "rate_limit",
    "upstream_error",
    "invalid_request",
    "cli_missing",
    "cli_start_failed",
    "unknown",
]
_ENGINE_REASONS: dict[str, _EngineReason] = {
    "auth": "auth",
    "usage_limit": "usage_limit",
    "session_budget": "usage_limit",
    "rate_limit": "rate_limit",
    "upstream_error": "upstream_error",
    "invalid_request": "invalid_request",
    "cli_missing": "cli_missing",
    "cli_start_failed": "cli_start_failed",
}


class _Invocation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)

    backend: Literal["claude", "codex"]
    policy: AccessPolicy
    request: AppRunRequest
    session_id: str
    native_id: UUID
    turn_uuid: str
    cwd: str
    model: str
    limits: TurnLimits
    effort: str | None = None
    governor: tuple[int | None, float | None, str | None] = (None, None, None)


class _Reply(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    app_run: AppRunResult | None = None
    error: str = ""
    reason: _EngineReason = "unknown"
    usage: dict[str, int | float] | None = None


def app_result(
    error: str, *, reply: _Reply | None = None, started: float | None = None
) -> dict[str, Any]:
    return {
        "success": not error,
        "error_class": error,
        "errors": [error, reply.reason if reply else "unknown"]
        if error == "engine_error"
        else [error]
        if error
        else [],
        "output": "",
        "files_modified": [],
        "execution_time": time.monotonic() - started if started is not None else 0.0,
        "timestamp": datetime.now(tz=UTC).isoformat(),
        "return_code": int(bool(error)),
        **({"app_run": reply.app_run.model_dump(mode="json")} if reply and reply.app_run else {}),
        **({"usage": reply.usage} if reply and reply.usage else {}),
    }


def _config_dir() -> Path:
    return Path(os.getenv("CLAUDE_CONFIG_DIR") or (Path.home() / ".claude")).expanduser().resolve()


def _helper_env(node_id: str) -> dict[str, str]:
    from config.settings import SETTINGS_ENV_KEYS

    owned_keys = SETTINGS_ENV_KEYS | {
        agent_credential.CREDENTIAL_FILE_ENV,
        agent_credential.CREDENTIAL_DIR_ENV,
        "AI_TEAM_CASE_BIRTH_CAPABILITY",
        "AI_TEAM_CASE_CAPABILITY",
        "CONTROL_API_DOCS",
        "OPENCODE_ALLOWED_ROOT",
        "OPENCODE_SERVER_ENABLED",
        "QUOTA_COORDINATOR_ENABLED",
        "VITE_API_TARGET",
        "AGENT_CAPACITY_MAX_OPEN",
        "AGENT_CAPACITY_MAX_OPEN_PER_SOURCE",
        "AGENT_CAPACITY_REQUEST_TTL_SEC",
        "AGENT_CAPACITY_AUTO_MODELS",
        "AGENT_CAPACITY_AUTO_MAX_USD",
        "TELEGRAM_TOKEN",
        "TELEGRAM_BOT_TOKEN",
        "WORKER_ACCEPT_UNPINNED",
        "WORKER_API_PORT",
        "WORKER_BACKENDS",
        "WORKER_CANARY",
        "WORKER_MAX_CONCURRENT",
        "WORKER_MAX_OUTPUT_CHARS",
        "WORKER_MEMORY_WATCHDOG_MB",
        "WORKER_MEMORY_WATCHDOG_PCT",
        WORKER_NODE_ENV,
        "WORKER_OFFER_UNPROVEN_ACCESS",
        "WORKER_PROJECTS_ROOT",
        "WORKER_QUOTA_OBSERVE",
        "WORKER_REAP_STALE_SESSIONS",
        "WORKER_SESSION_RECONCILE_SEC",
        "WORKER_SHARES_CONTROLLER_FS",
        "WORKER_STATE_DIR",
        "WORKER_TAILSCALE_IP",
    }
    # Keep the incarnation stamp used for reaping and native provider settings,
    # including custom provider key names.
    env = {key: value for key, value in os.environ.items() if key not in owned_keys}
    env.update({_APP_NODE: node_id, "PYTHON_DOTENV_DISABLED": "1", "RUST_LOG": "off"})
    return env


async def _overstayed(marker: Path) -> None:
    """Returns once a helper has outlived its engine by the grace period."""
    while True:
        if await asyncio.to_thread(marker.exists):
            break
        await asyncio.sleep(1.0)
    await asyncio.sleep(_HELPER_EXIT_GRACE_SEC)


def _remove_claude_transcript(config_dir: Path, native_id: UUID) -> None:
    """Fallback for a CLI that writes a transcript despite disabling persistence."""
    projects = config_dir / "projects"
    if projects.is_dir():
        for directory in projects.iterdir():
            if directory.is_symlink() or not directory.is_dir():
                continue
            (directory / f"{native_id}.jsonl").unlink(missing_ok=True)
            sidecars = directory / str(native_id)
            if sidecars.is_dir() and not sidecars.is_symlink():
                shutil.rmtree(sidecars)
    (config_dir / "debug" / f"{native_id}.txt").unlink(missing_ok=True)


class AppRunRunner:
    """Own app helper subprocesses and their workspaces for this carrier."""

    def __init__(self, state_dir: Path, node_id: str = "", incarnation: str = "") -> None:
        self.root = state_dir.resolve() / "app-runs"
        self.node_id = node_id
        self.incarnation = incarnation
        self.active: dict[str, asyncio.Event] = {}

    def cancel(self, turn_uuid: str) -> bool:
        flag = self.active.get(turn_uuid)
        if flag is None:
            return False
        flag.set()
        return True

    def clear_leftovers(self) -> None:
        reap_stale_worker_children(
            self.incarnation,
            self.node_id,
            names=("claude", "claude.exe", "codex", "codex.exe"),
            node_key=_APP_NODE,
        )
        if not self.root.is_dir() or self.root.is_symlink():
            return
        for directory in self.root.iterdir():
            if directory.is_symlink() or not directory.is_dir():
                continue
            with suppress(ValueError, OSError, TypeError, KeyError):
                native_id = UUID(directory.name)
                owner = directory / "owner.json"
                if owner.is_symlink():
                    continue
                metadata = json.loads(owner.read_text(encoding="utf-8"))
                if not process_gone_proof(metadata["owner"]):
                    continue
                child = metadata.get("child")
                if child and not process_gone_proof(child):
                    if process_identity(child["pid"]) != child:
                        continue
                    terminate_process_tree(child["pid"])
                    if not process_gone_proof(child):
                        continue
                if metadata["backend"] == "claude":
                    _remove_claude_transcript(Path(metadata["config_dir"]), native_id)
                shutil.rmtree(directory)

    async def run(
        self,
        invocation: _Invocation,
        *,
        on_process: Any = None,
    ) -> dict[str, Any]:
        started = time.monotonic()
        turn_uuid = invocation.turn_uuid
        if turn_uuid in self.active:
            return app_result("engine_error", started=started)
        cancel = self.active[turn_uuid] = asyncio.Event()
        directory = self.root / str(invocation.native_id)
        proc: asyncio.subprocess.Process | None = None
        communication: asyncio.Task[tuple[bytes, bytes | None]] | None = None
        cancellation: asyncio.Task[bool] | None = None
        overstay: asyncio.Task[None] | None = None
        owned_dir = False
        reply = _Reply(error="engine_error")
        config_dir = _config_dir()
        try:
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
            if self.root.is_symlink():
                return app_result("engine_error", started=started)
            directory.mkdir(mode=0o700)
            owned_dir = True
            cwd = directory / "work"
            cwd.mkdir(mode=0o700)
            marker = directory / "owner.json"
            metadata = {
                "owner": process_identity(os.getpid()),
                "backend": invocation.backend,
                "config_dir": str(config_dir),
            }
            marker.write_text(json.dumps(metadata), encoding="utf-8")
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "src.worker.app_runs",
                cwd=_REPO,
                env=_helper_env(self.node_id),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            identity = process_identity(proc.pid)
            metadata["child"] = identity
            marker.write_text(json.dumps(metadata), encoding="utf-8")
            if on_process is not None and on_process(identity) is False:
                return app_result("engine_error", started=started)
            wire = invocation.model_copy(update={"cwd": str(cwd)}).model_dump_json().encode()
            communication = asyncio.create_task(proc.communicate(wire))
            cancellation = asyncio.create_task(cancel.wait())
            overstay = asyncio.create_task(_overstayed(directory / ENGINE_ENDED_MARKER))
            await asyncio.wait(
                (communication, cancellation, overstay), return_when=asyncio.FIRST_COMPLETED
            )
            if cancel.is_set():
                reply = _Reply(error="cancelled")
            elif not communication.done():
                # Hung after its engine ended: it would hold its slot for good.
                reply = _Reply(error="recovery_required")
            else:
                stdout, _ = communication.result()
                if proc.returncode == 0 and stdout and len(stdout) <= _RESULT_BYTES:
                    reply = _Reply.model_validate_json(stdout)
                    if reply.error not in _ERROR_CODES and (reply.error or reply.app_run is None):
                        reply = _Reply(error="engine_error")
                else:
                    reply = _Reply(error="recovery_required")
        except (OSError, RuntimeError, ValueError):
            reply = _Reply(error="engine_error")
        finally:
            try:
                for waiter in (cancellation, overstay):
                    if waiter is not None:
                        waiter.cancel()
                if proc is not None and proc.returncode is None:
                    await asyncio.to_thread(terminate_process_tree, proc.pid)
                    # Keep the claim until the child has really stopped.
                    await proc.wait()
                if communication is not None:
                    await asyncio.gather(communication, return_exceptions=True)
                if owned_dir:
                    if invocation.backend == "claude":
                        _remove_claude_transcript(config_dir, invocation.native_id)
                    shutil.rmtree(directory)
            except OSError:
                # The boot sweep can retry a remaining workspace. Return no content.
                reply = _Reply(error="engine_error")
            finally:
                self.active.pop(turn_uuid, None)
        return app_result(reply.error, reply=reply, started=started)


async def execute_claimed_app_run(
    runner: AppRunRunner | None,
    payload: dict[str, Any],
    backend: str,
    session: Session | None,
    action: str,
    ownership: Any,
    on_process: Any,
) -> dict[str, Any]:
    if runner is None or ownership is None or action not in ("create_session", "resume_session"):
        return app_result("access_unavailable")
    if (
        session is None
        or not session.session_id
        or session.session_id != ownership.session_id
        or session.backend_session_id
        or not session.model
        or not ownership.turn_uuid
    ):
        return app_result("access_unavailable")
    if backend not in ("claude", "codex"):
        return app_result("access_unavailable")
    try:
        # Apply the wire limit before validation decodes any base64 input.
        content = payload["app_run"]
        if (
            len(
                json.dumps(
                    content, ensure_ascii=False, allow_nan=False, separators=(",", ":")
                ).encode()
            )
            > _REQUEST_BYTES
        ):
            return app_result("invalid_task_payload")
        request = AppRunRequest.model_validate(content)
        policy = parse_access(session.access, session.access_read_root)
        if policy is None:
            return app_result("access_unavailable")
        invocation = _Invocation(
            backend=cast("Literal['claude', 'codex']", backend),
            policy=policy,
            request=request,
            session_id=session.session_id,
            turn_uuid=ownership.turn_uuid,
            native_id=uuid4(),
            cwd="",
            model=session.model,
            effort=session.effort,
            limits=turn_limits(),
        )
    except (ValidationError, AccessError, ValueError, TypeError, RecursionError):
        return app_result("invalid_task_payload")
    from config.models import unknown_model_detail, validate_effort

    if unknown_model_detail(backend, invocation.model):
        return app_result("engine_error")
    if backend == "claude":
        from src.backends.claude_driver import _read_spawn_settings

        try:
            governor = _read_spawn_settings()
        except RuntimeError:
            return app_result("engine_error")
        invocation = invocation.model_copy(
            update={"governor": governor, "effort": validate_effort("claude", session.effort)}
        )
    return await runner.run(invocation, on_process=on_process)


def _numeric_usage(usage: object) -> dict[str, int | float] | None:
    if not isinstance(usage, dict):
        return None
    return {
        key: usage[key]
        for key in (
            "input_tokens",
            "output_tokens",
            "cached_input_tokens",
            "cache_read_input_tokens",
            "cache_creation_input_tokens",
            "total_tokens",
            "reasoning_output_tokens",
        )
        if type(usage.get(key)) in (int, float)
    } or None


async def _invoke(invocation: _Invocation) -> _Reply:
    session = Session(
        session_id=invocation.session_id,
        backend=invocation.backend,
        repo_path=invocation.cwd,
        status=SessionStatus.IDLE,
        created_at="",
        updated_at="",
        model=invocation.model,
        effort=invocation.effort,
        access=invocation.policy.level.value,
        access_read_root=invocation.policy.read_root,
    )
    turn = TurnControl(turn_uuid=invocation.turn_uuid, limits=invocation.limits)
    if invocation.backend == "claude":
        from claude_agent_sdk import CLIConnectionError, CLINotFoundError, ProcessError, ResultError

        from src.backends.claude_app_run import (
            ClaudeAppRunError,
            classify_app_failure,
            run_claude_app,
        )

        try:
            app_run, usage = await run_claude_app(
                invocation.request,
                session,
                invocation.policy,
                turn,
                str(invocation.native_id),
                invocation.governor,
            )
        except ClaudeAppRunError as exc:
            return _Reply(error=str(exc), reason=_ENGINE_REASONS.get(exc.failure_class, "unknown"))
        except CLINotFoundError:
            return _Reply(error="engine_error", reason="cli_missing")
        except ResultError as exc:
            error = classify_app_failure(exc)
            return _Reply(
                error=str(error), reason=_ENGINE_REASONS.get(error.failure_class, "unknown")
            )
        except (CLIConnectionError, ProcessError):
            return _Reply(error="recovery_required")
        return _Reply(app_run=app_run, usage=_numeric_usage(usage))
    from src.backends.codex_native import CodexBackend

    backend = CodexBackend(private=True)
    try:
        result = await asyncio.to_thread(
            backend.create_session, session, turn=turn, app_run=invocation.request
        )
    finally:
        (Path(invocation.cwd).parent / ENGINE_ENDED_MARKER).touch()
        await asyncio.to_thread(backend.terminate_active_processes)
    if not result.success:
        return _Reply(
            error=result.error_class if result.error_class in _ERROR_CODES else "engine_error",
            reason=_ENGINE_REASONS.get(result.error_class, "unknown"),
        )
    try:
        output = (
            json.loads(result.output)
            if invocation.request.output_schema is not None
            else result.output
        )
        if invocation.request.output_schema is not None:
            json.dumps(output, allow_nan=False)
    except (ValueError, RecursionError):
        return _Reply(error="invalid_output")
    return _Reply(
        app_run=AppRunResult(output=output, model_used=result.parsed_output["model_used"]),
        usage=_numeric_usage(result.parsed_output.get("usage")),
    )


def _main() -> None:
    # Preserve only the private reply pipe. Engine diagnostics, subprocess
    # stderr and imports cannot publish input, output or error text from here.
    with os.fdopen(os.dup(sys.stdout.fileno()), "wb") as reply_pipe, open(os.devnull, "wb") as null:
        os.dup2(null.fileno(), sys.stdout.fileno())
        os.dup2(null.fileno(), sys.stderr.fileno())
        logging.disable(logging.CRITICAL)
        try:
            request = _Invocation.model_validate_json(sys.stdin.buffer.read(_REQUEST_BYTES + 65536))
            reply = asyncio.run(_invoke(request))
            encoded = json.dumps(reply.model_dump(mode="json"), allow_nan=False).encode()
            if len(encoded) > _RESULT_BYTES:
                encoded = b'{"error":"invalid_output"}'
        except TimeoutError:
            encoded = b'{"error":"timed_out"}'
        except AccessError:
            encoded = b'{"error":"policy_not_enforced"}'
        except Exception as exc:
            logging.getLogger(__name__).exception(
                "App helper failed (%s)", type(exc).__name__, exc_info=False
            )
            encoded = b'{"error":"engine_error"}'
        reply_pipe.write(encoded)


if __name__ == "__main__":
    _main()
