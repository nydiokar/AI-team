"""Private stdio runtime for the one Codex backend.

Owns exactly one ``codex app-server`` process per ``CodexBackend`` carrier:
process-tree lifetime, JSON-RPC framing, request correlation, bounded buffers,
and event routing. It has no Session, Task, database, or admission-policy
knowledge. Unknown backend notifications are intentionally ignored here.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import queue
import signal
import subprocess
import threading
import time
from collections.abc import Callable

from pydantic import BaseModel, ConfigDict, JsonValue, field_validator

MAX_FRAME = 4 * 1024 * 1024
MAX_BUFFER = 16 * 1024 * 1024
MAX_PENDING = 32
RPC_TIMEOUT = 30.0
INTERRUPT_TIMEOUT = 5.0
logger = logging.getLogger(__name__)
# [A82 step 4 rework, M1] Ids of requests whose caller stopped waiting: their
# late reply is routed (or dropped) instead of failing the shared client.
MAX_LATE = 256
REQUEST_METHODS = frozenset(
    {
        "initialize",
        "thread/start",
        "thread/resume",
        "thread/unsubscribe",
        "thread/archive",
        "thread/unarchive",
        "thread/compact/start",
        "turn/start",
        "turn/interrupt",
        "model/list",
        "thread/read",
        "account/rateLimits/read",
        "mcpServerStatus/list",
    }
)
CONSUMED_NOTIFICATIONS = frozenset(
    {
        "turn/started",
        "turn/completed",
        "thread/tokenUsage/updated",
        "item/started",
        "item/completed",
        "error",
    }
)


_CONFINED_NOTIFICATIONS = frozenset({"model/rerouted", "hook/started", "hook/completed"})
_CONFINED_ITEMS = frozenset({"userMessage", "reasoning", "agentMessage"})
_CONFINED_SANDBOX = {"type": "readOnly", "networkAccess": False}
_INLINE_IMAGE_TYPES = frozenset(
    f"data:image/{kind};base64" for kind in ("png", "jpeg", "webp", "gif")
)


class ConfinedTurnOptions(BaseModel):
    """Instructions and app-supplied data for one answer-only Codex turn."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    developer_instructions: str = "Answer directly in one short reply."
    output_schema: dict[str, JsonValue] | None = None
    inline_images: tuple[str, ...] = ()

    @field_validator("inline_images")
    @classmethod
    def validate_inline_images(cls, images: tuple[str, ...]) -> tuple[str, ...]:
        if sum(map(len, images)) >= MAX_FRAME:
            raise ValueError("inline image payload exceeds the Codex frame limit")
        for image in images:
            media, _, encoded = image.partition(",")
            if media not in _INLINE_IMAGE_TYPES or not encoded:
                raise ValueError("expected an inline image data URL")
            try:
                base64.b64decode(encoded, validate=True)
            except ValueError as exc:
                raise ValueError("invalid inline image base64") from exc
        return images


def confined_event_violation(method: JsonValue, params: JsonValue) -> str:
    """Only normal input and answer items are allowed, including embedded items."""
    if method == "model/rerouted":
        return "codex_model_rerouted"
    if method in ("codex/serverRequest", "hook/started", "hook/completed"):
        return "codex_unexpected_confined_activity"
    items: JsonValue
    if method in ("item/started", "item/completed"):
        items = [params.get("item")] if isinstance(params, dict) else None
    elif method in ("turn/started", "turn/completed"):
        turn = params.get("turn") if isinstance(params, dict) else None
        items = turn.get("items", []) if isinstance(turn, dict) else None
    else:
        return ""
    if not isinstance(items, list) or any(
        not isinstance(item, dict)
        or not isinstance(item.get("type"), str)
        or item["type"] not in _CONFINED_ITEMS
        for item in items
    ):
        return "codex_unexpected_confined_activity"
    return ""


def _create_windows_job(process: subprocess.Popen[bytes]) -> int:
    """Own the full native runtime tree until this client closes it."""
    import ctypes
    from ctypes import wintypes

    class BasicLimitInformation(ctypes.Structure):
        _fields_ = [
            ("per_process_user_time_limit", ctypes.c_longlong),
            ("per_job_user_time_limit", ctypes.c_longlong),
            ("limit_flags", wintypes.DWORD),
            ("minimum_working_set_size", ctypes.c_size_t),
            ("maximum_working_set_size", ctypes.c_size_t),
            ("active_process_limit", wintypes.DWORD),
            ("affinity", ctypes.c_size_t),
            ("priority_class", wintypes.DWORD),
            ("scheduling_class", wintypes.DWORD),
        ]

    class IoCounters(ctypes.Structure):
        _fields_ = [
            (name, ctypes.c_ulonglong)
            for name in (
                "read_operation_count",
                "write_operation_count",
                "other_operation_count",
                "read_transfer_count",
                "write_transfer_count",
                "other_transfer_count",
            )
        ]

    class ExtendedLimitInformation(ctypes.Structure):
        _fields_ = [
            ("basic_limit_information", BasicLimitInformation),
            ("io_info", IoCounters),
            ("process_memory_limit", ctypes.c_size_t),
            ("job_memory_limit", ctypes.c_size_t),
            ("peak_process_memory_used", ctypes.c_size_t),
            ("peak_job_memory_used", ctypes.c_size_t),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    job = kernel32.CreateJobObjectW(None, None)
    if not job:
        raise OSError(ctypes.get_last_error(), "CreateJobObjectW failed")
    info = ExtendedLimitInformation()
    info.basic_limit_information.limit_flags = 0x00002000  # KILL_ON_JOB_CLOSE
    if not kernel32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
        kernel32.CloseHandle(job)
        raise OSError(ctypes.get_last_error(), "SetInformationJobObject failed")
    if not kernel32.AssignProcessToJobObject(job, process._handle):
        kernel32.CloseHandle(job)
        raise OSError(ctypes.get_last_error(), "AssignProcessToJobObject failed")
    return int(job)


def _close_windows_job(job: int) -> None:
    import ctypes

    ctypes.WinDLL("kernel32", use_last_error=True).CloseHandle(job)


class CodexProtocolError(RuntimeError):
    """Protocol/transport failure; possibly executed calls must not be replayed."""


class CodexPolicyError(CodexProtocolError):
    """The engine did not establish the requested answer-only policy."""


class CodexRPCTimeout(CodexProtocolError):
    """[A82 step 4 rework, M1] One request's reply deadline expired. Request-
    scoped: the shared app-server and every other thread on it stay healthy;
    the late reply is routed to the request's ``on_late`` (or dropped)."""

    def __init__(self, message: str, request_id: int = 0) -> None:
        super().__init__(message)
        self.request_id = request_id


class CodexRPCError(CodexProtocolError):
    def __init__(self, error: dict[str, JsonValue]) -> None:
        super().__init__("codex_rpc_rejected")
        self.error = error

    def is_archived_thread(self, thread_id: str) -> bool:
        # Codex reports archived resume under the generic invalid-request code,
        # with no dedicated error data. Match the native message for this ID.
        message = self.error.get("message")
        return (
            self.error.get("code") == -32600
            and isinstance(message, str)
            and message.startswith(f"session {thread_id} is archived.")
        )


class EventChannel:
    def __init__(self, client: CodexAppServerClient, *, confined: bool = False) -> None:
        self.client = client
        self.confined = confined
        self.policy_violation = ""
        self.turn_observed = False
        self.events: queue.Queue[tuple[dict[str, JsonValue], int]] = queue.Queue(256)

    def get(self, timeout: float = 0.1) -> dict[str, JsonValue]:
        try:
            event, size = self.events.get(timeout=timeout)
        except queue.Empty:
            self.client.check()
            raise
        with self.client.lock:
            self.client.buffered -= size
        return event


class CodexAppServerClient:
    def __init__(self, executable: str, env: dict[str, str], *, private: bool = False) -> None:
        self.private = private
        self.executable = executable
        self.env = env
        self.lock = threading.RLock()
        self.shutdown_lock = threading.Lock()
        self.process: subprocess.Popen[bytes] | None = None
        self.failure: str = ""
        self.pending: dict[int, queue.Queue[dict[str, JsonValue]]] = {}
        self.late: dict[int, Callable[[dict[str, JsonValue]], None] | None] = {}
        # [A82 pre-cutover, N1] When each still-unanswered late id was given up
        # on, and the late ids whose waiter was forgotten (reply discarded).
        self.late_at: dict[int, float] = {}
        self.ignored: set[int] = set()
        self.channels: dict[str, EventChannel] = {}
        self.buffered: int = 0
        self.sequence: int = 0
        self.writes: queue.Queue[bytes | None] = queue.Queue(MAX_PENDING)
        self.deferred_unloads: list[bytes] = []
        self.readers: list[threading.Thread] = []
        self.rate_limits: dict[str, JsonValue] = {}
        self.stderr: bytearray = bytearray()
        self.windows_job: int | None = None

    def start(self) -> None:
        args = [self.executable, "app-server", "--stdio"]
        if self.private:
            # Exporters are initialized at process startup. Override only the
            # dedicated app-run process, leaving the model provider configured.
            args.extend(
                [
                    "-c",
                    'otel.exporter="none"',
                    "-c",
                    'otel.trace_exporter="none"',
                    "-c",
                    'otel.metrics_exporter="none"',
                    "-c",
                    "otel.log_user_prompt=false",
                    "-c",
                    "analytics.enabled=false",
                ]
            )
        self.process = subprocess.Popen(
            args,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=self.env,
            start_new_session=os.name != "nt",
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
        )
        if os.name == "nt":
            try:
                self.windows_job = _create_windows_job(self.process)
            except OSError as exc:
                self.process.terminate()
                self.process.wait(timeout=2)
                self.process = None
                raise CodexProtocolError("codex_runtime_ownership_unavailable") from exc
        for name, target in (
            ("reader", self._read),
            ("writer", self._write),
            ("stderr", self._read_stderr),
        ):
            thread = threading.Thread(target=target, name=f"codex-app-server-{name}", daemon=True)
            self.readers.append(thread)
            thread.start()
        try:
            self.request(
                "initialize",
                {
                    "clientInfo": {"name": "ai-team", "version": "1"},
                    # Per-thread empty environment disables native workspace tools.
                    "capabilities": {"experimentalApi": True},
                },
            )
            self.writes.put_nowait(b'{"method":"initialized","params":{}}\n')
            # Account metadata only: no inference and no token spend. Optional
            # for API-key/older runtimes; never prevent sessions from starting.
            try:
                result = self.request("account/rateLimits/read", {}, timeout=5.0)
                self._set_rate_limits(result.get("rateLimits"))
            except CodexProtocolError:
                pass
        except BaseException as exc:
            process = self.process
            self.close()
            # Never copy native stderr (may contain credentials or prompts) to
            # the shared log. Preserve bounded diagnostic facts before discard.
            logger.warning(
                "event=codex_startup_failed error_type=%s pid=%s exit_code=%s stderr_bytes=%d",
                type(exc).__name__,
                process.pid if process else None,
                process.returncode if process else None,
                len(self.stderr),
            )
            raise

    def check(self) -> None:
        if self.failure:
            raise CodexProtocolError(self.failure)
        if self.process is None or self.process.poll() is not None:
            raise CodexProtocolError("codex_runtime_lost")

    def read_rate_limits(self, timeout: float = 5.0) -> dict[str, JsonValue]:
        """Read account plan limits without starting a turn or spending tokens.

        The response is normalized through ``_set_rate_limits`` so the caller
        only ever sees the allowlisted counters (never credits/account payloads).
        The read is request-scoped: a slow app-server yields a late reply that is
        routed instead of failing the shared client.
        """
        result = self.request("account/rateLimits/read", {}, timeout=timeout)
        from src.core.telemetry_adapters.codex import native_rate_limits

        limits = native_rate_limits(result.get("rateLimits"))
        self.rate_limits = limits
        return dict(limits)

    def mcp_server_status(
        self, thread_id: str, server: str, timeout: float
    ) -> dict[str, JsonValue] | None:
        """One server's live state on a thread's own connection, or None if the
        thread has no such server. Waits for a server that is still starting."""
        result = self.request(
            "mcpServerStatus/list",
            {"threadId": thread_id, "serverName": server, "detail": "toolsAndAuthOnly"},
            timeout=timeout,
        )
        servers = result.get("data")
        for entry in servers if isinstance(servers, list) else []:
            if isinstance(entry, dict) and entry.get("name") == server:
                return entry
        return None

    def attach_thread(
        self,
        thread_id: str,
        cwd: str,
        model: str | None,
        config: dict[str, JsonValue],
    ) -> dict[str, JsonValue]:
        """Attach the exact thread under the caller's ownership, restoring it if archived."""
        params: dict[str, JsonValue] = {
            "cwd": cwd,
            "model": model,
            "approvalPolicy": "never",
            "sandbox": "danger-full-access",
            "config": config,
        }
        if not thread_id:
            return self.request("thread/start", params, timeout=RPC_TIMEOUT)
        params.update({"threadId": thread_id, "excludeTurns": True})
        deadline = time.monotonic() + RPC_TIMEOUT

        def attach_request(method: str, payload: dict[str, JsonValue]) -> dict[str, JsonValue]:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CodexRPCTimeout(f"codex_rpc_deadline_exceeded:{method}")
            return self.request(method, payload, timeout=remaining)

        try:
            return attach_request("thread/resume", params)
        except CodexRPCError as exc:
            if not exc.is_archived_thread(thread_id):
                raise

        restored = attach_request("thread/unarchive", {"threadId": thread_id}).get("thread")
        if not isinstance(restored, dict) or restored.get("id") != thread_id:
            raise CodexProtocolError("codex_thread_identity_mismatch")
        return attach_request("thread/resume", params)

    def start_confined_thread(
        self,
        cwd: str,
        model: str,
        *,
        developer_instructions: str,
        standard_speed: bool = False,
    ) -> str:
        """Start and attest a fresh answer-only thread before sending user input."""
        config: dict[str, JsonValue] = {
            "web_search": "disabled",
            "features.hooks": False,
            "thread_unload_delay_secs": 0,
        }
        if standard_speed:
            config["service_tier"] = "default"
        try:
            response = self.request(
                "thread/start",
                {
                    "cwd": cwd,
                    "model": model,
                    "allowProviderModelFallback": False,
                    "approvalPolicy": "never",
                    "sandbox": "read-only",
                    "ephemeral": True,
                    "environments": [],
                    "runtimeWorkspaceRoots": [],
                    "isolatedDynamicTools": True,
                    "dynamicTools": [],
                    "baseInstructions": "Answer using only the supplied input.",
                    "developerInstructions": developer_instructions,
                    "config": config,
                },
                timeout=RPC_TIMEOUT,
                on_late=self._unload_late_confined_start,
            )
        except CodexProtocolError as exc:
            if isinstance(exc, CodexRPCTimeout) or str(exc) == "codex_rpc_capacity_exceeded":
                raise
            raise CodexPolicyError("codex_confined_start_unavailable") from exc
        thread = response.get("thread")
        if not isinstance(thread, dict):
            raise CodexPolicyError("codex_confined_thread_unverified")
        thread_id = thread.get("id")
        if not isinstance(thread_id, str) or not thread_id:
            raise CodexPolicyError("codex_confined_thread_unverified")
        try:
            if response.get("isolatedDynamicTools") is not True:
                raise CodexPolicyError("codex_isolated_dynamic_tools_unverified")
            sandbox = response.get("sandbox")
            if (
                thread.get("ephemeral") is not True
                or thread.get("environments") != []
                or thread.get("turns") != []
                or thread.get("status") != {"type": "idle"}
                or thread.get("cwd") != cwd
                or response.get("cwd") != cwd
                or response.get("runtimeWorkspaceRoots") != []
                or response.get("instructionSources") != []
                or response.get("approvalPolicy") != "never"
                or sandbox != _CONFINED_SANDBOX
                or not isinstance(sandbox, dict)
                or sandbox.get("networkAccess") is not False
            ):
                raise CodexPolicyError("codex_confined_thread_unverified")
            # Codex selects the provider from the cwd's config. Comparing
            # that selection to the reply would require a separate config RPC.
            provider = response.get("modelProvider")
            if (
                response.get("model") != model
                or not isinstance(provider, str)
                or not provider.strip()
                or (standard_speed and response.get("serviceTier") != "default")
            ):
                raise CodexPolicyError("codex_confined_model_or_speed_mismatch")
            try:
                mcp = self.request(
                    "mcpServerStatus/list",
                    {"threadId": thread_id, "detail": "toolsAndAuthOnly"},
                    timeout=5.0,
                )
            except CodexProtocolError as exc:
                if isinstance(exc, CodexRPCTimeout) or str(exc) == "codex_rpc_capacity_exceeded":
                    raise
                raise CodexPolicyError("codex_confined_mcp_unverified") from exc
            if mcp.get("data") != [] or "nextCursor" not in mcp or mcp["nextCursor"] is not None:
                raise CodexPolicyError("codex_confined_mcp_unverified")
        except CodexProtocolError:
            if thread.get("ephemeral") is True and thread.get("status") == {"type": "idle"}:
                try:
                    self.unload(thread_id)
                except CodexProtocolError as exc:
                    if str(exc) == "codex_rpc_capacity_exceeded":
                        self._queue_thread_unload(thread_id)
            raise
        return thread_id

    def _unload_late_confined_start(self, reply: dict[str, JsonValue]) -> None:
        result = reply.get("result")
        thread = result.get("thread") if isinstance(result, dict) else None
        if not isinstance(thread, dict):
            return
        thread_id = thread.get("id")
        if (
            isinstance(thread_id, str)
            and thread_id
            and thread.get("ephemeral") is True
            and thread.get("status") == {"type": "idle"}
        ):
            self._queue_thread_unload(thread_id)

    def _queue_thread_unload(self, thread_id: str) -> None:
        """Queue cleanup without waiting for a reply on the stdout reader."""
        with self.lock:
            if self.failure or thread_id in self.channels:
                return
            # A late start frees its own slot. Leave room for cleanup after a
            # refused MCP inventory request even when ordinary RPCs saturate.
            if len(self.late) + len(self.ignored) >= MAX_LATE + MAX_PENDING:
                logger.warning("event=codex_confined_unload_capacity_exceeded")
                return
            self.sequence += 1
            request_id = self.sequence
            frame = {
                "id": request_id,
                "method": "thread/unsubscribe",
                "params": {"threadId": thread_id},
            }
            encoded = (json.dumps(frame, separators=(",", ":")) + "\n").encode()
            self.ignored.add(request_id)
            self.late_at[request_id] = time.monotonic()
            try:
                self.writes.put_nowait(encoded)
            except queue.Full:
                # The writer is already awake and drains these after its frame.
                self.deferred_unloads.append(encoded)

    def start_turn(
        self,
        thread_id: str,
        message: str,
        cwd: str,
        model: str | None,
        effort: str | None,
        client_message_id: str | None = None,
        on_late: Callable[[dict[str, JsonValue]], None] | None = None,
        *,
        confined: ConfinedTurnOptions | None = None,
        pin_model: bool = False,
    ) -> dict[str, JsonValue]:
        params: dict[str, JsonValue] = {
            "threadId": thread_id,
            "input": [{"type": "text", "text": message}],
            "cwd": cwd,
            "model": model,
            "effort": effort,
        }
        if confined is not None:
            params.pop("cwd")
            if not pin_model:
                params.pop("model")
            params["environments"] = []
            inputs: list[JsonValue] = [{"type": "text", "text": message, "text_elements": []}]
            inputs.extend({"type": "image", "url": image} for image in confined.inline_images)
            params["input"] = inputs
            if confined.output_schema is not None:
                params["outputSchema"] = confined.output_schema
        if client_message_id:
            # Native correlation: echoed as the userMessage item's ``clientId``
            # and persisted in the thread's turn history.
            params["clientUserMessageId"] = client_message_id
        return self.request("turn/start", params, timeout=RPC_TIMEOUT, on_late=on_late)

    def read_thread(self, thread_id: str) -> dict[str, JsonValue]:
        """Native thread metadata incl. ``status`` (no turn history)."""
        return self.request("thread/read", {"threadId": thread_id}, timeout=RPC_TIMEOUT)

    def interrupt(self, thread_id: str, turn_id: str) -> None:
        self.request(
            "turn/interrupt", {"threadId": thread_id, "turnId": turn_id}, timeout=INTERRUPT_TIMEOUT
        )

    def compact(
        self, thread_id: str, on_late: Callable[[dict[str, JsonValue]], None] | None = None
    ) -> None:
        self.request("thread/compact/start", {"threadId": thread_id}, on_late=on_late)

    def unload(self, thread_id: str) -> None:
        self.request("thread/unsubscribe", {"threadId": thread_id})

    def archive(self, thread_id: str) -> None:
        """Stop the quiet thread and its MCP servers, and archive its rollout.

        A later :meth:`attach_thread` can restore the archived rollout.
        """
        self.request("thread/archive", {"threadId": thread_id})

    def list_models(self) -> dict[str, JsonValue]:
        return self.request("model/list", {"includeHidden": False, "limit": 1000})

    def subscribe(self, thread_id: str, *, confined: bool = False) -> EventChannel:
        with self.lock:
            self.check()
            if thread_id in self.channels:
                raise CodexProtocolError("codex_thread_busy")
            if len(self.channels) >= 8:
                raise CodexProtocolError("codex_capacity_exceeded")
            channel = EventChannel(self, confined=confined)
            self.channels[thread_id] = channel
            return channel

    def unsubscribe(self, thread_id: str) -> None:
        with self.lock:
            channel = self.channels.pop(thread_id, None)
            if channel:
                while True:
                    try:
                        _, size = channel.events.get_nowait()
                        self.buffered -= size
                    except queue.Empty:
                        break

    def request(
        self,
        method: str,
        params: dict[str, JsonValue],
        timeout: float = RPC_TIMEOUT,
        on_late: Callable[[dict[str, JsonValue]], None] | None = None,
    ) -> dict[str, JsonValue]:
        with self.lock:
            self.check()
            if method not in REQUEST_METHODS or not isinstance(params, dict):
                raise CodexProtocolError("codex_invalid_client_request")
            if len(self.pending) >= MAX_PENDING or len(self.late) + len(self.ignored) >= MAX_LATE:
                # Request-scoped refusal; never evict a late id (its reply would
                # then read as unmatched and fail the shared client).
                raise CodexProtocolError("codex_rpc_capacity_exceeded")
            self.sequence += 1
            request_id = self.sequence
            message = {"id": request_id, "method": method, "params": params}
            encoded = (json.dumps(message, separators=(",", ":")) + "\n").encode()
            if len(encoded) > MAX_FRAME:
                raise CodexProtocolError("codex_request_too_large")
            reply: queue.Queue[dict[str, JsonValue]] = queue.Queue(1)
            self.pending[request_id] = reply
            try:
                self.writes.put_nowait(encoded)
            except queue.Full as exc:
                self.pending.pop(request_id)
                raise CodexProtocolError("codex_rpc_capacity_exceeded") from exc
        try:
            try:
                response = reply.get(timeout=timeout)
            except queue.Empty:
                with self.lock:
                    try:
                        response = reply.get_nowait()  # raced in under the lock
                    except queue.Empty:
                        # [A82 step 4 rework, M1] Request-scoped deadline: never
                        # fail the SHARED client (that would kill every other
                        # thread's turn). Its late reply is routed, not fatal.
                        self.late[request_id] = on_late
                        self.late_at[request_id] = time.monotonic()
                        raise CodexRPCTimeout(
                            f"codex_rpc_deadline_exceeded:{method}", request_id
                        ) from None
            self.check()
            if "error" in response:
                error = response["error"]
                if not isinstance(error, dict) or not isinstance(error.get("code"), int):
                    raise CodexProtocolError("codex_invalid_rpc_error")
                raise CodexRPCError(error)
            result = response.get("result")
            if not isinstance(result, dict):
                raise CodexProtocolError("codex_invalid_rpc_result")
            return result
        finally:
            with self.lock:
                self.pending.pop(request_id, None)

    def outstanding(self, request_id: int) -> bool:
        """[A82 pre-cutover, N1] The late request ``request_id`` is still unanswered."""
        with self.lock:
            return request_id in self.late or request_id in self.ignored

    def forget_late(self, request_id: int) -> bool:
        """[A82 pre-cutover, N1] Drop the late route of ``request_id``: its reply,
        if it ever comes, is discarded (still matched, so it never reads as an
        unmatched response that would fail the shared client). True iff the
        request is still unanswered."""
        with self.lock:
            if request_id in self.late:
                self.late.pop(request_id)
                self.ignored.add(request_id)
            return request_id in self.ignored

    def unresponsive(self, window: float) -> bool:
        """[A82 pre-cutover, N1] Some request has gone unanswered for longer than
        ``window`` seconds while the process is alive: the app-server is hung."""
        with self.lock:
            return bool(self.late_at) and time.monotonic() - min(self.late_at.values()) > window

    def _fail(self, reason: str) -> None:
        with self.lock:
            self.failure = self.failure or reason
            for reply in self.pending.values():
                try:
                    reply.put_nowait({})
                except queue.Full:
                    pass

    def _set_rate_limits(self, value: JsonValue) -> None:
        from src.core.telemetry_adapters.codex import native_rate_limits

        # Retain only the allowlisted counters, never credits/account payloads.
        self.rate_limits = native_rate_limits(value)

    def _read(self) -> None:
        assert self.process is not None and self.process.stdout is not None
        event: object = None
        try:
            while True:
                raw = self.process.stdout.readline(MAX_FRAME + 1)
                if not raw:
                    raise CodexProtocolError("codex_runtime_lost")
                if len(raw) > MAX_FRAME or not raw.endswith(b"\n"):
                    raise CodexProtocolError("codex_invalid_frame_size")
                event = json.loads(raw)
                if not isinstance(event, dict):
                    raise CodexProtocolError("codex_invalid_envelope")
                with self.lock:
                    if "id" in event:
                        if "method" in event:
                            # A confined thread must report and deny any request for
                            # client authority without taking unrelated turns down.
                            params = event.get("params")
                            thread_id = params.get("threadId") if isinstance(params, dict) else None
                            channel = (
                                self.channels.get(thread_id) if isinstance(thread_id, str) else None
                            )
                            if channel is None or not channel.confined:
                                raise CodexProtocolError("codex_unsupported_server_request")
                            request_id = event["id"]
                            if type(request_id) not in (int, str):
                                raise CodexProtocolError("codex_unsupported_server_request")
                            self._queue_event(
                                channel,
                                {
                                    "method": "codex/serverRequest",
                                    "params": {"threadId": thread_id},
                                },
                                len(raw),
                            )
                            denial = {
                                "id": request_id,
                                "error": {
                                    "code": -32601,
                                    "message": "Confined turn denies requests",
                                },
                            }
                            self.writes.put_nowait((json.dumps(denial) + "\n").encode())
                            continue
                        request_id = event["id"]
                        if type(request_id) is int and request_id in self.late:
                            self.late_at.pop(request_id, None)
                            route = self.late.pop(request_id)
                            if route is not None:
                                route(event)  # must not block: the reader holds the lock
                            continue
                        if type(request_id) is int and request_id in self.ignored:
                            self.late_at.pop(request_id, None)
                            self.ignored.discard(request_id)  # [N1] forgotten waiter
                            continue
                        if type(request_id) is not int or request_id not in self.pending:
                            raise CodexProtocolError("codex_unmatched_response")
                        self.pending[request_id].put_nowait(event)
                        continue
                    method = event.get("method")
                    if method == "account/rateLimits/updated":
                        params = event.get("params")
                        if isinstance(params, dict):
                            limits = params.get("rateLimits")
                            # Model-scoped buckets cannot replace overall Codex limits.
                            if isinstance(limits, dict) and limits.get("limitId") in (
                                None,
                                "codex",
                            ):
                                self._set_rate_limits(limits)
                        continue
                    if (
                        method not in CONSUMED_NOTIFICATIONS
                        and method not in _CONFINED_NOTIFICATIONS
                    ):
                        continue
                    params = event.get("params", {})
                    if method == "error" and not (
                        isinstance(params, dict)
                        and isinstance(params.get("threadId"), str)
                        and isinstance(params.get("turnId"), str)
                        and isinstance(params.get("error"), dict)
                        and params.get("willRetry") is False
                    ):
                        continue
                    if not isinstance(params, dict) or not isinstance(params.get("threadId"), str):
                        if method in _CONFINED_NOTIFICATIONS and not any(
                            channel.confined for channel in self.channels.values()
                        ):
                            continue
                        raise CodexProtocolError(f"codex_invalid_native_event:{method}")
                    channel = self.channels.get(params["threadId"])
                    if channel and (channel.confined or method in CONSUMED_NOTIFICATIONS):
                        self._queue_event(channel, event, len(raw))
        except Exception as exc:
            if isinstance(exc, CodexProtocolError):
                self._fail(str(exc))
            else:
                method = event.get("method") if isinstance(event, dict) else None
                suffix = method if isinstance(method, str) else "unknown"
                self._fail(f"codex_invalid_native_event:{suffix}")

    def _queue_event(self, channel: EventChannel, event: dict[str, JsonValue], size: int) -> None:
        if channel.confined:
            if event["method"] in ("turn/started", "turn/completed"):
                channel.turn_observed = True
            if not channel.policy_violation:
                channel.policy_violation = confined_event_violation(
                    event["method"], event["params"]
                )
        if self.buffered + size > MAX_BUFFER:
            raise CodexProtocolError("codex_event_buffer_exceeded")
        channel.events.put_nowait((event, size))
        self.buffered += size

    def _write(self) -> None:
        assert self.process is not None and self.process.stdin is not None
        try:
            while True:
                data = self.writes.get()
                if data is None:
                    return
                self.process.stdin.write(data)
                self.process.stdin.flush()
                with self.lock:
                    deferred = self.deferred_unloads
                    self.deferred_unloads = []
                for frame in deferred:
                    self.process.stdin.write(frame)
                    self.process.stdin.flush()
        except (OSError, ValueError):
            self._fail("codex_runtime_write_failed")

    def _read_stderr(self) -> None:
        assert self.process is not None and self.process.stderr is not None
        try:
            while data := self.process.stderr.read(4096):
                with self.lock:
                    self.stderr.extend(data)
                    del self.stderr[:-65536]
        except (OSError, ValueError):
            pass

    def close(self) -> None:
        with self.shutdown_lock:
            self._fail("codex_runtime_closed")
            process = self.process
            if process is not None:
                # Own process group includes native tool/MCP descendants, even if
                # app-server itself already died. Never signal a foreign runtime.
                try:
                    if process.stdin:
                        process.stdin.close()
                except (BrokenPipeError, OSError):
                    pass
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass
                if os.name == "nt":
                    if process.poll() is None:
                        try:
                            process.send_signal(signal.CTRL_BREAK_EVENT)
                        except (OSError, ProcessLookupError, SystemError):
                            pass
                        try:
                            process.wait(timeout=2)
                        except subprocess.TimeoutExpired:
                            pass
                elif process.poll() is None:
                    for sig in (signal.SIGTERM, signal.SIGKILL):
                        try:
                            os.killpg(process.pid, sig)
                        except ProcessLookupError:
                            pass
                        try:
                            process.wait(timeout=2)
                        except subprocess.TimeoutExpired:
                            continue
                try:
                    self.writes.put_nowait(None)
                except queue.Full:
                    while not self.writes.empty():
                        self.writes.get_nowait()
                    self.writes.put_nowait(None)
                for reader in self.readers:
                    if reader is not threading.current_thread():
                        reader.join(timeout=3)
                for pipe in (process.stdin, process.stdout, process.stderr):
                    if pipe:
                        try:
                            pipe.close()
                        except BrokenPipeError:
                            # The server may have exited after its process group
                            # was signalled; its stdin is no longer writable.
                            pass
                if any(reader.is_alive() for reader in self.readers):
                    raise CodexProtocolError("codex_reader_shutdown_incomplete")
                if self.windows_job is not None:
                    _close_windows_job(self.windows_job)
                    self.windows_job = None
                self.process = None
