"""One Claude SDK query for a private app attempt."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any, Literal, cast

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    CLINotFoundError,
    RateLimitEvent,
    ResultError,
    ResultMessage,
    SystemMessage,
    TextBlock,
)

from config.settings import sdk_cli_path_problem
from src.backends.claude_access import (
    init_violation,
    read_supported,
    require_cli,
    resolve_read_root,
    restricted_env,
    restricted_options,
)
from src.backends.claude_driver import _governor_option_kwargs, classify_error_text
from src.core.access import AccessError, AccessPolicy
from src.core.app_run import (
    ENGINE_ENDED_MARKER,
    AppRunRequest,
    AppRunResult,
    app_run_user_message,
)
from src.core.interfaces import Session
from src.core.process_utils import WORKER_INCARNATION_ENV, ensure_node_on_path
from src.core.test_guard import assert_live_calls_allowed
from src.core.turn_liveness import TurnControl


class ClaudeAppRunError(RuntimeError):
    """A fixed app-run failure code."""

    def __init__(self, code: str, *, failure_class: str = "unknown") -> None:
        super().__init__(code)
        self.failure_class = failure_class


def classify_app_failure(
    result: ResultMessage | ResultError, *, rate_limit_rejected: bool = False
) -> ClaudeAppRunError:
    if result.subtype == "error_max_structured_output_retries":
        return ClaudeAppRunError("invalid_output")
    status = result.api_error_status
    failure_class = (
        "invalid_request"
        if status in (400, 413, 415, 422)
        else classify_error_text(
            "; ".join(result.errors or []) or result.result or "",
            subtype=result.subtype or "",
            api_error_status=status,
            rate_limit_rejected=rate_limit_rejected,
        )
    )
    return ClaudeAppRunError("engine_error", failure_class=failure_class)


def build_app_options(
    run: AppRunRequest,
    session: Session,
    policy: AccessPolicy,
    native_id: str,
    governor: tuple[int | None, float | None, str | None],
    instructions_file: Path | None = None,
) -> ClaudeAgentOptions:
    max_turns, max_budget, cli_path = governor
    if sdk_cli_path_problem(cli_path):
        raise ClaudeAppRunError("engine_error", failure_class="cli_missing")
    require_cli(cli_path)
    cwd = session.repo_path
    if policy.read_root is not None:
        if not read_supported():
            raise AccessError("read is unavailable on this worker")
        cwd = resolve_read_root(policy.read_root)
    proc_env = ensure_node_on_path()
    env = restricted_env(proc_env)
    # Boot reaping needs the worker stamps, which carry no session authority.
    for key in (WORKER_INCARNATION_ENV, "AI_TEAM_APP_RUN_NODE"):
        if key in proc_env:
            env[key] = proc_env[key]
    env.update(
        CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
        DISABLE_TELEMETRY="1",
        DISABLE_ERROR_REPORTING="1",
    )
    return ClaudeAgentOptions(
        cwd=cwd,
        **restricted_options(policy, structured_output=run.output_schema is not None),
        env=env,
        cli_path=cli_path,
        model=session.model,
        effort=cast("Literal['low', 'medium', 'high', 'xhigh', 'max'] | None", session.effort)
        if session.effort in ("low", "medium", "high", "xhigh", "max")
        else None,
        # A file, never an argument: arguments are visible in the process list and
        # the operating system limits their length.
        system_prompt={"type": "file", "path": str(instructions_file)}
        if instructions_file is not None
        else "",
        output_format={"type": "json_schema", "schema": run.output_schema}
        if run.output_schema is not None
        else None,
        session_id=native_id,
        extra_args={"no-session-persistence": None},
        include_partial_messages=True,
        max_buffer_size=8 * 1024 * 1024,
        **_governor_option_kwargs(max_turns, max_budget),
    )


async def _app_prompt(run: AppRunRequest) -> AsyncIterator[dict[str, Any]]:
    content: list[dict[str, Any]] = [{"type": "text", "text": app_run_user_message(run.text)}]
    content.extend(
        {
            "type": "image",
            "source": {"type": "base64", "media_type": image.media_type, "data": image.data},
        }
        for image in run.images
    )
    yield {
        "type": "user",
        "message": {"role": "user", "content": content},
        "parent_tool_use_id": None,
    }


def _write_instructions(run: AppRunRequest, session: Session) -> Path | None:
    """The instructions in the run's own 0700 folder, outside its working folder."""
    if not run.instructions:
        return None
    path = Path(session.repo_path).parent / "instructions.md"
    handle = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(handle, "w", encoding="utf-8", newline="") as file:
        file.write(run.instructions)
    return path


@asynccontextmanager
async def _marking_the_end(session: Session) -> AsyncIterator[None]:
    """Left before the client closes, however the engine ended."""
    try:
        yield
    finally:
        (Path(session.repo_path).parent / ENGINE_ENDED_MARKER).touch()


async def run_claude_app(
    run: AppRunRequest,
    session: Session,
    policy: AccessPolicy,
    turn: TurnControl,
    native_id: str,
    governor: tuple[int | None, float | None, str | None],
) -> tuple[AppRunResult, dict[str, Any] | None]:
    assert_live_calls_allowed("claude-app-run")
    instructions_file = _write_instructions(run, session)
    options = build_app_options(run, session, policy, native_id, governor, instructions_file)
    checked = False
    model: str | None = None
    rate_limit_rejected = False
    text: list[str] = []
    size = 0
    started = False
    try:
        async with ClaudeSDKClient(options=options) as client, _marking_the_end(session):
            started = True
            # The CLI has read it. Gone before the model runs, so no tool can reach it,
            # whatever folder the run may read.
            if instructions_file is not None:
                with suppress(OSError):
                    instructions_file.unlink()
            await client.query(_app_prompt(run))
            messages = client.receive_response()
            while not turn.expired():
                try:
                    msg = await asyncio.wait_for(anext(messages), timeout=turn.remaining())
                except StopAsyncIteration:
                    break
                turn.progress.touch()
                if isinstance(msg, SystemMessage) and msg.subtype == "init":
                    if init_violation(
                        msg.data, policy, structured_output=run.output_schema is not None
                    ):
                        raise ClaudeAppRunError("policy_not_enforced")
                    checked = True
                elif isinstance(msg, RateLimitEvent):
                    rate_limit_rejected |= msg.rate_limit_info.status == "rejected"
                elif isinstance(msg, (AssistantMessage, ResultMessage)):
                    if not checked:
                        raise ClaudeAppRunError("policy_not_enforced")
                    if isinstance(msg, AssistantMessage):
                        if msg.model:
                            model = msg.model
                        for block in msg.content:
                            if isinstance(block, TextBlock):
                                size += len(block.text.encode())
                                if size > 7 * 1024 * 1024:
                                    raise ClaudeAppRunError("invalid_output")
                                text.append(block.text)
                        continue
                    if msg.is_error:
                        raise classify_app_failure(msg, rate_limit_rejected=rate_limit_rejected)
                    if not model:
                        raise ClaudeAppRunError("engine_error")
                    if run.output_schema is not None:
                        if msg.structured_output is None:
                            # The SDK maps missing and JSON null to the same value.
                            raise ClaudeAppRunError("invalid_output")
                        output = msg.structured_output
                    else:
                        output = msg.result if msg.result is not None else "".join(text)
                    return AppRunResult(output=output, model_used=model), msg.usage
    except CLINotFoundError:
        raise
    except Exception as exc:
        if started:
            raise
        # Nothing ran, and another worker or another attempt would fail the same way.
        raise ClaudeAppRunError("engine_error", failure_class="cli_start_failed") from exc
    raise ClaudeAppRunError("timed_out" if turn.expired() else "recovery_required")
