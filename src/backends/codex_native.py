"""The one Codex ``CodingBackend`` implementation.

This module owns gateway semantics: Session-to-thread mapping, one active turn
per session, output/usage projection, and the public ``CodingBackend`` methods.
It does not parse stdio frames or implement SQLite claims; those are delegated
to ``codex_app_server`` and ``codex_ownership`` respectively.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from src.backends.codex_app_server import (
    CodexAppServerClient,
    CodexPolicyError,
    CodexProtocolError,
    CodexRPCError,
    CodexRPCTimeout,
    ConfinedTurnOptions,
    EventChannel,
    confined_event_violation,
)
from src.backends.codex_failures import MISSING_TURN_REASON, codex_failure
from src.backends.codex_ownership import CodexOwnership
from src.backends.manager_mcp import (
    DISCOVERY_TIMEOUT_SEC,
    FORWARDED_ENV,
    MANAGER_SERVER_NAME,
    STARTUP_TIMEOUT_SEC,
    ManagerToolsUnavailableError,
    manager_access,
    manager_server,
    require_manager_tools,
    required_tools,
)
from src.control.telemetry_sink import NullTelemetrySink
from src.core import agent_credential
from src.core.access import AccessError, AccessLevel, parse_access
from src.core.app_run import AppRunRequest, app_run_user_message
from src.core.interfaces import CodingBackend, ExecutionResult, Session, SessionStatus
from src.core.process_utils import (
    ensure_node_on_path,
    process_gone_proof,
    process_identity,
    resolve_codex_executable,
)
from src.core.roles import MANAGER_ROLE_ID
from src.core.telemetry import EMITTER_PROCESS_INSTANCE_ID, TelemetryContext
from src.core.telemetry_adapters.codex import CodexTelemetryAdapter
from src.core.turn_liveness import ProgressClock, TurnControl, TurnLimits, turn_control

logger = logging.getLogger(__name__)
MAX_OUTPUT = 8 * 1024 * 1024
# [A102] No turn-wait policy lives here any more: how long a running turn is
# awaited (the NO-PROGRESS window) is decided by the carrier and handed over in
# the ``TurnControl`` (``turn.expired()`` / ``turn.remaining()``). A turn whose
# app-server keeps streaming events is never given up on; expiry NEVER
# interrupts — the turn is held for recovery and its reply binds to its uuid.
# Native thread states in which no turn of OURS runs: "notLoaded" (this carrier's
# app-server does not hold it) and "gone" (that app-server process is dead).
_QUIET_STATES = frozenset({"idle", "systemError", "notLoaded", "gone"})
# [A82 step 4 rework, m5] Native states that accept a managed turn, the SAME on
# attach and on an already-loaded thread. ``systemError`` = the thread's last
# turn failed and none is running (probe: status after a failed turn); it is
# recoverable, not busy — refusing it would wedge every session whose last turn
# failed. If native refuses the new turn, that is a visible rejected failure.
_SUBMITTABLE_STATES = frozenset({"idle", "systemError"})
# [A82 step 4 rework, m5] Capability probe cache: binary identity → (supported,
# probed-at). A definitive answer holds for that binary; a failed probe is
# retried after ``_PROBE_RETRY_SEC`` (fail closed meanwhile).
_PROTOCOL_PROBES: dict[tuple[str, int, int], tuple[bool, bool, float]] = {}
_PROBE_RETRY_SEC = 300.0
_PRE_SUBMIT_CONFLICTS = frozenset(
    {"codex_thread_busy", "codex_capacity_exceeded", "codex_rpc_capacity_exceeded"}
)
# [A82 pre-cutover, N1] An app-server that leaves a request unanswered this long
# while alive is hung: it is recycled once no live turn runs on it (held turns
# on it then resolve by process-death proof) — never a session wedged until a
# worker restart.
UNRESPONSIVE_AFTER_SEC = 300.0


def _managed_protocol_supported(executable: str, env: dict[str, str]) -> bool:
    """[A82 step 4 rework, m5] The installed app-server speaks the managed
    protocol iff its OWN generated schema lists the ``thread/read`` request and
    ``turn/start``'s ``clientUserMessageId``. Offline: ``codex app-server
    generate-json-schema`` (no app-server session, no model call); cached per
    binary identity (path, mtime, size)."""
    try:
        stat = os.stat(executable)
    except OSError:
        return False
    key = (os.path.realpath(executable), stat.st_mtime_ns, stat.st_size)
    cached = _PROTOCOL_PROBES.get(key)
    if cached is not None and (cached[1] or time.monotonic() - cached[2] < _PROBE_RETRY_SEC):
        return cached[0]
    supported, definitive = False, False
    with tempfile.TemporaryDirectory(prefix="codex-schema-") as out:
        try:
            subprocess.run(
                [executable, "app-server", "generate-json-schema", "--out", out],
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=30,
                check=True,
            )
            requests = (Path(out) / "ClientRequest.json").read_text()
            turn_start = json.loads((Path(out) / "v2" / "TurnStartParams.json").read_text())
            properties = turn_start.get("properties") if isinstance(turn_start, dict) else None
            supported = (
                '"thread/read"' in requests
                and isinstance(properties, dict)
                and "clientUserMessageId" in properties
            )
            definitive = True
        except subprocess.CalledProcessError:
            definitive = True  # the CLI has no schema generator: an older app-server
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
    _PROTOCOL_PROBES[key] = (supported, definitive, time.monotonic())
    if not supported:
        logger.warning("event=codex_managed_protocol_unsupported definitive=%s", definitive)
    return supported


def _publish_codex_activity(context: TelemetryContext | None, method: object, item: object) -> None:
    """Translate only known app-server item kinds into live activity categories."""
    if context is None or not isinstance(item, dict):
        return
    event_method = method if method in ("item/started", "item/completed") else None
    item_type = item.get("type")
    if not isinstance(item_type, str):
        return
    tool_by_type = {
        "commandExecution": "Bash",
        "fileChange": "Edit",
        "mcpToolCall": "MCP tool",
        "webSearch": "WebSearch",
    }
    if item_type == "agentMessage" and event_method == "item/started":
        category, tool = "writing", None
    elif item_type in tool_by_type and event_method:
        category = "tool_started" if event_method == "item/started" else "tool_completed"
        tool = tool_by_type[item_type]
    else:
        return
    from src.core.activity import publish_activity

    publish_activity(
        session_id=context.session_id,
        task_id=context.turn_id,
        category=category,
        tool=tool,
    )


def runtime_available() -> bool:
    """Offline executable/protocol readiness; never starts an agent turn."""
    env = ensure_node_on_path()
    executable = resolve_codex_executable(env)
    return executable is not None and _managed_protocol_supported(executable, env)


class ActiveTurn(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)
    session_id: str
    task_id: str
    thread_id: str = ""
    turn_id: str = ""
    status: str = "starting"
    cancel: threading.Event = Field(default_factory=threading.Event)
    turn_uuid: str = ""  # [A82 step 4a] managed attempt identity ("" = legacy)


class _NotSubmitted(Exception):
    """Managed refusal decided BEFORE the prompt reached the app-server."""


class _Unattributable(Exception):
    """Managed outcome that cannot be attributed (recovery required)."""


class _ManagedCall(BaseModel):
    """One turn invocation's mutable submit/abandon state, bound to the carrier's
    :class:`TurnControl` (identity, ownership fencing, progress clock, limits).
    The submit/abandon decision is atomic under ``lock`` so a deadline either
    prevents submission or knows it happened. ``turn_uuid`` / ``on_process`` /
    ``progress`` read straight off ``turn`` so the clock the ``_run`` reader
    ``touch()``es is the SAME one the carrier's ``turn.expired()`` waits on."""

    model_config = ConfigDict(arbitrary_types_allowed=True)
    turn: TurnControl
    session_key: str = ""
    confined: ConfinedTurnOptions | None = None
    quota: bool = False
    app_run: bool = False
    policy_violation: str = ""
    lock: Any = Field(default_factory=threading.Lock)  # a threading.Lock
    submitted: bool = False
    abandoned: bool = False
    forgotten: bool = False

    @property
    def turn_uuid(self) -> str:
        return self.turn.turn_uuid

    @property
    def on_process(self) -> Callable[[dict], Any] | None:
        return self.turn.on_process

    @property
    def progress(self) -> ProgressClock:
        return self.turn.progress


class _Hold(BaseModel):
    """A submitted managed turn whose outcome was unattributable on a still
    healthy app-server: ownership is retained until native status (or proof
    that app-server is gone) shows the turn is no longer running."""

    model_config = ConfigDict(arbitrary_types_allowed=True)
    ownership: CodexOwnership
    client: CodexAppServerClient | None
    thread_id: str
    turn_uuid: str
    native_turn_id: str = ""
    # [A82 step 4 rework, M1] Set when the submitting request (turn/start or
    # compaction) timed out: its late reply lands here and alone decides.
    late_reply: Any = None  # queue.Queue[dict] | None
    late_id: int = 0  # [A82 pre-cutover, N1] that request's JSON-RPC id


class _Forgotten(BaseModel):
    """[A82 pre-cutover rework, F1] A forgotten hold whose native effect may
    still be live: its ownership rows stay the cross-process fence until its
    submission is answered AND the thread is natively quiet on that
    app-server, or that app-server is provably gone."""

    model_config = ConfigDict(arbitrary_types_allowed=True)
    client: CodexAppServerClient
    request_id: int = 0  # the still-unanswered submission's JSON-RPC id (0: none)
    ownership: CodexOwnership
    thread_id: str


class LateManagedOutcome(BaseModel):
    """The real reply of a managed turn that outlived its deadline, delivered to
    the carrier's proactive sink and bound by ``managed_turn_uuid`` only."""

    late_managed: bool = True
    managed_turn_uuid: str
    output: str
    is_error: bool
    error_text: str = ""
    error_class: str = ""
    backend_session_id: str = ""
    raw_ndjson: str = ""


def _managed_conflict(native_id: str, reason: str) -> ExecutionResult:
    return ExecutionResult(
        False,
        "",
        native_id,
        errors=[f"not_submitted: OwnershipConflictError: {reason}"],
        error_class="managed_conflict",
        return_code=1,
    )


def _recovery_required(native_id: str, reason: str) -> ExecutionResult:
    return ExecutionResult(
        False,
        "",
        native_id,
        errors=[f"RecoveryRequiredError: {reason}"],
        error_class="recovery_required",
        return_code=1,
    )


def _policy_refusal(reason: str, native_id: str = "") -> ExecutionResult:
    return ExecutionResult(
        False, "", native_id, errors=[reason], error_class="policy_not_enforced", return_code=1
    )


def _resolve_model(session: Session) -> str | None:
    from config.models import resolve_model

    return resolve_model(session)


def _resolve_effort(session: Session) -> str | None:
    from config.models import validate_effort

    return validate_effort("codex", session.effort or os.getenv("CODEX_DEFAULT_EFFORT", "medium"))


class CodexBackend(CodingBackend):
    def __init__(self, *, private: bool = False) -> None:
        self._private = private
        self._lock = threading.RLock()
        self._runtime_lock = threading.Lock()
        self._client: CodexAppServerClient | None = None
        self._loaded: dict[str, str] = {}
        self._confined_loaded: set[str] = set()
        self._active: dict[str, ActiveTurn] = {}
        self._capacity = threading.BoundedSemaphore(8)
        # [A82 Stage 5] session_key → current sender capability (memory only),
        # and native thread id → the capability its loaded config carries.
        self._sender_tokens: dict[str, str] = {}
        self._sender_attached: dict[str, str | None] = {}
        self._case_capabilities: dict[str, str] = {}
        self._case_capability_births: set[str] = set()
        self._case_attached: dict[str, tuple[str | None, bool, str | None]] = {}
        # Sessions that ran as a Manager here. Closing a Case clears the role, but
        # the same session opens its next Case with these tools.
        self._manager_sessions: set[str] = set()
        # [A82 step 4a] managed turns: live calls by turn uuid, held (recovery)
        # ownerships by session key, armed cancels, and the late-reply sink.
        self._calls: dict[str, _ManagedCall] = {}
        self._held: dict[str, _Hold] = {}
        self._armed: dict[str, None] = {}
        self._proactive_sink: Callable[[str, LateManagedOutcome], Any] | None = None
        # [A82 pre-cutover, N1 + rework F1] session key → a forgotten hold whose
        # submission is unanswered or whose native turn may still run on a live
        # app-server: busy, its ownership kept, until answered and natively
        # quiet or that app-server is gone (recycled when unresponsive).
        self._unanswered: dict[str, _Forgotten] = {}
        self._busy_reasons: dict[str, str] = {}  # [A82 pre-cutover, m2] last not-quiescent reason
        # [#236] session key → thread id for a ``close`` that had to be deferred
        # (a held/forgotten turn kept the thread loaded). The archive — which
        # stops the thread's per-thread MCP children — is completed once the
        # session is provably quiescent.
        self._pending_close: dict[str, str] = {}

    def provision_sender_capability(self, session_id: str, token: str | None) -> bool:
        """[A82 Stage 5] Per-thread sender tool: the next attach of this
        session's thread carries a dedicated stdio server whose OWN env holds
        the capability; a loaded thread whose capability changed is re-attached
        at its next turn. No global env/config.toml mutation."""
        if not session_id:
            return False
        with self._lock:
            if token:
                self._sender_tokens[session_id] = token
            else:
                self._sender_tokens.pop(session_id, None)
        return True

    def provision_case_capability(
        self,
        session_id: str,
        token: str | None,
        *,
        birth: bool = False,
    ) -> bool:
        """Store a Case capability for the per-thread Manager MCP environment."""
        if not session_id:
            return False
        with self._lock:
            prior = self._case_capabilities.get(session_id)
            prior_birth = session_id in self._case_capability_births
            if session_id in self._active and (prior != token or prior_birth != birth):
                return False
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

    def _runtime(self) -> CodexAppServerClient:
        with self._runtime_lock:
            if self._client is not None:
                try:
                    self._client.check()
                    return self._client
                except CodexProtocolError:
                    self._client.close()
                    self._loaded.clear()
                    self._confined_loaded.clear()
            env = ensure_node_on_path()
            for key in (
                "SESSION_ID",
                "AI_TEAM_SESSION_ID",
                "AI_TEAM_TURN_ID",
                "AI_TEAM_INVOCATION_ID",
            ):
                env.pop(key, None)
            executable = resolve_codex_executable(env)
            if executable is None:
                raise FileNotFoundError(
                    "codex_executable_not_found: not on the carrier PATH nor at the "
                    "standalone install location"
                )
            for attempt in range(2):
                client = (
                    CodexAppServerClient(executable, env, private=True)
                    if self._private
                    else CodexAppServerClient(executable, env)
                )
                try:
                    client.start()
                    break
                except CodexRPCTimeout as exc:
                    # Only initialize is safe to retry: this client has never
                    # been published and cannot own a session or a model turn.
                    # start() must finish teardown before a replacement spawns.
                    if str(exc) != "codex_rpc_deadline_exceeded:initialize" or attempt:
                        raise
                    logger.warning("event=codex_startup_retry reason=initialize_timeout attempt=2")
            self._client = client
            logger.info("event=codex_app_server_ready pid=%s", client.process.pid)
            return client

    def read_account_rate_limits(self, timeout: float = 5.0) -> dict[str, JsonValue]:
        """Read plan limits from the owned app-server without a model turn.

        Reuses the live runtime (and its startup read/cache) when it exists. A
        lazy start here uses the SAME carrier process later used for sessions,
        not a parallel app-server.
        """
        return self._runtime().read_rate_limits(timeout=timeout)

    def access_levels(self, *, unproven: bool = False) -> tuple[str, ...]:
        return (AccessLevel.NONE.value,) if unproven or sys.platform == "linux" else ()

    def create_session(
        self,
        session: Session,
        *,
        turn: TurnControl,
        telemetry_context=None,
        telemetry_sink=None,
        confined: ConfinedTurnOptions | None = None,
        app_run: AppRunRequest | None = None,
    ) -> ExecutionResult:
        """Start the native session if needed and run the first prompt
        (``session.last_user_message``) tagged with ``turn.turn_uuid``."""
        message = session.last_user_message
        if app_run is not None:
            message = app_run_user_message(app_run.text)
            confined = ConfinedTurnOptions(
                developer_instructions=app_run.instructions,
                inline_images=tuple(
                    f"data:{image.media_type};base64,{image.data}" for image in app_run.images
                ),
                output_schema=app_run.output_schema,
            )
        return self._run_turn(
            session,
            message,
            turn,
            telemetry_context,
            telemetry_sink,
            compact=False,
            confined=confined,
            app_run=app_run is not None,
        )

    def resume_session(
        self,
        session: Session,
        message: str,
        *,
        turn: TurnControl,
        telemetry_context=None,
        telemetry_sink=None,
    ) -> ExecutionResult:
        """Submit ``message`` on the native session tagged with ``turn.turn_uuid``
        (busy ⇒ typed conflict before submit; never interrupts)."""
        return self._run_turn(
            session, message, turn, telemetry_context, telemetry_sink, compact=False
        )

    def run_oneoff(
        self,
        cwd: str,
        message: str,
        *,
        turn: TurnControl | None = None,
        telemetry_context=None,
        telemetry_sink=None,
    ) -> ExecutionResult:
        """[A102 R1] A thin wrapper: a throwaway ``Session`` + ``create_session``
        with its own ``turn_control`` (production refuses gateway-local one-offs,
        so this is consolidation only — one body per operation)."""
        turn = turn or turn_control(uuid.uuid4().hex)
        session = Session(
            session_id=f"oneoff-{turn.turn_uuid}",
            backend="codex",
            repo_path=cwd,
            status=SessionStatus.IDLE,
            created_at="",
            updated_at="",
            last_user_message=message,
        )
        return self.create_session(
            session, turn=turn, telemetry_context=telemetry_context, telemetry_sink=telemetry_sink
        )

    def prewarm_quota(self, run_id: str, message: str, timeout: float = 90) -> dict[str, object]:
        """Run an ephemeral, read-only turn on the already owned app-server."""
        session = Session(
            session_id=f"quota-{run_id}",
            backend="codex",
            repo_path="",
            status=SessionStatus.IDLE,
            created_at="",
            updated_at="",
            model="gpt-6-luna",
            effort="low",
            access=AccessLevel.NONE.value,
        )
        turn = TurnControl(
            turn_uuid=run_id, limits=TurnLimits(stall_sec=timeout, hard_cap_sec=timeout)
        )
        result = self._run_turn(session, message, turn, None, None, compact=False, quota=True)
        uncertain = result.error_class == "recovery_required"
        return {
            "ok": result.success,
            "uncertain": uncertain,
            "quiet": not uncertain and self.quota_prewarm_quiet(run_id),
            "error": result.error_class or ("" if result.success else "codex_prewarm_failed"),
        }

    def quota_prewarm_quiet(self, run_id: str) -> bool:
        session = Session(
            session_id=f"quota-{run_id}",
            backend="codex",
            repo_path="",
            status=SessionStatus.IDLE,
            created_at="",
            updated_at="",
        )
        if self._busy_reason(session):
            return False
        with self._lock:
            thread_id = self._pending_close.get(session.session_id)
        if thread_id:
            client = self._client if thread_id in self._confined_loaded else None
            return self._unload_confined_thread(session.session_id, thread_id, client)
        return True

    def _unload_confined_thread(
        self, key: str, thread_id: str, client: CodexAppServerClient | None
    ) -> bool:
        if client is not None and not client.failure:
            try:
                client.unload(thread_id)
            except CodexProtocolError:
                with self._lock:
                    self._pending_close[key] = thread_id
                return False
        with self._runtime_lock:
            self._forget_loaded(thread_id)
        with self._lock:
            self._pending_close.pop(key, None)
        return True

    def cancel(self, session: Session, turn_uuid: str) -> bool:
        """[A102] The single turn-cancel seam (collapses the four Codex cancel
        mechanisms). With ``turn_uuid``: cancel EXACTLY that turn — arm it (a
        not-yet-submitted turn is then never submitted), signal its live run
        (whose loop interrupts only its OWN native turn id), and interrupt a held
        turn's native id. Abort only that turn if running; arm if not started;
        refuse (no-op) otherwise. Returns whether a cancel was armed/delivered."""
        if not turn_uuid:
            return False
        with self._lock:
            self._armed[turn_uuid] = None
            while len(self._armed) > 256:
                self._armed.pop(next(iter(self._armed)))
            for active in self._active.values():
                if active.turn_uuid == turn_uuid:
                    active.cancel.set()
            hold = next((h for h in self._held.values() if h.turn_uuid == turn_uuid), None)
        if hold is not None and hold.client is not None and hold.native_turn_id:
            try:
                hold.client.interrupt(hold.thread_id, hold.native_turn_id)
            except CodexProtocolError:
                pass  # Completion may already be queued; native status settles the hold.
        return True

    def close(self, session: Session) -> None:
        with self._lock:
            active = self._active.get(session.session_id)
        if active is not None:
            self.cancel(session, active.turn_uuid)
        with self._lock:
            if session.session_id in self._active:
                return  # The turn's owner unloads after confirmed interruption.
        with self._lock:
            self._sender_tokens.pop(session.session_id, None)  # [A82 Stage 5]
            self._case_capabilities.pop(session.session_id, None)
            self._case_capability_births.discard(session.session_id)
            self._manager_sessions.discard(session.session_id)
            # [A82 Stage 8a, pre-cutover N-A] A held or forgotten managed turn
            # may still run natively: unloading the thread here would make
            # ``_native_status`` report ``notLoaded`` (quiet) without asking the
            # app-server, releasing the ownership fence early. Keep it loaded;
            # the hold / forgotten entry settles on native truth.
            if session.session_id in self._held or session.session_id in self._unanswered:
                # [#236] The thread must stay loaded until the turn settles, but
                # unsubscribe (the old behaviour) would never archive it — the
                # MCP children would leak forever. Defer the archive to the next
                # quiescent poll (:meth:`is_quiescent`).
                if session.backend_session_id:
                    self._pending_close[session.session_id] = session.backend_session_id
                return
        thread_id = session.backend_session_id
        with self._lock:
            self._pending_close.pop(session.session_id, None)
        if thread_id in self._confined_loaded:
            self._unload_confined_thread(session.session_id, thread_id, self._client)
            return
        # [#236] A cleanly closed session archives its thread (stops the
        # per-thread MCP servers) instead of merely unsubscribing.
        self._archive_thread(thread_id)

    def _archive_thread(self, thread_id: str | None) -> None:
        """[#236] Natively unload ``thread_id`` (``thread/archive``) so its
        per-thread MCP stdio children are stopped, not merely unsubscribed.
        A no-op when the thread is not loaded on this carrier's app-server."""
        if not thread_id:
            return
        with self._runtime_lock:
            if self._client and thread_id in self._loaded:
                self._client.archive(thread_id)
                self._loaded.pop(thread_id, None)
                self._sender_attached.pop(thread_id, None)
                self._case_attached.pop(thread_id, None)

    def _complete_pending_close(self, key: str) -> None:
        """[#236] Finish a deferred :meth:`close` once the session is quiescent:
        archive the thread that a held/forgotten turn had kept loaded."""
        with self._lock:
            thread_id = self._pending_close.pop(key, None)
        if thread_id in self._confined_loaded:
            self._unload_confined_thread(key, thread_id, self._client)
        else:
            self._archive_thread(thread_id)

    def terminate_active_processes(self) -> None:
        """Compatibility spelling for the existing carrier shutdown hook."""
        with self._lock:
            for active in self._active.values():
                active.cancel.set()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            with self._lock:
                if not self._active:
                    break
            time.sleep(0.05)
        with self._runtime_lock:
            if self._client:
                self._client.close()
                self._client = None
            self._loaded.clear()
            self._confined_loaded.clear()
            self._sender_attached.clear()
            self._case_attached.clear()

    def compact_session(
        self, session: Session, *, turn: TurnControl, telemetry_context=None, telemetry_sink=None
    ) -> ExecutionResult:
        """Native compaction run as ONE turn under ``turn.turn_uuid`` (same
        ownership/liveness contract as :meth:`resume_session`)."""
        return self._run_turn(session, "", turn, telemetry_context, telemetry_sink, compact=True)

    def list_models(self) -> list[dict[str, JsonValue]]:
        response = self._runtime().list_models()
        data = response.get("data", [])
        return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []

    # ------------------------------------------------------------------ #
    # [A82 step 4a] Managed (protocol-1) turn contract on the native
    # app-server protocol. Correlation: the carrier's turn uuid is written
    # ahead to ``managed_turns`` and submitted as ``clientUserMessageId`` (the
    # native userMessage ``clientId``); the native turn id from the
    # ``turn/start`` response is bound to it. Never interrupts on conflict.
    # ------------------------------------------------------------------ #

    def set_proactive_sink(self, sink: Callable[[str, LateManagedOutcome], Any]) -> None:
        """Carrier sink for late managed replies (bound by turn uuid there)."""
        self._proactive_sink = sink

    def _run_turn(
        self,
        session: Session,
        message: str,
        turn: TurnControl,
        telemetry_context,
        telemetry_sink,
        *,
        compact: bool,
        confined: ConfinedTurnOptions | None = None,
        quota: bool = False,
        app_run: bool = False,
    ) -> ExecutionResult:
        """Run ONE turn: submit ``message`` (or a compaction) tagged with the
        turn uuid on a worker thread, and await progress under ``turn``'s clock.
        Gives up only when ``turn.expired()`` (typed recovery, never an
        interrupt/abort); an abandoned turn keeps running and delivers its real
        reply late through the proactive sink. A caller with no ``turn`` (the S1
        gateway-local path / a one-off) gets a self-owned ``turn_control``."""
        from src.control.turn_queue import ManagedUnsupportedError, OwnershipConflictError

        try:
            access = parse_access(session.access, session.access_read_root)
        except AccessError:
            return _policy_refusal("codex_invalid_access")
        if access is not None:
            if access.level is not AccessLevel.NONE or compact:
                return ExecutionResult(
                    False,
                    "",
                    errors=["codex_access_unavailable"],
                    error_class="access_unavailable",
                    return_code=1,
                )
            if session.backend_session_id:
                return _policy_refusal("codex_confined_thread_cannot_resume")
            confined = confined if confined is not None else ConfinedTurnOptions()
        elif confined is not None:
            return _policy_refusal("codex_confined_input_requires_access_none")
        if not runtime_available():
            if app_run and resolve_codex_executable(ensure_node_on_path()) is None:
                return ExecutionResult(
                    False, "", errors=["cli_missing"], error_class="cli_missing", return_code=1
                )
            raise ManagedUnsupportedError(
                "codex app-server is not available on this carrier", backend=type(self).__name__
            )
        ownership = turn.ownership
        if ownership is not None and (ownership.session_id or "") != (session.session_id or ""):
            raise OwnershipConflictError(
                "managed ownership does not match the session", task_id=ownership.task_id
            )
        turn_uuid: str = turn.turn_uuid
        if not turn_uuid:
            raise OwnershipConflictError(
                "managed Codex turn needs the carrier turn uuid",
                task_id=getattr(ownership, "task_id", None),
            )
        if confined is None:
            self._note_case_role(session)
        call = _ManagedCall(
            turn=turn,
            session_key=session.session_id or "",
            confined=confined,
            quota=quota,
            app_run=app_run,
        )
        box: dict[str, Any] = {}

        def target() -> None:
            try:
                try:
                    result = self._run(
                        session.repo_path,
                        message,
                        session.backend_session_id or None,
                        session.session_id,
                        _resolve_model(session),
                        _resolve_effort(session),
                        telemetry_context,
                        telemetry_sink,
                        compact=compact,
                        call=call,
                    )
                except BaseException as exc:  # surfaced to the caller if it still waits
                    with call.lock:
                        box["error"] = exc
                    return
                with call.lock:
                    box["result"] = result
                    late = call.abandoned and not call.forgotten
                if late and result.error_class not in ("recovery_required", "managed_conflict"):
                    self._deliver_late(session.session_id, turn_uuid, result)
            finally:
                # [A82 step 4 rework, m3] Popped only AFTER the late-delivery
                # attempt: until then an abandoned call keeps its session
                # non-quiescent (reconcile must not resolve a reply in flight).
                with self._lock:
                    if self._calls.get(turn_uuid) is call:
                        self._calls.pop(turn_uuid, None)

        with self._lock:
            self._calls[turn_uuid] = call
        worker = threading.Thread(target=target, name="codex-managed-turn", daemon=True)
        worker.start()
        while worker.is_alive() and not turn.expired():
            worker.join(max(0.01, min(1.0, turn.remaining())))
        with call.lock:
            if "error" in box:
                raise box["error"]
            if "result" in box:
                return box["result"]
            call.abandoned = True
            submitted = call.submitted
        native_id = session.backend_session_id or ""
        if not submitted:
            return _managed_conflict(native_id, "managed turn deadline expired before submission")
        if confined is not None:
            self.cancel(session, turn_uuid)
            if call.policy_violation:
                return _policy_refusal(call.policy_violation, native_id)
        if app_run:
            # The private helper closes its app-server before returning this result.
            return ExecutionResult(
                False, "", errors=["timed_out"], error_class="timed_out", return_code=1
            )
        logger.warning(
            "event=codex_managed_turn_deadline turn_uuid=%s — not interrupted; held", turn_uuid
        )
        return _recovery_required(
            native_id,
            "managed turn exceeded its deadline without a terminal result; backend not interrupted",
        )

    def _deliver_late(self, session_id: str, turn_uuid: str, result: ExecutionResult) -> None:
        sink = self._proactive_sink
        if sink is None:
            logger.warning("event=codex_managed_late_result_dropped turn_uuid=%s", turn_uuid)
            return
        outcome = LateManagedOutcome(
            managed_turn_uuid=turn_uuid,
            output=result.output or "",
            is_error=not result.success,
            error_text="; ".join(result.errors or []),
            error_class=result.error_class or "",
            backend_session_id=result.backend_session_id or "",
            raw_ndjson=result.raw_stdout or "",
        )
        try:
            sink(session_id, outcome)
        except Exception:
            logger.warning("event=codex_managed_late_result_sink_failed turn_uuid=%s", turn_uuid)

    # [A102 S1] Deprecated managed-twin shims (S2 deletes them; the carrier
    # still calls them in S1).

    def forget_turn(self, session: Session, turn_uuid: str) -> bool:
        """Drop the wait for ``turn_uuid`` (its row is terminal server-side): no
        late delivery; a held attempt's hold (and its late route) is dropped and
        its ownership released. Quiescence still follows native truth — a turn
        that is still running natively, or a submission still unanswered by a
        live app-server, keeps the session busy until it ends (bounded by the
        unresponsive-app-server recycle, [A82 pre-cutover, N1])."""
        removed = False
        with self._lock:
            call = self._calls.get(turn_uuid)
            if call is not None:
                with call.lock:
                    call.forgotten = True
                removed = True
            key = next(
                (k for k, h in self._held.items() if turn_uuid and h.turn_uuid == turn_uuid), None
            )
            hold = self._held.pop(key) if key is not None else None
        if turn_uuid and CodexOwnership().finish_managed(turn_uuid, "forgotten"):
            removed = True
        if hold is not None:
            # [A82 pre-cutover, N1] Drop the hold and its late route (no late
            # delivery). [rework F1] Its ownership rows are the only fence for a
            # successor / another carrier on this CODEX_HOME: while its app-server
            # lives they are kept until the submission is answered and the thread
            # is natively quiet (or that app-server is gone/recycled).
            removed = True
            request_id = (
                hold.late_id
                if hold.late_reply is not None
                and hold.client is not None
                and hold.late_id
                and hold.client.forget_late(hold.late_id)
                else 0
            )
            process = hold.client.process if hold.client is not None else None
            if (
                hold.client is not None
                and process is not None
                and process.poll() is None
                and (request_id or hold.native_turn_id or hold.late_reply is not None)
            ):
                with self._lock:
                    self._unanswered[key] = _Forgotten(
                        client=hold.client,
                        request_id=request_id,
                        ownership=hold.ownership,
                        thread_id=hold.thread_id,
                    )
            else:
                hold.ownership.release()
        return removed

    def _recycle_unresponsive(self) -> None:
        """[A82 pre-cutover, N1] Close every app-server this backend still
        depends on that left a request unanswered past ``UNRESPONSIVE_AFTER_SEC``
        — but never one with a live run (``_active``) on it. Its process-group
        death is then the proof that settles every turn it held."""
        with self._lock:
            candidates = [
                self._client,
                *(h.client for h in self._held.values()),
                *(f.client for f in self._unanswered.values()),
            ]
        seen: set[int] = set()
        for client in candidates:
            if (
                client is None
                or id(client) in seen
                or not client.unresponsive(UNRESPONSIVE_AFTER_SEC)
            ):
                continue
            seen.add(id(client))
            with self._runtime_lock, self._lock:
                if client is self._client:
                    if self._active:
                        logger.warning(
                            "event=codex_app_server_unresponsive_not_recycled reason=live_turn"
                        )
                        continue
                    self._client = None
                    self._loaded.clear()
                    self._confined_loaded.clear()
                    self._sender_attached.clear()
                    self._case_attached.clear()
            process = client.process
            logger.warning(
                "event=codex_app_server_unresponsive_recycled pid=%s",
                process.pid if process is not None else None,
            )
            try:
                client.close()
            except CodexProtocolError:
                logger.warning("event=codex_app_server_recycle_incomplete")

    def is_quiescent(self, session: Session) -> bool:
        """No native work for ``session``: no live run here, no held turn still
        running natively, no other owner whose app-server is not provably gone,
        and the native thread status (on this carrier's app-server) is not
        active. Anything unknown ⇒ False ([A82 pre-cutover, m2] the reason is
        kept for :meth:`quiescence_reason`)."""
        key = session.session_id or ""
        reason = self._busy_reason(session)
        with self._lock:
            if reason:
                self._busy_reasons[key] = reason
            else:
                self._busy_reasons.pop(key, None)
        if not reason:
            # [#236] Provably quiescent: a deferred close can now archive the
            # thread it had to keep loaded, stopping its per-thread MCP children.
            self._complete_pending_close(key)
        return not reason

    def quiescence_reason(self, session: Session) -> str | None:
        """[A82 pre-cutover, m2] Why the last ``is_quiescent`` was False."""
        with self._lock:
            return self._busy_reasons.get(session.session_id or "")

    def _busy_reason(self, session: Session) -> str:
        """ "" iff quiescent, else the short reason it is not."""
        key = session.session_id
        if not key:
            return "no_session_key"
        with self._lock:
            if key in self._active:
                return "turn_running_here"
            if any(call.abandoned and call.session_key == key for call in self._calls.values()):
                return "late_reply_delivery_pending"
        self._recycle_unresponsive()
        with self._lock:
            unanswered = self._unanswered.get(key)
        if unanswered is not None:
            process = unanswered.client.process
            alive = process is not None and process.poll() is None
            if (
                alive
                and unanswered.request_id
                and unanswered.client.outstanding(unanswered.request_id)
            ):
                return "forgotten_submission_unanswered"  # [N1] it may still be accepted
            if (
                alive
                and self._native_status(unanswered.client, unanswered.thread_id)
                not in _QUIET_STATES
            ):
                return "forgotten_turn_running"  # [rework F1] the fence stays until it ends
            with self._lock:
                if self._unanswered.get(key) is unanswered:
                    self._unanswered.pop(key, None)
            unanswered.ownership.release()  # answered and quiet, or its app-server is gone
        if not self._settle_hold(key):
            return "held_turn_unresolved"
        ownership = CodexOwnership()
        thread_id = session.backend_session_id or ownership.thread_for(key)
        if not ownership.clear_dead_owners(key, thread_id, process_gone_proof):
            return "other_owner_not_provably_gone"
        if not thread_id:
            return ""
        status = self._native_status(self._client, thread_id)
        return "" if status in _QUIET_STATES else f"native_status:{status or 'unknown'}"

    def _native_status(self, client: CodexAppServerClient | None, thread_id: str) -> str | None:
        """Native status of ``thread_id`` on ``client``'s app-server, "gone" when
        that process is dead, "notLoaded" when it does not hold the thread,
        None when unknown."""
        with self._runtime_lock:
            current = client is not None and client is self._client
            loaded = current and thread_id in self._loaded
        if client is None:
            return "notLoaded"
        process = client.process
        if process is None or process.poll() is not None:
            return "gone"
        if current and not loaded:
            return "notLoaded"
        try:
            client.check()
            status = client.read_thread(thread_id)["thread"]["status"]["type"]
        except (CodexProtocolError, KeyError, TypeError):
            return None
        return status if isinstance(status, str) else None

    def _settle_hold(self, key: str) -> bool:
        """True iff no held managed turn remains for ``key`` (a hold whose turn
        is provably no longer running is released here)."""
        with self._lock:
            hold = self._held.get(key)
        if hold is None:
            return True
        state = "stopped"
        if hold.late_reply is not None:
            # [A82 step 4 rework, M1] The submitting request timed out: until its
            # late reply arrives the prompt may still be accepted (a thread/read
            # "idle" cannot prove otherwise). Only that reply — the native turn
            # id of the request carrying our clientUserMessageId — or the death
            # of that app-server decides.
            try:
                reply = hold.late_reply.get_nowait()
            except queue.Empty:
                process = hold.client.process if hold.client is not None else None
                if process is not None and process.poll() is None:
                    return False
                reply = None
            if reply is not None:
                hold.late_reply = None
                result = reply.get("result")
                turn = result.get("turn") if isinstance(result, dict) else None
                if "error" in reply:
                    state = "rejected"  # native refused the prompt: nothing of ours ran
                elif isinstance(turn, dict) and isinstance(turn.get("id"), str):
                    hold.native_turn_id = turn["id"]
                    if hold.turn_uuid:
                        hold.ownership.bind_native_turn(hold.turn_uuid, turn["id"])
        if (
            state == "stopped"
            and self._native_status(hold.client, hold.thread_id) not in _QUIET_STATES
        ):
            return False
        hold.ownership.finish_managed(hold.turn_uuid, state)
        hold.ownership.release()
        with self._lock:
            if self._held.get(key) is hold:
                self._held.pop(key, None)
        return True

    def _managed_submit_gate(
        self,
        call: _ManagedCall,
        ownership: CodexOwnership,
        active: ActiveTurn,
        thread_id: str,
        identity: dict,
        compact: bool,
    ) -> None:
        """Last step before the prompt reaches the app-server: report the
        app-server identity, write the turn uuid ahead durably, then decide
        submit-vs-refuse atomically with the caller's deadline and any cancel."""
        if call.on_process is not None:
            call.on_process(dict(identity))
        try:
            ownership.begin_managed(
                call.turn_uuid, thread_id, "compaction" if compact else "turn", identity
            )
        except RuntimeError as exc:
            # An earlier life may already have submitted this exact attempt.
            raise _Unattributable(f"{exc}: never re-submitted") from exc
        with self._lock:
            armed = self._armed.pop(call.turn_uuid, "absent") != "absent"
        with call.lock:
            refused = call.abandoned or armed or active.cancel.is_set()
            call.submitted = not refused
        if refused:
            ownership.finish_managed(call.turn_uuid, "not_submitted")
            raise _NotSubmitted("cancelled or abandoned before submission")

    def _managed_failure(
        self,
        exc: Exception,
        call: _ManagedCall,
        ownership: CodexOwnership | None,
        client: CodexAppServerClient | None,
        active: ActiveTurn | None,
        native_id: str,
        submitted: bool,
        terminal: bool,
    ) -> tuple[ExecutionResult | None, bool]:
        """Classify a managed failure → (typed result, or None for the generic
        failure projection; whether ownership is HELD for recovery)."""
        if isinstance(exc, ManagerToolsUnavailableError):
            return ExecutionResult(
                False,
                "",
                native_id,
                errors=[str(exc)],
                error_class="managed_conflict",
                return_code=1,
            ), False
        if isinstance(exc, _NotSubmitted) or (
            not submitted
            and (str(exc) in _PRE_SUBMIT_CONFLICTS or isinstance(exc, CodexRPCTimeout))
        ):
            # [A82 pre-cutover, N2] A pre-submit deadline (thread/start|resume,
            # status read) proves nothing of ours ran: requeue, never a failure.
            return _managed_conflict(native_id, str(exc)), False
        if isinstance(exc, _Unattributable):
            return _recovery_required(native_id, str(exc)), False
        if not submitted or terminal or ownership is None:
            return None, False  # nothing of ours ran / it already ended: attributable
        if isinstance(exc, CodexRPCError):
            ownership.finish_managed(call.turn_uuid, "rejected")  # native refused the prompt
            return None, False
        if client is not None and client.failure:
            # The transport is already lost; closing makes the stop provable
            # (the shared app-server process is gone ⇒ every turn it ran stopped).
            try:
                client.close()
            except CodexProtocolError:
                logger.warning("event=codex_managed_runtime_close_incomplete")
            ownership.finish_managed(call.turn_uuid, "stopped")
            if active is not None and active.turn_id and not call.app_run:
                return None, False  # our known turn died with its process
            return _recovery_required(native_id, f"{exc}: prompt acceptance unknown"), False
        return _recovery_required(
            native_id, f"{exc}: outcome not attributable; not interrupted"
        ), True

    def _thread_config(self, session_id: str) -> dict[str, JsonValue]:
        identity: dict[str, JsonValue] = {
            "SESSION_ID": session_id,
            "AI_TEAM_SESSION_ID": session_id,
            **agent_credential.session_env(session_id),
        }
        config: dict[str, JsonValue] = {"shell_environment_policy.set": identity}
        root = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
        path = root / "config.toml"
        servers: dict[str, Any] = {}
        if path.exists():
            servers = tomllib.loads(path.read_text()).get("mcp_servers", {})
        for name, server in servers.items():
            if name != MANAGER_SERVER_NAME and "command" in server:
                config[f"mcp_servers.{name}.env"] = {**server.get("env", {}), **identity}
        config.update(self._manager_config(session_id, servers.get(MANAGER_SERVER_NAME)))
        token = self._sender_tokens.get(session_id)
        if token:
            from src.control.agent_sender import (
                SENDER_SERVER_NAME,
                codex_sender_server,
                sender_base_url,
            )

            server_def = codex_sender_server(token, sender_base_url(os.environ))
            for field in ("command", "args", "env"):
                config[f"mcp_servers.{SENDER_SERVER_NAME}.{field}"] = server_def[field]
        return config

    def _note_case_role(self, session: Session) -> None:
        """Remember a Manager; any other explicit role ends that. No role keeps it."""
        role = getattr(session, "case_role", None)
        with self._lock:
            if role == MANAGER_ROLE_ID:
                self._manager_sessions.add(session.session_id)
            elif role:
                self._manager_sessions.discard(session.session_id)

    def _case_binding(self, session_id: str) -> tuple[str | None, bool, str | None]:
        """(capability, birth, Manager MCP access) the session's thread must carry."""
        token = self._case_capabilities.get(session_id)
        birth = session_id in self._case_capability_births
        role = MANAGER_ROLE_ID if session_id in self._manager_sessions else None
        return token, birth, manager_access(role, has_capability=bool(token), birth=birth)

    def _manager_config(
        self, session_id: str, registered: dict[str, Any] | None
    ) -> dict[str, JsonValue]:
        """Thread config of the Manager MCP server. A ``manager`` entry in the user's
        config.toml would reach every thread, so it is off without Case access."""
        prefix = f"mcp_servers.{MANAGER_SERVER_NAME}"
        token, birth, access = self._case_binding(session_id)
        if access is None:
            # Disabling a server that is not configured makes Codex refuse the thread.
            return {f"{prefix}.enabled": False} if registered is not None else {}
        server = manager_server(
            session_id, token, birth=birth, base_env=(registered or {}).get("env")
        )
        settings: dict[str, Any] = {
            **server,
            "enabled": True,
            "env_vars": list(FORWARDED_ENV),
            "startup_timeout_sec": STARTUP_TIMEOUT_SEC,
        }
        if access != MANAGER_ROLE_ID:
            settings["enabled_tools"] = list(required_tools(access))
        return {f"{prefix}.{field}": value for field, value in settings.items()}

    def _verify_manager_tools(
        self, client: CodexAppServerClient, native_id: str, session_id: str
    ) -> None:
        """Refuse the turn unless this thread's Manager MCP server is usable now."""
        access = self._case_binding(session_id)[2]
        if access is None:
            return
        status, tools, error = "not_configured", [], ""
        try:
            entry = client.mcp_server_status(native_id, MANAGER_SERVER_NAME, DISCOVERY_TIMEOUT_SEC)
        except (CodexRPCError, CodexRPCTimeout) as exc:
            status, error = "discovery_failed", str(exc)
        else:
            if entry is not None:
                found, error = entry.get("tools"), str(entry.get("toolsError") or "")
                tools = list(found) if isinstance(found, dict) else []
                # Older app-servers list the tools without a connection state.
                status = str(entry.get("runtimeStatus") or ("failed" if error else "connected"))
        require_manager_tools(
            access, session_id=session_id, status=status, tools=tools, error=error
        )

    def _forget_loaded(self, native_id: str) -> None:
        self._loaded.pop(native_id, None)
        self._confined_loaded.discard(native_id)
        self._sender_attached.pop(native_id, None)
        self._case_attached.pop(native_id, None)

    def _thread_mcp_config_changed(self, native_id: str, session_id: str) -> bool:
        return self._sender_attached.get(native_id) != self._sender_tokens.get(
            session_id
        ) or self._case_attached.get(native_id) != self._case_binding(session_id)

    def _run(
        self,
        cwd: str,
        message: str,
        resume_id: str | None,
        session_key: str | None,
        model: str | None = None,
        effort: str | None = None,
        telemetry_context: TelemetryContext | None = None,
        telemetry_sink=None,
        *,
        compact: bool = False,
        call: _ManagedCall,
    ) -> ExecutionResult:
        from src.core.test_guard import assert_live_calls_allowed

        assert_live_calls_allowed("codex")
        started = time.monotonic()
        native_id: str = resume_id or ""
        if len(message.encode()) > 1024 * 1024:
            return ExecutionResult(False, "", native_id, errors=["codex_input_too_large"])
        if not self._capacity.acquire(blocking=False):
            return _managed_conflict(native_id, "codex_capacity_exceeded")
        task_id = telemetry_context.turn_id if telemetry_context else uuid.uuid4().hex
        key = session_key or f"oneoff-{task_id}"
        sink = telemetry_sink or NullTelemetrySink()
        adapter = (
            CodexTelemetryAdapter(
                telemetry_context, emitter_process_instance_id=EMITTER_PROCESS_INSTANCE_ID
            )
            if telemetry_context
            else None
        )
        ownership: CodexOwnership | None = None
        client: CodexAppServerClient | None = None
        active: ActiveTurn | None = None
        terminal = False
        mutation_submitted = False
        release_safe = True
        output: dict[str, str] = {}
        final_answer: str | None = None
        output_size = 0
        confined = call.confined
        confined_workspace: tempfile.TemporaryDirectory[str] | None = None
        confined_thread = False
        channel: EventChannel | None = None
        usage: dict[str, int] = {}
        seen_usage: set[str] = set()
        diagnostic: dict[str, JsonValue] = {}
        notified_failure: tuple[str, str] | None = None
        file_changes: dict[str, dict] = {}
        identity: dict = {}
        awaiting_reply: queue.Queue[dict] | None = None
        awaiting_id = 0
        try:
            with self._lock:
                if key in self._active:
                    raise CodexProtocolError("codex_thread_busy")
                active = ActiveTurn(session_id=key, task_id=task_id, turn_uuid=call.turn_uuid)
                self._active[key] = active
            ownership = CodexOwnership()
            if confined is not None:
                if native_id or ownership.thread_for(key):
                    return _policy_refusal("codex_confined_thread_cannot_resume")
                if not model:
                    return _policy_refusal("codex_confined_model_unavailable")
                if call.app_run:
                    workspace = str(Path(cwd).resolve(strict=True))
                else:
                    confined_workspace = tempfile.TemporaryDirectory(
                        prefix="ai-team-codex-confined-"
                    )
                    workspace = str(Path(confined_workspace.name).resolve(strict=True))
            else:
                workspace = str(Path(cwd or os.getcwd()).resolve(strict=True))
            # [A82 step 4a] The app-server that will run the turn is known BEFORE
            # ownership: its identity is the only basis on which a successor may
            # clear this owner's no-TTL rows.
            client = self._runtime()
            identity = process_identity(client.process.pid)
            # [#236] A new turn reactivates the session: cancel any deferred
            # close so we never archive the thread we are about to reuse.
            with self._lock:
                self._pending_close.pop(key, None)
            if not self._settle_hold(key):
                raise _NotSubmitted("codex_managed_turn_held")
            try:
                try:
                    native_id = ownership.acquire(
                        key,
                        native_id,
                        workspace,
                        process=identity or None,
                        confined=confined is not None,
                        remember_confined=not call.quota,
                    )
                except RuntimeError as exc:
                    if not (
                        str(exc).startswith("codex_thread_busy")
                        and ownership.clear_dead_owners(
                            key, ownership.thread_id or native_id, process_gone_proof
                        )
                    ):
                        raise
                    native_id = ownership.acquire(
                        key,
                        native_id,
                        workspace,
                        process=identity,
                        confined=confined is not None,
                        remember_confined=not call.quota,
                    )
            except RuntimeError as exc:
                # Durable gateway ownership failures are expected adapter
                # outcomes, not an unclassified implementation exception.
                if str(exc).startswith("codex_thread_busy"):
                    raise _NotSubmitted("codex_thread_busy") from exc
                if str(exc) in (
                    "codex_confined_thread_cannot_resume",
                    "codex_confined_access_changed",
                ):
                    raise CodexPolicyError(str(exc)) from exc
                raise CodexProtocolError(str(exc)) from exc
            if compact and not native_id:
                raise CodexProtocolError("codex_compaction_requires_existing_thread")
            if active.cancel.is_set() or ownership.cancelled(task_id):
                raise _NotSubmitted("cancelled before submission")
            if confined is None and native_id in self._confined_loaded:
                return _policy_refusal("codex_confined_thread_cannot_resume")
            if (
                confined is None
                and native_id in self._loaded
                and self._thread_mcp_config_changed(native_id, key)
            ):
                # [A82 Stage 5] A session capability changed: re-attach (no turn
                # is active for this key) so its tool config is current.
                # [#236] KNOWN LEAK (deferred): ``unload`` here unsubscribes but
                # keeps the thread loaded, so the previous sender/jobs MCP pair
                # is orphaned while ``attach_thread`` below spawns a fresh pair.
                # Archiving here would also affect persisted history and can
                # archive descendant threads. This is a capability refresh.
                client.unload(native_id)
                self._forget_loaded(native_id)
            verify_tools = confined is None and not compact
            if confined is not None:
                assert model is not None
                native_id = client.start_confined_thread(
                    workspace,
                    model,
                    developer_instructions=confined.developer_instructions,
                    standard_speed=call.quota,
                )
                if native_id in self._loaded:
                    return _policy_refusal("codex_confined_thread_identity_reused")
                ownership.record_thread(native_id)
                self._loaded[native_id] = workspace
                self._confined_loaded.add(native_id)
                confined_thread = True
            elif native_id not in self._loaded:
                response = client.attach_thread(
                    native_id, workspace, model, self._thread_config(key)
                )
                thread = response["thread"]
                returned_id = str(thread["id"])
                if native_id and returned_id != native_id:
                    raise CodexProtocolError("codex_thread_identity_mismatch")
                if verify_tools and not native_id:
                    # Before the thread is recorded: Codex cannot resume a thread
                    # that never ran, so a refused first turn must start a new one.
                    try:
                        self._verify_manager_tools(client, returned_id, key)
                    except ManagerToolsUnavailableError:
                        with contextlib.suppress(CodexProtocolError):
                            client.archive(returned_id)
                        raise
                    verify_tools = False
                native_id = returned_id
                ownership.record_thread(native_id)
                if str(Path(thread["cwd"]).resolve()) != workspace:
                    raise CodexProtocolError("codex_workspace_mismatch")
                if thread["status"]["type"] not in _SUBMITTABLE_STATES:
                    raise _NotSubmitted("codex_thread_not_idle")
                self._loaded[native_id] = workspace
                self._case_attached[native_id] = self._case_binding(key)
                self._sender_attached[native_id] = self._sender_tokens.get(key)
            elif self._loaded[native_id] != workspace:
                raise CodexProtocolError("codex_workspace_mismatch")
            else:
                # Never submit onto native work: only an idle (or last-turn
                # errored) thread on this app-server accepts a managed turn.
                status = self._native_status(client, native_id)
                if status not in _SUBMITTABLE_STATES:
                    raise _NotSubmitted(f"codex_thread_not_idle:{status}")
            if verify_tools:
                try:
                    self._verify_manager_tools(client, native_id, key)
                except ManagerToolsUnavailableError:
                    # The retry re-attaches, which starts the server again.
                    client.unload(native_id)
                    self._forget_loaded(native_id)
                    raise
            active.thread_id = native_id
            channel = (
                client.subscribe(native_id, confined=True)
                if confined
                else client.subscribe(native_id)
            )

            def emit(events: list) -> None:
                try:
                    sink.emit_many(events)
                except Exception:
                    logger.warning("event=codex_telemetry_emit_failed")

            if adapter:
                emit(adapter.coverage_events())
            if active.cancel.is_set() or ownership.cancelled(task_id):
                raise _NotSubmitted("cancelled before submission")
            self._managed_submit_gate(call, ownership, active, native_id, identity, compact)
            mutation_submitted = True
            release_safe = False
            start_reply: queue.Queue[dict] = queue.Queue(1)
            try:
                if compact:
                    client.compact(native_id, on_late=start_reply.put_nowait)
                else:
                    response = client.start_turn(
                        native_id,
                        message,
                        workspace,
                        model,
                        effort,
                        call.turn_uuid,
                        on_late=start_reply.put_nowait,
                        confined=confined,
                        pin_model=call.quota,
                    )
            except CodexRPCError as exc:
                if confined is None:
                    raise
                if channel.turn_observed or channel.policy_violation:
                    raise CodexProtocolError("codex_turn_start_rejection_after_activity") from exc
                if not ownership.reject_confined_start(call.turn_uuid):
                    raise
                release_safe = True
                with call.lock:
                    call.submitted = False
                error_class, _ = codex_failure(exc.error) or ("backend_error", "")
                return ExecutionResult(
                    False, "", errors=[error_class], error_class=error_class, return_code=1
                )
            except CodexRPCTimeout as exc:
                awaiting_reply = start_reply  # [M1] the prompt may still be accepted, late
                awaiting_id = exc.request_id
                raise
            if not compact:
                active.turn_id = response["turn"]["id"]
                ownership.bind_native_turn(call.turn_uuid, active.turn_id)
                if confined is not None:
                    call.policy_violation = channel.policy_violation or confined_event_violation(
                        "turn/started", response
                    )
                    if call.policy_violation:
                        active.cancel.set()
            active.status = "inProgress"
            interrupted_at: float | None = None
            next_cancel_poll = 0.0

            def interrupt() -> None:
                nonlocal interrupted_at
                if interrupted_at is None and active.turn_id:
                    interrupted_at = time.monotonic()
                    try:
                        client.interrupt(native_id, active.turn_id)
                    except (CodexRPCError, CodexRPCTimeout):
                        # A queued completion can win. Keep ownership until the
                        # event loop or native status settles the attributed turn.
                        pass

            while True:
                now = time.monotonic()
                if now >= next_cancel_poll:
                    next_cancel_poll = now + 1
                    if ownership.cancelled(task_id):
                        active.cancel.set()
                # No wall-clock cut-off here: the caller's ``turn`` deadline holds
                # and NEVER interrupts; only an explicit cancel interrupts.
                if active.cancel.is_set():
                    interrupt()
                if interrupted_at is not None and now - interrupted_at > 10:
                    raise CodexProtocolError("codex_interrupt_unconfirmed")
                try:
                    event = channel.get()
                except queue.Empty:
                    continue
                method = event["method"]
                params = event["params"]
                turn_id = params.get("turnId")
                if method == "error":
                    # A refusal is evidence only for the turn bound by the native
                    # start response (or the compaction start notification).
                    if (
                        active.turn_id
                        and turn_id == active.turn_id
                        and params.get("willRetry") is False
                    ):
                        notified_failure = codex_failure(params.get("error")) or notified_failure
                    continue
                call.progress.touch()
                if method in ("turn/started", "turn/completed"):
                    turn_id = params["turn"]["id"]
                    if compact and not active.turn_id and method == "turn/started":
                        active.turn_id = turn_id
                        ownership.bind_native_turn(call.turn_uuid, turn_id)
                if turn_id and turn_id != active.turn_id:
                    raise CodexProtocolError("codex_turn_identity_mismatch")
                if confined is not None:
                    call.policy_violation = (
                        call.policy_violation
                        or channel.policy_violation
                        or confined_event_violation(method, params)
                    )
                    if call.policy_violation:
                        active.cancel.set()
                        interrupt()
                        if method != "turn/completed":
                            continue
                if (
                    method == "item/started"
                    and params["item"].get("type") == "userMessage"
                    and params["item"].get("clientId") not in (None, call.turn_uuid)
                ):
                    raise CodexProtocolError("codex_turn_identity_mismatch")  # not our prompt
                if method == "thread/tokenUsage/updated":
                    native_usage = params["tokenUsage"]
                    fingerprint = json.dumps(native_usage["total"], sort_keys=True)
                    if fingerprint not in seen_usage:
                        seen_usage.add(fingerprint)
                        mapping = {
                            "inputTokens": "input_tokens",
                            "outputTokens": "output_tokens",
                            "cachedInputTokens": "cached_input_tokens",
                            "reasoningOutputTokens": "reasoning_output_tokens",
                            "totalTokens": "total_tokens",
                        }
                        last = {v: native_usage["last"][k] for k, v in mapping.items()}
                        for name, count in last.items():
                            usage[name] = usage.get(name, 0) + count
                        if adapter:
                            emit(
                                adapter.consume_token_count(
                                    {
                                        "rate_limits": getattr(client, "rate_limits", {}),
                                        "info": {
                                            "last_token_usage": last,
                                            "total_token_usage": {
                                                v: native_usage["total"][k]
                                                for k, v in mapping.items()
                                            },
                                            "model_context_window": native_usage.get(
                                                "modelContextWindow"
                                            ),
                                        },
                                    }
                                )
                            )
                if method in ("item/started", "item/completed"):
                    item = params["item"]
                    if confined is None:
                        _publish_codex_activity(telemetry_context, method, item)
                    if method == "item/completed" and item["type"] == "agentMessage":
                        text = item["text"]
                        output_size += len(text.encode())
                        if call.quota and output_size > 1024:
                            call.policy_violation = "codex_confined_output_limit"
                            active.cancel.set()
                            continue
                        if output_size > MAX_OUTPUT:
                            raise CodexProtocolError("codex_output_limit_exceeded")
                        if call.app_run:
                            if not isinstance(text, str):
                                raise CodexProtocolError("codex_invalid_agent_text")
                            phase = item.get("phase")
                            if phase in (None, "final_answer"):
                                final_answer = text
                        else:
                            output[item["id"]] = text
                    if item["type"] == "fileChange" and method == "item/completed":
                        for change in item["changes"]:
                            path, kind = change["path"], change["kind"]
                            file_changes[path] = {"path": path, "kind": kind}
                    if adapter and confined is None:
                        mapping = {
                            "commandExecution": "command_execution",
                            "fileChange": "file_change",
                            "mcpToolCall": "mcp_tool_call",
                            "webSearch": "web_search",
                        }
                        translated = {**item, "type": mapping.get(item["type"], item["type"])}
                        emit(
                            adapter.consume_line(
                                json.dumps({"type": method.replace("/", "."), "item": translated})
                            )
                        )
                if method == "turn/completed":
                    turn = params["turn"]
                    if not isinstance(turn, dict) or turn["status"] not in (
                        "completed",
                        "interrupted",
                        "failed",
                    ):
                        raise CodexProtocolError("codex_nonterminal_completion")
                    terminal = True
                    release_safe = True
                    active.status = turn["status"]
                    if call.policy_violation:
                        ownership.finish_managed(call.turn_uuid, "policy_not_enforced")
                        return _policy_refusal(call.policy_violation, native_id)
                    ownership.finish_managed(call.turn_uuid, active.status)
                    if call.app_run and active.status == "completed":
                        if final_answer is None:
                            return ExecutionResult(
                                False,
                                "",
                                errors=["invalid_output"],
                                error_class="invalid_output",
                                return_code=1,
                            )
                        # Verified against the thread/start reply. The protocol
                        # does not attest the serving model on each response.
                        return ExecutionResult(
                            True, final_answer, parsed_output={"model_used": model, "usage": usage}
                        )
                    diagnostic = {
                        "status": active.status,
                        "error": turn.get("error") if confined is None else None,
                        "usage": usage,
                    }
                    error_class, errors = "", []
                    if active.status == "failed":
                        error_class, reason = (
                            codex_failure(turn.get("error"))
                            or notified_failure
                            or ("backend_error", MISSING_TURN_REASON)
                        )
                        errors = [reason]
                    elif active.status == "interrupted":
                        error_class, errors = "cancelled", ["cancelled"]
                    projection = {
                        "type": "turn.completed",
                        "usage": usage,
                        "output": "\n".join(output.values()),
                        **diagnostic,
                    }
                    # Raw stdout is sent to the carrier and may become a stored
                    # diagnostic tail. Expose only the normalized provider reason.
                    stream = {**projection, "error": {"message": errors[0]} if errors else None}
                    success = active.status == "completed"
                    if confined is not None and not success:
                        return ExecutionResult(
                            False,
                            "",
                            native_id,
                            errors=[error_class],
                            error_class=error_class,
                            return_code=1,
                        )
                    result = ExecutionResult(
                        success,
                        projection["output"],
                        native_id,
                        files_modified=list(file_changes),
                        errors=errors,
                        error_class=error_class,
                        execution_time=time.monotonic() - started,
                        parsed_output=projection,
                        raw_stdout=json.dumps(stream),
                        return_code=0 if success else 1,
                        file_changes=list(file_changes.values()),
                    )
                    return result
        except Exception as exc:
            if isinstance(exc, CodexPolicyError):
                return _policy_refusal(str(exc), native_id)
            if confined is not None:
                if channel is not None:
                    call.policy_violation = call.policy_violation or channel.policy_violation
                if str(exc) == "codex_unsupported_server_request":
                    call.policy_violation = "codex_unexpected_confined_activity"
            if not isinstance(
                exc,
                (CodexProtocolError, _NotSubmitted, _Unattributable, ManagerToolsUnavailableError),
            ):
                # Native exceptions can include input and output in their text.
                logger.exception(
                    "event=codex_adapter_failed type=%s", type(exc).__name__, exc_info=False
                )
            failure: tuple[str, str] | None = None
            if isinstance(exc, CodexRPCError):
                diagnostic = {"error": exc.error}
                failure = codex_failure(exc.error)
            else:
                diagnostic = {"error": str(exc)}
            outcome, hold = self._managed_failure(
                exc, call, ownership, client, active, native_id, mutation_submitted, terminal
            )
            if hold and ownership is not None and active is not None:
                release_safe = False
                with self._lock:
                    self._held[key] = _Hold(
                        ownership=ownership,
                        client=client,
                        thread_id=native_id,
                        turn_uuid=call.turn_uuid,
                        native_turn_id=active.turn_id,
                        late_reply=awaiting_reply,
                        late_id=awaiting_id,
                    )
                return (
                    _policy_refusal(call.policy_violation, native_id)
                    if call.policy_violation
                    else outcome
                )
            if outcome is not None:
                release_safe = True  # nothing of ours runs (never submitted / provably stopped)
                return (
                    _policy_refusal(call.policy_violation, native_id)
                    if call.policy_violation
                    else outcome
                )
            # Transport ambiguity must not release a mutation-capable runtime.
            if client and not terminal and getattr(client, "failure", ""):
                client.close()  # transport already lost: closing makes the stop provable
                release_safe = True
            elif (
                client
                and not terminal
                and mutation_submitted
                and not isinstance(exc, CodexRPCError)
                and ownership is not None
                and active is not None
            ):
                # [A82 step 4 rework, M1] Healthy SHARED app-server, ambiguous
                # outcome: never kill it (that stops every other thread's turn).
                # Ownership is held until native status shows this thread quiet.
                release_safe = False
                with self._lock:
                    self._held[key] = _Hold(
                        ownership=ownership,
                        client=client,
                        thread_id=native_id,
                        turn_uuid="",
                        native_turn_id=active.turn_id,
                        late_reply=awaiting_reply,
                        late_id=awaiting_id,
                    )
            elif isinstance(exc, CodexRPCError):
                release_safe = True
            if call.policy_violation:
                return _policy_refusal(call.policy_violation, native_id)
            if confined is not None:
                error_class = failure[0] if failure else "backend_error"
                return ExecutionResult(
                    False,
                    "",
                    native_id,
                    errors=[error_class],
                    error_class=error_class,
                    return_code=1,
                )
            error_class, reason = failure or (
                "",
                str(exc) if isinstance(exc, CodexProtocolError) else "codex_adapter_failed",
            )
            return ExecutionResult(
                False,
                "\n".join(output.values()),
                native_id,
                errors=[reason],
                error_class=error_class,
                parsed_output=diagnostic,
                execution_time=time.monotonic() - started,
                return_code=1,
            )
        finally:
            if client and channel is not None:
                client.unsubscribe(native_id)
            if client and confined_thread:
                if release_safe:
                    self._unload_confined_thread(key, native_id, client)
                else:
                    with self._lock:
                        self._pending_close[key] = native_id
            if ownership and release_safe:
                ownership.release()
            with self._lock:
                if active and self._active.get(key) is active:
                    self._active.pop(key, None)
            self._capacity.release()
            if confined_workspace is not None:
                confined_workspace.cleanup()
            try:
                sink.flush()
            except Exception:
                logger.warning("event=codex_telemetry_flush_failed")
