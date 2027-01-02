"""Claude driver boundary -- replaces the per-turn spawn pattern."""

# Phase 0 viability findings (2026-06-30)
#
# Auth:      ~/.claude.json shows billingType=stripe_subscription (Pro OAuth).
#            claude-code-sdk v0.0.25 uses the local 'claude' binary, which
#            inherits that OAuth session -- no API key required. Auth-compatible.
#
# SDK:       claude-agent-sdk uses --input-format stream-json to keep ONE claude
#            process alive and receive multiple user messages via ClaudeSDKClient.
#            This is the proven continuous-session mechanism. WINNER.
#            (Package was renamed claude-code-sdk -> claude-agent-sdk at v0.1.0;
#             ClaudeCodeOptions -> ClaudeAgentOptions.)
#
# Background: claude --bg + claude agents --json lets you *launch* but there is
#             no CLI mechanism to send follow-up prompts into the bg session from
#             outside. Log-reading only. Not viable as a multi-turn driver.
#
# RemoteControl: --remote-control exists but no documented programmatic protocol
#             was discoverable. Not viable without reverse-engineering.
#
# Winner: ClaudeSDKClientDriver using claude-code-sdk. [A102/R2] It is the ONE
#         Claude driver — the legacy print/resume CLI driver was deleted.
#
# Async note: The SDK is async (anyio). The existing CodingBackend protocol is
# sync (called via asyncio.to_thread). ClaudeSDKClientDriver therefore runs
# its own asyncio event loop inside the to_thread call using asyncio.run(),
# which is correct because to_thread runs in a threadpool worker with no
# running event loop in the thread.

import asyncio
import json
import logging
import math
import os
import re
import threading
import time
import uuid
from abc import ABC, abstractmethod
from collections import deque
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, is_dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from src.control.telemetry_sink import TelemetrySink

from src.backends.claude_access import (
    init_violation,
    managed_settings_dir,
    read_supported,
    require_cli,
    resolve_read_root,
    restricted_env,
    restricted_options,
)
from src.backends.claude_role_adapter import (
    CASE_SUBMISSION_TOOL_NAME,
    claude_system_prompt,
)
from src.backends.manager_mcp import (
    DISCOVERY_TIMEOUT_SEC,
    MANAGER_SERVER_NAME,
    ManagerToolsUnavailableError,
    manager_access,
    manager_server,
    require_manager_tools,
)

# [A108] Tool names resolve through the overlay-aware source (controller-authoritative
# when TOOL_PROFILES_DYNAMIC is ON, else the static seed) — same signatures as the
# adapter's static helpers, so the grant logic below is unchanged.
from src.backends.tool_profile_source import (
    base_tool_names,
    profile_tool_names,
    tool_profile_for_role,
)
from src.core.access import REVOKED_PREFIX, AccessError, AccessPolicy, parse_access
from src.core.activity import ActivityTool
from src.core.agent_credential import CREDENTIAL_FILE_ENV
from src.core.failure_markers import RATE_LIMIT_MARKERS, USAGE_LIMIT_MARKERS
from src.core.interfaces import ExecutionResult, Session
from src.core.native_session_status import (
    NATIVE_STATUS_MAX_SESSIONS,
    NativeJobLabel,
    NativeSessionReport,
    NativeSessionState,
)
from src.core.process_utils import process_tree_snapshot, terminate_snapshot
from src.core.roles import (
    MANAGER_ROLE_ID,
    WORKER_ROLE_ID,
    load_manager_role,
    load_worker_role,
)
from src.core.turn_liveness import ProgressClock, TurnControl

try:
    from claude_agent_sdk import CLIConnectionError as _CLIConnectionError
except Exception:  # pragma: no cover - SDK may not be importable in all envs
    _CLIConnectionError = None

logger = logging.getLogger(__name__)

_DEFAULT_TOOLS = ["Read", "Edit", "MultiEdit", "LS", "Grep", "Glob", "Bash"]

# Cache health thresholds
_CACHE_UNHEALTHY_CREATION_THRESHOLD = 50_000
_CACHE_UNHEALTHY_HIT_RATIO_THRESHOLD = 0.2


# ---------------------------------------------------------------------------
# Cache health helpers
# ---------------------------------------------------------------------------


@dataclass
class CacheStats:
    cache_read: int = 0
    cache_creation: int = 0
    input_tokens: int = 0
    output_tokens: int = 0

    @property
    def hit_ratio(self) -> float:
        total = self.cache_read + self.cache_creation
        if total == 0:
            return 1.0
        return self.cache_read / total

    @property
    def is_unhealthy(self) -> bool:
        return (
            self.cache_creation > _CACHE_UNHEALTHY_CREATION_THRESHOLD
            and self.hit_ratio < _CACHE_UNHEALTHY_HIT_RATIO_THRESHOLD
        )


def _plain_usage_dict(usage: Any) -> dict[str, Any] | None:
    """Return SDK usage as a plain dict, across SDK versions."""
    if usage is None:
        return None
    if isinstance(usage, dict):
        return usage
    if hasattr(usage, "model_dump"):
        data = usage.model_dump()
        return data if isinstance(data, dict) else None
    if is_dataclass(usage):
        data = asdict(usage)
        return data if isinstance(data, dict) else None
    if hasattr(usage, "__dict__"):
        data = vars(usage)
        return data if isinstance(data, dict) else None
    return None


# ---------------------------------------------------------------------------
# Turn outcome + error classification
# ---------------------------------------------------------------------------

# Phrases that mean "the cumulative context exceeded the model's window". These
# mirror the checks in src/services/result_text.py and src/orchestrator.py so the
# whole stack agrees on what "context_overflow" looks like. Keep them in sync.
_CONTEXT_OVERFLOW_MARKERS = (
    "prompt is too long",
    "context_window",
    "context window",
    "blocking_limit",
    "exceeds the maximum",
    "too many tokens",
)

# The quota wording (account window spent vs generic burst) is the ONE shared
# vocabulary in src/core/failure_markers.py, also read by the orchestrator's
# `_classify_error` and the failure label — never a local copy (A97).


def classify_error_text(
    text: str,
    *,
    subtype: str = "",
    api_error_status: int | None = None,
    rate_limit_rejected: bool = False,
) -> str:
    """Map a backend error result to an ExecutionResult.error_class.

    Prefers the SDK's own structured terminal signals over guessing from free
    text — ``subtype``/``api_error_status`` come straight off the
    ``ResultMessage`` (see ``_outcome_from_result``) instead of being pattern-
    matched out of a concatenated error string, which used to collapse every
    unrecognized case into the generic ``"backend_error"`` bucket even when
    the SDK told us exactly what happened.

    Returns ``"max_turns"`` when the CLI stopped the turn for hitting its
    turn budget (not a "wording" case — it never appears in free text);
    ``"upstream_error"`` when the terminal result carries an ``api_error_status``
    (429/500/502/503/529 — the turn's own lifecycle finished fine, but the
    Anthropic API call underneath it failed, almost always transient
    infra); ``"usage_limit"`` when the turn saw a REJECTED ``RateLimitEvent``
    (the provider's own refusal, A78 §3 — same precedence as the orchestrator:
    a 5xx status still wins); ``"context_overflow"``/``"usage_limit"`` from
    free-text markers as before; else the true fallback ``"backend_error"``.

    ``text`` is the SDK's own error string (``errors``, else the ``is_error``
    result string, which the CLI fills from its API-error message) — never the
    agent's narration, which travels separately as ``salvaged_output``.
    """
    if subtype == "error_max_turns":
        return "max_turns"
    if api_error_status == 401:
        return "auth"
    if api_error_status == 429:
        return "usage_limit"
    if api_error_status is not None and api_error_status >= 500:
        return "upstream_error"
    if rate_limit_rejected:
        return "usage_limit"
    if api_error_status is not None:
        return "upstream_error"
    low = (text or "").lower()
    if "not logged in" in low:
        return "auth"
    # Precedence is intentional: context_overflow is checked first because it has a
    # SPECIFIC recovery (compact / new session), so on the rare string that carries
    # both markers the actionable "/compact" banner wins. (The orchestrator's own
    # _classify_error checks rate_limit before context_overflow for retry policy —
    # that divergence only affects a pathological both-markers is_error result and
    # is harmless: the worst case is a bounded rate-limit retry of a compact-able
    # turn. Do not reorder either side to "align" them without weighing that.)
    if any(m in low for m in _CONTEXT_OVERFLOW_MARKERS):
        return "context_overflow"
    if any(m in low for m in USAGE_LIMIT_MARKERS):
        return "usage_limit"
    if any(m in low for m in RATE_LIMIT_MARKERS):
        return "rate_limit"
    return "backend_error"


# Safety cap for the ONE pathological case — a genuine context overflow can leave a
# very large trailing assistant dump. Every other error turn (usage limit, plain
# backend error) delivers the agent's FULL response inline: truncating a real,
# complete answer down to a 4k preview was the defect that made a finished turn read
# as a broken one. The full text is also stored untruncated in the DB (reply_text).
_SALVAGE_INLINE_CAP = 24000


# Leading banner of every salvaged error reply. Shared with the orchestrator so
# the session-status salvage detection can recognize "the agent did work, then
# its terminal wrap-up failed" without depending on error_class (which the
# orchestrator reclassifies) or files_modified (empty when the work is committed).
SALVAGE_ERROR_BANNER = (
    "⚠️ The turn ended with a backend error before a final summary. "
    "The agent's progress up to that point is below."
)


def _reset_hint(error_text: str) -> str:
    """Extract a human 'resets <when>' hint from a usage-limit error string, if any.
    e.g. "You've hit your session limit · resets 4:40pm (Europe/Kiev)" -> "4:40pm (Europe/Kiev)".
    """
    m = re.search(r"resets?\s+([^\n\"\}·]{1,50})", error_text or "", flags=re.IGNORECASE)
    return m.group(1).strip() if m else ""


def _is_login_refusal(text: str) -> bool:
    """Recognize only the CLI's synthetic refusal, never agent narration."""
    return bool(re.fullmatch(r"not logged in\s*·\s*please run /login", text.strip(), re.IGNORECASE))


def _build_salvaged_reply(error_class: str, salvaged: str, error_text: str = "") -> str:
    """Compose the user-facing reply for an error turn: a short honest banner
    followed by the agent's salvaged work. Never returns the raw error string alone
    (the original bug), and never truncates a real answer (usage_limit /
    backend_error deliver the FULL response — only a context overflow is capped).
    """
    salvaged = (salvaged or "").strip()
    if error_class == "auth":
        signed_out = _is_login_refusal(salvaged) or (
            not salvaged and "not logged in" in error_text.casefold()
        )
        banner = (
            "Claude is signed out on this session's node. No work was completed. "
            if signed_out
            else "Claude authentication failed on this session's node. "
        )
        banner += (
            "Open Home → Claude accounts, sign in on the same node, then send your message again. "
            "In the web chat, enter /login to open the account panel."
        )
        return banner if signed_out or not salvaged else f"{banner}\n\n---\n\n{salvaged}"
    if error_class == "cancelled":
        banner = "Stopped by you."
        if salvaged:
            banner += " The agent's progress before stopping is below."
    elif error_class == "context_overflow":
        banner = (
            "⚠️ Context window full — the agent did the work but ran out of room to "
            "write its final summary. Use /compact or start a new session to continue."
        )
    elif error_class == "usage_limit":
        reset = _reset_hint(error_text)
        when = f" — resets {reset}" if reset else ""
        banner = (
            f"⏳ Claude usage limit reached{when}. This is NOT a task failure — the "
            f"agent's full response so far is below, and the turn resumes automatically "
            f"once the limit resets."
        )
    elif error_class == "upstream_error":
        banner = (
            "⚠️ Anthropic's API returned an error while finishing this turn — the "
            "turn itself ran fine, the failure was in the underlying API call "
            "(almost always transient). The agent's progress so far is below; "
            "this retries automatically."
        )
    elif error_class == "max_turns":
        banner = (
            "⚠️ The turn hit its max-turns limit before writing a final summary. "
            "The agent's progress so far is below — increase CLAUDE_SDK_MAX_TURNS "
            "or split the task to let it finish."
        )
    elif error_class == "sdk_stream_closed":
        banner = (
            "⚠️ The connection to the agent closed before it sent a final summary "
            "(the backend stream dropped). The agent's progress up to that point is "
            "below; this retries automatically."
        )
    else:
        banner = SALVAGE_ERROR_BANNER
    if not salvaged:
        return banner
    body = salvaged
    # Only the giant context-overflow dump is capped; a real answer is delivered whole.
    if error_class == "context_overflow" and len(body) > _SALVAGE_INLINE_CAP:
        head = body[:_SALVAGE_INLINE_CAP].rstrip()
        omitted = len(body) - len(head)
        body = head + f"\n\n[… {omitted:,} more chars — open the full reply in the web UI …]"
    return f"{banner}\n\n---\n\n{body}"


def _make_activity_cb(session_id: str | None, task_id: str | None):
    """Return a thread-safe publisher bound to this SDK invocation's IDs."""
    if not session_id or not task_id:
        return None

    def cb(category: str, tool: str | None = None) -> None:
        from src.core.activity import publish_activity

        publish_activity(
            session_id=session_id,
            task_id=task_id,
            category=category,
            tool=tool,
        )

    return cb


def _claude_activity_tool(name: object) -> ActivityTool | None:
    """Allowlist SDK tool names before they can influence a live label."""
    if not isinstance(name, str):
        return None
    tools: dict[str, ActivityTool] = {
        "bash": "Bash",
        "read": "Read",
        "edit": "Edit",
        "write": "Write",
        "glob": "Glob",
        "grep": "Grep",
        "task": "Task",
        "websearch": "WebSearch",
        "webfetch": "WebFetch",
        "notebookedit": "NotebookEdit",
    }
    return tools.get(name.casefold())


@dataclass
class TurnOutcome:
    """Structured result of one SDK turn — carries the error signal so an
    ``is_error`` ResultMessage is never silently treated as a success reply."""

    output: str
    backend_session_id: str
    raw_ndjson: str
    is_error: bool = False
    error_class: str = ""
    error_text: str = ""
    # The last streamed assistant narration — the real work done this turn,
    # surfaced when the terminal result was an error (e.g. wrap-up overflow).
    salvaged_output: str = ""
    # True when this turn was NOT triggered by a user query we sent — i.e. the
    # live session continued on its own (a run_in_background job finished and the
    # agent produced a follow-up). These are delivered as proactive messages.
    proactive: bool = False
    # [A82 Stage 3 rework] The late real reply of a MANAGED turn whose caller
    # already hit its deadline (turn held in recovery). Delivered through the
    # proactive sink so the carrier can commit it to the held turn — never
    # dropped into an unread future.
    late_managed: bool = False
    # [A82 Stage 3 rework 5] The managed turn identity (the echoed prompt uuid)
    # a late reply belongs to — the carrier binds it to EXACTLY that attempt.
    managed_turn_uuid: str = ""


@dataclass
class _TurnAccumulator:
    """Per-turn scratch state built up by the persistent stream reader.

    One accumulator spans the messages of a single agent turn (all the
    ``AssistantMessage`` deltas up to and including the terminal
    ``ResultMessage``). It is reset after every ``ResultMessage`` so the next
    turn — solicited or autonomous — starts clean.
    """

    last_assistant_text: str = ""
    backend_session_id: str = ""
    ndjson_lines: list[str] = field(default_factory=list)
    # True once this turn saw a REJECTED RateLimitEvent — the provider's own
    # structured refusal (A78 §3), a classification signal for the driver.
    rate_limit_rejected: bool = False
    # Restricted sessions: this turn's ``init`` message was checked (#475).
    policy_checked: bool = False


# [A82 Stage 4b rework] Operator cancels armed for a managed turn uuid whose
# prompt is not registered on any SDK loop yet (the CLI process may still be
# spawning). Consumed by `_SDKSession._submit_turn` in the same loop step that
# would register the prompt: an armed turn is never submitted (typed
# not-submitted conflict ⇒ the carrier releases it not-invoked ⇒ `cancelled`).
# Keyed by the carrier's per-attempt uuid (globally unique); bounded.
_ARMED_CANCEL_LOCK = threading.Lock()
_ARMED_CANCELS: dict[str, float] = {}
_ARMED_CANCEL_CAP = 256


def arm_managed_cancel(turn_uuid: str) -> None:
    if not turn_uuid:
        return
    with _ARMED_CANCEL_LOCK:
        _ARMED_CANCELS.pop(turn_uuid, None)
        _ARMED_CANCELS[turn_uuid] = time.monotonic()
        while len(_ARMED_CANCELS) > _ARMED_CANCEL_CAP:
            _ARMED_CANCELS.pop(next(iter(_ARMED_CANCELS)))


def disarm_managed_cancel(turn_uuid: str) -> bool:
    with _ARMED_CANCEL_LOCK:
        return _ARMED_CANCELS.pop(turn_uuid or "", None) is not None


@dataclass
class _PendingTurn:
    """A user query we sent and are still awaiting the terminal result for.

    The reader fulfils ``future`` when the matching ``ResultMessage`` arrives.
    ``progress_cb`` is the activity callback for *this* turn, routed by the
    reader while this turn is the active (head) one.

    [A82 Stage 3 rework 4] Turns are correlated by ECHO: the query is written
    with a caller-chosen ``turn_uuid`` and the session runs with
    ``--replay-user-messages``, so the CLI echoes a ``UserMessage`` whose
    ``uuid`` is ours when (and only when) it begins the turn that processes our
    prompt (verified live, §15 spike). The turn is served EXACTLY the
    ``ResultMessage`` that closes the turn begun by that echo; any other turn's
    result (an autonomous continuation, a turn already running at submit) goes
    to the proactive sink.
    """

    future: "asyncio.Future"
    progress_cb: Any = None
    usage_cb: Callable[[dict[str, object], str], None] | None = None
    turn_uuid: str | None = None
    echo_seen: bool = False
    native_next: bool = False
    native_command_completed: bool = False
    local_command: bool = False
    # The managed caller hit its deadline; the eventual reply is routed as
    # ``late_managed`` instead of being set on an unread future.
    abandoned: bool = False
    # [A82 Stage 4b] Operator cancel armed before this turn began (no echo
    # yet): the interrupt is sent the moment its echo starts the turn.
    cancel_requested: bool = False


class PolicyNotEnforcedError(RuntimeError):
    """A restricted session could not be shown to run under its access level.
    Nothing it produced may be returned (#475)."""


class SessionRevokedError(PolicyNotEnforcedError):
    """The engine itself broke the level. The session is finished: its transcript
    may hold the discarded output, so it is never respawned or resumed."""


class SDKStreamEndedError(RuntimeError):
    """The SDK message stream ended before a pending turn emitted ResultMessage.

    ``salvaged`` carries the agent's accumulated assistant text (if any) that
    the reader built up before the stream died, and ``raw_ndjson`` the partial
    NDJSON. These let the caller DELIVER the work the agent already produced
    instead of dropping it — the stream-close analogue of the ``is_error``
    ResultMessage salvage path.
    """

    def __init__(self, reason: str, salvaged: str = "", raw_ndjson: str = "") -> None:
        self.reason = reason
        self.salvaged = (salvaged or "").strip()
        self.raw_ndjson = raw_ndjson or ""
        super().__init__(
            "SDK session stream closed before the turn completed "
            f"({reason}; missing terminal ResultMessage)"
        )


def parse_cache_stats_from_ndjson(raw_stdout: str) -> CacheStats | None:
    """Extract first usage stats from NDJSON stream output."""
    for line in raw_stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            d = json.loads(line)
        except Exception:
            continue
        # Usage is in assistant message or result
        usage = None
        if d.get("type") == "assistant":
            msg = d.get("message", {})
            usage = msg.get("usage") if isinstance(msg, dict) else None
        elif d.get("type") == "result":
            usage = d.get("usage")
        if usage and isinstance(usage, dict):
            return CacheStats(
                cache_read=int(usage.get("cache_read_input_tokens", 0)),
                cache_creation=int(usage.get("cache_creation_input_tokens", 0)),
                input_tokens=int(usage.get("input_tokens", 0)),
                output_tokens=int(usage.get("output_tokens", 0)),
            )
    return None


# ---------------------------------------------------------------------------
# Driver ABC
# ---------------------------------------------------------------------------


class ClaudeDriver(ABC):
    """Narrow interface all Claude execution drivers must implement."""

    @abstractmethod
    def start_session(
        self,
        session: Session,
        message: str,
        *,
        model: str | None = None,
        telemetry_context: Any = None,
        telemetry_sink: "TelemetrySink | None" = None,
        proc_env: dict[str, str] | None = None,
    ) -> ExecutionResult: ...

    @abstractmethod
    def send_turn(
        self,
        session: Session,
        message: str,
        *,
        model: str | None = None,
        telemetry_context: Any = None,
        telemetry_sink: "TelemetrySink | None" = None,
        proc_env: dict[str, str] | None = None,
    ) -> ExecutionResult: ...

    @abstractmethod
    def cancel(self, session: Session) -> None: ...

    @abstractmethod
    def close(self, session: Session) -> None: ...

    def provision_sender_capability(self, session_id: str, token: str | None) -> bool:
        """[A82 Stage 5] Per-session sender tool; only the SDK driver has one."""
        return False

    def driver_type(self) -> str:
        return type(self).__name__


# ---------------------------------------------------------------------------
# ClaudeSDKClientDriver  (primary continuous driver)
# ---------------------------------------------------------------------------


def _mcp_jobs_configured() -> bool:
    try:
        cfg = json.loads((Path.home() / ".claude.json").read_text(encoding="utf-8"))
        return "jobs" in cfg.get("mcpServers", {})
    except Exception:
        return False


def _registered_manager_env() -> dict[str, object]:
    """Settings of the operator's own 'manager' entry in ~/.claude.json, if any."""
    try:
        cfg = json.loads((Path.home() / ".claude.json").read_text(encoding="utf-8"))
        return dict(cfg["mcpServers"]["manager"].get("env") or {})
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def _session_allowed_tools(
    role: str | None = None,
    *,
    case_submission_enabled: bool = False,
) -> list[str]:
    """Assemble a Claude session's allowed-tool list: the built-in defaults, the
    UNIVERSAL base profile, and the role's own profile. Pure + gated so the grant
    logic is unit-testable without booting the SDK.

    Layering (provider-neutral, one source each):
      1. ``_DEFAULT_TOOLS`` — Claude's built-in file/shell tools.
      2. ``base_tool_names()`` (BASE_TOOL_PROFILE) — universal MCP tools every role
         gets; granted only when the jobs server is configured on the node.
      3. The role's own profile, resolved via ``tool_profile_for_role`` — the ONE
         role→profile map. A new role/subtype is a registry entry, not a branch
         here. The 'manager' server behind ``manager_v1`` is attached by the
         session itself (``manager_mcp``), not by the node's configuration. The
         protected assignment-submission tool is granted only to a Worker holding a
         Case claim capability, independently of the general role profile.

    The Manager grant is scoped per session via the role→profile registry.
    """
    tools = list(_DEFAULT_TOOLS)
    if _mcp_jobs_configured():
        tools.extend(base_tool_names())
    if role:
        role_tools = [
            name
            for name in profile_tool_names(tool_profile_for_role(role))
            if name != CASE_SUBMISSION_TOOL_NAME
        ]
        if role == WORKER_ROLE_ID and case_submission_enabled:
            role_tools.append(CASE_SUBMISSION_TOOL_NAME)
        tools.extend(role_tools)
    return tools


def _governor_option_kwargs(
    max_turns: int | None,
    max_budget_usd: float | None,
) -> dict[str, Any]:
    """[A53] The ClaudeAgentOptions governor kwargs for an SDK session.

    Returns ``max_turns`` / ``max_budget_usd`` ONLY when set to a positive value —
    so an unconfigured session passes neither and boots byte-identically to the
    pre-A53 path. Pure + module-level so the enforcement wiring is unit-testable
    without booting the SDK. Both are first-class ClaudeAgentOptions fields; the
    SDK halts the session on breach (surfaced honestly, not a silent stall)."""
    kw: dict[str, Any] = {}
    if isinstance(max_turns, int) and not isinstance(max_turns, bool) and max_turns > 0:
        kw["max_turns"] = max_turns
    if (
        isinstance(max_budget_usd, (int, float))
        and not isinstance(max_budget_usd, bool)
        and max_budget_usd > 0
    ):
        kw["max_budget_usd"] = float(max_budget_usd)
    return kw


# ---------------------------------------------------------------------------
# SDK stdout stream resilience  (stream-poisoning → dead session)
# ---------------------------------------------------------------------------
#
# The SDK transport reads the CLI's stream-json stdout by ACCUMULATING text into
# a buffer and speculatively json.loads()-ing it, because a chunk boundary can
# split one JSON message. It only skips a non-JSON line when the buffer is
# EMPTY. So if anything unparseable ever lands while the buffer holds a partial
# message, that buffer can never parse again: it keeps growing with every
# following message until it trips `max_buffer_size` (default 1 MB), at which
# point the transport raises and our reader loop tears the whole session down.
#
# Observed live on the Windows node (8 incidents, 2026-08-13/14): NO CLI
# transcript on that box has a line anywhere near 1 MB (215 transcripts / 7
# days, max 149 KB), so the overflow was never a legitimately large message —
# it was a poisoned buffer swallowing the rest of the stream.
#
# Two defects, two fixes, both here:
#   1. ONE bad frame must not kill a live session. Resync instead: when the
#      current line parses as a complete message on its own, the accumulated
#      prefix is provably garbage — drop it, keep the session, and carry on.
#   2. The poison bytes were never recorded, which is why this stayed
#      unexplained across deploys. Log a bounded sample of the discarded buffer
#      so the NEXT occurrence names its own cause.
# The hard ceiling stays as a memory bound, but discards-and-continues instead
# of raising, and is raised well above any real message.

_STREAM_BUFFER_BYTES = 16 * 1024 * 1024
_POISON_SAMPLE_CHARS = 500
_stream_resync_installed = False

# [A102] Per-session identity keys that MUST come from the session's own proc_env,
# never inherited from the worker process env.  A worker restarted mid-agent-turn
# (2026-09-09) captures a dead identity in os.environ; any session started after
# that restart would inherit the stale values unless we force-override them.
_AGENT_IDENTITY_KEYS: frozenset[str] = frozenset(
    {
        "SESSION_ID",
        "AI_TEAM_SESSION_ID",
        "AI_TEAM_TURN_ID",
        "AI_TEAM_INVOCATION_ID",
        CREDENTIAL_FILE_ENV,
    }
)


def _log_stream_poison(discarded: str, reason: str) -> None:
    """Record a bounded, escaped sample of stdout text that could never parse.

    ``repr`` on purpose: the whole question is WHICH bytes poison the pipe, so
    control characters, ANSI escapes and \\r must stay visible."""
    logger.error(
        "event=sdk_stream_poison reason=%s discarded_chars=%d head=%s tail=%s",
        reason,
        len(discarded),
        repr(discarded[:_POISON_SAMPLE_CHARS]),
        repr(discarded[-_POISON_SAMPLE_CHARS:]) if len(discarded) > _POISON_SAMPLE_CHARS else "''",
    )


def _resync_stdout_reader(read_lines, max_buffer_size: int):
    """Return an async iterator of parsed CLI messages that survives poisoning.

    ``read_lines`` is the transport's raw stdout chunk iterator. Pure w.r.t. the
    SDK (it only needs *something* async-iterating strings), which is what makes
    the parse contract unit-testable without spawning a CLI."""

    async def _iter():
        json_buffer = ""
        async for chunk in read_lines:
            # TextReceiveStream yields arbitrary chunks, including boundaries
            # inside JSON strings. Stripping a chunk corrupts message content.
            chunk_str = chunk
            if not chunk_str:
                continue
            for raw_line in chunk_str.split("\n"):
                line = raw_line if json_buffer else raw_line.lstrip()
                if not line:
                    continue
                # Non-JSON noise while nothing is half-parsed: skip it, exactly
                # like the SDK does. This is the case that never hurt anyone.
                if not json_buffer and not line.startswith("{"):
                    logger.debug("skipping non-JSON CLI stdout line: %s", line[:200])
                    continue
                json_buffer += line
                if len(json_buffer) > max_buffer_size:
                    # Apply the bound before decoding complete frames too.
                    # Drop and resync rather than end the native session.
                    _log_stream_poison(json_buffer, "overflow")
                    # A new bounded frame can be what crossed the ceiling.
                    json_buffer = (
                        line if len(line) <= max_buffer_size and line.startswith("{") else ""
                    )
                    if not json_buffer:
                        continue
                try:
                    data = json.loads(json_buffer)
                except json.JSONDecodeError:
                    # The buffer is either a genuine partial message (normal —
                    # keep accumulating) or poisoned. Distinguish them: if THIS
                    # line is a complete message by itself, everything before it
                    # is garbage that would otherwise eat the rest of the stream.
                    if len(json_buffer) > len(line) and line.startswith("{"):
                        try:
                            standalone = json.loads(line)
                        except json.JSONDecodeError:
                            standalone = None
                        if standalone is not None:
                            _log_stream_poison(json_buffer[: -len(line)], "resync")
                            json_buffer = ""
                            yield standalone
                            continue
                    continue
                json_buffer = ""
                yield data

    return _iter()


def _client_pid(client: Any) -> int:
    """pid of a connected ClaudeSDKClient's claude process (0 when unknown).

    The SDK keeps it private (``_transport._process``); a custom transport or a
    future SDK layout simply yields 0, which disables only the tree-kill.
    """
    proc = getattr(getattr(client, "_transport", None), "_process", None)
    pid = getattr(proc, "pid", 0)
    return pid if isinstance(pid, int) else 0


def _native_next_configured() -> bool:
    return (
        os.getenv("CLAUDE_NATIVE_SESSION_STATUS") == "1"
        and os.getenv("CLAUDE_NATIVE_NEXT_INPUT") == "1"
    )


def _stream_prompt_disposition(frame: dict[str, Any]) -> dict[str, Any]:
    # The pinned SDK consumes this frame in its read-until-idle path but its
    # public continuous reader omits it. Retain the terminal lifecycle frames
    # in the existing stream so a hook-blocked prompt can settle observably.
    if frame.get("type") == "command_lifecycle" and frame.get("state") in (
        "completed",
        "discarded",
    ):
        return {**frame, "type": "system", "subtype": "command_lifecycle"}
    return frame


def _install_sdk_stream_resync() -> None:
    """Patch the SDK transport's stdout reader with the resyncing one.

    Patching (rather than injecting a custom Transport) is deliberate and
    minimal: a custom transport bypasses the SDK's own connect path
    (resume materialisation, exit-code handling), while this replaces exactly
    the parse loop that is broken and leaves everything else untouched.
    Idempotent, and a no-op if the SDK internals ever move — the driver must
    still boot on an SDK whose private module layout changed."""
    global _stream_resync_installed
    if _stream_resync_installed:
        return
    try:
        import anyio
        from claude_agent_sdk._errors import CLIConnectionError, ProcessError
        from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport
    except Exception:  # pragma: no cover - SDK internals unavailable
        logger.warning("event=sdk_stream_resync_unavailable", exc_info=True)
        return

    async def _read_messages_impl(self):  # type: ignore[no-untyped-def]
        if not self._process or not self._stdout_stream:
            raise CLIConnectionError("Not connected")
        try:
            async for data in _resync_stdout_reader(self._stdout_stream, self._max_buffer_size):
                self._check_claude_version(data)
                yield _stream_prompt_disposition(data) if _native_next_configured() else data
        except anyio.ClosedResourceError:
            pass
        except GeneratorExit:
            # Closing an async generator must not fall through to an await.
            return
        # Preserved verbatim from the SDK: a non-zero exit is still an error.
        try:
            returncode = await self._process.wait()
        except Exception:
            returncode = -1
        if returncode is not None and returncode != 0:
            self._exit_error = ProcessError(
                f"Command failed with exit code {returncode}",
                exit_code=returncode,
                stderr="Check stderr output for details",
            )
            raise self._exit_error

    SubprocessCLITransport._read_messages_impl = _read_messages_impl
    _stream_resync_installed = True
    logger.info("event=sdk_stream_resync_installed max_buffer_bytes=%d", _STREAM_BUFFER_BYTES)


class _SDKSession:
    """Holds the live async SDK client and its dedicated asyncio event loop,
    both running in a background daemon thread.

    Lifecycle:
      - Created when start_session() is first called.
      - Stays alive until close() or cancel() is called.
      - send_turn() submits work to the background thread.
    """

    # The SDK's own control-protocol handshake (query.initialize) has a 60s
    # floor. Wait comfortably past that or a legitimately-in-progress connect()
    # reads as a false failure -- the subprocess keeps running on the worker
    # while the gateway reports "failed to connect", orphaning the live task.
    _CONNECT_TIMEOUT_SEC = 90

    def __init__(
        self,
        session_key: str,
        cwd: str,
        model: str | None,
        proc_env: dict[str, str],
        *,
        effort: str | None = None,
        resume: str | None = None,
        system_prompt: dict[str, object] | None = None,
        allowed_tools: list[str] | None = None,
        setting_sources: list[str] | None = None,
        max_turns: int | None = None,
        max_budget_usd: float | None = None,
        cli_path: str | None = None,
        sender_slot: Any | None = None,
        case_capability: str | None = None,
        case_capability_birth: bool = False,
        manager_access: str | None = None,
        access: AccessPolicy | None = None,
    ):
        # The session's access level (#475). None ⇒ an ordinary session.
        self.access = access
        self.session_key = session_key
        self.cwd = cwd
        self.model = model
        self.effort = effort
        self.resume = resume
        # SDK result USD is cumulative, including spend restored on resume.
        # A fresh process has a zero baseline; a resumed first turn is unknown.
        self._cost_baseline: float | None = None if resume else 0.0
        self._cost_session_id: str | None = resume
        self.proc_env = proc_env
        # Explicit CLI binary for this session. None ⇒ the SDK's bundled
        # claude executable (the legacy path). Set it to run workers on a
        # newer CLI than the one pinned inside the installed SDK.
        self.cli_path = cli_path
        # pid of this session's claude process (0 until connected) — lets close
        # kill its whole tree and the worker's sweep tell owned children apart.
        self.pid: int = 0
        # [A53] Governor ceilings for this SDK session (None ⇒ no cap ⇒ legacy).
        self.max_turns = max_turns
        self.max_budget_usd = max_budget_usd
        # [A38] Role-boot injection: when set (manager session, flag ON), the
        # options build appends the role's system_prompt and uses the pre-scoped
        # tool list. Both None ⇒ the default path (byte-identical to pre-A38).
        self.system_prompt = system_prompt
        self.allowed_tools = allowed_tools
        # [autonomy] Filesystem settings to load. The SDK leaves this None by
        # default, which does NOT load project CLAUDE.md — a role-bound session
        # would boot with its behavior system-prompt but ZERO project orientation.
        # We set ["project"] for role sessions so the repo CLAUDE.md (the project
        # layer: canonical docs + how to find open work) reaches the agent. The
        # SDK only emits --setting-sources when this is non-None; None ⇒
        # byte-identical legacy boot.
        self.setting_sources = setting_sources
        # [A82 Stage 5] This session's sender slot (agent_sender.SenderSlot),
        # shared by reference with the driver so a rotation/revocation reaches
        # the live process. None ⇒ no sender tool (byte-identical options).
        self.sender_slot = sender_slot
        self.case_capability = case_capability
        self.case_capability_birth = case_capability_birth
        # Which Manager MCP surface this process carries (manager_mcp.manager_access).
        self.manager_access = manager_access
        # Why this process was stopped for not holding its access level.
        self.policy_violation: str = ""
        self.backend_session_id: str = ""
        self._lock = threading.Lock()  # serialises concurrent send_turn calls
        self._loop: asyncio.AbstractEventLoop | None = None
        self._client: Any = None  # ClaudeSDKClient
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._error: Exception | None = None
        self._closed = False
        self._native_status_enabled = os.getenv("CLAUDE_NATIVE_SESSION_STATUS") == "1"
        self._native_status = NativeSessionReport()
        self._native_background_ids: set[str] = set()
        self._native_next_input_enabled = _native_next_configured()
        self._native_state_seen = False
        self._native_result_ids_seen = False
        # Persistent stream reader + FIFO of unfulfilled user turns. The reader
        # drains receive_messages() continuously so a result is NEVER left
        # buffered to be mis-attributed to the next query (the -1 turn offset
        # bug). Every entry is touched only on the SDK loop thread.
        self._reader_task: asyncio.Task | None = None
        self._pending: deque[_PendingTurn] = deque()
        # Sink for autonomous turns (background-job continuations). Set by the
        # driver; called as on_proactive(session_key, outcome) off the loop.
        self._on_proactive: Any | None = None
        # [A82 Stage 2] Native background-task lifecycle tracking for the
        # quiescence oracle (design §6, Stage 0 §3). The installed SDK 0.2.110
        # emits TaskUpdatedMessage / TaskNotificationMessage for run_in_background
        # tasks; we record each task_id's latest status so `is_quiescent()` can
        # answer the CONJUNCTION Stage 0 requires. Touched only on the SDK loop
        # thread (reader) except the read in the oracle, which reads a plain dict
        # snapshot — a benign race that can only make the oracle MORE conservative.
        self._bg_task_status: dict[str, str] = {}
        # [A82 Stage 3 rework 4] Echo correlation state. `_turn_owner` is the
        # managed pending whose echoed UserMessage began the CURRENT CLI turn;
        # the next ResultMessage closes that turn and is served to it.
        # their echo, so a later echo still routes their reply as late_managed.
        self._turn_owner: _PendingTurn | None = None
        # Every carrier turn requires the CLI's user-message echo for correlation.
        self._replay_user_messages: bool = True
        # [A82 Stage 3 rework 6] True once the reader loop has ended for ANY
        # reason (normal EOF on a clean CLI exit included): the CLI is gone, no
        # backend work can be in flight. Managed-visible only.
        self._reader_ended: bool = False
        # How long a managed caller waits, after its deadline, for the loop to
        # run the abandon step before it may attest "not submitted".
        self._abandon_wait_sec: float = 5.0
        # Progress clock of the current managed turn: reset per managed send,
        # touched by the reader on EVERY native message, so a long turn that
        # keeps streaming is never given up on (only a stall / the hard cap is).
        self._turn_progress: ProgressClock = ProgressClock()
        # Late managed replies handed to the sink but not yet accepted by it —
        # the session is not quiescent until the carrier has taken them.
        self._late_handoffs: int = 0
        # True once the terminal ResultMessage of the most recent query has been
        # observed. A fresh session with no query yet is trivially "last query
        # terminal" = True. Set False when a managed/legacy query is submitted,
        # True when its terminal ResultMessage is dispatched.
        self._last_query_terminal: bool = True
        # True when an AssistantMessage has arrived with no subsequent terminal
        # ResultMessage — i.e. a model continuation is IN FLIGHT. A background
        # task finishing and the agent then autonomously continuing (assistant
        # text, no result yet) is NOT quiescence even though the task is terminal
        # and _pending is empty (Stage 0 §3 / SDK04b). Reset on each ResultMessage.
        self._assistant_in_flight: bool = False
        # [A82 Stage 4b] True once ANY query was written to this CLI process. A
        # process that never received a query has no turn/background work of
        # its own, so the first ResultMessage it emits answers our first
        # prompt — the attribution a local slash command (`/compact`, which the
        # CLI does NOT echo back) relies on.
        self._ever_submitted: bool = False

    def _log_cli_stderr(self, line: str) -> None:
        """Sink for the CLI subprocess's stderr.

        Nothing captured this before, so every stream-death post-mortem ended at
        "stderr unavailable". Bounded per line; the CLI is normally silent here,
        so anything that shows up is diagnostic by definition."""
        text = (line or "").strip()
        if not text:
            return
        logger.warning("event=sdk_cli_stderr session_key=%s line=%s", self.session_key, text[:500])

    def start(self) -> None:
        """Boot the background event loop and SDK client."""
        self._thread = threading.Thread(
            target=self._run_loop, daemon=True, name=f"claude-sdk-{self.session_key[:8]}"
        )
        self._thread.start()
        if not self._ready.wait(timeout=self._CONNECT_TIMEOUT_SEC):
            self._closed = True
            if self._loop and self._loop.is_running():
                self._loop.call_soon_threadsafe(lambda: None)
            raise TimeoutError(f"SDK session failed to connect within {self._CONNECT_TIMEOUT_SEC}s")
        if self._error:
            raise self._error

    def _run_loop(self) -> None:
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._async_run())
        except Exception as e:
            self._error = e
        finally:
            # start() may still be waiting. Without this it reports only a timeout.
            self._ready.set()
            try:
                self._loop.run_until_complete(self._loop.shutdown_asyncgens())
                self._loop.run_until_complete(self._loop.shutdown_default_executor(timeout=25))
            finally:
                self._loop.close()

    def _sdk_options(self) -> Any:
        """Build this session's ``ClaudeAgentOptions`` (pure; no spawn).

        [A82 Stage 5] A session with a sender slot gets the in-process
        ``send_instruction`` SDK MCP server under its own name in
        ``mcp_servers`` — ADDED to the user/project servers the CLI loads
        (``strict_mcp_config`` stays off; settings/env untouched). The secret
        stays in carrier memory: no CLI env, argv or config file carries it."""
        from claude_agent_sdk import ClaudeAgentOptions  # noqa: F401 — verify this SDK exposes the required API

        if self.access is not None:
            return self._restricted_sdk_options(ClaudeAgentOptions, self.access)
        tools = self.allowed_tools if self.allowed_tools is not None else _session_allowed_tools()
        mcp_servers: dict[str, Any] = {}
        slot = getattr(self, "sender_slot", None)
        if slot is not None:
            from src.control.agent_sender import (
                SENDER_SERVER_NAME,
                TOOL_FQNS,
                build_claude_sender_server,
            )

            tools = [*tools, *TOOL_FQNS]
            mcp_servers[SENDER_SERVER_NAME] = build_claude_sender_server(slot)
        if self.manager_access:
            mcp_servers[MANAGER_SERVER_NAME] = manager_server(
                self.session_key,
                self.case_capability,
                birth=self.case_capability_birth,
                base_env=_registered_manager_env(),
            )
        return ClaudeAgentOptions(
            cwd=self.cwd,
            allowed_tools=tools,
            permission_mode="bypassPermissions",
            # Per-session identity keys (A102): always resolve from this session's
            # proc_env, never from the worker process env — a stale SESSION_ID
            # captured at worker startup must never shadow a live session's identity.
            # All other keys use the existing "supplement, don't override" filter.
            env={
                **{
                    k: v
                    for k, v in self.proc_env.items()
                    if k in _AGENT_IDENTITY_KEYS or k not in os.environ
                },
                **(
                    {"CLAUDE_CODE_EMIT_SESSION_STATE_EVENTS": "1"}
                    if self._native_status_enabled
                    else {}
                ),
            },
            # Raised far above any real message (observed max on a live node:
            # 149 KB) so the ceiling is a memory bound, not a failure mode.
            max_buffer_size=_STREAM_BUFFER_BYTES,
            # The CLI's own stderr was never captured, which is why every past
            # incident report ended at "unavailable". Bounded (WARNING-level,
            # one line per emission) — this stream is normally silent.
            stderr=self._log_cli_stderr,
            **({"cli_path": self.cli_path} if self.cli_path else {}),
            **({"model": self.model} if self.model else {}),
            **({"effort": self.effort} if self.effort else {}),
            **({"resume": self.resume} if self.resume else {}),
            **({"system_prompt": self.system_prompt} if self.system_prompt else {}),
            **({"setting_sources": self.setting_sources} if self.setting_sources else {}),
            **_governor_option_kwargs(self.max_turns, self.max_budget_usd),
            # [A82 Stage 3 rework 4] Echo correlation for managed turns.
            **(
                {"extra_args": {"replay-user-messages": None}} if self._replay_user_messages else {}
            ),
            **({"mcp_servers": mcp_servers} if mcp_servers else {}),
        )

    def _restricted_sdk_options(self, options_type: Any, access: AccessPolicy) -> Any:
        """The options of a restricted session, built from scratch: nothing of
        the ordinary build (role, MCP servers, sender tool, settings, agent
        environment) can leak into it by being added there later."""
        return options_type(
            cwd=self.cwd,
            **restricted_options(access),
            env=restricted_env(self.proc_env),
            max_buffer_size=_STREAM_BUFFER_BYTES,
            stderr=self._log_cli_stderr,
            **({"cli_path": self.cli_path} if self.cli_path else {}),
            **({"model": self.model} if self.model else {}),
            **({"effort": self.effort} if self.effort else {}),
            **({"resume": self.resume} if self.resume else {}),
            **_governor_option_kwargs(self.max_turns, self.max_budget_usd),
            **(
                {"extra_args": {"replay-user-messages": None}} if self._replay_user_messages else {}
            ),
        )

    def _policy_violation(self, msg: Any, acc: "_TurnAccumulator") -> str | None:
        """Every turn of a restricted session must open with an ``init`` message
        that shows the level in force, before any reply."""
        from claude_agent_sdk import AssistantMessage, ResultMessage, SystemMessage

        if self.access is None:
            return None
        if isinstance(msg, SystemMessage) and msg.subtype == "init":
            violation = init_violation(msg.data, self.access)
            acc.policy_checked = violation is None
            return violation
        if isinstance(msg, (AssistantMessage, ResultMessage)) and not acc.policy_checked:
            return "a reply arrived before a checked init message"
        return None

    def _stop_for_violation(self, violation: str) -> None:
        """Kill the process at once (a graceful disconnect would let it keep
        running tools) and fail every waiting turn without any of its output."""
        logger.error(
            "event=sdk_policy_not_enforced session_key=%s detail=%s", self.session_key, violation
        )
        self.policy_violation = violation
        self._closed = True
        for process in process_tree_snapshot(self.pid):
            try:
                process.kill()
            except Exception:  # close() reaps the tree again
                logger.exception("event=sdk_policy_kill_failed session_key=%s", self.session_key)
        self._turn_owner = None
        while self._pending:
            pending = self._pending.popleft()
            if pending.future.done():
                continue
            if pending.abandoned:
                pending.future.cancel()
            else:
                pending.future.set_exception(SessionRevokedError(violation))

    async def _async_run(self) -> None:
        try:
            # Check both SDK entry points before reporting the driver as ready.
            from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient  # noqa: F401
        except ImportError:
            self._error = ImportError(
                "claude-agent-sdk is not installed. Reconcile this environment with uv sync --locked."
            )
            self._ready.set()
            return

        # A single unparseable stdout frame used to kill the whole session (and
        # silently drop its conversation). Install the resyncing reader before
        # the client spawns anything.
        _install_sdk_stream_resync()

        options = self._sdk_options()

        self._client = ClaudeSDKClient(options=options)
        try:
            await self._client.connect()
        except Exception as e:
            # Surface the REAL connect failure (missing CLI, auth, initialize
            # error) instead of masking it behind start()'s generic timeout.
            self._error = e
            self._ready.set()
            try:
                await self._client.disconnect()
            except Exception:
                pass
            return
        self.pid = _client_pid(self._client)
        self._ready.set()
        # One long-lived consumer of the message stream for the life of the
        # session. This is the SDK's intended pattern for an interactive chat:
        # receive_response() (read-until-first-ResultMessage) is only correct
        # when the stream is empty between turns, which is false here — the CLI
        # emits unsolicited turns (a run_in_background job finishing, task
        # notifications) with no new query(). Draining continuously keeps every
        # result matched to the turn it belongs to.
        self._reader_task = asyncio.create_task(self._reader_loop())
        try:
            # Keep the event loop alive; work arrives via run_coroutine_threadsafe
            # We run a simple await loop so the loop stays spinning until close.
            while not self._closed:
                await asyncio.sleep(0.5)
        finally:
            if self._reader_task is not None:
                self._reader_task.cancel()
                try:
                    await self._reader_task
                except asyncio.CancelledError:
                    pass
            # disconnect() signals only the direct claude pid; its MCP servers
            # (cmd → npx → node on Windows) would outlive it. Snapshot the tree
            # while the root is alive, close gracefully, then kill survivors.
            tree = process_tree_snapshot(self.pid)
            try:
                await self._client.disconnect()
            except Exception:
                pass
            # The per-session loop must not leave process-tree cleanup dependent
            # on a default-executor wakeup during loop shutdown. terminate_snapshot
            # is bounded to five seconds and this loop owns only this closing session.
            survivors = terminate_snapshot(tree)
            if survivors:
                logger.info(
                    "event=sdk_close_reaped_tree session_key=%s pid=%s survivors=%d",
                    self.session_key,
                    self.pid,
                    survivors,
                )

    async def _manager_server_status(self) -> dict[str, Any]:
        """The Manager MCP server as the CLI sees it now, once it stopped starting."""
        deadline = time.monotonic() + DISCOVERY_TIMEOUT_SEC
        while True:
            report = await self._client.get_mcp_status()
            entry = next(
                (s for s in report.get("mcpServers", []) if s.get("name") == MANAGER_SERVER_NAME),
                {"status": "not_configured"},
            )
            if entry.get("status") != "pending" or time.monotonic() >= deadline:
                return dict(entry)
            await asyncio.sleep(0.2)

    def ensure_manager_tools(self, access: str) -> None:
        """Raise ``ManagerToolsUnavailableError`` unless this process has a usable
        Manager MCP server for ``access`` now; it is closed if that can be done
        without cutting work off. Nothing has been submitted at this point."""
        entry: dict[str, Any] = {"status": "discovery_failed"}
        if self._loop is not None and not self._closed:
            fut = asyncio.run_coroutine_threadsafe(self._manager_server_status(), self._loop)
            failure: BaseException | None
            try:
                failure = fut.exception(timeout=DISCOVERY_TIMEOUT_SEC + 5)
            except TimeoutError as exc:
                fut.cancel()
                failure = exc
            if failure is None:
                entry = fut.result()
            else:  # an unanswered probe is a refusal
                entry["error"] = str(failure) or type(failure).__name__
        try:
            require_manager_tools(
                access,
                session_id=self.session_key,
                status=str(entry.get("status") or "unknown"),
                tools=[str(tool.get("name")) for tool in entry.get("tools") or []],
                error=str(entry.get("error") or ""),
            )
        except ManagerToolsUnavailableError:
            if self._native_next_input_enabled:
                self.retire_if_quiescent()
            elif self.is_quiescent():
                self.close()
            raise

    async def _reader_loop(self) -> None:
        """Drain the SDK message stream for the life of the session.

        This is the single consumer of ``receive_messages()``. It accumulates
        each turn's assistant narration and, on the terminal ``ResultMessage``,
        builds a :class:`TurnOutcome` and dispatches it:

          * A result naming a pending prompt fulfills that prompt. Sequential
            turns can also be correlated by the echo that started the turn.
          * Otherwise the turn is *autonomous* (a run_in_background job finished
            and the agent kept going) — it's routed to the proactive sink so the
            user gets it as its own message instead of it silently buffering and
            being mis-served as the reply to their *next* prompt (the -1 offset).

        Draining continuously is what guarantees no result is ever left waiting
        in the transport between turns, which is the whole bug.
        """
        if self._client is None:
            return
        from claude_agent_sdk import (
            AssistantMessage,
            ResultMessage,
            SystemMessage,
            TextBlock,
            ThinkingBlock,
            ToolUseBlock,
        )

        # [A82 Stage 3 rework 4] Replayed user-message echoes carry the uuid of
        # the prompt that begins a turn (managed correlation). Import defensively.
        try:
            from claude_agent_sdk import UserMessage
        except ImportError:  # pragma: no cover - depends on installed SDK version
            UserMessage = ()  # type: ignore
        # [A82 Stage 2] Background-task lifecycle messages ship in SDK 0.2.110.
        # Import them defensively so an older SDK that lacks them still boots
        # (the oracle then simply never sees a non-terminal background task).
        try:
            from claude_agent_sdk import (
                TaskNotificationMessage,
                TaskUpdatedMessage,
            )
        except ImportError:  # pragma: no cover - depends on installed SDK version
            TaskNotificationMessage = TaskUpdatedMessage = ()  # type: ignore
        # [A78 §3] The provider's structured refusal (SDK 0.2.110). Defensive
        # like the imports above: without it a refusal is classified from the
        # result's own api_error_status / error string, as before.
        try:
            from claude_agent_sdk import RateLimitEvent
        except ImportError:  # pragma: no cover - depends on installed SDK version
            RateLimitEvent = ()  # type: ignore

        acc = _TurnAccumulator(backend_session_id=self.backend_session_id)
        end_reason = "normal EOF from SDK stream"
        try:
            async for msg in self._client.receive_messages():
                self._turn_progress.touch()
                violation = self._policy_violation(msg, acc)
                if violation:
                    end_reason = "access policy not enforced"
                    acc = _TurnAccumulator(backend_session_id=self.backend_session_id)
                    self._stop_for_violation(violation)
                    return
                if isinstance(msg, AssistantMessage):
                    # [A82 Stage 2] A model continuation is now in flight until
                    # its terminal ResultMessage arrives — a quiescence conjunct
                    # (SDK04b: task-finished + autonomous continuation ≠ idle).
                    self._assistant_in_flight = True
                    # Overwrite (not append) so only the last assistant block of
                    # the turn survives as the salvage source.
                    blocks_text = "".join(
                        block.text for block in msg.content if isinstance(block, TextBlock)
                    ).strip()
                    if blocks_text:
                        acc.last_assistant_text = blocks_text
                    # Real-time activity signals for the head (active) turn only.
                    progress_cb = self._head_progress_cb()
                    if self._native_status_enabled and not msg.parent_tool_use_id:
                        tool = next(
                            (
                                name
                                for block in msg.content
                                if isinstance(block, ToolUseBlock)
                                and (name := _claude_activity_tool(block.name))
                            ),
                            None,
                        )
                        self._set_native_state("working", tool)
                    if progress_cb is not None:
                        for block in msg.content:
                            if isinstance(block, ToolUseBlock):
                                tool = _claude_activity_tool(block.name)
                                if tool:
                                    progress_cb("tool_started", tool)
                            elif isinstance(block, ThinkingBlock):
                                progress_cb("thinking")
                            elif isinstance(block, TextBlock) and block.text:
                                progress_cb("writing")
                    if self._native_next_input_enabled and not msg.parent_tool_use_id:
                        owner = self._native_prompt_owner(msg)
                        if (
                            owner is not None
                            and owner.native_next
                            and self._turn_owner is not owner
                        ):
                            self._turn_owner = owner
                            if owner.cancel_requested:
                                self._spawn_managed_interrupt(owner)
                    usage = _plain_usage_dict(getattr(msg, "usage", None))
                    if usage is not None and not getattr(msg, "parent_tool_use_id", None):
                        message_id = getattr(msg, "message_id", None) or ""
                        acc.ndjson_lines.append(
                            json.dumps(
                                {
                                    "type": "assistant",
                                    "message": {
                                        "usage": usage,
                                        "id": message_id,
                                        "model": getattr(msg, "model", None),
                                    },
                                }
                            )
                        )
                        # Only the echoed owner can receive this usage. An
                        # unsolicited continuation or subagent is not our turn.
                        owner = self._turn_owner
                        if (
                            owner is not None
                            and owner.usage_cb is not None
                            and not getattr(msg, "parent_tool_use_id", None)
                        ):
                            try:
                                owner.usage_cb(usage, message_id)
                            except Exception:
                                logger.debug("event=claude_live_usage_failed", exc_info=True)
                    sid = getattr(msg, "session_id", None) or ""
                    if sid:
                        acc.backend_session_id = sid
                        self.backend_session_id = sid
                elif isinstance(msg, ResultMessage):
                    # [A82 Stage 2] The terminal ResultMessage of the last query
                    # has now been observed — one of the quiescence conjuncts. The
                    # in-flight model continuation (if any) has also ended. Set
                    # BEFORE dispatch so an oracle read racing the dispatch sees
                    # the updated flags.
                    self._last_query_terminal = True
                    self._assistant_in_flight = False
                    if self._native_status_enabled:
                        self._native_status = self._native_status.model_copy(
                            update={"tool": None, "activity_id": None}
                        )
                    if self._native_next_input_enabled:
                        self._correlate_result(msg)
                    outcome = self._outcome_from_result(acc, msg)
                    self._dispatch(outcome)
                    if self._native_next_input_enabled and msg.num_turns > 0:
                        self._settle_completed_native_prompt(msg)
                    acc = _TurnAccumulator(backend_session_id=self.backend_session_id)
                elif RateLimitEvent and isinstance(msg, RateLimitEvent):
                    # [A78 §3] Mirror a REJECTED refusal into the NDJSON in the
                    # CLI's own wire shape, which the orchestrator's existing
                    # `_extract_rate_limit_info` parses — so the provider's
                    # `resetsAt` reaches the quota store on this path too. An
                    # allowed/allowed_warning event is not a refusal: skipped.
                    self._note_rate_limit_event(acc, msg)
                elif TaskUpdatedMessage and isinstance(msg, TaskUpdatedMessage):
                    # [A82 Stage 2] A background task changed status. Track the
                    # latest per task_id so the oracle knows whether any
                    # non-terminal background work is still in flight (Stage 0 §3:
                    # held native work must retain ownership).
                    tid = getattr(msg, "task_id", None)
                    status = getattr(msg, "status", None)
                    if tid and status:
                        self._bg_task_status[str(tid)] = str(status)
                elif TaskNotificationMessage and isinstance(msg, TaskNotificationMessage):
                    # A background task reached a terminal status. Record it —
                    # but a terminal task alone is NOT quiescence (the model may
                    # autonomously continue), which is why the oracle also
                    # requires _last_query_terminal + empty _pending.
                    tid = getattr(msg, "task_id", None)
                    status = getattr(msg, "status", None)
                    if tid and status:
                        self._bg_task_status[str(tid)] = str(status)
                elif (
                    self._native_status_enabled
                    and isinstance(msg, SystemMessage)
                    and msg.subtype in ("session_state_changed", "background_tasks_changed")
                ):
                    self._update_native_status(msg.subtype, msg.data)
                elif (
                    self._native_next_input_enabled
                    and isinstance(msg, SystemMessage)
                    and msg.subtype == "command_lifecycle"
                ):
                    self._note_native_prompt_lifecycle(
                        msg.data.get("command_uuid"), msg.data.get("state")
                    )
                elif isinstance(msg, SystemMessage) and msg.subtype == "compact_boundary":
                    metadata = msg.data.get("compact_metadata") or msg.data.get("compactMetadata")
                    if isinstance(metadata, dict):
                        acc.ndjson_lines.append(
                            json.dumps(
                                {
                                    "type": "system",
                                    "subtype": "compact_boundary",
                                    "compact_metadata": {
                                        key: metadata.get(key)
                                        for key in ("pre_tokens", "preTokens", "trigger")
                                    },
                                }
                            )
                        )
                elif UserMessage and isinstance(msg, UserMessage):
                    # [A82 Stage 3 rework 4] A replayed echo of a prompt the CLI
                    # is now beginning a turn for. If its uuid is one of OUR
                    # managed prompts, that turn (closed by the next
                    # ResultMessage) is the managed turn. Tool-result user
                    # messages and legacy echoes match nothing and are ignored,
                    # exactly as before.
                    uid = getattr(msg, "uuid", None)
                    if uid:
                        owner = next(
                            (p for p in self._pending if p.turn_uuid == uid),
                            None,
                        )
                        if owner is not None:
                            owner.echo_seen = True
                            if not owner.native_next:
                                self._turn_owner = owner
                                if owner.cancel_requested:
                                    self._spawn_managed_interrupt(owner)
        except asyncio.CancelledError:
            # Session closing. Fall through to `finally` so waiters don't hang.
            end_reason = "reader task cancelled"
            raise
        except Exception as e:
            # The stream broke (subprocess died, transport closed). Don't leave
            # callers blocked forever — fail every pending turn with the error.
            end_reason = f"{type(e).__name__}: {e}"
            logger.warning(
                "event=sdk_reader_stream_ended session_key=%s err=%s",
                self.session_key,
                e,
            )
            self._closed = True
        finally:
            self._reader_ended = True
            # Any turn still waiting when the stream stops will never get a
            # result — fail it rather than block the worker thread forever, but
            # carry the agent's accumulated text so the caller can DELIVER the
            # work it already did instead of dropping it.
            if self._pending:
                self._fail_pending(
                    SDKStreamEndedError(
                        end_reason,
                        salvaged=acc.last_assistant_text,
                        raw_ndjson="\n".join(acc.ndjson_lines),
                    )
                )

    @staticmethod
    def _note_rate_limit_event(acc: "_TurnAccumulator", msg: Any) -> None:
        """Record a REJECTED ``RateLimitEvent`` on the turn: flag it for
        classification and append ``{"type": "rate_limit_event",
        "rate_limit_info": {...}}`` (the CLI's wire keys, e.g. ``resetsAt``,
        ``rateLimitType``) to the turn's NDJSON."""
        info = getattr(msg, "rate_limit_info", None)
        if getattr(info, "status", None) != "rejected":
            return
        wire = dict(getattr(info, "raw", None) or {})
        wire.setdefault("status", "rejected")
        for key, attr in (("resetsAt", "resets_at"), ("rateLimitType", "rate_limit_type")):
            value = getattr(info, attr, None)
            if value is not None:
                wire.setdefault(key, value)
        acc.rate_limit_rejected = True
        acc.ndjson_lines.append(json.dumps({"type": "rate_limit_event", "rate_limit_info": wire}))

    def _outcome_from_result(self, acc: "_TurnAccumulator", msg: Any) -> "TurnOutcome":
        """Build a :class:`TurnOutcome` from the accumulated turn + its terminal
        ``ResultMessage``.

        Error handling (critical): the SDK yields a terminal ``ResultMessage``
        with ``is_error=True`` and terminates the turn normally — it does NOT
        raise on a long-lived stream-json session. So we MUST inspect
        ``is_error`` here; we cannot rely on an exception. On an error result
        ``ResultMessage.result`` is the error string, NOT an answer, so we
        surface the salvaged narration as ``output`` and carry the error in the
        error fields. The synthesised terminal ``result`` NDJSON line keeps
        usage + structural error fields so the M3 telemetry adapter classifies
        the turn honestly.
        """
        sid = getattr(msg, "session_id", "") or ""
        if sid:
            acc.backend_session_id = sid
            self.backend_session_id = sid
        is_error = bool(getattr(msg, "is_error", False))
        subtype = str(getattr(msg, "subtype", "") or "")
        stop_reason = str(getattr(msg, "stop_reason", "") or "") or None
        errors = getattr(msg, "errors", None)
        # The SDK's own structured signal for "the turn's lifecycle finished
        # normally but the underlying Anthropic API call itself failed" — set
        # only when is_error is True and subtype is "success". Prefer this
        # over guessing the cause from free text (classify_error_text below).
        api_error_status = getattr(msg, "api_error_status", None)
        if not isinstance(api_error_status, int):
            api_error_status = None
        result_text = ""
        r = getattr(msg, "result", None)
        if r and isinstance(r, str):
            result_text = r.strip()
        error_text = ""
        if is_error:
            if isinstance(errors, list) and errors:
                error_text = "; ".join(str(e).strip() for e in errors if str(e).strip())
            error_text = error_text or result_text or subtype or "backend error result"
        usage = _plain_usage_dict(getattr(msg, "usage", None))
        result_line: dict[str, Any] = {"type": "result"}
        if subtype:
            result_line["subtype"] = subtype
        result_line["is_error"] = is_error
        reported_cost = getattr(msg, "total_cost_usd", None)
        if sid and self._cost_session_id and sid != self._cost_session_id:
            self._cost_baseline = None
        self._cost_session_id = sid or self._cost_session_id
        if (
            type(reported_cost) in (int, float)
            and 0 <= reported_cost <= 2**63 - 1
            and math.isfinite(reported_cost)
            and not (is_error and reported_cost == 0)
        ):
            result_line["total_cost_usd"] = reported_cost
            if sid and self._cost_baseline is not None and reported_cost >= self._cost_baseline:
                result_line["turn_cost_usd"] = round(reported_cost - self._cost_baseline, 8)
            self._cost_baseline = (
                float(reported_cost)
                if sid and (self._cost_baseline is None or reported_cost >= self._cost_baseline)
                else None
            )
        else:
            self._cost_baseline = None
        if stop_reason:
            result_line["stop_reason"] = stop_reason
        if usage is not None:
            result_line["usage"] = usage
        model_usage = getattr(msg, "model_usage", None)
        if isinstance(model_usage, dict):
            result_line["modelUsage"] = {
                model: {"contextWindow": counters.get("contextWindow")}
                for model, counters in model_usage.items()
                if isinstance(counters, dict)
            }
        if result_text:
            result_line["result"] = result_text
        if isinstance(errors, list) and errors:
            result_line["errors"] = [str(e) for e in errors]
        if api_error_status is not None:
            result_line["api_error_status"] = api_error_status
        acc.ndjson_lines.append(json.dumps(result_line))

        raw_ndjson = "\n".join(acc.ndjson_lines)
        if is_error:
            error_class = classify_error_text(
                error_text,
                subtype=subtype,
                api_error_status=api_error_status,
                rate_limit_rejected=acc.rate_limit_rejected,
            )
            # An interrupt ends Claude's stream with error_during_execution.
            # Correlate with this exact echoed owner, never another pending
            # prompt or free-text guesses. Keep specific provider failures.
            owner = self._turn_owner
            if error_class == "backend_error" and owner is not None and owner.cancel_requested:
                error_class = "cancelled"
            return TurnOutcome(
                output=acc.last_assistant_text,
                backend_session_id=acc.backend_session_id,
                raw_ndjson=raw_ndjson,
                is_error=True,
                error_class=error_class,
                error_text=error_text,
                salvaged_output=acc.last_assistant_text,
            )
        return TurnOutcome(
            output=result_text or acc.last_assistant_text,
            backend_session_id=acc.backend_session_id,
            raw_ndjson=raw_ndjson,
            is_error=False,
        )

    def native_status(self) -> NativeSessionReport:
        if self._reader_ended or self._closed:
            return NativeSessionReport()
        return self._native_status

    def _set_native_state(self, state: NativeSessionState, tool: ActivityTool | None) -> None:
        status = self._native_status
        activity_id = None
        if state in ("working", "needs_input"):
            activity_id = status.activity_id or uuid.uuid4().hex
        self._native_status = status.model_copy(
            update={"state": state, "tool": tool, "activity_id": activity_id}
        )

    def stop_autonomous(self, activity_id: str) -> bool:
        loop = self._loop
        if loop is None or not loop.is_running() or not self._lock.acquire(blocking=False):
            return False
        try:
            request = asyncio.run_coroutine_threadsafe(
                self._interrupt_autonomous(activity_id), loop
            )
            try:
                return request.result(timeout=6)
            except TimeoutError:
                request.cancel()
                return False
        finally:
            self._lock.release()

    async def _interrupt_autonomous(self, activity_id: str) -> bool:
        status = self.native_status()
        if (
            not self._native_status_enabled
            or not activity_id
            or status.activity_id != activity_id
            or self._pending
            or self._client is None
        ):
            return False
        # Consume this address before interrupting. A duplicate control row
        # cannot stop another turn, even if the outcome of this write is unknown.
        self._native_status = status.model_copy(update={"activity_id": None})
        from claude_agent_sdk import ClaudeSDKError

        try:
            async with asyncio.timeout(5):
                await self._client.interrupt()
        except (ClaudeSDKError, TimeoutError):
            return False
        return True

    def _update_native_status(self, subtype: str, data: dict[str, Any]) -> None:
        if subtype == "session_state_changed":
            raw_state = data.get("state")
            state: NativeSessionState = "unknown"
            if raw_state == "running":
                state = "working"
            elif raw_state == "idle":
                state = "idle"
            elif raw_state == "requires_action":
                state = "needs_input"
            self._native_state_seen |= state != "unknown"
            self._set_native_state(state, self._native_status.tool if state == "working" else None)
            if state == "idle" and self._native_next_input_enabled:
                owner = self._completed_native_prompt()
                if owner is not None:
                    self._hold_unattributed_native_prompt(owner)
            return

        tasks = data.get("tasks")
        if not isinstance(tasks, list):
            return
        labels: list[NativeJobLabel] = []
        categories: dict[str, NativeJobLabel] = {
            "local_bash": "Shell",
            "local_agent": "Agent",
            "monitor": "Monitor",
        }
        active_ids: set[str] = set()
        for task in tasks:
            if not isinstance(task, dict) or task.get("ambient") is True:
                continue
            task_id = task.get("task_id")
            if not isinstance(task_id, str) or not task_id:
                continue
            active_ids.add(task_id)
            task_type = task.get("task_type")
            label = (
                categories.get(task_type, "Background job")
                if isinstance(task_type, str)
                else "Background job"
            )
            if label not in labels:
                labels.append(label)
        # The CLI can emit a background snapshot and task_started without any
        # running task_updated. Feed that evidence into the existing retirement
        # oracle even though the same job does not block next input.
        self._bg_task_status.update(dict.fromkeys(active_ids, "running"))
        for task_id in self._native_background_ids - active_ids:
            self._bg_task_status.pop(task_id, None)
        self._native_background_ids = active_ids
        self._native_status = self._native_status.model_copy(
            update={"background_jobs": len(active_ids), "background_labels": tuple(labels)}
        )

    def _native_prompt_owner(self, message: Any) -> _PendingTurn | None:
        listed = getattr(message, "user_message_uuids", None)
        if isinstance(listed, list):
            ids = {uid for uid in listed[:64] if isinstance(uid, str)}
        else:
            single = getattr(message, "user_message_uuid", None)
            ids = {single} if isinstance(single, str) else set()
        return next((pending for pending in self._pending if pending.turn_uuid in ids), None)

    def _correlate_result(self, message: Any) -> None:
        if self._turn_owner is not None and self._turn_owner.local_command:
            return  # reserved on a fresh process, so there is no competing result
        listed = getattr(message, "user_message_uuids", None)
        single = getattr(message, "user_message_uuid", None)
        if isinstance(listed, list):
            self._native_result_ids_seen = True
        if isinstance(listed, list) or isinstance(single, str):
            self._turn_owner = self._native_prompt_owner(message)
        elif self._turn_owner is not None and self._turn_owner.native_next:
            # An echo can prove a legacy sequential turn started. A steered
            # prompt needs positive attribution, including on an error result.
            self._turn_owner = None

    def _note_native_prompt_lifecycle(self, prompt_id: object, state: object) -> None:
        if not isinstance(prompt_id, str):
            return
        owner = next(
            (
                pending
                for pending in self._pending
                if pending.native_next and pending.turn_uuid == prompt_id
            ),
            None,
        )
        if owner is None:
            return
        if state == "discarded":
            self._discard_native_prompt(owner)
        elif state == "completed":
            owner.native_command_completed = True

    def _completed_native_prompt(self) -> _PendingTurn | None:
        return next((p for p in self._pending if p.native_command_completed), None)

    def _settle_completed_native_prompt(self, message: Any) -> None:
        # A hook-blocked command reaches completed before the containing
        # autonomous turn's result. The SDK's result list is authoritative.
        # Let dispatch consume any listed UUID first. Zero-turn notifications
        # are placeholders and must not settle a prompt whose result follows.
        owner = self._completed_native_prompt()
        if owner is None:
            return
        listed = getattr(message, "user_message_uuids", None)
        if message.is_error or (isinstance(listed, list) and len(listed) >= 64):
            self._hold_unattributed_native_prompt(owner)
        else:
            self._discard_native_prompt(owner)

    def _hold_unattributed_native_prompt(self, owner: _PendingTurn) -> None:
        from src.control.turn_queue import RecoveryRequiredError

        # Idle can precede the terminal frame. Preserve the address for a late
        # result and settle any current waiter through the existing hold path.
        owner.abandoned = True
        if not owner.future.done():
            owner.future.set_exception(
                RecoveryRequiredError(
                    "Claude completed the command without confirming an attributable reply",
                    session_key=self.session_key,
                )
            )

    def _discard_native_prompt(self, owner: _PendingTurn) -> None:
        previous = self._turn_owner
        self._turn_owner = owner
        self._last_query_terminal = True
        self._dispatch(
            TurnOutcome(
                output="",
                backend_session_id=self.backend_session_id,
                raw_ndjson="",
                is_error=True,
                error_class="prompt_discarded",
                error_text="Claude discarded the instruction before producing a reply.",
            )
        )
        if previous is not owner:
            self._turn_owner = previous

    def _native_next_available(self) -> bool:
        return (
            self._native_next_input_enabled
            and self._native_state_seen
            and self._native_result_ids_seen
        )

    def can_accept_input(self) -> bool:
        if not self._native_next_available() or self._reader_ended or self._closed:
            return self.is_quiescent()
        return (
            not self._pending
            and not self._late_handoffs
            and self._native_status.state in ("idle", "working")
        )

    def _head_progress_cb(self) -> Any:
        """Activity callback of the active (oldest unfulfilled) turn, or None."""
        return self._pending[0].progress_cb if self._pending else None

    def _dispatch(self, outcome: "TurnOutcome") -> None:
        """Route a finished turn: fulfil the turn begun by our echoed prompt, or
        — if none — treat it as an autonomous turn and hand it to the proactive
        sink. Runs on the SDK loop thread."""
        # [A82 Stage 3 rework 4] Turns are correlated by ECHO (see _PendingTurn):
        # this result closes the turn begun by `_turn_owner`'s echoed prompt, if
        # any.
        owner = self._turn_owner
        self._turn_owner = None
        if owner is not None:
            try:
                self._pending.remove(owner)
            except ValueError:
                pass  # a ghost (abandoned + popped before its echo)
            if owner.abandoned or owner.future is None or owner.future.done():
                # Late reply of a deadline-held turn (M3): route it to the
                # carrier as late_managed, never to an unread future.
                outcome.late_managed = True
                outcome.managed_turn_uuid = owner.turn_uuid or ""
            else:
                owner.future.set_result(outcome)
                return
        # No echo owner: this result belongs to another turn (autonomous
        # continuation / a turn already running) → proactive sink. A prompt that
        # was written to the CLI but not yet echoed is STILL owed by the CLI, so
        # it stays pending (the session is NOT quiescent) — even if its caller
        # already hit the deadline. Its exits: its own echo + result (routed
        # late_managed), session close, or stream end.
        outcome.proactive = True
        if self.access is not None and not outcome.late_managed:
            # A restricted session has no background work: a reply nobody asked
            # for is not delivered anywhere.
            logger.warning(
                "event=sdk_restricted_proactive_turn_dropped session_key=%s", self.session_key
            )
            return
        if outcome.late_managed and self._on_proactive is not None:
            self._late_handoffs += 1
        if self._on_proactive is None:
            logger.info(
                "event=sdk_proactive_turn_dropped session_key=%s chars=%d "
                "(no proactive sink configured)",
                self.session_key,
                len(outcome.output or ""),
            )
            return
        asyncio.create_task(self._run_proactive(outcome))

    async def _run_proactive(self, outcome: "TurnOutcome") -> None:
        """Deliver an autonomous turn without blocking the reader loop."""
        try:
            await asyncio.to_thread(self._on_proactive, self.session_key, outcome)
        except Exception:
            logger.warning(
                "event=sdk_proactive_delivery_failed session_key=%s",
                self.session_key,
                exc_info=True,
            )
        finally:
            if getattr(outcome, "late_managed", False):
                self._late_handoffs = max(0, self._late_handoffs - 1)

    def _fail_pending(self, err: Exception) -> None:
        """Reject every waiting turn — used when the stream dies."""
        self._turn_owner = None
        while self._pending:
            pending = self._pending.popleft()
            if pending.future.done():
                continue
            if pending.abandoned:
                pending.future.cancel()
            elif pending.native_next:
                from src.control.turn_queue import RecoveryRequiredError

                pending.future.set_exception(
                    RecoveryRequiredError(
                        "Claude disconnected before confirming the instruction's result",
                        session_key=self.session_key,
                    )
                )
            else:
                pending.future.set_exception(err)

    async def _submit_turn(
        self,
        message: str,
        *,
        turn_uuid: str | None = None,
        progress_cb=None,
        ticket: dict[str, Any] | None = None,
        local_command: bool = False,
        native_next: bool = False,
        usage_cb: Callable[[dict[str, object], str], None] | None = None,
    ) -> "TurnOutcome":
        """Send one user turn and await its terminal result.

        Registers a pending entry BEFORE writing the query so the reader can
        never fulfil it out of order, then writes the query (tagged with the
        caller's ``turn_uuid`` for echo correlation) and awaits the future the
        reader will complete. Runs on the SDK loop thread.
        """
        if self._client is None:
            raise RuntimeError("SDK client not initialised")
        if ticket is not None and ticket.get("abandoned"):
            # The caller's deadline expired before this coroutine even ran (a
            # starved loop): never submit a prompt nobody awaits.
            from src.control.turn_queue import RecoveryRequiredError

            raise RecoveryRequiredError(
                "turn abandoned before submission",
                session_key=self.session_key,
            )
        if turn_uuid and disarm_managed_cancel(turn_uuid):
            # [A82 Stage 4b rework] Cancelled before it could be registered:
            # never submit it (same loop step as the registration below).
            from src.control.turn_queue import OwnershipConflictError

            raise OwnershipConflictError(
                "turn cancelled by the operator before submission (not submitted)",
                session_key=self.session_key,
                reason="not_submitted",
            )
        loop = asyncio.get_event_loop()
        future: asyncio.Future = loop.create_future()
        pending = _PendingTurn(
            future=future,
            progress_cb=progress_cb,
            usage_cb=usage_cb,
            native_next=native_next,
            local_command=local_command,
        )
        self._pending.append(pending)
        # [A82 Stage 3] A query is now outstanding — this is the quiescence
        # oracle's `_last_query_terminal` conjunct (reset True by the reader on
        # this query's terminal ResultMessage). Setting it here (not only in the
        # reader) closes the Stage-0 gap where an oracle read between submit and
        # the first response wrongly reported the session idle.
        self._last_query_terminal = False
        from claude_agent_sdk import ClaudeSDKError

        try:
            # session_id here is the SDK's *internal* conversation-thread
            # selector, not the gateway session id; one _SDKSession owns one
            # claude process, so the default thread is correct.
            # [A82 Stage 3 rework 4] Caller-chosen uuid, echoed back by the CLI
            # when it begins the turn that processes this prompt.
            import uuid as _uuid

            pending.turn_uuid = turn_uuid or str(_uuid.uuid4())
            if ticket is not None:
                ticket["pending"] = pending
            if local_command:
                # [A82 Stage 4b] A local slash command is never echoed by the
                # CLI. Its reservation proved this process never ran a query (no
                # other turn/background work can exist), so the turn it starts is
                # ours by construction.
                pending.echo_seen = True
                self._turn_owner = pending

            async def _one(text: str = message, uid: str = pending.turn_uuid):
                yield {
                    "type": "user",
                    "message": {"role": "user", "content": text},
                    "parent_tool_use_id": None,
                    "uuid": uid,
                    **({"priority": "next"} if native_next else {}),
                }

            self._ever_submitted = True
            await self._client.query(_one())
        except (ClaudeSDKError, OSError, RuntimeError, TypeError, ValueError) as exc:
            if native_next:
                from src.control.turn_queue import RecoveryRequiredError

                if future.done() and not future.cancelled():
                    if future.exception() is None:
                        return future.result()
                pending.abandoned = True
                raise RecoveryRequiredError(
                    "Claude did not confirm the instruction write",
                    session_key=self.session_key,
                ) from exc
            # Query never landed — drop the pending entry so it can't swallow a
            # later result and re-introduce an offset.
            try:
                self._pending.remove(pending)
            except ValueError:
                pass
            if self._turn_owner is pending:
                self._turn_owner = None
            raise
        return await future

    def is_quiescent(self) -> bool:
        """[A82 Stage 2] Native-work quiescence oracle (design §6, Stage 0 §3).

        The session is quiescent IFF ALL hold:
          1. ``_pending`` is empty (no explicit turn awaiting a reply);
          2. no tracked background task is in a non-terminal status
             (a run_in_background job still running retains ownership — SDK03);
          3. the terminal ``ResultMessage`` of the last query has been observed
             (``_last_query_terminal``);
          4. no model continuation is in flight (``_assistant_in_flight`` is
             False) — a background task finishing and the agent then continuing
             autonomously is NOT idle (SDK04b).

        Each signal ALONE is insufficient (Stage 0 §3): an empty ``_pending`` with
        a running background task (SDK04a), or a task-finished notification with a
        continuation still streaming (SDK04b), are both non-quiescent. Reads a
        snapshot; any race can only report MORE conservatively (still busy)."""
        return not self.busy_reason()

    def busy_reason(self) -> str:
        """ "" iff quiescent (:meth:`is_quiescent`), else the short,
        operator-visible reason the session is not."""
        try:
            from claude_agent_sdk import TERMINAL_TASK_STATUSES
        except ImportError:  # pragma: no cover
            TERMINAL_TASK_STATUSES = frozenset({"completed", "failed", "killed", "stopped"})
        if self._pending:
            return "turn_running"
        if self._reader_ended:
            # [A82 Stage 3 rework 6] The CLI exited (clean EOF or error): no
            # native work can be in flight — only an un-handed-off late reply.
            return "late_reply_delivery_pending" if self._late_handoffs else ""
        if not self._last_query_terminal or self._assistant_in_flight:
            return "agent_working"
        if self._late_handoffs:
            return "late_reply_delivery_pending"
        for status in list(self._bg_task_status.values()):
            if status not in TERMINAL_TASK_STATUSES:
                return "background_jobs"
        return ""

    def send(
        self,
        message: str,
        *,
        turn: "TurnControl",
        progress_cb=None,
        local_command: bool = False,
        usage_cb: Callable[[dict[str, object], str], None] | None = None,
    ) -> "TurnOutcome":
        """[A102] The ONE turn send. Fail-closed on conflict (NEVER interrupt),
        echo correlation, and a no-interrupt wait driven entirely by ``turn``:
        the carrier owns the policy (``turn.limits``); the backend only reports
        progress (the reader ``touch``es ``turn``'s clock per native event) and
        gives up (typed :class:`RecoveryRequiredError`, never an interrupt/abort)
        only when ``turn.expired()`` is non-empty.

        On a lock conflict (a turn already in flight) it FAILS CLOSED with a
        typed :class:`OwnershipConflictError` and NEVER calls ``cancel_inflight``
        — the durable queue serialises turns, so the driver must not interrupt
        the current owner. Once the lock is acquired the submit reuses the exact
        same reader/dispatch machinery."""
        from src.control.turn_queue import OwnershipConflictError

        if not self._lock.acquire(blocking=False):
            logger.warning(
                "event=sdk_turn_conflict session_key=%s — a turn is in flight; "
                "the send FAILS CLOSED (no interrupt)",
                self.session_key,
            )
            raise OwnershipConflictError(
                "session is busy with an in-flight turn; send is fail-closed "
                "and does not interrupt the current owner",
                session_key=self.session_key,
            )
        try:
            # One ticket per call binds the deadline abandon to THIS call's
            # pending entry (set on the loop at registration).
            ticket: dict[str, Any] = {"abandoned": False, "pending": None}
            # The reader touches THIS turn's clock on every native message, so a
            # long but working turn is never given up on (only a stall / the
            # hard cap is) — and the limits are the carrier's, not the backend's.
            self._turn_progress = turn.progress
            return self._submit_and_wait(
                self._reserve_and_submit(
                    message,
                    turn,
                    progress_cb,
                    ticket,
                    local_command=local_command,
                    usage_cb=usage_cb,
                ),
                turn,
                ticket,
            )
        finally:
            self._lock.release()

    async def _reserve_and_submit(
        self,
        message: str,
        turn: "TurnControl",
        progress_cb=None,
        ticket: dict[str, Any] | None = None,
        local_command: bool = False,
        usage_cb: Callable[[dict[str, object], str], None] | None = None,
    ) -> "TurnOutcome":
        """[A82 Stage 3 rework, M4] Quiescence reservation ON THE SDK LOOP.

        Design §6: "reserve on the SDK loop before submitting a query". The
        quiescence read and the ``_pending`` registration in :meth:`_submit_turn`
        run in the same loop callback with no ``await`` between them, and every
        oracle input (``_pending``, background-task status, terminal/assistant
        flags) is mutated only on this loop thread — so no reader frame can
        interleave between the check and the reservation (no caller-thread
        TOCTOU). Not quiescent ⇒ typed :class:`OwnershipConflictError`; the
        durable queue re-activates the turn once the session settles."""
        from src.control.turn_queue import ManagedUnsupportedError, OwnershipConflictError

        if not self._replay_user_messages:
            raise ManagedUnsupportedError(
                "turns need --replay-user-messages (echo correlation) on this session",
                session_key=self.session_key,
            )
        quiescent = self.is_quiescent()
        if (local_command and not quiescent) or (not local_command and not self.can_accept_input()):
            logger.warning(
                "event=sdk_turn_not_quiescent session_key=%s — native work is "
                "still in flight; send fails closed",
                self.session_key,
            )
            raise OwnershipConflictError(
                "session is not quiescent (native background work in flight); send is fail-closed",
                session_key=self.session_key,
            )
        if local_command and self._ever_submitted:
            # [A82 Stage 4b] Attribution of an un-echoed local command needs a
            # process that never ran a query (see `_ever_submitted`).
            raise OwnershipConflictError(
                "local command needs a fresh session process (not submitted)",
                session_key=self.session_key,
            )
        return await self._submit_turn(
            message,
            turn_uuid=turn.turn_uuid,
            progress_cb=progress_cb,
            ticket=ticket,
            local_command=local_command,
            native_next=(
                not local_command
                and self._native_next_available()
                and (not quiescent or self._native_status.state == "working")
            ),
            usage_cb=usage_cb,
        )

    def process_identity(self) -> dict[str, Any]:
        """Wall-clock-immune identity of this session's CLI subprocess (see
        ``process_utils.process_identity``); empty when unknown."""
        proc = getattr(getattr(self._client, "_transport", None), "_process", None)
        pid = getattr(proc, "pid", None)
        if not isinstance(pid, int):
            return {}
        from src.core.process_utils import process_identity

        return process_identity(pid)

    def forget_turn(self, turn_uuid: str) -> bool:
        """[A82 Stage 3 rework 6] The carrier learned this turn's row is
        terminal (operator-resolved / definitively refused): drop its pending
        entry so the session can become quiescent again without close/restart.
        A later echo of it matches nothing (its result → proactive sink).
        Thread-safe; returns True iff an entry was removed."""
        if not turn_uuid or not self._loop or not self._loop.is_running():
            return False
        done = threading.Event()
        removed = {"v": False}

        def _drop() -> None:
            try:
                for p in [p for p in self._pending if p.turn_uuid == turn_uuid]:
                    self._pending.remove(p)
                    removed["v"] = True
                    if p.future is not None and not p.future.done():
                        p.future.cancel()
                    if self._turn_owner is p:
                        self._turn_owner = None
                if removed["v"] and not self._pending:
                    # The operator/server resolved the uncertainty; the query
                    # this entry stood for no longer holds the session.
                    self._last_query_terminal = True
            finally:
                done.set()

        self._loop.call_soon_threadsafe(_drop)
        done.wait(5)
        return removed["v"]

    def cancel_turn(self, turn_uuid: str) -> bool:
        """[A82 Stage 4b] Operator cancel of EXACTLY the turn ``turn_uuid`` (the
        carrier's per-attempt identity) — never another turn:
        if it is the turn the CLI is running (its echo began it), interrupt now;
        if it was written but not yet begun, arm the interrupt for its echo.
        Thread-safe (decided on the SDK loop). Returns True iff delivered/armed;
        False when no such pending turn exists (already finished / forgotten)."""
        if not turn_uuid or not self._loop or not self._loop.is_running() or self._client is None:
            return False
        done = threading.Event()
        hit = {"v": False}

        def _arm() -> None:
            try:
                p = next(
                    (p for p in self._pending if p.turn_uuid == turn_uuid),
                    None,
                )
                if p is None:
                    return
                hit["v"] = True
                p.cancel_requested = True
                if self._turn_owner is p:
                    self._spawn_managed_interrupt(p)
            finally:
                done.set()

        self._loop.call_soon_threadsafe(_arm)
        done.wait(5)
        return hit["v"]

    def _spawn_managed_interrupt(self, owner: "_PendingTurn") -> None:
        """Interrupt the CLI's current turn, which is ``owner``'s (runs on the
        loop). The CLI ends that turn with its own terminal ResultMessage, which
        the reader serves to ``owner`` as usual."""

        async def _interrupt() -> None:
            try:
                await self._client.interrupt()
            except Exception:
                logger.warning(
                    "event=sdk_managed_cancel_interrupt_failed session_key=%s",
                    self.session_key,
                    exc_info=True,
                )

        logger.info(
            "event=sdk_managed_cancel_interrupt session_key=%s turn_uuid=%s",
            self.session_key,
            owner.turn_uuid,
        )
        asyncio.ensure_future(_interrupt())

    def retire_if_quiescent(self) -> bool:
        """[A82 Stage 4b] Stop this process WITHOUT interrupting anything, iff it
        is quiescent — decided on the SDK loop in the same step as marking it
        closed, so no reader frame can start work in between. The idle loop
        then disconnects (no interrupt). Returns True iff retired (or already
        closed); False ⇒ native work in flight, nothing changed."""
        if self._closed:
            return True
        if not self._loop or not self._loop.is_running():
            return False
        done = threading.Event()
        retired = {"v": False}

        def _retire() -> None:
            try:
                native_idle = (
                    not self._native_next_available()
                    or self._reader_ended
                    or self._native_status.state == "idle"
                )
                if native_idle and self.is_quiescent():
                    self._closed = True
                    retired["v"] = True
            finally:
                done.set()

        self._loop.call_soon_threadsafe(_retire)
        done.wait(5)
        return retired["v"]

    def _abandon_managed_pending(self, ticket: dict[str, Any]) -> None:
        """Deadline expired (runs on the loop). If the reply was served to the
        future between the caller's timeout and now (m5), route that outcome as
        late_managed instead of leaving it on an unread future; otherwise mark
        the outstanding managed turn abandoned so its eventual reply is."""
        ticket["abandoned"] = True
        p = ticket.get("pending")
        if p is None:
            return  # never submitted; _submit_turn will refuse to submit it
        p.abandoned = True
        fut = p.future
        if fut.done() and not fut.cancelled() and fut.exception() is None:
            outcome = fut.result()
            outcome.late_managed = True
            outcome.managed_turn_uuid = p.turn_uuid or ""
            outcome.proactive = True
            if self._on_proactive is not None:
                self._late_handoffs += 1
                asyncio.create_task(self._run_proactive(outcome))

    def _submit_and_wait(
        self, coro, turn: "TurnControl", ticket: dict[str, Any] | None = None
    ) -> "TurnOutcome":
        """[A102] Run the submit coroutine on the SDK loop and wait WITHOUT ever
        interrupting on failure (never ``cancel_inflight``). The wait ends only
        when ``turn.expired()`` is non-empty — no native progress for the stall
        window (``turn``'s clock is touched by the reader per message) or the
        hard cap — then it raises a typed :class:`RecoveryRequiredError` and
        leaves the turn registered in ``_pending`` so the quiescence oracle keeps
        the session held until the backend actually reaches a terminal result
        (design §3.3: uncertainty retains ownership). The limits are the
        carrier's (``turn.limits``); this backend reads no timeout config."""
        import concurrent.futures

        from src.control.turn_queue import RecoveryRequiredError

        if not self._loop or self._closed:
            coro.close()
            raise RuntimeError("SDK session loop is not running")
        fut = asyncio.run_coroutine_threadsafe(coro, self._loop)
        while True:
            try:
                return fut.result(timeout=max(0.01, min(1.0, turn.remaining())))
            except concurrent.futures.TimeoutError:
                expiry = turn.expired()
                if expiry:
                    break  # no native progress for the window (or hard cap)
        logger.warning(
            "event=sdk_turn_deadline session_key=%s expiry=%s — no interrupt; "
            "turn held for recovery",
            self.session_key,
            expiry,
        )
        # M3: the eventual real reply must reach the carrier, not an unread
        # future — mark the outstanding turn abandoned (on the loop).
        try:
            if ticket is not None:
                abandoned = threading.Event()

                def _abandon_and_signal() -> None:
                    try:
                        self._abandon_managed_pending(ticket)
                    finally:
                        abandoned.set()

                self._loop.call_soon_threadsafe(_abandon_and_signal)
                if abandoned.wait(self._abandon_wait_sec) and ticket.get("pending") is None:
                    # The loop never registered (so never submitted) this
                    # prompt: attest "not submitted" (typed conflict ⇒ the
                    # carrier releases it to pending, prompt preserved).
                    from src.control.turn_queue import OwnershipConflictError

                    raise OwnershipConflictError(
                        "turn deadline expired before submission (not submitted)",
                        session_key=self.session_key,
                        reason="not_submitted",
                    )
        except RuntimeError:
            pass
        raise RecoveryRequiredError(
            "turn exceeded its deadline without a terminal result; backend not "
            "interrupted — recovery required",
            session_key=self.session_key,
            reason="managed_turn_deadline",
        )

    def cancel_inflight(self) -> None:
        """Best-effort interrupt of a turn in progress.

        Without this, cancelling only detaches the caller from the session —
        the claude subprocess is still generating the turn, which the reader
        loop keeps consuming to completion in the background thread. A
        cancelled-then-resent prompt would then race
        a brand-new session against the still-live old one, both writing to
        their own transcripts (the ever-growing-session bug). Sending the
        SDK's control-protocol interrupt makes the CLI end the current turn so
        `receive_response()` returns promptly and the background thread can
        actually stop.
        """
        if not self._loop or not self._loop.is_running() or self._client is None:
            return
        try:
            fut = asyncio.run_coroutine_threadsafe(self._client.interrupt(), self._loop)
            fut.result(timeout=10)
        except Exception:
            # The legacy print/resume driver's answer to an unresponsive turn
            # was unconditional: terminate_many_popen(), no cooperation
            # required. A cooperative interrupt that doesn't land within 10s
            # means the CLI itself is wedged, so the same escalation applies
            # here — force the session closed. `_async_run`'s idle loop picks
            # up `_closed` on its next tick and disconnects, which itself
            # escalates through SIGTERM then SIGKILL (see claude_agent_sdk's
            # transport.close()) if the process still won't exit gracefully.
            # This also unblocks whatever `send()` call is still stuck in
            # `submit()` for this session: once the subprocess actually dies,
            # its blocked read raises and that call returns. The pool
            # (`ClaudeSDKClientDriver._get_or_create`) discards a `_closed`
            # entry rather than handing a dead client to the next turn.
            logger.warning(
                "event=sdk_interrupt_failed session_key=%s — forcing a hard "
                "teardown instead of leaving an unresponsive session running",
                self.session_key,
                exc_info=True,
            )
            self._closed = True
            if self._loop and self._loop.is_running():
                self._loop.call_soon_threadsafe(lambda: None)

    def close(self) -> None:
        self.cancel_inflight()
        self._closed = True
        # Poke the event loop so the await sleep(0.5) unblocks
        if self._loop and self._loop.is_running():
            self._loop.call_soon_threadsafe(lambda: None)


def _read_spawn_settings() -> tuple[int | None, float | None, str | None]:
    """[A53] The SDK-driver governor ceilings (None ⇒ no cap) and the CLI path.

    [A62] Ceilings resolve registry → env → no cap via the runtime-flag seam (the
    controller snapshot on a worker). [#475] A failure raises: continuing would run
    the bundled CLI without the configured ceilings.
    """
    try:
        from config import config as _cfg
        from src.control.db import sdk_governor_ceilings

        ceilings = sdk_governor_ceilings()
        return (
            ceilings["sdk_max_turns"],
            ceilings["sdk_max_budget_usd"],
            _cfg.claude.sdk_cli_path,
        )
    except Exception as exc:
        raise RuntimeError(
            f"could not read the Claude SDK settings: {type(exc).__name__}: {exc}"
        ) from exc


class ClaudeSDKClientDriver(ClaudeDriver):
    """Continuous multi-turn driver backed by claude-code-sdk.

    One _SDKSession per gateway session. The SDK client keeps a single claude
    process alive using --input-format stream-json and receives multiple turns.
    """

    def __init__(self):
        self._sessions: dict[str, _SDKSession] = {}
        self._lock = threading.Lock()
        # Sink for autonomous (background-job continuation) turns. Injected by
        # the worker at startup; propagated to every _SDKSession. Signature:
        # on_proactive(session_key: str, outcome: TurnOutcome) -> None.
        self._on_proactive: Any | None = None
        # [A82 Stage 5] session_id → agent_sender.SenderSlot (carrier memory).
        self._sender_slots: dict[str, Any] = {}
        self._case_capabilities: dict[str, str] = {}
        self._case_capability_births: set[str] = set()
        # Level each restricted session was first started with (#475).
        self._access_levels: dict[str, AccessPolicy] = {}

    def provision_sender_capability(self, session_id: str, token: str | None) -> bool:
        """[A82 Stage 5] Set (or withdraw) THIS session's sender capability. The
        slot object is shared with the session's live SDK process, so a rotation
        or revocation takes effect on its next tool call without a respawn. A
        process booted before the session had a slot gets the tool at its next
        (re)spawn. Never touches os.environ or another session's slot."""
        from src.control.agent_sender import SenderSlot, sender_base_url

        if not session_id:
            return False
        with self._lock:
            slot = self._sender_slots.get(session_id)
            if slot is None:
                if token is None:
                    return True
                slot = SenderSlot(base_url=sender_base_url(os.environ))
                self._sender_slots[session_id] = slot
            slot.base_url = sender_base_url(os.environ)
            slot.token = token
        return True

    def provision_case_capability(
        self,
        session_id: str,
        token: str | None,
        *,
        birth: bool = False,
    ) -> bool:
        """Update this session's Case authority, resuming a quiet CLI if needed."""
        if not session_id:
            return False
        with self._lock:
            live = self._sessions.get(session_id)
            prior = self._case_capabilities.get(session_id)
            prior_birth = session_id in self._case_capability_births
            if live is not None and (prior != token or prior_birth != birth):
                if _native_next_configured():
                    if not live.retire_if_quiescent():
                        return False
                else:
                    if not live.is_quiescent():
                        return False
                    live.close()
            if token:
                self._case_capabilities[session_id] = token
            else:
                self._case_capabilities.pop(session_id, None)
            if token and birth:
                self._case_capability_births.add(session_id)
            else:
                self._case_capability_births.discard(session_id)
        return True

    def current_case_capability(self, session_id: str) -> str | None:
        """Return this process's existing per-session token for idempotent recovery."""
        with self._lock:
            return self._case_capabilities.get(session_id)

    def set_proactive_sink(self, sink: Any) -> None:
        """Register the callback that delivers autonomous turns. Applies to
        sessions created after this call and back-fills live ones."""
        self._on_proactive = sink
        with self._lock:
            for sess in self._sessions.values():
                sess._on_proactive = sink

    def _role_boot(self, session: Session) -> tuple[dict[str, object] | None, list[str] | None]:
        """[A38] Resolve (system_prompt, allowed_tools) for a role-bound session.

        Returns ``(None, None)`` — the default path — unless this session's
        ``case_role`` is 'manager' (or it opted into the Worker role). It loads
        the canonical Manager role, builds the Claude ``system_prompt`` (preset +
        appended instructions) and the per-session manager tool grant. Isolated:
        any failure logs and falls back to the default path so a role-load problem
        never blocks a session from booting.
        """
        if getattr(session, "access", None) is not None:
            return None, None  # a restricted session gets no role (#475)
        try:
            # Manager: role-ful when the session's Case role is 'manager'.
            if getattr(session, "case_role", None) == MANAGER_ROLE_ID:
                role = load_manager_role()
                return claude_system_prompt(role), _session_allowed_tools(role=MANAGER_ROLE_ID)
            # Worker: EXPLICIT opt-in ONLY, via the session's `role_boot` signal.
            # `case_role == 'worker'` is deliberately NOT sufficient — EVERY
            # Case-joined worker carries that today and must stay tier-0
            # (byte-identical role-less boot). Promoting on `case_role` would
            # auto-promote every joined worker; the separate `role_boot` field is
            # the opt-in threaded from dispatch_worker(role='worker'). Absent ⇒
            # default path below.
            if getattr(session, "role_boot", None) == WORKER_ROLE_ID:
                role = load_worker_role()
                # The assignment tool is a capability: only a claim token already
                # provisioned for this canonical session can add it to the grant.
                # _get_or_create calls _role_boot while holding the driver lock.
                case_capability = getattr(self, "_case_capabilities", {}).get(
                    getattr(session, "session_id", ""),
                )
                return claude_system_prompt(role), _session_allowed_tools(
                    role=WORKER_ROLE_ID,
                    case_submission_enabled=bool(case_capability),
                )
            return None, None
        except Exception as e:
            logger.warning(
                "event=role_boot_failed session_id=%s err=%s",
                getattr(session, "session_id", "?"),
                e,
            )
            return None, None

    def _manager_access(self, session: Session) -> str | None:
        if getattr(session, "access", None) is not None:
            return None
        key = session.session_id
        return manager_access(
            getattr(session, "case_role", None),
            has_capability=bool(getattr(self, "_case_capabilities", {}).get(key)),
            birth=key in getattr(self, "_case_capability_births", set()),
        )

    def _get_or_create(
        self,
        session: Session,
        model: str | None,
        effort: str | None,
        proc_env: dict[str, str],
        resume_if_new: str | None = None,
    ) -> _SDKSession:
        key = session.session_id
        # [A82 Stage 4b] Only the managed compaction passes this: a process it
        # spawns must continue the session's native conversation.
        resume_id: str | None = resume_if_new or None
        # Raises on a level it cannot read, before the pool is touched (#475).
        access: AccessPolicy | None = parse_access(
            getattr(session, "access", None), getattr(session, "access_read_root", None)
        )
        cwd: str = session.repo_path
        if access is not None and access.read_root is not None:
            if not read_supported():  # the folder may appear after registration
                raise AccessError(f"level 'read' is refused: {managed_settings_dir()} exists")
            cwd = resolve_read_root(access.read_root)
        with self._lock:
            # Read before the pool is touched: a failure fails this turn and leaves
            # the pooled process (and its conversation) for the next one.
            gov_max_turns, gov_max_budget, cli_path = _read_spawn_settings()
            existing = self._sessions.get(key)
            if existing is not None and getattr(existing, "policy_violation", None):
                raise SessionRevokedError(existing.policy_violation)
            # A later turn never changes the level, also across a respawn.
            if (key in self._access_levels and self._access_levels[key] != access) or (
                existing is not None and getattr(existing, "access", None) != access
            ):
                raise PolicyNotEnforcedError("the session's access level changed")
            if access is not None:
                require_cli(cli_path)
                self._access_levels[key] = access
            if existing is not None and existing.effort != effort:
                native_next = _native_next_configured()
                if native_next and not existing.retire_if_quiescent():
                    from src.control.turn_queue import OwnershipConflictError

                    raise OwnershipConflictError(
                        "Claude must finish native work before changing effort",
                        session_key=key,
                    )
                resume_id = (
                    existing.backend_session_id
                    or (access is None and getattr(session, "backend_session_id", ""))
                    or None
                )
                if not native_next:
                    existing.close()
                self._sessions.pop(key, None)
                existing = None
            if (
                existing is not None
                and not existing._closed
                and existing._reader_ended
                and existing._replay_user_messages
            ):
                # [A82 Stage 3 rework 6] A managed-carrier session whose CLI
                # exited cleanly (reader ended, not marked closed) is dead:
                # stop its idle loop and respawn below. Flag OFF sessions never
                # take this branch (legacy byte-identical).
                existing._closed = True
                if existing._loop and existing._loop.is_running():
                    existing._loop.call_soon_threadsafe(lambda: None)
            if existing is not None and existing._closed:
                # A prior turn force-closed this session (its interrupt never
                # landed — see _SDKSession.cancel_inflight), or its stdout
                # stream died. Handing it to the next turn would just fail
                # immediately ("loop is not running"); start clean instead,
                # same as the legacy driver's `_register_process` replacing a
                # stale Popen for the same session key before spawning the next
                # one.
                #
                # RESUME the backend conversation on that respawn. Without this
                # the replacement process booted EMPTY: a Manager that lost its
                # stream came back with no memory of its own Case and no signal
                # that anything was dropped. The id is the same one the
                # effort-change branch above uses.
                resume_id = (
                    existing.backend_session_id
                    or (access is None and getattr(session, "backend_session_id", ""))
                    or None
                )
                logger.warning(
                    "event=sdk_session_respawn session_key=%s resume=%s",
                    key,
                    bool(resume_id),
                )
                self._sessions.pop(key, None)
                existing = None
            if existing is None:
                system_prompt, allowed_tools = self._role_boot(session)
                # [autonomy] A role-bound session (system_prompt set) also loads
                # filesystem settings so the repo CLAUDE.md — the project
                # orientation layer (canonical docs + how to find open work) —
                # reaches the agent. Behavior lives in system_prompt; project
                # context lives in CLAUDE.md; the two stay cleanly separate.
                # None for non-role sessions ⇒ byte-identical legacy boot.
                #
                # ["user", "project"] — NOT ["project"]. The scoped MCP tool grant
                # (manager_tool_names / mcp__manager__dispatch_worker) only NAMES the
                # tools in allowed_tools; the `manager` (and `jobs`) MCP *servers* that
                # actually back them live in USER scope (~/.claude.json). The SDK loads
                # user-scope MCP servers only when "user" is in setting_sources (it
                # defaults to ["user","project"] when this is None). Pinning to
                # ["project"] alone (703faf5 / PR #28) dropped user scope, so a Manager
                # booted with its role prompt + tool NAMES but the servers never
                # connected — dispatch_worker silently absent. Keeping "user" restores
                # the MCP wiring while still loading the project CLAUDE.md.
                setting_sources = ["user", "project"] if system_prompt is not None else None
                sdk_sess = _SDKSession(
                    key,
                    cwd,
                    model,
                    proc_env,
                    effort=effort,
                    resume=resume_id,
                    system_prompt=system_prompt,
                    allowed_tools=allowed_tools,
                    setting_sources=setting_sources,
                    max_turns=gov_max_turns,
                    max_budget_usd=gov_max_budget,
                    cli_path=cli_path,
                    access=access,
                    # A restricted session gets no sender tool or Case authority,
                    # whatever a claim handed to this carrier.
                    sender_slot=None
                    if access is not None
                    else getattr(self, "_sender_slots", {}).get(key),
                    case_capability=None
                    if access is not None
                    else getattr(self, "_case_capabilities", {}).get(key),
                    case_capability_birth=access is None and key in self._case_capability_births,
                    manager_access=self._manager_access(session),
                )
                sdk_sess._on_proactive = self._on_proactive
                sdk_sess.start()
                self._sessions[key] = sdk_sess
        return self._sessions[key]

    def _remove(self, session_key: str) -> _SDKSession | None:
        with self._lock:
            return self._sessions.pop(session_key, None)

    def start_session(
        self,
        session,
        message,
        *,
        turn: "TurnControl",
        model=None,
        telemetry_context=None,
        telemetry_sink=None,
        proc_env=None,
    ) -> ExecutionResult:
        return self._run_turn(
            session,
            message,
            turn=turn,
            model=model,
            effort=getattr(session, "effort", None),
            proc_env=proc_env or {},
            telemetry_context=telemetry_context,
            telemetry_sink=telemetry_sink,
        )

    def send_turn(
        self,
        session,
        message,
        *,
        turn: "TurnControl",
        model=None,
        telemetry_context=None,
        telemetry_sink=None,
        proc_env=None,
    ) -> ExecutionResult:
        return self._run_turn(
            session,
            message,
            turn=turn,
            model=model,
            effort=getattr(session, "effort", None),
            proc_env=proc_env or {},
            telemetry_context=telemetry_context,
            telemetry_sink=telemetry_sink,
        )

    def compact_session(
        self,
        session,
        *,
        turn: "TurnControl",
        model=None,
        telemetry_context=None,
        telemetry_sink=None,
        proc_env=None,
    ) -> ExecutionResult:
        """[A82 Stage 4b] `/compact`. The CLI answers a local slash command
        WITHOUT echoing the caller uuid (bundled CLI 2.1.191: the local command
        path yields init / local-command output / compact_boundary / result,
        never the input message), so echo correlation cannot attribute it on a
        process that may have run other turns. Instead it runs on a process that
        never received a query: a pooled process that did is retired only if
        quiescent — atomically on its loop, never interrupted (not quiescent ⇒
        typed conflict, nothing submitted) — and a fresh one is resumed from the
        session's native id. Nothing else can produce a turn there, so its first
        result is ours."""
        from src.control.turn_queue import OwnershipConflictError

        if getattr(session, "access", None) is not None:
            # ``verbatim_prompts`` turns "/compact" into ordinary text (#475).
            return ExecutionResult(
                success=False,
                output="",
                errors=["access_unavailable: a restricted session cannot be compacted"],
                error_class="access_unavailable",
            )
        with self._lock:
            existing = self._sessions.get(session.session_id)
        if existing is not None and not existing._closed and existing._ever_submitted:
            if not existing.retire_if_quiescent():
                return ExecutionResult(
                    success=False,
                    output="",
                    errors=[
                        f"not_submitted: {OwnershipConflictError.__name__}: session not quiescent"
                    ],
                    error_class="managed_conflict",
                )
        return self._run_turn(
            session,
            "/compact",
            turn=turn,
            model=model,
            effort=getattr(session, "effort", None),
            proc_env=proc_env or {},
            telemetry_context=telemetry_context,
            telemetry_sink=telemetry_sink,
            local_command=True,
            resume_if_new=getattr(session, "backend_session_id", "") or None,
        )

    def holds_conversation(self, session_id: str) -> bool:
        """Whether the next turn continues the native conversation. A closed pooled
        process counts, because its replacement resumes it (``_get_or_create``)."""
        with self._lock:
            return session_id in self._sessions

    def is_session_quiescent(self, session_id: str) -> bool:
        """Quiescence of the pooled SDK session. No live pooled process ⇒ no
        native work in flight on this carrier ⇒ quiescent."""
        with self._lock:
            sdk_sess = self._sessions.get(session_id)
        if sdk_sess is None or sdk_sess._closed:
            return True
        # A session whose CLI exited (reader ended) reports quiescent itself,
        # unless a late reply is still being handed off.
        return sdk_sess.is_quiescent()

    def can_accept_input(self, session: Session) -> bool:
        with self._lock:
            sdk_session = self._sessions.get(session.session_id)
        if sdk_session is None:
            return True
        if sdk_session.effort != getattr(session, "effort", None):
            return sdk_session.is_quiescent()
        return sdk_session.can_accept_input()

    def session_busy_reason(self, session_id: str) -> str:
        """Why :meth:`is_session_quiescent` is False, or "" when it is not."""
        with self._lock:
            sdk_sess = self._sessions.get(session_id)
        return "" if sdk_sess is None or sdk_sess._closed else sdk_sess.busy_reason()

    def _run_turn(
        self,
        session: Session,
        message: str,
        *,
        turn: "TurnControl",
        model: str | None,
        effort: str | None,
        proc_env: dict[str, str],
        telemetry_context=None,
        telemetry_sink=None,
        local_command: bool = False,
        resume_if_new: str | None = None,
    ) -> ExecutionResult:
        start = time.time()
        try:
            sdk_sess = (
                self._get_or_create(session, model, effort, proc_env, resume_if_new=resume_if_new)
                if resume_if_new
                else self._get_or_create(session, model, effort, proc_env)
            )
            session.driver_type = "sdk"
            access = None if local_command else self._manager_access(session)
            if access:
                try:
                    sdk_sess.ensure_manager_tools(access)
                except ManagerToolsUnavailableError:
                    # A pooled process may predate the session's role, or its server
                    # died: continue the conversation in a new process, once. A new
                    # process that fails is a carrier problem and refuses the turn.
                    if not (sdk_sess._ever_submitted and sdk_sess._closed):
                        raise
                    sdk_sess = self._get_or_create(session, model, effort, proc_env)
                    sdk_sess.ensure_manager_tools(access)
            # Build a lightweight progress callback so the SDK message loop can
            # emit task_activity events in real time. IDs are passed explicitly
            # (not via contextvars) because the SDK loop runs in its own thread.
            sess_id = getattr(telemetry_context, "session_id", None) or (
                session.session_id if session else None
            )
            t_id = getattr(telemetry_context, "turn_id", None)
            progress_cb = _make_activity_cb(sess_id, t_id)
            # [A82 Stage 3 rework 4] Report the backend process identity BEFORE
            # the prompt is submitted, so a crashed carrier's successor can prove
            # this exact process is gone (B2 carrier_restarted).
            if turn.on_process is not None:
                try:
                    turn.on_process(sdk_sess.process_identity())
                except Exception:
                    logger.warning("event=sdk_process_identity_report_failed", exc_info=True)
            usage_cb = None
            if telemetry_context is not None and telemetry_sink is not None:
                from src.core.telemetry import new_telemetry_id
                from src.core.telemetry_adapters.claude_stream_json import ClaudeStreamJsonAdapter

                adapter = ClaudeStreamJsonAdapter(
                    telemetry_context,
                    emitter_process_instance_id=new_telemetry_id("proc"),
                )

                def report_usage(usage: dict[str, object], message_id: str) -> None:
                    for event in adapter.observe_assistant_usage(usage, message_id):
                        telemetry_sink.emit_deferred(event)

                usage_cb = report_usage
            outcome = sdk_sess.send(
                message,
                turn=turn,
                progress_cb=progress_cb,
                local_command=local_command,
                **({"usage_cb": usage_cb} if usage_cb is not None else {}),
            )
            elapsed = time.time() - start
            session.driver_status = "live"

            if outcome.is_error:
                # The turn did real work but its terminal result was an error
                # (typically the final wrap-up message overflowed the context
                # window). Fail honestly so retry/compact policy engages, but
                # DELIVER the salvaged progress + an actionable banner instead of
                # discarding 4 minutes of work or dumping a bare error string.
                # Claude can put its synthetic login refusal in assistant text
                # while the terminal error only says error_during_execution.
                signed_out = _is_login_refusal(outcome.salvaged_output)
                error_class = "auth" if signed_out else outcome.error_class
                if error_class == "auth":
                    # A long-lived CLI can retain the rejected credentials.
                    # Keep the native conversation ID, but start a fresh CLI
                    # after login instead of reusing the rejected client.
                    sdk_sess.close()
                reply = _build_salvaged_reply(
                    error_class, outcome.salvaged_output, outcome.error_text
                )
                return ExecutionResult(
                    success=False,
                    output=reply,
                    backend_session_id=outcome.backend_session_id,
                    errors=[
                        "Claude not logged in"
                        if signed_out
                        else outcome.error_text or "backend returned an error result"
                    ],
                    error_class=error_class or "backend_error",
                    execution_time=elapsed,
                    raw_stdout=outcome.raw_ndjson,
                    raw_stderr="",
                )

            return ExecutionResult(
                success=True,
                output=outcome.output,
                backend_session_id=outcome.backend_session_id,
                errors=[],
                execution_time=elapsed,
                raw_stdout=outcome.raw_ndjson,
                raw_stderr="",
            )
        except (PolicyNotEnforcedError, AccessError) as e:
            # No output, transcript or native id: all may carry what the
            # unconfined turn produced.
            return ExecutionResult(
                success=False,
                output="",
                errors=[
                    f"{REVOKED_PREFIX}: {e}"
                    if isinstance(e, SessionRevokedError)
                    else f"policy_not_enforced: {e}"
                ],
                error_class="policy_not_enforced",
                execution_time=time.time() - start,
            )
        except Exception as e:
            import concurrent.futures as _cf

            elapsed = time.time() - start
            err_str = str(e)
            if not err_str:
                # TimeoutError / concurrent.futures.TimeoutError str() is blank in Python 3.11+
                if isinstance(e, (TimeoutError, _cf.TimeoutError)):
                    err_str = (
                        f"SDK turn timed out after {elapsed:.0f}s — claude produced no response"
                    )
                else:
                    err_str = f"{type(e).__name__} after {elapsed:.0f}s"
            if (
                _CLIConnectionError is not None
                and isinstance(e, _CLIConnectionError)
                and ("terminated process" in err_str or "Cannot write to" in err_str)
            ):
                # The subprocess backing this session was killed out from under
                # us (e.g. a gateway restart) — the write to its stdin fails
                # with this specific SDK error. Handing the dead client to the
                # next turn would just fail the same way again, so tear the
                # session down here and classify as transient so the retry
                # path (Orchestrator._get_retry_strategy) respawns a fresh
                # process instead of surfacing this as a fatal, no-retry error.
                dead_sess = self._remove(session.session_id)
                if dead_sess is not None:
                    try:
                        dead_sess.close()
                    except Exception:
                        logger.warning(
                            "event=dead_session_close_failed session_id=%s",
                            session.session_id,
                            exc_info=True,
                        )
                # [A82 Stage 3 round 5] The prompt's write was refused by a
                # terminated CLI: it was never sent. Attest "not submitted" so
                # the carrier releases it as not-invoked (prompt preserved, back
                # to pending) instead of recording a terminal failure.
                return ExecutionResult(
                    success=False,
                    output="",
                    errors=[f"not_submitted: {err_str}"],
                    error_class="managed_conflict",
                    execution_time=elapsed,
                )
            if isinstance(e, SDKStreamEndedError):
                # The stream died before a terminal ResultMessage, but the agent
                # may have already produced text. DELIVER that salvaged work with
                # an honest banner instead of an empty reply — the same contract
                # as the is_error ResultMessage path.
                reply = _build_salvaged_reply("sdk_stream_closed", e.salvaged, err_str)
                return ExecutionResult(
                    success=False,
                    output=reply,
                    errors=[err_str],
                    error_class="sdk_stream_closed",
                    execution_time=elapsed,
                    raw_stdout=e.raw_ndjson,
                    raw_stderr=f"error_class=sdk_stream_closed\nreason={e.reason}",
                )
            from src.control.turn_queue import RecoveryRequiredError, TurnQueueError

            if isinstance(e, TurnQueueError):
                # Typed outcome: RecoveryRequiredError = backend outcome
                # uncertain (hold the session); any other typed conflict was
                # raised BEFORE the query was submitted.
                return ExecutionResult(
                    success=False,
                    output="",
                    errors=[err_str],
                    error_class=(
                        "recovery_required"
                        if isinstance(e, RecoveryRequiredError)
                        else "managed_conflict"
                    ),
                    execution_time=elapsed,
                )
            return ExecutionResult(
                success=False,
                output="",
                errors=[err_str],
                execution_time=elapsed,
            )

    def cancel(self, session: Session) -> None:
        """Abort the in-flight turn but keep the session's process alive.

        This is "stop what you're doing", not "close the session" — the
        subprocess and its conversation state stay pooled so the next turn on
        this session resumes the same live process instead of paying to spin
        up a fresh one. Popping/closing here was the bug: it looked like
        cleanup but actually just abandoned the running query with no one
        watching it, while the pool no longer knew about it either.
        """
        with self._lock:
            sdk_sess = self._sessions.get(session.session_id)
        if sdk_sess is not None:
            sdk_sess.cancel_inflight()

    def close(self, session: Session) -> None:
        sdk_sess = self._remove(session.session_id)
        with self._lock:
            slot = getattr(self, "_sender_slots", {}).pop(session.session_id, None)
            self._case_capabilities.pop(session.session_id, None)
            self._case_capability_births.discard(session.session_id)
            # Closed for good; only an open session's level must be remembered.
            getattr(self, "_access_levels", {}).pop(session.session_id, None)
        if slot is not None:
            slot.token = None  # [A82 Stage 5] closed session: no sender capability
        if sdk_sess is not None:
            sdk_sess.close()

    def run_oneoff(
        self,
        cwd: str,
        message: str,
        *,
        turn: "TurnControl",
        model: str | None = None,
        proc_env: dict[str, str] | None = None,
    ) -> ExecutionResult:
        """[R1] One-shot (stateless) call rooted on the SDK client, NOT
        `claude -p`: a throwaway :class:`Session` run through the single turn
        pipeline (``create_session`` semantics) in a TRANSIENT session — open →
        one turn → close — so no work ever silently lands on the CLI path. The
        ephemeral session is role-less (case_role/role_boot default None ⇒ plain
        boot) and is ALWAYS torn down in ``finally`` (no leaked SDK client /
        event-loop thread). A unique key guarantees it never collides with a
        pooled session."""
        from src.core.interfaces import SessionStatus
        from src.core.test_guard import assert_live_calls_allowed
        from src.core.timeutil import now_iso

        assert_live_calls_allowed("claude")
        _ts = now_iso()
        ephemeral = Session(
            session_id=f"oneoff-{turn.turn_uuid}",
            backend="claude",
            repo_path=cwd,
            status=SessionStatus.BUSY,
            created_at=_ts,
            updated_at=_ts,
        )
        try:
            return self._run_turn(
                ephemeral, message, turn=turn, model=model, effort=None, proc_env=proc_env or {}
            )
        finally:
            self.close(ephemeral)

    def mark_lost(self, session_id: str) -> None:
        """Called on worker restart: mark session as detached without closing."""
        with self._lock:
            self._sessions.pop(session_id, None)

    def live_session_count(self) -> int:
        """Number of pooled live SDK sessions (each owns one claude process).

        Reported in worker live_state so the mesh can reconcile pooled backend
        processes against the gateway's session view — the delta is orphans.

        Deliberately LOCKLESS: this is called from the worker heartbeat on the
        asyncio event-loop thread, and ``_get_or_create`` holds ``self._lock``
        across ``start()`` (up to a 90s connect). Taking the lock here would
        freeze the event loop for that whole window. ``len()`` on a dict is
        atomic under the GIL; a momentary off-by-one during a concurrent
        insert/pop is irrelevant for a heartbeat gauge.
        """
        return len(self._sessions)

    def stop_autonomous(self, session_id: str, activity_id: str) -> bool:
        session = self._sessions.get(session_id)
        return bool(session and session.stop_autonomous(activity_id))

    def native_session_reports(self) -> dict[str, dict[str, Any]]:
        # As with live_session_ids, the pool lock may be held during SDK connect.
        items = list(self._sessions.items())[-NATIVE_STATUS_MAX_SESSIONS:]
        return {
            sid: session.native_status().model_dump(mode="json")
            for sid, session in items
            if session._native_status_enabled
        }

    def live_session_ids(self) -> list[str]:
        """Pooled session ids — what the worker reconciles against the gateway.
        Lockless for the same reason as ``live_session_count``."""
        return list(self._sessions)

    def owned_pids(self) -> list[int]:
        """claude pids owned by pooled sessions (the orphan sweep spares these)."""
        return [s.pid for s in list(self._sessions.values()) if s.pid]

    def driver_type(self) -> str:
        return "sdk"


# ---------------------------------------------------------------------------
# Parse helper (shared for print/resume path)
# ---------------------------------------------------------------------------


def _extract_text_blocks(blocks: Any) -> str:
    if not isinstance(blocks, list):
        return ""
    parts: list[str] = []
    for block in blocks:
        if isinstance(block, dict) and block.get("type") == "text":
            text = block.get("text")
            if isinstance(text, str) and text:
                parts.append(text)
    return "".join(parts).strip()


def _extract_output(payload: Any) -> str:
    if isinstance(payload, str):
        return payload.strip()
    if isinstance(payload, list):
        for item in reversed(payload):
            text = _extract_output(item)
            if text:
                return text
        return ""
    if not isinstance(payload, dict):
        return ""
    for key in ("result", "content", "output", "message", "text"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        text = _extract_output(value)
        if text:
            return text
    for key in ("messages", "items"):
        value = payload.get(key)
        if isinstance(value, list):
            text = _extract_output(value)
            if text:
                return text
    if payload.get("type") in ("text", "message") and isinstance(payload.get("text"), str):
        return payload["text"].strip()
    return ""


def _parse_print_resume(
    stdout: str, stderr: str, returncode: int, elapsed: float, known_session_id: str = ""
) -> ExecutionResult:
    success = returncode == 0
    backend_session_id = known_session_id or ""
    output = stdout.strip()
    parsed_output = None
    parsed_errors: list[str] = []

    if stdout:
        try:
            data = json.loads(stdout)
            backend_session_id = data.get("session_id", "") or backend_session_id
            parsed_output = data
            output = _extract_output(data)
            maybe_errors = data.get("errors")
            if isinstance(maybe_errors, list):
                parsed_errors = [str(item).strip() for item in maybe_errors if str(item).strip()]
        except Exception:
            assistant_text = ""
            delta_parts: list[str] = []
            final_result: dict[str, Any] | None = None
            for line in stdout.splitlines():
                line = line.strip()
                if not line.startswith("{"):
                    continue
                try:
                    d: dict[str, Any] = json.loads(line)
                    if "session_id" in d:
                        backend_session_id = d["session_id"]
                    if d.get("type") == "assistant":
                        message = d.get("message")
                        text = ""
                        if isinstance(message, dict):
                            text = _extract_text_blocks(message.get("content"))
                        if text:
                            assistant_text = text
                    elif d.get("type") == "stream_event":
                        event = d.get("event")
                        if isinstance(event, dict) and event.get("type") == "content_block_delta":
                            delta = event.get("delta")
                            if isinstance(delta, dict) and delta.get("type") == "text_delta":
                                text = delta.get("text")
                                if isinstance(text, str) and text:
                                    delta_parts.append(text)
                    elif d.get("type") == "result":
                        final_result = d
                        maybe_errors = d.get("errors")
                        if isinstance(maybe_errors, list):
                            parsed_errors = [
                                str(item).strip() for item in maybe_errors if str(item).strip()
                            ]
                    candidate = _extract_output(d)
                    if candidate:
                        output = candidate
                        parsed_output = d
                except Exception:
                    pass
            if assistant_text:
                output = assistant_text
            elif delta_parts:
                output = "".join(delta_parts).strip()
            if final_result is not None:
                if output:
                    final_result["assistant_text"] = output
                parsed_output = final_result
                maybe_errors = final_result.get("errors")
                if isinstance(maybe_errors, list):
                    parsed_errors = [
                        str(item).strip() for item in maybe_errors if str(item).strip()
                    ]
            if not output:
                output = stdout.strip()

    errors = [stderr.strip()] if stderr and not success else []
    if not success and not errors and parsed_errors:
        errors = parsed_errors
    if not success and not errors:
        errors = [f"Claude exited with code {returncode}"]
    return ExecutionResult(
        success=success,
        output=output,
        backend_session_id=backend_session_id,
        errors=errors,
        execution_time=elapsed,
        raw_stdout=stdout,
        raw_stderr=stderr,
        parsed_output=parsed_output,
        return_code=returncode,
    )


# ---------------------------------------------------------------------------
# Driver factory
# ---------------------------------------------------------------------------


def build_driver(driver_type: str = "sdk") -> ClaudeDriver:
    """[A102 / R2] The SDK continuous driver is the ONE Claude driver. The
    legacy print/resume CLI driver and driver selection were deleted — its
    inactivity-reader idea now lives in ``turn_liveness``. ``driver_type`` is
    accepted for signature compatibility; any value yields the SDK driver."""
    return ClaudeSDKClientDriver()
