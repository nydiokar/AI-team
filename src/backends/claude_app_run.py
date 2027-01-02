"""One Claude SDK query for a private app attempt."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any, Literal, cast

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    ResultMessage,
    SystemMessage,
    TextBlock,
)

from src.backends.claude_access import (
    init_violation,
    read_supported,
    require_cli,
    resolve_read_root,
    restricted_env,
    restricted_options,
)
from src.backends.claude_driver import _governor_option_kwargs
from src.core.access import AccessError, AccessPolicy
from src.core.app_run import AppRunRequest, AppRunResult, app_run_user_message
from src.core.interfaces import Session
from src.core.process_utils import WORKER_INCARNATION_ENV, ensure_node_on_path
from src.core.test_guard import assert_live_calls_allowed
from src.core.turn_liveness import TurnControl


class ClaudeAppRunError(RuntimeError):
    """A fixed app-run failure code."""


def build_app_options(
    run: AppRunRequest,
    session: Session,
    policy: AccessPolicy,
    native_id: str,
    governor: tuple[int | None, float | None, str | None],
) -> ClaudeAgentOptions:
    max_turns, max_budget, cli_path = governor
    require_cli(cli_path)
    if policy.read_root is not None:
        if not read_supported():
            raise AccessError("read is unavailable on this worker")
        resolve_read_root(policy.read_root)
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
        cwd=session.repo_path,
        **restricted_options(policy, read_cwd=session.repo_path),
        env=env,
        cli_path=cli_path,
        model=session.model,
        effort=cast("Literal['low', 'medium', 'high', 'xhigh', 'max'] | None", session.effort)
        if session.effort in ("low", "medium", "high", "xhigh", "max")
        else None,
        system_prompt=run.instructions,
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


async def run_claude_app(
    run: AppRunRequest,
    session: Session,
    policy: AccessPolicy,
    turn: TurnControl,
    native_id: str,
    governor: tuple[int | None, float | None, str | None],
) -> tuple[AppRunResult, dict[str, Any] | None]:
    assert_live_calls_allowed("claude-app-run")
    options = build_app_options(run, session, policy, native_id, governor)
    checked = False
    model: str | None = None
    text: list[str] = []
    size = 0
    async with ClaudeSDKClient(options=options) as client:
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
                    if msg.subtype == "error_max_structured_output_retries":
                        raise ClaudeAppRunError("invalid_output")
                    raise ClaudeAppRunError("engine_error")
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
    raise ClaudeAppRunError("timed_out" if turn.expired() else "recovery_required")
