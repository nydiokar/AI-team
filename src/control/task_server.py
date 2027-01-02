"""
Mesh task server — FastAPI app (VPS-side).

Locally testable without Tailscale or a VPS:
    uvicorn src.control.task_server:app --host 127.0.0.1 --port 9002

All endpoints except /health require:
    Authorization: Bearer {WORKER_TOKEN}

The backing store is MeshDB (src/control/db.py). No SQL lives here.
"""

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import shutil
import sqlite3
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Iterable, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import (
    BackgroundTasks,
    Depends,
    FastAPI,
    File,
    HTTPException,
    Query,
    Request,
    Security,
    UploadFile,
)
from fastapi.responses import FileResponse, JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError
from starlette.requests import ClientDisconnect

from src.services.quota_operations import (
    QUOTA_CLAIM_PREFIX,
    QUOTA_PROTOCOL,
    QuotaOperation,
    QuotaReceipt,
)

_STAGING_ROOT = Path(__file__).resolve().parent.parent.parent / "state" / "uploads"

from src.control.app_metrics import RequestTimingMiddleware
from src.control.caller_audit import CallerAuditMiddleware
from src.control.caller_identity import Caller
from src.control.db import cache_heartbeat_interval_sec, get_db
from src.control.delegated_assignment import Disposition, Identifier
from src.control.job_completion import JobCompletionPage
from src.control.mesh_health import get_mesh_health
from src.control.node_registry import NodeCapabilities, NodeInfo, get_registry
from src.control.staged_uploads import prune, staged_file
from src.control.telemetry_store import TelemetryStore
from src.core.agent_credential import AGENT_HEADER
from src.core.app_run import AppRunResult
from src.core.build_info import build_info, node_build_skew
from src.core.native_session_status import NativeSessionReports
from src.core.telemetry import TelemetryEvent

logger = logging.getLogger(__name__)

_SLOW_REQUEST_SECONDS = 1.0
_MESH_HEALTH_SAMPLE_SECONDS = 30.0
_MANAGED_RECOVERY_SLOTS = threading.BoundedSemaphore(4)
_MANAGED_CLAIM_SLOTS = threading.BoundedSemaphore(4)
_JOB_COMPLETION_READ_SLOTS = threading.BoundedSemaphore(4)
_JOBS_LIST_READ_SLOTS = threading.BoundedSemaphore(4)
_JOB_RESULT_SLOTS = threading.BoundedSemaphore(4)
_JOB_DONE_SLOTS = threading.BoundedSemaphore(4)
_JOB_WRITE_SLOTS = threading.BoundedSemaphore(4)
_HEARTBEAT_SLOTS = threading.BoundedSemaphore(8)
_HEARTBEAT_MAX_BYTES = 256 * 1024

# --- Deferred telemetry projection ------------------------------------------
# Raw telemetry events insert synchronously (fast, indexed). The CPU-bound turn
# projection + session-growth refresh is the write-heavy half; it is deferred to
# a background flusher so it never holds the DB write lock inside a worker's
# request (heartbeat/claim/result share that one lock). Dirty ids coalesce, so a
# turn that receives 20 activity events in a second is projected once, not 20x.
_TELEMETRY_FLUSH_INTERVAL_SEC = 1.0
_TELEMETRY_DIRTY_CAP = 20000  # bound memory if the projector stalls (telemetry is droppable)
_WAL_CHECKPOINT_INTERVAL_SEC = 60.0  # bound WAL growth without contending on the hot path
# Fairness: telemetry projection shares mesh.db's single write lock with the
# control plane (heartbeat/claim/result). Under a backlog, projecting everything
# in one shot holds/re-grabs that lock in a tight loop and STARVES control-plane
# requests (observed: heartbeat/jobs/pending all stalling ~2s together). So each
# tick projects a BOUNDED number of turns, in small chunks, pausing between
# chunks to hand the lock back. Telemetry is eventually-consistent and droppable,
# so falling behind is acceptable; a stalled heartbeat is not.
_TELEMETRY_PROJECT_MAX_PER_TICK = 25
_TELEMETRY_PROJECT_CHUNK = 5
_TELEMETRY_PROJECT_CHUNK_PAUSE_SEC = 0.01
_telemetry_dirty_lock = threading.Lock()
_telemetry_dirty_turns: set[str] = set()
_telemetry_dirty_sessions: set[str] = set()


def _enqueue_projection(turn_ids: Iterable[str], session_ids: Iterable[str]) -> None:
    """Mark turns/sessions dirty for the background projection flusher."""
    with _telemetry_dirty_lock:
        if len(_telemetry_dirty_turns) < _TELEMETRY_DIRTY_CAP:
            _telemetry_dirty_turns.update(t for t in turn_ids if t)
        if len(_telemetry_dirty_sessions) < _TELEMETRY_DIRTY_CAP:
            _telemetry_dirty_sessions.update(s for s in session_ids if s)


def _drain_projection(max_turns: int | None = None) -> tuple[list[str], list[str]]:
    """Remove and return dirty ids. With ``max_turns`` set, drain at most that
    many turns and leave the rest queued for the next tick (fairness); sessions
    are few, so always fully drained."""
    with _telemetry_dirty_lock:
        if max_turns is None or len(_telemetry_dirty_turns) <= max_turns:
            turns = list(_telemetry_dirty_turns)
            _telemetry_dirty_turns.clear()
        else:
            all_turns = list(_telemetry_dirty_turns)
            turns = all_turns[:max_turns]
            _telemetry_dirty_turns.clear()
            _telemetry_dirty_turns.update(all_turns[max_turns:])
        sessions = list(_telemetry_dirty_sessions)
        _telemetry_dirty_sessions.clear()
    return turns, sessions


async def _telemetry_projection_flusher_loop(
    interval_sec: float = _TELEMETRY_FLUSH_INTERVAL_SEC,
) -> None:
    """Coalesce and apply deferred telemetry projections off the request path.

    Doubles as the WAL maintenance tick: a time-gated ``wal_checkpoint`` keeps the
    write-ahead log from growing unbounded under sustained telemetry write volume.
    """
    last_checkpoint = time.monotonic()
    while True:
        try:
            await asyncio.sleep(interval_sec)
            db = get_db()
            if db is None:
                continue
            turns, sessions = _drain_projection(_TELEMETRY_PROJECT_MAX_PER_TICK)
            store = TelemetryStore(db)
            try:
                await asyncio.to_thread(store.repair_turn_lifecycle, limit=_TELEMETRY_PROJECT_CHUNK)
            except Exception:
                # Historical repair is independent of the already-drained live
                # batch. A failed repair must not lose those current dirty ids.
                logger.debug("event=telemetry_lifecycle_repair_failed", exc_info=True)
            # Project in small chunks, releasing the write lock between each so a
            # control-plane heartbeat/claim can win it. The chunk runs in a worker
            # thread (holds the lock); the pause runs on the loop (lock released).
            for i in range(0, len(turns), _TELEMETRY_PROJECT_CHUNK):
                chunk = turns[i : i + _TELEMETRY_PROJECT_CHUNK]
                await asyncio.to_thread(store.project_dirty, chunk, [], isolate=True)
                await asyncio.sleep(_TELEMETRY_PROJECT_CHUNK_PAUSE_SEC)
            if sessions:
                await asyncio.to_thread(store.project_dirty, [], sessions, isolate=True)
            now = time.monotonic()
            if now - last_checkpoint >= _WAL_CHECKPOINT_INTERVAL_SEC:
                last_checkpoint = now
                await asyncio.to_thread(db.checkpoint_wal)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("event=telemetry_projection_flush_failed", exc_info=True)


# Optional hook into the in-process orchestrator, set only when this server runs
# EMBEDDED in the gateway. Lets a worker-reported proactive turn trigger the
# gateway's live notification fan-out (web push / Telegram). When unset (the
# server runs standalone) the turn is still persisted to the DB, so the
# conversation stays correct — only the live "reach back" ping is skipped.
_PROACTIVE_HOOK: Any | None = None


def bind_proactive_hook(hook: Any | None) -> None:
    """Register (or clear) the proactive-turn notification hook. Signature:
    ``hook(session_id, task_id, text, backend_session_id)``. Best-effort."""
    global _PROACTIVE_HOOK
    _PROACTIVE_HOOK = hook


# Identified proactive turns this process has notified, newest last. A turn whose
# write failed is notified at once, so its repeat must not notify it again.
_NOTIFIED_PROACTIVE: OrderedDict[str, None] = OrderedDict()
_NOTIFIED_PROACTIVE_MAX = 1024
_NOTIFIED_PROACTIVE_LOCK = threading.Lock()


def _first_proactive_notice(task_id: str) -> bool:
    with _NOTIFIED_PROACTIVE_LOCK:
        if task_id in _NOTIFIED_PROACTIVE:
            return False
        _NOTIFIED_PROACTIVE[task_id] = None
        while len(_NOTIFIED_PROACTIVE) > _NOTIFIED_PROACTIVE_MAX:
            _NOTIFIED_PROACTIVE.popitem(last=False)
        return True


# Backend error phrases that can leak into `output` when a pre-fix worker treats
# an is_error result as a successful reply. A NORMAL reply that merely *mentions*
# these words won't match: we only test a short output that IS essentially the
# phrase (bounded length), never long prose. Kept deliberately conservative to
# avoid downgrading a genuine answer that discusses context windows.
def _looks_like_backend_error(output: str | None) -> str:
    """Return an error_class if `output` looks like a bare backend error string,
    else "". Only fires on short outputs that are essentially just the phrase."""
    text = (output or "").strip()
    if not text or len(text) > 200:
        return ""
    from src.backends.claude_driver import _CONTEXT_OVERFLOW_MARKERS

    low = text.lower()
    if any(m in low for m in _CONTEXT_OVERFLOW_MARKERS):
        return "context_overflow"
    return ""


def classify_completion_outcome(
    success: bool, output: str | None, errors: list[str] | None
) -> "tuple[bool, str]":
    """[A82 Stage 3] Shared completion classification (design §6: "Extract shared
    completion classification rather than duplicating salvage/quota/cache-health/
    native-id rules").

    Returns ``(effective_success, downgraded_error_class)``. The single source of
    truth for the success-downgrade trust boundary: a worker running pre-fix
    driver code can report ``success=True`` while ``output`` is actually a bare
    backend error string. Both the legacy protocol-0 ``submit_result`` and the
    managed protocol-1 result path classify through here, so the two never drift.
    """
    if success and not errors:
        err_class = _looks_like_backend_error(output)
        if err_class:
            return False, err_class
    return success, ""


def _register_local_node() -> None:
    """Register the gateway's OWN host as an online node so its in-process
    self-claims are recognized as LIVE by the stale-claim reaper.

    The orchestrator locks a locally-run task to this process by self-claiming its
    mesh_tasks row under ``socket.gethostname()`` (so no remote daemon can pick it
    up — a double-execution guard). But nothing kept that host's node registration
    alive, so it was perpetually 'offline': any local task running longer than
    ``claim_lease_sec`` (300s) had its self-claim released as ``node_offline`` by the
    reaper, re-exposing the row to a remote daemon. Registering here mints a FRESH
    incarnation per gateway start (``register`` → ``upsert_node``), so self-claims
    orphaned by a *previous* gateway process are reaped via ``incarnation_mismatch``
    (register()'s fast path), while the *current* process's live self-claims are
    kept. Empty ``backends`` ⇒ never a remote-routing target (routing is pin-based
    and a pin to this host always runs locally), so this changes nothing but
    liveness truthfulness.
    """
    import socket

    from config import config as _cfg

    host = socket.gethostname()
    info = NodeInfo(
        node_id=host,
        tailscale_ip="",
        api_port=int(getattr(_cfg.mesh, "dashboard_port", 9003) or 9003),
        capabilities=NodeCapabilities(
            backends=[],
            max_concurrent=int(getattr(_cfg.system, "max_concurrent_tasks", 3) or 3),
        ),
    )
    get_registry().register(info)
    logger.info("event=local_node_registered node_id=%s (gateway self-claim liveness)", host)


async def _local_node_heartbeat_loop() -> None:
    """Keep the gateway's own node heartbeat fresh (< node_heartbeat_timeout_sec)
    so it stays 'online' while the gateway runs. Pure liveness — no live_state is
    published, so the reaper's online path (``_stale_online_claim_reason``) returns
    None and leaves local self-claims to the in-process task lifecycle (timeout /
    cancel), never releasing a live one."""
    import socket

    from config import config as _cfg

    host = socket.gethostname()
    timeout = int(getattr(_cfg.mesh, "node_heartbeat_timeout_sec", 90) or 90)
    interval = max(10, timeout // 3)
    try:
        while True:
            await asyncio.sleep(interval)
            try:
                if not await asyncio.to_thread(get_registry().heartbeat, host):
                    await asyncio.to_thread(
                        _register_local_node
                    )  # re-register if the row was dropped
            except Exception as e:
                logger.debug("event=local_node_heartbeat_error err=%s", e)
    except asyncio.CancelledError:
        pass


async def _mesh_health_sampler_loop() -> None:
    """Record aggregate health outside worker liveness request handling."""
    try:
        while True:
            db = get_db()
            if db is not None:
                try:
                    await asyncio.to_thread(
                        db.maybe_record_mesh_health_sample,
                        source="task_server",
                        min_interval_seconds=_MESH_HEALTH_SAMPLE_SECONDS,
                    )
                except Exception:
                    logger.warning("event=mesh_health_sample_failed", exc_info=True)
            await asyncio.sleep(_MESH_HEALTH_SAMPLE_SECONDS)
    except asyncio.CancelledError:
        pass


def _parse_claimed_at(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        text = str(value)
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(UTC).replace(tzinfo=None)
        return parsed
    except Exception:
        return None


def _should_release_stale_claim(
    row: dict[str, Any], *, max_runtime_sec: int, now: datetime | None = None
) -> bool:
    """Whether the stale-claim reaper may requeue this row.

    `missing_from_live_state` is weak evidence: a heartbeat can overwrite a node's
    active task list while the original worker turn is still alive. Releasing it
    at the short claim lease creates duplicate execution. Wait until the bounded
    max-runtime window before requeueing that reason; stronger reasons still
    release immediately after the lease.
    """
    reason = str(row.get("_stale_reason") or "")
    if reason != "missing_from_live_state":
        return True
    max_runtime = max(0, int(max_runtime_sec or 0))
    if max_runtime <= 0:
        return False
    claimed = _parse_claimed_at(row.get("claimed_at"))
    if claimed is None:
        return False
    clock = now or datetime.now(UTC)
    if clock.tzinfo is not None:
        clock = clock.astimezone(UTC).replace(tzinfo=None)
    return (clock - claimed).total_seconds() >= max_runtime


@asynccontextmanager
async def _lifespan(app: FastAPI):
    from config import config as _cfg

    from .turn_queue import BackingStoreError

    get_registry().start()
    # The self-node only keeps in-process local self-claims live; with local
    # execution disabled there are none, and the row leaks as a phantom node.
    local_execution: bool = bool(_cfg.system.local_execution_enabled)
    if local_execution:
        try:
            _register_local_node()
        except (BackingStoreError, sqlite3.Error) as e:
            # The heartbeat loop below registers an unknown node again.
            logger.warning("event=local_node_registration_failed err=%s", e)
    logger.info("event=task_server_started")
    reaper_task = asyncio.create_task(_stale_claim_reaper_loop())
    local_hb_task = asyncio.create_task(_local_node_heartbeat_loop()) if local_execution else None
    health_sampler_task = asyncio.create_task(_mesh_health_sampler_loop())
    projection_task = asyncio.create_task(_telemetry_projection_flusher_loop())
    from .turn_signal_transport import forward_turn_changes

    signal_url: str = os.getenv("GATEWAY_TURN_SIGNAL_URL", "").strip()
    signal_task = (
        asyncio.create_task(
            forward_turn_changes(signal_url, _cfg.mesh.worker_token),
            name="gateway-turn-signal",
        )
        if signal_url and _cfg.mesh.worker_token
        else None
    )
    _bg_tasks = tuple(
        t
        for t in (reaper_task, local_hb_task, health_sampler_task, projection_task, signal_task)
        if t is not None
    )
    try:
        # Register the sender before accepting the first carrier request.
        await asyncio.sleep(0)
        yield
    finally:
        for _t in _bg_tasks:
            _t.cancel()
        # Await every cancelled task even when another background loop failed.
        await asyncio.gather(*_bg_tasks, return_exceptions=True)
        # Final drain so a clean shutdown does not strand pending projections.
        try:
            turns, sessions = _drain_projection()
            if turns or sessions:
                db = get_db()
                if db is not None:
                    TelemetryStore(db).project_dirty(turns, sessions, isolate=True)
        except Exception:
            logger.debug("event=telemetry_projection_final_drain_failed", exc_info=True)
        get_registry().stop()


app = FastAPI(title="AI-Team Mesh Task Server", version="1.0", lifespan=_lifespan)
# Only requests that name an agent are recorded; a carrier's own traffic is not.
app.add_middleware(CallerAuditMiddleware, component="task_server", get_db=lambda: get_db())
app.add_middleware(RequestTimingMiddleware, component="task_server")
# [A82 Stage 3 rework 4, m2] Streamed byte cap on every managed carrier route
# (chunked bodies included), enforced before the body is parsed.
from config import config as _config  # noqa: E402
from src.control.app_keys import AppKeyScopeMiddleware  # noqa: E402
from src.control.body_cap import BodyCapMiddleware  # noqa: E402

_MANAGED_ROUTE_BODY_CAP = 8 * 1024 * 1024 + 64 * 1024
# The unmanaged result routes take what a worker can legitimately send: output,
# raw_stdout and raw_stderr of 500,000 characters each (WORKER_MAX_OUTPUT_CHARS),
# posted ASCII-escaped by older workers (now UTF-8, which is smaller), so up to
# 12 bytes a character (18,000,000), plus framing.
_WORKER_RESULT_BODY_CAP = 18 * 1024 * 1024 + 64 * 1024
# The route's own limit, applied before parsing. No read deadline: the sender drops
# a batch on any 4xx, a 408 included.
_TELEMETRY_BODY_CAP = int(_config.telemetry.upload_max_bytes) + 64 * 1024
app.add_middleware(
    BodyCapMiddleware,
    rules=[
        (r"/tasks/[^/]+/(result-managed|quiescence)", _MANAGED_ROUTE_BODY_CAP),
        (r"/tasks/[^/]+/(claim-managed|start-managed|release-managed)", 16 * 1024),
        (r"/tasks/[^/]+/result", _WORKER_RESULT_BODY_CAP),
        (r"/sessions/[^/]+/proactive-turn", _WORKER_RESULT_BODY_CAP),
        (r"/telemetry/batches", _TELEMETRY_BODY_CAP),
    ],
)
# Small worker requests: a node's registration is a few KiB of repos and models
# (the heartbeat takes the same model list in 256 KiB), a claim or release names
# one node. No concurrency gate: workers all register at once after a restart, and
# a refusal is only for a body no worker sends. They retry a 408 or a 413.
app.add_middleware(
    BodyCapMiddleware,
    rules=[
        (r"/nodes/register", 256 * 1024),
        (r"/tasks/[^/]+/(claim|release)", 16 * 1024),
        (r"/nodes/deregister", 16 * 1024),
        (r"/nodes/sessions/reconcile", 256 * 1024),
        (r"/events/activity", 16 * 1024),
        (r"/jobs/[^/]+/(start|probe)", 256 * 1024),
    ],
    read_deadline_sec=5,
)
app.add_middleware(
    BodyCapMiddleware,
    rules=[
        (r"/tasks/[^/]+/enter-recovery", 16 * 1024, 4),
        (r"/tasks/[^/]+/native-recovery", 64 * 1024, 4),
    ],
    read_deadline_sec=5,
)
app.add_middleware(
    BodyCapMiddleware,
    rules=[(r"/tasks/[^/]+/claim-managed", 16 * 1024, 4)],
    read_deadline_sec=5,
)


@app.middleware("http")
async def _log_slow_request(request: Request, call_next):
    """Emit a correlated record when task-server work delays a worker request."""
    started = time.perf_counter()
    request_id = request.headers.get("X-AI-Team-Request-ID", "")
    status_code: int | None = None
    try:
        response = await call_next(request)
        status_code = response.status_code
        return response
    finally:
        elapsed = time.perf_counter() - started
        if elapsed >= _SLOW_REQUEST_SECONDS:
            logger.warning(
                "event=task_server_request_slow method=%s path=%s status=%s elapsed_ms=%.1f request_id=%s",
                request.method,
                request.url.path,
                status_code if status_code is not None else "error",
                elapsed * 1000,
                request_id or "none",
            )


# [#475] Added last, so it runs first. No route here takes an app key.
app.add_middleware(AppKeyScopeMiddleware)

# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------

_bearer = HTTPBearer()


def _worker_token() -> str:
    try:
        from config import config as _cfg

        return _cfg.mesh.worker_token
    except Exception:
        import os

        return os.getenv("WORKER_TOKEN", "")


def _agent_behind(raw: str) -> Caller | None:
    """The agent a carrier's request names, if its credential is live. The shared token
    already authenticated the request, so an unknown one only loses the name."""
    from .turn_queue import TurnQueueError

    db = get_db()
    if db is None:
        return None
    try:
        return db.agent_caller(raw)
    except TurnQueueError as exc:
        logger.info("event=task_server_agent_unknown reason=%s", exc.code)
        return None


def _require_auth(
    request: Request,
    creds: HTTPAuthorizationCredentials = Security(_bearer),
) -> None:
    token = _worker_token()
    if not token:
        raise HTTPException(status_code=500, detail="WORKER_TOKEN not configured on server")
    if not hmac.compare_digest(creds.credentials.encode(), token.encode()):
        raise HTTPException(status_code=401, detail="Invalid token")
    named = request.headers.get(AGENT_HEADER, "")
    if named:
        request.state.caller = _agent_behind(named)


# ---------------------------------------------------------------------------
# Pydantic models
# ---------------------------------------------------------------------------


class _Capabilities(BaseModel):
    backends: list[str] = Field(default_factory=list)
    max_concurrent: int = 2
    projects_root: str = ""
    repos: list[dict[str, str]] = Field(default_factory=list)
    models: dict[str, list[dict[str, Any]]] = Field(default_factory=dict)
    # [A82 Stage 3] Managed turn-queue protocol versions this carrier supports.
    # Empty/[0] = legacy-only carrier: it MUST NOT be offered protocol-1 (managed)
    # rows (design §7: "Legacy workers must not receive managed rows"; capability
    # negotiation happens BEFORE managed pending rows are visible). A carrier
    # advertises 1 here once it runs the managed claim/result/spool path.
    queue_protocols: list[int] = Field(default_factory=lambda: [0])
    # [A82 Stage 3 rework] Backends on this carrier with a real managed
    # execution path; protocol-1 rows for any other backend are never offered.
    managed_backends: list[str] = Field(default_factory=list)
    # [#475] Access levels each backend enforces. An older worker sends none.
    access_levels: dict[str, list[str]] = Field(default_factory=dict, max_length=16)
    # [#475] Run protocol the worker implements. An older worker sends none.
    app_runs: int = Field(default=0, ge=0, le=1000)


class NodeRegisterPayload(BaseModel):
    node_id: str
    tailscale_ip: str = ""
    api_port: int = 9001
    incarnation_id: str = ""
    capabilities: _Capabilities = Field(default_factory=_Capabilities)


class LiveStatePayload(BaseModel):
    model_config = ConfigDict(extra="allow")

    v: int = 1
    active_tasks: list[str] = Field(default_factory=list)
    active_task_details: dict[str, dict[str, Any]] = Field(default_factory=dict)
    slots_used: int = 0
    slots_total: int = 0
    canary: bool = False
    incarnation_id: str = ""
    native_sessions: NativeSessionReports | None = None


class HeartbeatPayload(BaseModel):
    node_id: str
    live_state: LiveStatePayload | None = None
    models: dict[str, list[dict[str, Any]]] = Field(default_factory=dict)


class DeregisterPayload(BaseModel):
    node_id: str


# A worker pools at most a few dozen live sessions; the cap bounds the IN-query.
_MAX_RECONCILE_SESSION_IDS = 500


class SessionReconcilePayload(BaseModel):
    node_id: str
    session_ids: list[str] = Field(default_factory=list, max_length=_MAX_RECONCILE_SESSION_IDS)


class ClaimPayload(BaseModel):
    node_id: str


class ExecutionResultPayload(BaseModel):
    node_id: str
    success: bool
    output: str = ""
    errors: list[str] = []
    files_modified: list[str] = []
    execution_time: float = 0.0
    timestamp: str = ""
    return_code: int = 0
    artifact_path: str | None = None
    backend_session_id: str = ""  # worker echoes back the native session ID for affinity continuity
    driver_type: str = ""
    driver_status: str = ""
    cache_health: str = "unknown"
    cache_unhealthy_count: int = 0
    previous_backend_session_ids: list[str] = Field(default_factory=list)
    usage: dict[str, Any] | None = None
    telemetry_invocation_id: str = ""
    error_detail: str = ""  # full traceback when the worker caught an exception (D2)
    inspect: dict[str, Any] | None = None  # repo inspection op result (action=='inspect')


class TelemetryBatchPayload(BaseModel):
    batch_id: str = Field(min_length=1, max_length=96)
    node_id: str = Field(min_length=1, max_length=128)
    events: list[dict[str, Any]] = Field(default_factory=list, max_length=200)


class ActivityPayload(BaseModel):
    """A single live ``task_activity`` signal forwarded by a remote worker.

    The gateway re-emits it into its own event stream so the UI pill shows the
    worker's granular state ("Using Bash", "Thinking…") instead of a bare
    "Working…". This is ephemeral live signal only — durable turn/token facts
    still travel via /telemetry/batches, never here.
    """

    node_id: str = Field(min_length=1, max_length=128)
    session_id: str | None = Field(default=None, max_length=128)
    task_id: str | None = Field(default=None, max_length=128)
    turn_id: str | None = Field(default=None, max_length=128)
    label: str = Field(min_length=1, max_length=200)


class QuotaObservationPayload(BaseModel):
    """Legacy worker quota observation. Codex replies use the quota operation receipt."""

    node_id: str = Field(min_length=1, max_length=128)
    provider: str = Field(default="claude", max_length=32)
    principal_key: str = Field(default="", max_length=200)
    sdk_version: str | None = Field(default=None, max_length=64)
    claude_code_version: str | None = Field(default=None, max_length=128)
    observed_at: str | None = Field(default=None, max_length=64)
    usage: dict[str, Any] | None = None
    limits: dict[str, Any] | None = None
    error: str = Field(default="", max_length=200)


# ---------------------------------------------------------------------------
# Job models (T3)
# ---------------------------------------------------------------------------


class RegisterJobPayload(BaseModel):
    node_id: str = Field(min_length=1, max_length=128)
    session_id: str | None = Field(default=None, max_length=128)
    label: str = Field(min_length=1, max_length=512)
    command: str | None = Field(default=None, max_length=8000)
    attach_pid: int | None = Field(default=None, gt=0, le=2**31 - 1)
    cwd: str | None = Field(default=None, max_length=1000)
    log_path: str | None = Field(default=None, max_length=1000)
    notify: bool = True
    notify_agent: bool = False
    expected_runtime_sec: int | None = Field(default=None, ge=0, le=86400)
    cache_heartbeat: str = Field(default="auto", max_length=8)
    turn_id: Identifier | None = None
    turn_proof: Identifier | None = Field(default=None, repr=False)
    operation_id: Identifier | None = None
    timeout_sec: int | None = Field(default=None, ge=1, le=7 * 86400)


class JobDonePayload(BaseModel):
    node_id: str
    exit_code: int = Field(strict=True, ge=-(2**63), le=2**63 - 1)
    tail: str = ""
    status: str | None = None


class JobResultPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    turn_id: Identifier | None = None
    turn_proof: Identifier | None = Field(default=None, repr=False)
    session_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")
    node_id: str = Field(min_length=1, max_length=128)


class ProactiveTurnPayload(BaseModel):
    """A turn the agent produced on its own (a run_in_background job finished and
    it kept going), reported by the worker so the gateway can deliver it."""

    node_id: str = Field(min_length=1, max_length=128)
    session_id: str = Field(min_length=1, max_length=128)
    backend: str = Field(default="claude", max_length=64)
    output: str = ""
    backend_session_id: str = Field(default="", max_length=256)
    usage: dict[str, Any] | None = None
    is_error: bool = False
    error_text: str = Field(default="", max_length=2000)
    # Made once per turn by the worker, so a repeat is the same turn. Older
    # workers send none.
    proactive_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")


class JobStartPayload(BaseModel):
    node_id: str
    pid: int
    pgid: int = 0
    log_path: str | None = None
    started_epoch: float | None = None
    observed_command: str | None = None


class JobProbePayload(BaseModel):
    node_id: str
    observed_command: str | None = None
    observed_started_epoch: float | None = None
    probe_error: str = ""
    tail: str | None = Field(default=None, max_length=8000)


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------


@app.get("/health")
def health() -> dict[str, Any]:
    db = get_db()
    stats = db.stats() if db else {}
    mesh_health = get_mesh_health()
    build = build_info()
    return {
        "status": "ok",
        "db": stats,
        "mesh_health": mesh_health.stats(),
        # Counts only — node ids stay behind auth (/nodes).
        "build": {
            **build.model_dump(),
            **node_build_skew(get_registry().list_all(), build.git_sha),
        },
    }


@app.post("/telemetry/batches", dependencies=[Depends(_require_auth)])
def submit_telemetry_batch(payload: TelemetryBatchPayload, request: Request) -> dict[str, Any]:
    """Validate and idempotently persist one gateway/worker telemetry batch."""
    from config import config

    if not config.telemetry.enabled:
        return {
            "batch_id": payload.batch_id,
            "accepted": 0,
            "duplicates": 0,
            "rejected": 0,
            "rejections": [],
            "disabled": True,
        }
    max_bytes = int(config.telemetry.upload_max_bytes)
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > max_bytes:
                raise HTTPException(status_code=413, detail="Telemetry batch too large")
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid Content-Length")
    encoded_size = len(payload.model_dump_json(exclude_none=False).encode("utf-8"))
    if encoded_size > max_bytes:
        raise HTTPException(status_code=413, detail="Telemetry batch too large")

    db = get_db()
    if db is None:
        raise HTTPException(status_code=503, detail="Telemetry database unavailable")

    valid: list[TelemetryEvent] = []
    rejections: list[dict[str, Any]] = []
    for index, raw_event in enumerate(payload.events):
        try:
            event = TelemetryEvent.model_validate(raw_event)
        except ValidationError:
            rejections.append({"index": index, "code": "schema_invalid"})
            continue
        if event.node_id != payload.node_id:
            rejections.append({"index": index, "code": "node_id_mismatch"})
            continue
        valid.append(event)

    # Insert raw events synchronously (fast, indexed) but defer the CPU-bound
    # turn projection + session-growth refresh to the background flusher so this
    # request never holds the DB write lock ahead of a worker heartbeat/claim.
    result = TelemetryStore(db).insert_events(valid, rebuild=False)
    session_ids = {e.session_id for e in valid if e.session_id is not None}
    _enqueue_projection(result["turn_ids"], session_ids)
    return {
        "batch_id": payload.batch_id,
        "accepted": result["accepted"],
        "duplicates": result["duplicates"],
        "rejected": len(rejections),
        "rejections": rejections,
    }


@app.post("/events/activity", dependencies=[Depends(_require_auth)])
def submit_activity(payload: ActivityPayload) -> dict[str, Any]:
    """Re-emit a remote worker's live ``task_activity`` into the gateway stream.

    The gateway owns the SSE feed the UI tails; a remote worker's own
    events.ndjson is never read, so without this hop the pill is stuck on
    "Working…". Requires a session/task scope so stale cross-turn events can be
    filtered client-side, matching the in-process emitter's contract.
    """
    if not payload.session_id and not payload.task_id:
        raise HTTPException(status_code=422, detail="session_id or task_id required")
    from src.core.observability import emit_event

    emit_event(
        "task_activity",
        node_id=payload.node_id,
        session_id=payload.session_id,
        task_id=payload.task_id,
        turn_id=payload.turn_id,
        label=payload.label,
    )
    return {"accepted": True}


@app.post(
    "/telemetry/quota-observation",
    dependencies=[Depends(_require_auth)],
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {"schema": QuotaObservationPayload.model_json_schema()},
            },
        }
    },
)
async def submit_quota_observation(request: Request) -> dict[str, Any]:
    """Ingest a worker-originated quota observation into the shared quota store.

    Observation happens harness-side (worker); the controller only validates and
    persists — it never spawns a provider. Reuses the existing coordinator
    observe→persist pipeline with provider-neutral ingest, so stored rows match
    the in-process observer without a local spawn. The gateway process reads the
    same ``state/quota_windows.db`` for ``/api/quota-windows`` (both controller
    services share ``controller/state``), exactly like ``/telemetry/batches``
    shares ``mesh.db``.
    """
    from src.control.quota_http import quota_request
    from src.services.quota_policy_store import QuotaPolicyStore
    from src.services.quota_window_coordinator import _ingest_store, ingest_worker_quota_observation

    def ingest(payload: QuotaObservationPayload) -> dict[str, Any]:
        from config import config

        store = QuotaPolicyStore(_ingest_store(config.quota.db_path))
        if not store.legacy_observation_allowed(payload.provider):
            return {"accepted": False, "reason": "quota_policy_owns_observation"}
        return asyncio.run(
            ingest_worker_quota_observation(**payload.model_dump(exclude={"limits"}))
        )

    return await quota_request(request, QuotaObservationPayload, ingest)


# ---------------------------------------------------------------------------
# Metrics — live aggregates for operators and the future project-manager agent
# ---------------------------------------------------------------------------


@app.get("/metrics", dependencies=[Depends(_require_auth)])
def metrics() -> dict[str, Any]:
    """Live system aggregates: task counts, node liveness, success rate.

    Authenticated (unlike /health) because it exposes operational detail. Built
    from db.stats() plus the in-memory registry, so it reflects the embedded
    server's real-time view. Intended to be polled over Tailscale rather than
    tailing logs, and to be consumed by a task-distributing agent.
    """
    db = get_db()
    s = db.stats() if db else {}
    mesh_load = s.get("mesh_load") or {}
    completed = s.get("tasks_completed", 0)
    failed = s.get("tasks_failed", 0)
    finished = completed + failed
    success_rate = round(100.0 * completed / finished, 1) if finished else None

    registry = get_registry()
    nodes = [
        {
            "node_id": n.node_id,
            "status": n.status,
            "backends": n.capabilities.backends,
            "last_heartbeat": n.last_heartbeat.isoformat() if n.last_heartbeat else None,
        }
        for n in registry.list_all()
    ]

    return {
        "tasks": {
            "pending": s.get("tasks_pending", 0),
            "claimed": s.get("tasks_claimed", 0),
            "completed": completed,
            "failed": failed,
            "success_rate_pct": success_rate,
        },
        "nodes": {
            "online": s.get("nodes_online", 0),
            "total": s.get("nodes_total", 0),
            "slots_used": mesh_load.get("slots_used", 0),
            "slots_total": mesh_load.get("slots_total", 0),
            "slots_available": mesh_load.get("slots_available", 0),
            "active_tasks": mesh_load.get("active_tasks", 0),
            "nodes_with_live_state": mesh_load.get("nodes_with_live_state", 0),
            "nodes_without_live_state": mesh_load.get("nodes_without_live_state", 0),
            "stale_live_state_nodes": mesh_load.get("stale_live_state_nodes", []),
            "detail": nodes,
        },
        "sessions": {
            "total": s.get("sessions_total", 0),
            "busy": s.get("sessions_busy", 0),
            "stale_busy": mesh_load.get("stale_busy_sessions", 0),
        },
        "history": {
            "recent": db.list_mesh_health_samples(limit=24) if db else [],
        },
        "schema_version": s.get("schema_version", 0),
    }


# ---------------------------------------------------------------------------
# Node endpoints
# ---------------------------------------------------------------------------


@app.post("/nodes/register", dependencies=[Depends(_require_auth)])
def register_node(payload: NodeRegisterPayload) -> dict[str, str]:
    from .turn_queue import BackingStoreError

    info = NodeInfo(
        node_id=payload.node_id,
        tailscale_ip=payload.tailscale_ip,
        api_port=payload.api_port,
        capabilities=NodeCapabilities(
            backends=list(payload.capabilities.backends),
            max_concurrent=payload.capabilities.max_concurrent,
            projects_root=payload.capabilities.projects_root,
            repos=list(payload.capabilities.repos),
            models=dict(payload.capabilities.models),
            queue_protocols=list(payload.capabilities.queue_protocols),
            managed_backends=list(payload.capabilities.managed_backends),
            access_levels=dict(payload.capabilities.access_levels),
            app_runs=payload.capabilities.app_runs,
        ),
        incarnation_id=payload.incarnation_id or None,
    )
    try:
        get_registry().register(info)
    except (BackingStoreError, sqlite3.Error) as e:
        raise HTTPException(status_code=503, detail="The node could not be saved; retry") from e
    return {"status": "registered", "node_id": payload.node_id}


@app.post("/nodes/heartbeat", dependencies=[Depends(_require_auth)])
async def receive_node_heartbeat(request: Request) -> dict[str, str]:
    if not _HEARTBEAT_SLOTS.acquire(blocking=False):
        raise HTTPException(status_code=429, detail="heartbeat_busy")
    release_here = True
    try:
        body = bytearray()
        async with asyncio.timeout(3):
            async for chunk in request.stream():
                if len(body) + len(chunk) > _HEARTBEAT_MAX_BYTES:
                    raise HTTPException(status_code=413, detail="heartbeat_body_too_large")
                body.extend(chunk)
        try:
            payload = HeartbeatPayload.model_validate_json(body)
        except ValidationError:
            raise HTTPException(status_code=422, detail="invalid_heartbeat") from None
        future = asyncio.get_running_loop().run_in_executor(None, node_heartbeat, payload)

        def finished(done: asyncio.Future) -> None:
            _HEARTBEAT_SLOTS.release()
            if not done.cancelled():
                done.exception()

        future.add_done_callback(finished)
        release_here = False
        return await asyncio.shield(future)
    except (TimeoutError, ClientDisconnect):
        raise HTTPException(status_code=408, detail="heartbeat_body_incomplete") from None
    finally:
        if release_here:
            _HEARTBEAT_SLOTS.release()


def node_heartbeat(payload: HeartbeatPayload) -> dict[str, str]:
    from src.control.turn_queue import BackingStoreError, OwnershipConflictError

    registry = get_registry()
    node = registry.get(payload.node_id)
    live_state = (
        payload.live_state.model_dump(mode="json") if payload.live_state is not None else None
    )
    previous_native = (node.live_state or {}).get("native_sessions") if node else None
    if live_state is not None and live_state.get("native_sessions") is None:
        live_state.pop("native_sessions", None)
    native = live_state is not None and "native_sessions" in live_state
    incarnation = payload.live_state.incarnation_id if native and payload.live_state else None
    if native and not incarnation:
        raise HTTPException(status_code=422, detail="invalid_heartbeat_incarnation")
    try:
        ok = registry.heartbeat(
            payload.node_id,
            live_state=live_state,
            models=payload.models,
            report_incarnation=incarnation,
        )
    except OwnershipConflictError:
        raise HTTPException(status_code=409, detail="heartbeat_superseded") from None
    except (BackingStoreError, sqlite3.Error):
        raise HTTPException(status_code=503, detail="heartbeat_unavailable") from None
    if not ok:
        # Unknown node — prompt re-register instead of silently failing
        raise HTTPException(status_code=404, detail="Node not found; send /nodes/register first")
    if live_state is not None and live_state.get("native_sessions") != previous_native:
        from src.core.observability import emit_event

        emit_event("session_native_status_changed", node_id=payload.node_id)
    # ``proactive_identity``: a worker repeats a proactive turn only to a server
    # that says a repeat is recognised.
    return {"status": "ok", "proactive_identity": "1"}


@app.post("/nodes/sessions/reconcile", dependencies=[Depends(_require_auth)])
def reconcile_node_sessions(payload: SessionReconcilePayload) -> dict[str, list[str]]:
    """Which of a worker's pooled backend sessions the gateway already closed.

    The worker closes (and tree-kills) every id returned — the backstop for a
    ``close_session`` teardown that never reached it (reaped, lost, or skipped).
    """
    return {"closed": get_db().terminal_session_ids(payload.session_ids)}


@app.post("/nodes/deregister", dependencies=[Depends(_require_auth)])
def deregister_node(payload: DeregisterPayload) -> dict[str, str]:
    get_registry().deregister(payload.node_id)
    return {"status": "deregistered", "node_id": payload.node_id}


@app.get("/nodes", dependencies=[Depends(_require_auth)])
def list_nodes() -> list[dict[str, Any]]:
    return [n.to_dict() for n in get_registry().list_all()]


@app.post("/nodes/{node_id}/nudge", dependencies=[Depends(_require_auth)])
def nudge_node(node_id: str) -> dict[str, str]:
    """VPS pushes a nudge to a worker so it polls immediately.

    The actual HTTP call to the worker's nudge listener is fire-and-forget;
    this endpoint just records the intent. The worker's poll loop will pick
    up tasks on its next cycle regardless.
    """
    node = get_registry().get(node_id)
    if not node:
        raise HTTPException(status_code=404, detail=f"Node {node_id!r} not found")
    if node.status != "online":
        raise HTTPException(status_code=409, detail=f"Node {node_id!r} is offline")
    # Best-effort HTTP push to worker's nudge listener
    _fire_nudge(node)
    return {"status": "nudged", "node_id": node_id}


def _fire_nudge(node: NodeInfo) -> None:
    """Non-blocking HTTP POST to worker nudge endpoint. Failures are logged, not raised."""
    import threading
    import urllib.request

    if not node.tailscale_ip:
        logger.debug("event=nudge_skipped node_id=%s reason=no_tailscale_ip", node.node_id)
        return

    def _do() -> None:
        url = f"http://{node.tailscale_ip}:{node.api_port}/nudge"
        try:
            req = urllib.request.Request(url, method="POST", data=b"")
            with urllib.request.urlopen(req, timeout=3):
                pass
        except Exception as e:
            logger.debug("event=nudge_failed node_id=%s url=%s err=%s", node.node_id, url, e)

    threading.Thread(target=_do, daemon=True).start()


# ---------------------------------------------------------------------------
# Controller-state endpoints (A88) — workers read controller-owned state here
# instead of opening a mesh.db of their own (docs/backend/DATABASE_AUTHORITY.md).
# ---------------------------------------------------------------------------


class RuntimeFlagRowOut(BaseModel):
    flag_name: str
    value: str
    set_at: str


class RuntimeFlagSnapshotOut(BaseModel):
    revision: str
    flags: list[RuntimeFlagRowOut]


@app.get("/control/runtime-flags", dependencies=[Depends(_require_auth)])
def control_runtime_flags() -> RuntimeFlagSnapshotOut:
    """The controller's registry rows (registry-writable flags only) + a revision.

    Workers resolve row → own env → default, exactly as the controller does.
    """
    from src.control.db import RUNTIME_FLAG_DEFINITIONS, runtime_flag_registry_writable

    db = get_db()
    if db is None:
        raise HTTPException(status_code=503, detail="Database unavailable")
    rows: list[RuntimeFlagRowOut] = [
        RuntimeFlagRowOut(
            flag_name=str(r["flag_name"]),
            value=str(r.get("value") or ""),
            set_at=str(r.get("set_at") or ""),
        )
        for r in db.list_runtime_flags()
        if r.get("flag_name") in RUNTIME_FLAG_DEFINITIONS
        and runtime_flag_registry_writable(str(r["flag_name"]))
    ]
    from config import config
    from src.services.quota_policy_store import QuotaPolicyStore
    from src.services.quota_window_coordinator import _ingest_store

    legacy_allowed = True
    if Path(config.quota.db_path).is_file():
        try:
            store = QuotaPolicyStore(_ingest_store(config.quota.db_path))
            claude_policy = store.policies().get("claude")
            legacy_allowed = not store.legacy_prewarm_retired() and (
                claude_policy is None or claude_policy[1].prewarm_enabled
            )
        except (sqlite3.Error, OSError):
            legacy_allowed = False
    if not legacy_allowed:
        # Explicit false overrides an old carrier's own environment after handoff.
        rows = [row for row in rows if row.flag_name != "QUOTA_PREWARM_ENABLED"]
        rows.append(RuntimeFlagRowOut(flag_name="QUOTA_PREWARM_ENABLED", value="0", set_at=""))
    digest = hashlib.sha256(
        json.dumps([[r.flag_name, r.value, r.set_at] for r in rows]).encode()
    ).hexdigest()[:16]
    return RuntimeFlagSnapshotOut(revision=digest, flags=rows)


# ---------------------------------------------------------------------------
# Task endpoints
# ---------------------------------------------------------------------------


@app.get("/tasks/pending", dependencies=[Depends(_require_auth)])
def get_pending_tasks(
    node_id: str | None = None,
    backends: str | None = None,
    accept_unpinned: bool = True,
    limit: int = 10,
) -> list[dict[str, Any]]:
    """Return pending tasks routable to this node.

    Query params:
      node_id  — filters by session affinity (machine_id IS NULL OR machine_id = node_id)
      backends — comma-separated list of backend names the worker supports
      accept_unpinned — when false, only return tasks pinned to node_id
      limit    — max rows returned (default 10)
    """
    db = get_db()
    if db is None:
        raise HTTPException(status_code=503, detail="Database unavailable")
    backend_list = [b.strip() for b in backends.split(",") if b.strip()] if backends else None
    rows = db.get_pending_tasks(
        node_id=node_id,
        backends=backend_list,
        accept_unpinned=accept_unpinned,
        limit=limit,
    )
    # Deserialise JSON payload column for convenience
    for row in rows:
        if isinstance(row.get("payload"), str):
            try:
                row["payload"] = json.loads(row["payload"])
            except Exception:
                pass
    return rows


@app.post("/tasks/{task_id}/claim", dependencies=[Depends(_require_auth)])
def claim_task(task_id: str, payload: ClaimPayload) -> dict[str, Any]:
    db = get_db()
    if db is None:
        raise HTTPException(status_code=503, detail="Database unavailable")
    from .turn_queue import TurnQueueError

    try:
        ok = db.claim_task(task_id, payload.node_id)  # protocol-0 only (DB-fenced)
    except TurnQueueError as e:  # [A82 Stage 4e review F4] enrolled-session refusal
        raise HTTPException(status_code=getattr(e, "status_code", 409), detail=str(e))
    if not ok:
        raise HTTPException(status_code=409, detail="Task already claimed or not pending")
    try:
        task = db.get_task(task_id)
    except sqlite3.Error as e:
        db.release_task(task_id, payload.node_id)
        raise HTTPException(status_code=503, detail="Claimed task could not be read; retry") from e
    if task and isinstance(task.get("payload"), str):
        try:
            task["payload"] = json.loads(task["payload"])
        except Exception:
            pass
    if task:
        _strip_managed_secrets(task)
    return {"status": "claimed", "task": task}


class QuotaWorkerPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    node_id: str = Field(pattern=r"^[a-zA-Z0-9._:-]{1,128}$")
    incarnation_id: str = Field(min_length=1, max_length=128)
    receipt: QuotaReceipt | None = None


@app.post("/tasks/{task_id}/quota", dependencies=[Depends(_require_auth)])
async def quota_worker_operation(task_id: str, request: Request) -> dict[str, Any]:
    from src.control.quota_http import quota_request

    if not re.fullmatch(r"[a-f0-9]{32}", task_id):
        raise HTTPException(status_code=422, detail="invalid_quota_task_id")
    return await quota_request(
        request, QuotaWorkerPayload, lambda payload: _quota_worker(task_id, payload)
    )


def _quota_worker(task_id: str, payload: QuotaWorkerPayload) -> dict[str, Any]:
    from config import config
    from src.services.quota_policy_store import QuotaPolicyStore
    from src.services.quota_provider_registry import QUOTA_PROVIDER_SPECS
    from src.services.quota_scheduler import node_quota_capabilities
    from src.services.quota_window_coordinator import _ingest_store, utc_now

    db = get_db()
    if db is None:
        raise HTTPException(status_code=503, detail="Database unavailable")
    store = QuotaPolicyStore(_ingest_store(config.quota.db_path))
    row = store.operation(task_id)
    if row is None or row["node"] != payload.node_id:
        raise HTTPException(status_code=409, detail="quota_operation_unavailable")
    now = utc_now()
    if payload.receipt is not None:
        if not store.record(
            task_id, payload.node_id, payload.receipt, now, incarnation=payload.incarnation_id
        ):
            raise HTTPException(status_code=409, detail="quota_receipt_refused")
        return {
            "status": "accepted",
            "task_id": task_id,
            "claim_token": f"{QUOTA_CLAIM_PREFIX}{payload.incarnation_id}",
        }

    if row["phase"] != "queued":
        raise HTTPException(status_code=409, detail="quota_operation_unavailable")
    op = QuotaOperation.model_validate_json(row["request"])
    node = db.get_node(payload.node_id)
    capabilities = node_quota_capabilities(node) if node else {}
    spec = QUOTA_PROVIDER_SPECS[op.provider]
    legacy_handoff = (
        op.kind == "activate"
        and spec.legacy_prewarm
        and any(
            spec.backend in (cap := node_quota_capabilities(other)).get("backends", [])
            and cap.get("quota_protocol") != QUOTA_PROTOCOL
            for other in db.list_nodes("online")
        )
    )
    if (
        node is None
        or node["incarnation_id"] != payload.incarnation_id
        or node["status"] != "online"
        or capabilities.get("quota_protocol") != QUOTA_PROTOCOL
        or legacy_handoff
        or (op.kind == "activate" and spec.legacy_prewarm and not store.legacy_prewarm_retired())
        or spec.backend not in capabilities.get("backends", [])
        or (
            op.kind == "activate"
            and capabilities.get("quota_principals", {}).get(op.provider) != op.principal_hash
        )
        or not db.claim_task(task_id, payload.node_id, quota=True)
    ):
        raise HTTPException(status_code=409, detail="quota_claim_refused")
    try:
        claimed = store.claim(task_id, payload.node_id, now, incarnation=payload.incarnation_id)
    except (sqlite3.Error, OSError):
        # Release only when the policy ledger confirms there is no granted claim.
        current = store.operation(task_id)
        if current is not None and current["phase"] == "queued":
            db.release_task(task_id, payload.node_id, quota_incarnation=payload.incarnation_id)
        raise
    if not claimed:
        db.release_task(task_id, payload.node_id, quota_incarnation=payload.incarnation_id)
        raise HTTPException(status_code=409, detail="quota_claim_refused")
    return {"operation": op.model_dump()}


def _strip_managed_secrets(row: dict[str, Any]) -> dict[str, Any]:
    """[A82 Stage 3 rework] Never return the managed execution credential or
    admission material through a legacy response."""
    for key in ("claim_token", "idempotency_key", "admission_hash"):
        row.pop(key, None)
    return row


def _refuse_if_managed(db: Any, task_id: str) -> dict[str, Any] | None:
    """[A82 Stage 3 rework, M5] Legacy protocol-0 routes must never mutate a
    protocol-1 row (that would bypass token fencing). Returns the row."""
    task = db.get_task(task_id)
    if task and int(task.get("queue_protocol") or 0) == 1:
        raise HTTPException(
            status_code=409,
            detail="managed (protocol-1) turn: use the managed carrier routes",
        )
    return task


# --------------------------------------------------------------------------- #
# [A82 Stage 3] Managed (protocol-1) carrier protocol — capability-negotiated.
# These extend the EXISTING poll/claim/result infrastructure; they do NOT form a
# parallel worker protocol. Legacy protocol-0 handlers above are unchanged.
# --------------------------------------------------------------------------- #
class ManagedClaimPayload(BaseModel):
    node_id: str
    carrier_kind: str = "gateway_local"
    # [A82 Stage 4e review F3] Required: the claim is fenced to the node's
    # current registered incarnation (a zombie process cannot claim).
    incarnation_id: str = Field(min_length=1, max_length=128)
    # A carrier MUST advertise it supports the managed protocol to receive a
    # managed claim; a legacy poll/claim never reaches this route.
    queue_protocols: list[int] = Field(default_factory=lambda: [1])
    # [A82 Stage 5] The sender-capability generation this carrier already
    # holds for the row's session (None ⇒ it holds none ⇒ mint). It can only
    # avoid a re-mint; it can never choose the capability's binding.
    sender_capability_generation: int | None = Field(default=None, ge=0, le=2**31)
    # The Case capability already held by this carrier for the canonical
    # session. It can only renew the same database binding; it cannot select one.
    case_capability_id: str | None = Field(default=None, max_length=64)


@app.get("/tasks/pending-managed", dependencies=[Depends(_require_auth)])
def get_pending_managed(
    node_id: str | None = None,
    backends: str | None = None,
    accept_unpinned: bool = True,
    limit: int = 10,
    queue_protocols: str = "1",
) -> list[dict[str, Any]]:
    """Return protocol-1 pending turns to a carrier that negotiated managed
    support (design §6/§7). Capability negotiation happens BEFORE managed rows
    are visible: a caller that does not declare protocol 1 gets an empty list, so
    a legacy carrier can never see or claim a managed turn. The execution
    credential is stripped from this view — the claim response carries it.
    """
    # [A82 Stage 3 rework] Gate on the node's REGISTERED capability, not on a
    # query parameter the caller controls: an unregistered node, a node that
    # did not register protocol 1, or a backend it did not register as managed
    # sees no managed rows. (`queue_protocols` is accepted for compatibility
    # and ignored.)
    managed_backends = _registered_managed_backends(node_id)
    if not managed_backends:
        return []
    db = get_db()
    if db is None:
        raise HTTPException(status_code=503, detail="Database unavailable")
    requested = (
        [b.strip() for b in backends.split(",") if b.strip()]
        if backends
        else list(managed_backends)
    )
    backend_list = [b for b in requested if b in managed_backends]
    if not backend_list:
        return []
    return db.get_pending_managed_turns(
        node_id=node_id,
        backends=backend_list,
        accept_unpinned=accept_unpinned,
        limit=limit,
    )


def _registered_managed_backends(node_id: str | None) -> list[str]:
    """Backends the node REGISTERED as managed-capable (protocol 1), else []."""
    if not node_id:
        return []
    node = get_registry().get(node_id)
    if node is None or 1 not in set(node.capabilities.queue_protocols or []):
        return []
    return list(node.capabilities.managed_backends or [])


def _claim_managed_impl(task_id: str, payload: ManagedClaimPayload) -> dict[str, Any]:
    """Claim a managed turn, minting a fresh per-attempt token and returning the
    FROZEN execution payload in the response (design §6). The carrier executes
    THIS response, not the poll snapshot. A lost claim response is resolved by
    re-claiming with the same task + carrier process (the same live claimed
    attempt returns its existing ownership via ``claim_turn`` CAS). The token is
    an execution credential and appears ONLY here — never in poll/list/telemetry.
    """
    from .turn_queue import TurnQueueError

    if 1 not in set(payload.queue_protocols or []):
        raise HTTPException(status_code=409, detail="carrier did not negotiate managed protocol")
    db = get_db()
    if db is None:
        raise HTTPException(status_code=503, detail="Database unavailable")
    # [A82 Stage 3 rework] Fail closed on the REGISTERED capability: the node
    # must have registered protocol 1 for this row's backend.
    pre = db.get_task(task_id)
    if pre is not None and (pre.get("backend") or "") not in _registered_managed_backends(
        payload.node_id
    ):
        raise HTTPException(
            status_code=409,
            detail="node has not registered a managed execution path for this backend",
        )
    try:
        token = db.claim_turn(
            task_id=task_id,
            node_id=payload.node_id,
            carrier_kind=payload.carrier_kind,
            incarnation_id=payload.incarnation_id,
        )
    except TurnQueueError as e:
        if (getattr(e, "context", None) or {}).get("reason") in (
            "expired",
            "not_idle",
            "case_manager_rebound",
            "access_unavailable",
        ):
            _hint_turn_scheduler()  # [A82 Stage 4d] expired optional turn freed the slot
        raise HTTPException(status_code=getattr(e, "status_code", 409), detail=str(e))
    # [A82 Stage 3 rework] The carrier executes THIS response, so it must carry
    # the routing fields the executor needs (backend/action) from the committed
    # row — non-secret columns only.
    row = db.get_task(task_id) or {}
    _emit_managed_change(row.get("session_id"), task_id, "claimed", row.get("status"))
    try:
        case_capability = db.issue_case_capability_for_claim(
            task_id,
            str(token),
            payload.node_id,
            payload.incarnation_id,
            presented_capability_id=payload.case_capability_id,
        )
    except Exception as e:
        # A claim that cannot receive its required Case authority must never
        # reach the backend. It is still unstarted, so release it back to queue.
        try:
            db.release_turn(
                task_id,
                str(token),
                backend_not_invoked=True,
                node_id=payload.node_id,
            )
        except Exception:
            logger.exception("event=case_capability_claim_release_failed task_id=%s", task_id)
        from .turn_queue import TurnQueueError

        if isinstance(e, TurnQueueError):
            raise HTTPException(status_code=e.status_code, detail=str(e)) from e
        logger.exception("event=case_capability_claim_failed task_id=%s", task_id)
        raise HTTPException(
            status_code=503, detail="Protected Case capability could not be issued"
        ) from e
    case_capability_payload = (
        case_capability.model_dump(exclude_none=True) if case_capability else None
    )
    if case_capability_payload is not None and not case_capability.birth:
        case_capability_payload.pop("birth", None)
    return {
        "status": "claimed",
        "claim_token": str(token),
        # [A82 Stage 5] PRIVATE provisioning: the session's scoped sender
        # capability (raw secret only when minted for this claim). Top-level,
        # never inside the frozen task payload the carrier may persist.
        "sender_capability": _sender_capability_for_claim(db, task_id, str(token), payload),
        "case_capability": case_capability_payload,
        # The frozen execution payload the carrier must run (design §5).
        "task": {
            "id": token.task_id,
            "session_id": token.session_id,
            "backend": row.get("backend", ""),
            "action": row.get("action", ""),
            "queue_protocol": 1,
            "claim_token": str(token),
            "status": token.status,
            "payload": token.payload,
        },
    }


def _sender_capability_for_claim(
    db: Any,
    task_id: str,
    claim_token: str,
    payload: "ManagedClaimPayload",
) -> dict[str, Any] | None:
    """[A82 Stage 5] Mint/confirm the claimed session's sender capability for
    the CURRENT owner (design §9). A minting failure never fails the claim:
    the turn runs without the sender tool (fail closed for sending only)."""
    from .turn_queue import TurnQueueError

    try:
        grant = db.issue_sender_capability(
            task_id,
            claim_token,
            payload.node_id,
            payload.incarnation_id,
            presented_generation=payload.sender_capability_generation,
        )
    except TurnQueueError as e:
        logger.warning(
            "event=sender_capability_not_issued task_id=%s reason=%s",
            task_id,
            getattr(e, "code", type(e).__name__),
        )
        return None
    return grant.model_dump() if grant is not None else None


@app.post("/tasks/{task_id}/claim-managed", dependencies=[Depends(_require_auth)])
def claim_managed(task_id: str, payload: ManagedClaimPayload) -> dict[str, Any]:
    """Bound the authenticated claim + capability DB work to four callers."""
    if not _MANAGED_CLAIM_SLOTS.acquire(blocking=False):
        raise HTTPException(status_code=429, detail="managed claim capacity reached")
    try:
        return _claim_managed_impl(task_id, payload)
    finally:
        _MANAGED_CLAIM_SLOTS.release()


class ManagedAttemptPayload(BaseModel):
    """Identifies one managed execution attempt (design §6): the carrier node,
    its process incarnation and the per-attempt claim token."""

    model_config = ConfigDict(extra="forbid")

    node_id: str = Field(min_length=1, max_length=128)
    claim_token: str = Field(min_length=1, max_length=128)
    incarnation_id: str | None = Field(default=None, max_length=128)
    # Release only: the carrier's write-ahead attestation that the backend was
    # never invoked for this attempt (allows release of a started row).
    backend_not_invoked: bool = False
    # [A82 step 4 rework, m2] Release only: the backend's pre-submit refusal
    # reason (``managed_conflict``), made operator-visible on the row.
    blocked_reason: str | None = Field(default=None, max_length=2000)


# [A82 Stage 3 rework, m2] Server-side byte cap for managed carrier bodies: one
# result envelope (8 MiB, design §7) plus bounded framing.
_MANAGED_BODY_MAX_BYTES = 8 * 1024 * 1024 + 64 * 1024


def _guard_managed_body(request: Request) -> None:
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            too_big = int(content_length) > _MANAGED_BODY_MAX_BYTES
        except ValueError:
            raise HTTPException(
                status_code=400, detail={"ok": False, "reason": "invalid_content_length"}
            )
        if too_big:
            raise HTTPException(
                status_code=413, detail={"ok": False, "reason": "payload_too_large"}
            )


@app.post("/tasks/{task_id}/start-managed", dependencies=[Depends(_require_auth)])
def start_managed(task_id: str, payload: ManagedAttemptPayload) -> dict[str, Any]:
    """[A82 Stage 3 rework, B2] Conditional managed start (``claimed -> running``)
    for the CURRENT token and carrier incarnation (design §7: "Managed start is a
    new conditional operation"). A repeated start with the same live attempt
    returns the same authorization; a superseded token or a restarted carrier
    incarnation is refused (409) so an old authorization can start nothing."""
    from .turn_queue import TurnQueueError

    db = get_db()
    if db is None:
        raise HTTPException(status_code=503, detail="Database unavailable")
    try:
        auth = db.start_turn(
            task_id=task_id,
            claim_token=payload.claim_token,
            incarnation_id=payload.incarnation_id,
        )
    except TurnQueueError as e:
        raise HTTPException(status_code=getattr(e, "status_code", 409), detail=str(e))
    _emit_managed_change(_turn_session(db, task_id), task_id, "started", auth.status)
    return {"status": auth.status, "task_id": auth.task_id, "started_at": auth.started_at}


@app.post("/tasks/{task_id}/release-managed", dependencies=[Depends(_require_auth)])
def release_managed(task_id: str, payload: ManagedAttemptPayload) -> dict[str, Any]:
    """[A82 Stage 3 rework] Release a claimed-but-NOT-started managed turn back
    to pending for the current token only (design §7: release before start is
    safe only for the current token). A started/foreign-token row is refused
    (409) — release after start is forbidden without quiescence evidence."""
    db = get_db()
    if db is None:
        raise HTTPException(status_code=503, detail="Database unavailable")
    from .turn_queue import TurnQueueError

    try:
        released = db.release_turn(
            task_id=task_id,
            claim_token=payload.claim_token,
            backend_not_invoked=payload.backend_not_invoked,
            node_id=payload.node_id,
            blocked_reason=payload.blocked_reason if payload.backend_not_invoked else None,
        )
    except TurnQueueError as e:
        raise HTTPException(status_code=getattr(e, "status_code", 503), detail=str(e))
    if not released:
        raise HTTPException(
            status_code=409,
            detail="managed turn not releasable (started, superseded or not claimed)",
        )
    _note_managed_released(1)  # [A82 Stage 7] waiting count rose: keep the fleet cap
    status = "pending"
    if payload.blocked_reason and payload.backend_not_invoked:
        try:
            status = (db.get_task(task_id) or {}).get("status") or status
        except Exception:  # noqa: BLE001 — the UI signal only
            pass
    _emit_managed_change(_turn_session(db, task_id), task_id, "released", status)
    return {"status": "released", "task_id": task_id}


class ManagedRecoveryPayload(ManagedAttemptPayload):
    reason: str = Field(default="", max_length=500)
    verify_incarnation: bool = False


class NativeRecoveryObservationPayload(ManagedAttemptPayload):
    reason: str = Field(default="", max_length=500)
    native_id: str = Field(default="", max_length=256)
    observation: Literal["reserve", "transient", "ambiguity"]
    native_state: Literal["unknown", "active", "quiescent"] = "unknown"
    revision: int = Field(default=0, ge=0, strict=True)
    observe_only: bool = False
    partial: str = Field(default="", max_length=4096)


def _admit_managed_recovery() -> Iterator[None]:
    if not _MANAGED_RECOVERY_SLOTS.acquire(blocking=False):
        raise HTTPException(status_code=503, detail="managed recovery capacity is full")
    try:
        yield
    finally:
        _MANAGED_RECOVERY_SLOTS.release()


@app.post(
    "/tasks/{task_id}/enter-recovery",
    dependencies=[Depends(_require_auth), Depends(_admit_managed_recovery)],
)
def enter_managed_recovery(task_id: str, payload: ManagedRecoveryPayload) -> dict[str, Any]:
    """[A82 Stage 3 rework] Carrier reports an UNCERTAIN managed outcome
    (uncorrelated result / managed deadline): move its claimed/running attempt
    to ``recovery_required`` via the Stage-2 ``enter_recovery`` helper. Fenced by
    the current claim token AND the claiming node. The slot stays held until
    resolved with recorded evidence (``/quiescence`` / operator) — this route
    never releases or completes anything."""
    db = get_db()
    if db is None:
        raise HTTPException(status_code=503, detail="Database unavailable")
    from .turn_queue import TurnQueueError

    task = db.get_task(task_id)
    if not task or int(task.get("queue_protocol") or 0) != 1:
        raise HTTPException(status_code=404, detail="no managed turn")
    verified: dict[str, str] = {}
    if payload.verify_incarnation:
        current = _registered_incarnation(db, payload.node_id)
        if not current or payload.incarnation_id != current:
            # This claim may still be recoverable by the successor sharing the
            # state directory. A stale carrier must not discard that record.
            raise HTTPException(
                status_code=403, detail="native recovery requires the registered worker incarnation"
            )
        verified["verified_incarnation"] = current
    if (
        not _token_matches(task.get("claim_token"), payload.claim_token)
        or str(task.get("claimed_by") or "") != payload.node_id
    ):
        raise HTTPException(
            status_code=409, detail="recovery request from a superseded or foreign attempt"
        )
    if str(task.get("status")) == "recovery_required":
        return {"status": "recovery_required", "task_id": task_id, **verified}  # idempotent
    try:
        moved = db.enter_recovery(
            task_id=task_id, claim_token=payload.claim_token, reason=payload.reason
        )
    except TurnQueueError as e:
        raise HTTPException(status_code=getattr(e, "status_code", 503), detail=str(e))
    if not moved:
        raise HTTPException(status_code=409, detail="turn not in a recoverable state")
    _emit_managed_change(task.get("session_id"), task_id, "recovery_required", "recovery_required")
    return {"status": "recovery_required", "task_id": task_id, **verified}


@app.post(
    "/tasks/{task_id}/native-recovery",
    dependencies=[Depends(_require_auth), Depends(_admit_managed_recovery)],
)
def update_native_recovery(
    task_id: str, payload: NativeRecoveryObservationPayload
) -> dict[str, Any]:
    """Reserve or report one OpenCode observation on an existing recovery hold."""
    from .turn_queue import TurnQueueError

    db = get_db()
    if db is None:
        raise HTTPException(status_code=503, detail="Database unavailable")
    current = _registered_incarnation(db, payload.node_id)
    if not current or payload.incarnation_id != current:
        raise HTTPException(
            status_code=403, detail="native recovery requires the registered worker incarnation"
        )
    verified = {"verified_incarnation": current}
    try:
        if payload.observation == "reserve":
            decision = db.reserve_native_recovery(
                task_id,
                payload.claim_token,
                payload.node_id,
                current,
                payload.native_id,
                reason=payload.reason,
                observe_only=payload.observe_only,
                partial=payload.partial,
            )
            if decision.pop("changed", False):
                _emit_managed_change(
                    decision.pop("session_id"), task_id, "recovery_required", "recovery_required"
                )
            return {**decision, **verified}
        observation = db.record_native_recovery(
            task_id,
            payload.claim_token,
            payload.node_id,
            current,
            payload.native_id,
            payload.revision,
            kind=payload.observation,
            native_state=payload.native_state,
            reason=payload.reason,
            partial=payload.partial,
        )
    except TurnQueueError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.code) from exc
    except sqlite3.Error as exc:
        raise HTTPException(
            status_code=503, detail="native recovery backing store unavailable"
        ) from exc
    if observation:
        session_id, status = observation
        _emit_managed_change(
            session_id,
            task_id,
            "recovery_required" if status == "recovery_required" else "resolved",
            status,
        )
        if status != "recovery_required":
            _hint_turn_scheduler()
    return {"recorded": bool(observation), **verified}


class _ManagedResultFields(BaseModel):
    """[A82 Stage 3 rework, m2] The exact result-envelope fields a carrier may
    send (the worker's ``_execute_task`` result dict); anything else is
    rejected (extra="forbid"). Text fields are length-bounded."""

    model_config = ConfigDict(extra="forbid")

    success: bool = True
    output: str = Field(default="", max_length=8 * 1024 * 1024)
    errors: list[str] = Field(default_factory=list, max_length=200)
    files_modified: list[str] = Field(default_factory=list, max_length=10000)
    execution_time: float = 0.0
    timestamp: str = Field(default="", max_length=64)
    return_code: int = 0
    error_detail: str = Field(default="", max_length=64 * 1024)
    raw_stdout: str = Field(default="", max_length=8 * 1024 * 1024)
    raw_stderr: str = Field(default="", max_length=1024 * 1024)
    error_class: str = Field(default="", max_length=128)
    backend_session_id: str | None = Field(default=None, max_length=256)
    driver_type: str = Field(default="", max_length=64)
    driver_status: str = Field(default="", max_length=64)
    cache_health: str = Field(default="unknown", max_length=64)
    cache_unhealthy_count: int = 0
    previous_backend_session_ids: list[str] = Field(default_factory=list, max_length=1000)
    usage: dict[str, Any] | None = None
    telemetry_invocation_id: str = Field(default="", max_length=128)
    artifact_path: str | None = Field(default=None, max_length=4096)
    # [#475] Only a run's turn has one; ``complete_turn`` refuses it on any other.
    app_run: AppRunResult | None = None


class ManagedResultPayload(_ManagedResultFields):
    node_id: str = Field(min_length=1, max_length=128)
    claim_token: str = Field(min_length=1, max_length=128)


@app.post(
    "/tasks/{task_id}/result-managed",
    dependencies=[Depends(_require_auth), Depends(_guard_managed_body)],
)
def submit_managed_result(task_id: str, payload: ManagedResultPayload) -> dict[str, Any]:
    """Atomic managed (protocol-1) result commit (design §6). Verifies the claim
    token + state and commits the terminal outcome, native session id and active
    identity in ONE transaction via ``complete_turn``; classification goes through
    the SHARED helper so it never drifts from the legacy path. Returns a durable
    receipt that echoes ``task_id`` AND ``claim_token`` so the carrier's result
    spool can prune ONLY on a task/token-matched receipt (never on a bare 2xx or
    timeout — design §6). An identical repeated commit for the current token is
    idempotent; a superseded/foreign token is rejected (409). Body size is
    capped BEFORE validation by the ``_guard_managed_body`` dependency (m2)."""
    db = get_db()
    if db is None:
        raise HTTPException(status_code=503, detail="Database unavailable")
    # Late arrival for a row that is already terminal: return a durable STALE
    # receipt so the carrier can retire its spool obligation (design §6) — but
    # ONLY when the presented token is the row's recorded token. A superseded or
    # foreign token is refused and never echoed back (m2: no unverified echo).
    task = db.get_task(task_id)
    if task and str(task.get("status")) in (
        "completed",
        "failed",
        "failed_node_offline",
        "cancelled",
        "withdrawn",
    ):
        if not _token_matches(task.get("claim_token"), payload.claim_token):
            raise HTTPException(
                status_code=409, detail="stale result presented a superseded or foreign claim token"
            )
        if task.get("error_class") != "outcome_unattributed":
            return {
                "status": "accepted (stale)",
                "task_id": task_id,
                "claim_token": payload.claim_token,
            }
    outcome = _commit_managed_result(
        db,
        task_id,
        payload.claim_token,
        success=payload.success,
        output=payload.output,
        errors=payload.errors,
        backend_session_id=payload.backend_session_id,
        artifact_path=payload.artifact_path,
        error_class=payload.error_class,
        envelope=payload,
    )
    return {
        "status": "accepted",
        "task_id": outcome.task_id,
        "claim_token": payload.claim_token,
        "resolved_status": outcome.status,
    }


def _token_matches(recorded: Any, presented: str) -> bool:
    import hmac

    return bool(recorded) and hmac.compare_digest(str(recorded), str(presented or ""))


def _commit_managed_result(
    db: Any,
    task_id: str,
    claim_token: str,
    *,
    success: bool,
    output: str,
    errors: list[str],
    backend_session_id: str | None,
    artifact_path: str | None = None,
    error_class: str | None = None,
    envelope: _ManagedResultFields | None = None,
) -> Any:
    """Classify through the SHARED helper and commit atomically via
    ``complete_turn`` (terminal status + result + native id + active identity in
    one transaction). Used by the managed result route and by quiescence
    reconciliation of a spooled terminal result, so the two never diverge.

    [A84] ``envelope`` (the carrier's full result) is persisted in the same
    commit: the legacy-shaped result dict, the transcript enrichment and the
    driver state. The post-commit effects run in the gateway consumer."""
    from .turn_queue import TurnQueueError

    app_run = envelope.app_run if envelope is not None else None
    # A run's output is not reply text, and its reply text is empty.
    effective_success, downgraded = (
        (success, "") if app_run else classify_completion_outcome(success, output, errors)
    )
    result_dict: dict[str, Any] = {
        "success": effective_success,
        "output": output,
        "errors": errors,
        "backend_session_id": backend_session_id,
        "error_detail": downgraded,
    }
    enrichment: dict[str, Any] | None = None
    driver_state: dict[str, Any] | None = None
    salvaged = False
    if envelope is not None:
        from src.services.result_text import is_salvaged_reply

        salvaged = not effective_success and is_salvaged_reply(
            output, envelope.raw_stdout, error_class, errors
        )
        result_dict, enrichment, driver_state = _managed_result_projection(
            envelope,
            result_dict,
            effective_success,
        )
    if effective_success:
        status, error = "completed", None
    else:
        status = "failed"
        error = (
            "; ".join(errors)
            if errors
            else (
                f"backend error result ({downgraded})" if downgraded else "worker reported failure"
            )
        )
    try:
        completion = db.complete_turn(
            task_id=task_id,
            claim_token=claim_token,
            result=result_dict,
            status=status,
            native_session_id=backend_session_id,
            error=error,
            artifact_path=artifact_path,
            # [A82 Stage 4e] the carrier's class (a downgraded success keeps its
            # own class); persisted and used to mark a Case pause candidate.
            error_class=(error_class or downgraded or None) if not effective_success else None,
            enrichment=enrichment,
            driver_state=driver_state,
            salvaged=salvaged,
            app_run=app_run,
        )
    except TurnQueueError as e:
        raise HTTPException(status_code=getattr(e, "status_code", 409), detail=str(e))
    _emit_managed_change(
        _turn_session(db, task_id), task_id, str(completion.status), str(completion.status)
    )
    return completion


def _managed_result_projection(
    envelope: _ManagedResultFields,
    base: dict[str, Any],
    effective_success: bool,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """[A84] Pure: the legacy-shaped result dict (every field the legacy result
    route persists), the transcript enrichment (``_mesh_complete_task`` reply
    precedence; usage from the envelope, else its NDJSON) and the driver state
    the carrier reported. Raw stdout/stderr are read here and never stored."""
    from types import SimpleNamespace

    from src.services.result_text import (
        extract_usage_from_ndjson,
        session_reply_text,
        short_failure_reason,
    )

    result_dict = dict(base)
    result_dict.update(
        {
            "files_modified": list(envelope.files_modified),
            "execution_time": envelope.execution_time,
            "timestamp": envelope.timestamp,
            "return_code": envelope.return_code,
            "driver_type": envelope.driver_type,
            "driver_status": envelope.driver_status,
            "cache_health": envelope.cache_health,
            "cache_unhealthy_count": envelope.cache_unhealthy_count,
            "previous_backend_session_ids": list(envelope.previous_backend_session_ids),
            "usage": envelope.usage,
            "telemetry_invocation_id": envelope.telemetry_invocation_id,
            "error_detail": envelope.error_detail or base.get("error_detail"),
        }
    )
    view = SimpleNamespace(
        success=effective_success,
        output=envelope.output,
        errors=envelope.errors,
        parsed_output=None,
        raw_stdout=envelope.raw_stdout,
        raw_stderr=envelope.raw_stderr,
    )
    if effective_success:
        reply = session_reply_text(view).strip()
    else:
        reply = (envelope.output or "").strip() or (
            short_failure_reason(view) or "(failed)"
        ).strip()
    usage = envelope.usage
    if usage is None and envelope.raw_stdout:
        try:
            usage = extract_usage_from_ndjson(envelope.raw_stdout)
        except Exception:  # noqa: BLE001 — usage is optional enrichment
            usage = None
    enrichment = {
        "reply_text": reply,
        "files_modified": list(envelope.files_modified),
        "usage": usage,
        "return_code": envelope.return_code,
    }
    driver_state = {
        "driver_type": envelope.driver_type,
        "driver_status": envelope.driver_status,
        "cache_health": envelope.cache_health,
        "cache_unhealthy_count": envelope.cache_unhealthy_count,
        "previous_backend_session_ids": list(envelope.previous_backend_session_ids),
    }
    return result_dict, enrichment, driver_state


def _turn_session(db: Any, task_id: str) -> str | None:
    """[A82 Stage 6] The owning session of a managed row (one PK read), for
    the post-commit UI signal only; never raises."""
    try:
        return db.turn_session_id(task_id)
    except Exception:  # noqa: BLE001 — the UI safety net still converges
        return None


def _emit_managed_change(
    session_id: Any,
    task_id: str,
    change: str,
    status: Any = None,
) -> None:
    """[A82 Stage 6] Post-commit ``turn_queue_changed`` for a carrier
    transition (claim / start / release / recovery / result / resolution)."""
    from .turn_queue import emit_turn_queue_changed

    _hint_turn_scheduler()
    emit_turn_queue_changed(
        str(session_id or ""),
        change,
        turn_id=task_id,
        status=str(status) if status else None,
    )


def _hint_turn_scheduler() -> None:
    """Post-commit shared hint, forwarded to the gateway in split deployments.
    Hints never carry authority and cannot delay or fail a carrier request."""
    try:
        from .turn_scheduler import notify_turn_queue_changed

        notify_turn_queue_changed()
    except Exception:  # noqa: BLE001 — consumer polling still covers it
        logger.debug("event=turn_scheduler_hint_failed", exc_info=True)


def _note_managed_released(count: int) -> None:
    """[A82 Stage 7] Post-commit: released managed rows re-entered the waiting
    count — raise this process's allowance. `_emit_managed_change` sends the
    post-commit signal; the gateway also refreshes its own DB count."""
    try:
        from .turn_admission import ALLOWANCE

        ALLOWANCE.note_managed_released(count)
    except Exception:  # noqa: BLE001 — the scheduler refresh still covers it
        logger.debug("event=turn_allowance_release_note_failed", exc_info=True)


class ManagedTerminalResult(_ManagedResultFields):
    """A durable terminal result presented as recovery evidence (m1): it must be
    a real result envelope — an explicit boolean ``success`` plus its output —
    not merely any non-null value."""

    success: bool


class QuiescenceObservationPayload(BaseModel):
    """An authenticated carrier observation of backend quiescence for a held
    (recovery_required) managed turn (design §6). Bound to the execution attempt:
    node/process/native identity + a terminal/stop signal, or a durable terminal
    result. Node registration/offline status is NOT quiescence — the validator
    rejects a bare boolean/offline label."""

    model_config = ConfigDict(extra="forbid")

    node_id: str = Field(min_length=1, max_length=128)
    claim_token: str = Field(min_length=1, max_length=128)
    quiescent: bool = False
    terminal: bool = False
    terminal_status: str | None = Field(default=None, max_length=32)
    native_session_id: str | None = Field(default=None, max_length=256)
    # [A82 Stage 3 rework] How the carrier knows the backend is stopped:
    #   backend_terminal  — native execution identity + terminal observation;
    #   backend_quiescent — the SAME live carrier process (observer incarnation ==
    #                       claim incarnation) observed its backend quiescent;
    #   carrier_restarted — a NEW carrier process (registered incarnation) that
    #                       reaped the old incarnation's backend children at boot.
    stop_evidence: str | None = Field(default=None, max_length=32)
    observer_incarnation: str | None = Field(default=None, max_length=128)
    # carrier_restarted only: {"pid": int, "observed": "absent"|"pid_reused"|"rebooted"}
    # — the carrier's proof that the attempt's recorded backend process is gone.
    process_proof: dict[str, Any] | None = None
    result: dict[str, Any] | None = None


def _registered_incarnation(db: Any, node_id: str) -> str | None:
    node = get_registry().get(node_id)
    if node is not None and node.incarnation_id:
        return node.incarnation_id
    row = db.get_node(node_id) if hasattr(db, "get_node") else None
    return (row or {}).get("incarnation_id")


@app.post(
    "/tasks/{task_id}/quiescence",
    dependencies=[Depends(_require_auth), Depends(_guard_managed_body)],
)
def record_quiescence_observation(
    task_id: str, payload: QuiescenceObservationPayload
) -> dict[str, Any]:
    """Record a carrier quiescence observation for a held managed turn and
    auto-reconcile it (design §6). If the observation carries a durable terminal
    ``result``, the turn is reconciled to that outcome; otherwise a valid
    quiescent+terminal observation resolves the recovery hold to the observed
    terminal status. An insufficient observation (bare boolean / offline) is
    refused (409) — the hold is retained with missing evidence. This is the
    RECORDED evidence the operator resolve-recovery endpoint (Stage 6) consumes;
    the carrier cannot supply a bare boolean."""
    from .turn_queue import TurnQueueError

    db = get_db()
    if db is None:
        raise HTTPException(status_code=503, detail="Database unavailable")
    task = db.get_task(task_id)
    if not task or int(task.get("queue_protocol") or 0) != 1:
        raise HTTPException(status_code=404, detail="no managed turn")
    # [A82 Stage 3 rework, m1] Evidence must be bound to THIS attempt: the
    # recorded token and the carrier node that holds the claim.
    if not _token_matches(task.get("claim_token"), payload.claim_token):
        raise HTTPException(
            status_code=409, detail="quiescence observation for a superseded or foreign attempt"
        )
    if str(task.get("claimed_by") or "") != payload.node_id:
        raise HTTPException(
            status_code=409,
            detail="quiescence observation from a carrier that does not hold the claim",
        )
    if payload.result is not None:
        # A durable spooled terminal result: validate it is a real result
        # envelope, then reconcile it through the SAME atomic completion as the
        # managed result route (result + native id + active identity).
        try:
            res = ManagedTerminalResult.model_validate(payload.result)
        except ValidationError:
            raise HTTPException(
                status_code=422, detail="result evidence is not a terminal result envelope"
            )
        outcome = _commit_managed_result(
            db,
            task_id,
            payload.claim_token,
            success=res.success,
            output=res.output,
            errors=res.errors,
            backend_session_id=res.backend_session_id or payload.native_session_id,
            artifact_path=res.artifact_path,
            error_class=res.error_class,
            envelope=res,
        )
        return {
            "status": "reconciled",
            "task_id": outcome.task_id,
            "resolved_status": outcome.status,
        }
    if task.get("backend") == "opencode-server" and task.get("status") == "recovery_required":
        # Old carriers discard their durable native checkpoint on 404/409.
        # This claim is still current, so ask for the new observation protocol
        # without sending a terminal or superseded-attempt signal.
        raise HTTPException(
            status_code=428, detail="OpenCode recovery requires a native observation"
        )
    # No result: a quiescence observation must carry an explicit terminal/stop
    # observation bound to a verifiable carrier identity. Without a result the
    # outcome is not success — only failed/cancelled may be recorded.
    if not (payload.quiescent and payload.terminal):
        raise HTTPException(
            status_code=409,
            detail="insufficient quiescence evidence (requires quiescent + terminal)",
        )
    kind = payload.stop_evidence or "backend_terminal"
    registered = _registered_incarnation(db, payload.node_id)
    claim_inc = task.get("claim_incarnation")
    if kind == "backend_terminal":
        ok = bool((payload.native_session_id or "").strip())
    elif kind == "backend_quiescent":
        ok = (
            bool(payload.observer_incarnation)
            and payload.observer_incarnation == claim_inc == registered
        )
    elif kind == "carrier_restarted":
        proof = payload.process_proof or {}
        ok = (
            bool(payload.observer_incarnation)
            and payload.observer_incarnation == registered
            and payload.observer_incarnation != claim_inc
            and isinstance(proof.get("pid"), int)
            and proof.get("observed") in ("absent", "pid_reused", "rebooted")
        )
    else:
        ok = False
    if not ok:
        raise HTTPException(
            status_code=409,
            detail="insufficient quiescence evidence (unverifiable stop evidence / carrier identity)",
        )
    if payload.terminal_status not in ("failed", "cancelled"):
        raise HTTPException(
            status_code=409,
            detail="terminal_status must be failed or cancelled without a durable result",
        )
    evidence: dict[str, Any] = {
        "task_id": task_id,
        "claim_token": payload.claim_token,
        "node_id": payload.node_id,
        "quiescent": True,
        "terminal": True,
        "terminal_status": payload.terminal_status,
        "native_session_id": payload.native_session_id,
        "stop_evidence": kind,
        "observer_incarnation": payload.observer_incarnation,
        "process_proof": payload.process_proof,
        "source": "carrier",
    }
    try:
        outcome = db.resolve_recovery(
            task_id=task_id,
            claim_token=payload.claim_token,
            quiescence_evidence=evidence,
            resolved_status=payload.terminal_status,
        )
    except TurnQueueError as e:
        raise HTTPException(status_code=getattr(e, "status_code", 409), detail=str(e))
    _emit_managed_change(task.get("session_id"), task_id, "resolved", str(outcome.resolved_status))
    return {
        "status": "reconciled",
        "task_id": outcome.task_id,
        "resolved_status": outcome.resolved_status,
    }


@app.post("/tasks/{task_id}/release", dependencies=[Depends(_require_auth)])
def release_task(task_id: str, payload: ClaimPayload) -> dict[str, str]:
    """Release a claimed task back to pending (worker graceful shutdown).

    Only the claiming worker can release its own claim. The stale-claim reaper
    handles hard-killed workers that don't call this endpoint.
    """
    db = get_db()
    if db is None:
        raise HTTPException(status_code=503, detail="Database unavailable")
    _refuse_if_managed(db, task_id)
    ok = db.release_task(task_id, payload.node_id)
    if not ok:
        raise HTTPException(
            status_code=409, detail="Task not claimed by this node or not in claimed state"
        )
    return {"status": "released", "task_id": task_id}


def _reconcile_result_telemetry(task_id: str) -> None:
    """Reconcile telemetry after a worker has received its result acknowledgement."""
    db = get_db()
    if db is None:
        return
    try:
        TelemetryStore(db).reconcile(turn_id=task_id, since_hours=0)
    except Exception:
        logger.debug(
            "event=telemetry_reconcile_after_result_failed task_id=%s", task_id, exc_info=True
        )


@app.post("/tasks/{task_id}/result", dependencies=[Depends(_require_auth)])
def submit_result(
    task_id: str,
    payload: ExecutionResultPayload,
    background_tasks: BackgroundTasks = None,  # type: ignore[assignment]  # FastAPI injects by type; None lets direct callers run reconcile inline
) -> dict[str, str]:
    db = get_db()
    if db is None:
        raise HTTPException(status_code=503, detail="Database unavailable")
    task = _refuse_if_managed(db, task_id)
    if not task:
        raise HTTPException(status_code=404, detail=f"Task {task_id!r} not found")

    # Terminal check first: if the task is already done, accept any late
    # result as stale regardless of who sends it. This is essential for
    # workers that were superseded by the reaper or another worker — they
    # must get "accepted (stale)" instead of 403.
    task_status = task.get("status")
    if task_status in ("completed", "failed", "failed_node_offline"):
        logger.debug(
            "event=submit_result_stale task_id=%s status=%s node=%s — ignoring late result",
            task_id,
            task_status,
            payload.node_id,
        )
        return {"status": "accepted (stale)", "task_id": task_id}

    claimed_by = task.get("claimed_by")
    if claimed_by and claimed_by != payload.node_id:
        raise HTTPException(
            status_code=403,
            detail=f"Task {task_id!r} was claimed by {claimed_by!r}, not {payload.node_id!r}",
        )
    # Trust boundary (defense in depth): a worker running pre-fix driver code can
    # report success=True while `output` is actually a backend error string (the
    # "Prompt is too long" bug — an is_error ResultMessage stored as a reply).
    # Independently re-validate here so the gateway never persists such a turn as
    # completed even before the worker is redeployed.
    # [A82 Stage 3] Classify through the shared helper so legacy and managed
    # paths apply the identical success-downgrade rule.
    effective_success, downgraded_error_class = classify_completion_outcome(
        payload.success, payload.output, payload.errors
    )
    if downgraded_error_class:
        logger.warning(
            "event=submit_result_downgraded task_id=%s node=%s error_class=%s "
            "— worker reported success but output is a backend error string "
            "(likely pre-fix driver); recording as failure",
            task_id,
            payload.node_id,
            downgraded_error_class,
        )

    result_dict = {
        "success": effective_success,
        "output": payload.output,
        "errors": payload.errors,
        "files_modified": payload.files_modified,
        "execution_time": payload.execution_time,
        "timestamp": payload.timestamp,
        "return_code": payload.return_code,
        "backend_session_id": payload.backend_session_id,
        "driver_type": payload.driver_type,
        "driver_status": payload.driver_status,
        "cache_health": payload.cache_health,
        "cache_unhealthy_count": payload.cache_unhealthy_count,
        "previous_backend_session_ids": payload.previous_backend_session_ids,
        "usage": payload.usage,
        "telemetry_invocation_id": payload.telemetry_invocation_id,
        "error_detail": payload.error_detail or downgraded_error_class,
        "inspect": payload.inspect,
    }
    session_id = task.get("session_id")
    # A close_session control task carries a session_id for pinning, but it is
    # not a conversational turn — the session is already CLOSED. Skip the turn
    # event so it doesn't render a phantom "turn" against a closed session.
    is_control_action = task.get("action") in ("close_session", "cancel_codex", "cancel_managed")
    if effective_success:
        if not db.complete_task(task_id, result_dict, payload.artifact_path):
            # The worker keeps the result and posts it again; "accepted" would lose it.
            raise HTTPException(status_code=503, detail="result_not_stored")
        # Append event for the session if present
        if session_id and not is_control_action:
            db.append_event(
                session_id=session_id,
                task_id=task_id,
                success=True,
                execution_time=payload.execution_time,
            )
    else:
        if payload.errors:
            error_str = "; ".join(payload.errors)
        elif downgraded_error_class:
            error_str = f"backend error result ({downgraded_error_class})"
        else:
            error_str = "worker reported failure"
        if not db.fail_task(
            task_id, error_str, result=result_dict, artifact_path=payload.artifact_path
        ):
            raise HTTPException(status_code=503, detail="result_not_stored")
        if session_id and not is_control_action:
            db.append_event(
                session_id=session_id,
                task_id=task_id,
                success=False,
                execution_time=payload.execution_time,
                error=error_str,
            )
        # Record the failure in the controller-side event stream too, so the
        # gateway's events.ndjson reflects remote failures (not only the
        # worker's local stream). Correlated by task_id/session_id.
        try:
            from src.core.observability import emit_event

            emit_event(
                "task_failed",
                task_id=task_id,
                session_id=session_id or None,
                node_id=payload.node_id,
                error=payload.errors[0] if payload.errors else error_str,
                error_detail=(payload.error_detail or "")[:4000],
                duration_s=round(payload.execution_time, 3),
            )
        except Exception:
            pass
    if payload.usage is not None:
        db.enrich_task(task_id, usage=payload.usage)
    if background_tasks is None:
        _reconcile_result_telemetry(task_id)
    else:
        background_tasks.add_task(_reconcile_result_telemetry, task_id)
    return {"status": "accepted"}


# ---------------------------------------------------------------------------
# Stale-claim reaper (T4) — runs as a background coroutine during the
# task server's lifetime.
# ---------------------------------------------------------------------------


def _reap_stale_claims_once() -> None:
    """Synchronously sweep stale claims; callers must keep this off the event loop.

    A task claim is stale when claimed_at is older than `lease_sec` AND one of:
    - the claiming node is offline or gone (original condition), OR
    - the claiming node is online but its incarnation_id changed since the
      claim was made — meaning the worker was hard-restarted in-place (e.g.
      pm2 restart) and the old process's claim will never complete.

    The fast path for restart-in-place is NodeRegistry.register(), which
    releases orphaned claims immediately on re-registration. This reaper is
    the safety net for cases where the fast path was missed (e.g. gateway
    restart between worker death and re-registration).
    """
    db = get_db()
    if db is None:
        return
    from config import config as _cfg

    lease_sec = getattr(_cfg.mesh, "claim_lease_sec", 300)
    max_runtime_sec = int(getattr(_cfg.mesh, "claim_max_runtime_sec", 1800) or 0)
    if max_runtime_sec <= 0:
        max_runtime_sec = int(getattr(_cfg.system, "task_timeout", 0) or 1800)
    stale = db.list_stale_claims(
        lease_sec=lease_sec,
        live_state_max_age_sec=getattr(_cfg.mesh, "routing_live_state_max_age_sec", 90),
        active_task_max_runtime_sec=max_runtime_sec,
    )
    for row in stale:
        task_id = row.get("id", "?")
        claimed_by = row.get("claimed_by", "?")
        claimed_at = row.get("claimed_at", "?")
        reason = row.get("_stale_reason", "unknown")
        if reason == "active_task_over_max_runtime":
            db.fail_task(
                task_id,
                f"remote task exceeded mesh max runtime while still active on {claimed_by}",
                status="failed",
            )
            logger.warning(
                "event=stale_claim_failed task_id=%s claimed_by=%s claimed_at=%s reason=%s",
                task_id,
                claimed_by,
                claimed_at,
                reason,
            )
        elif not _should_release_stale_claim(row, max_runtime_sec=max_runtime_sec):
            logger.warning(
                "event=stale_claim_release_deferred task_id=%s claimed_by=%s claimed_at=%s reason=%s max_runtime_sec=%s",
                task_id,
                claimed_by,
                claimed_at,
                reason,
                max_runtime_sec,
            )
        else:
            db.release_task(task_id, claimed_by)
            logger.info(
                "event=stale_claim_released task_id=%s claimed_by=%s claimed_at=%s reason=%s",
                task_id,
                claimed_by,
                claimed_at,
                reason,
            )


def _reap_stale_pending_once() -> None:
    """[#177] Synchronously cancel pending tasks that can never be claimed.

    Sibling of ``_reap_stale_claims_once`` for the ``pending`` state, which had
    no TTL before this change (orphans accumulated for up to 58 days live). A row
    is cancelled — not released — because none of these are claimable: a closed
    session, an unknown/offline pinned node past the grace window, or an
    age-ceiling leak (the only reason that retires a stuck continuation lease).
    Each cancellation writes a ``task_events`` row (via ``cancel_task``) and one
    bounded log line. Off the event loop: callers wrap this in ``to_thread``.
    """
    db = get_db()
    if db is None:
        return
    from config import config as _cfg

    grace_sec = int(getattr(_cfg.mesh, "pending_reaper_grace_sec", 1800) or 0)
    max_age_sec = int(getattr(_cfg.mesh, "pending_max_age_sec", 604800) or 0)
    stale = db.list_stale_pending_tasks(grace_sec=grace_sec, max_age_sec=max_age_sec)
    for row in stale:
        task_id = row.get("id", "?")
        reason = row.get("_stale_reason", "unknown")
        machine_id = row.get("machine_id")
        age_sec = int(row.get("_age_sec") or 0)
        if db.cancel_task(
            task_id,
            f"pending reaped: {reason} (machine_id={machine_id!r}, age={age_sec}s)",
            event_session_id=row.get("session_id"),
        ):
            logger.info(
                "event=stale_pending_cancelled task_id=%s reason=%s machine_id=%s age_sec=%d",
                task_id,
                reason,
                machine_id,
                age_sec,
            )


async def _stale_claim_reaper_loop(interval_sec: int = 30) -> None:
    """Periodically sweep stale claims without blocking gateway request handling.

    The same cadence also sweeps stale PENDING rows (#177) — one loop, two
    bounded synchronous sweeps, each guarded so a failure in one never starves
    the other.
    """
    from src.control.turn_queue import BackingStoreError

    logger.info("event=stale_claim_reaper_started interval=%ds", interval_sec)
    try:
        while True:
            try:
                await asyncio.to_thread(_reap_stale_claims_once)
            except BackingStoreError as e:
                # Not the same as "nothing stale": this tick examined no claims.
                logger.warning("event=stale_claim_scan_unavailable err=%s", e)
            except Exception as e:
                logger.debug("event=stale_claim_reaper_error err=%s", e)
            try:
                await asyncio.to_thread(_reap_stale_pending_once)
            except Exception as e:
                logger.debug("event=stale_pending_reaper_error err=%s", e)
            await asyncio.sleep(interval_sec)
    except asyncio.CancelledError:
        logger.info("event=stale_claim_reaper_stopped")


# ---------------------------------------------------------------------------
# File staging endpoints — server holds files so remote workers can pull them
# ---------------------------------------------------------------------------


@app.post("/files", dependencies=[Depends(_require_auth)])
async def stage_file(file: UploadFile = File(...)) -> dict[str, str]:
    """Accept a file upload and park it in a staging slot.

    Returns {file_id, filename}. The remote worker fetches it via GET /files/{file_id}
    and releases it via DELETE /files/{file_id} once saved locally.
    """
    import re as _re

    file_id = uuid.uuid4().hex[:16]
    dest_dir = _STAGING_ROOT / file_id
    dest_dir.mkdir(parents=True, exist_ok=True)
    # The client-supplied name becomes a path segment; a raw name with "../" escaped
    # the staging root (security review P0-1). Mirror the control-API upload policy:
    # sanitize to a safe charset, then enforce containment via resolve()/relative_to().
    safe_name = _re.sub(r"[^\w.\-]", "_", file.filename or "upload")[:200] or "upload"
    if not safe_name.strip("._"):
        safe_name = "upload"
    dest = (dest_dir / safe_name).resolve()
    try:
        dest.relative_to(dest_dir.resolve())
    except ValueError:
        shutil.rmtree(dest_dir, ignore_errors=True)
        raise HTTPException(status_code=400, detail="dangerous_filename")
    content = await file.read()
    dest.write_bytes(content)
    logger.info(
        "event=file_staged file_id=%s filename=%s size=%d", file_id, safe_name, len(content)
    )
    return {"file_id": file_id, "filename": safe_name}


@app.get("/files/{file_id}", dependencies=[Depends(_require_auth)])
def get_staged_file(file_id: str) -> FileResponse:
    f = staged_file(_STAGING_ROOT, file_id)
    if f is None:
        raise HTTPException(status_code=404, detail="Staged file not found")
    return FileResponse(str(f), filename=f.name, media_type="application/octet-stream")


@app.delete("/files/{file_id}", dependencies=[Depends(_require_auth)])
def release_staged_file(file_id: str) -> dict[str, str]:
    """The worker has its copy. The chat still shows this one, so it is only
    removed once it expires; each release sweeps the files that have."""
    db = get_db()
    if db is not None:
        removed: int = prune(_STAGING_ROOT, db.open_staged_file_ids())
        if removed:
            logger.info("event=staged_files_pruned count=%d", removed)
    return {"status": "released", "file_id": file_id}


# ---------------------------------------------------------------------------
# Job endpoints (T3 — Watched Jobs)
# ---------------------------------------------------------------------------


def register_job(payload: RegisterJobPayload) -> dict[str, Any]:
    """Register a new watched job.

    Two modes:
    - command: worker spawns the command detached and monitors it.
    - attach_pid: job is already running; worker monitors the existing PID.
    """
    import uuid

    db = get_db()
    if db is None:
        raise HTTPException(status_code=503, detail="Database unavailable")
    hb_mode = str(payload.cache_heartbeat or "auto").strip().lower()
    if hb_mode not in ("auto", "on", "off"):
        raise HTTPException(
            status_code=422, detail={"ok": False, "reason": "invalid_cache_heartbeat"}
        )
    job_id = db.register_job(
        job_id=f"job_{uuid.uuid4().hex[:12]}",
        node_id=payload.node_id,
        label=payload.label,
        session_id=payload.session_id,
        command=payload.command,
        cwd=payload.cwd,
        log_path=payload.log_path,
        notify=payload.notify,
        notify_agent=payload.notify_agent,
        turn_id=payload.turn_id,
        turn_proof=payload.turn_proof,
        operation_id=payload.operation_id,
        attach_pid=payload.attach_pid,
        timeout_sec=payload.timeout_sec,
        strict=True,
    )
    runtime_sec = payload.expected_runtime_sec
    auto_below_interval = (
        hb_mode == "auto"
        and runtime_sec is not None
        and runtime_sec < cache_heartbeat_interval_sec()
    )
    if (
        payload.session_id
        and not payload.turn_id
        and hb_mode != "off"
        and (payload.notify_agent or hb_mode == "on")
        and not auto_below_interval
    ):
        db.ensure_cache_heartbeat_owner(
            payload.session_id,
            reason="watched_job",
            owner_type="job",
            owner_id=job_id,
            expected_runtime_sec=runtime_sec,
        )
    job = db.get_job(job_id)
    _hint_turn_scheduler()
    _nudge_job_node(payload.node_id)
    return {"status": "registered", "job_id": job_id, "job": job}


def _nudge_job_node(node_id: str) -> None:
    """Tell the worker to look at its jobs now; its own poll covers a lost nudge."""
    node = get_registry().get(node_id)
    if node is not None:
        _fire_nudge(node)


async def _bounded_job_write(request: Request, model: type[BaseModel], run: Any) -> Any:
    """Bound memory and retain admission through cancellation of the HTTP waiter."""
    from .turn_queue import TurnQueueError

    if not _JOB_WRITE_SLOTS.acquire(blocking=False):
        raise HTTPException(status_code=429, detail="job_write_busy")
    release_here = True
    try:
        body = bytearray()
        async with asyncio.timeout(3):
            async for chunk in request.stream():
                if len(body) + len(chunk) > 40 * 1024:
                    raise HTTPException(status_code=413, detail="job_write_body_too_large")
                body.extend(chunk)
        try:
            payload = model.model_validate_json(body)
        except ValidationError:
            raise HTTPException(status_code=422, detail="invalid_job_write") from None
        future = asyncio.get_running_loop().run_in_executor(None, run, payload)

        def finished(done: asyncio.Future) -> None:
            _JOB_WRITE_SLOTS.release()
            if not done.cancelled():
                done.exception()

        future.add_done_callback(finished)
        release_here = False
        return await asyncio.shield(future)
    except (TimeoutError, ClientDisconnect):
        raise HTTPException(status_code=408, detail="job_write_body_incomplete") from None
    except TurnQueueError as exc:
        raise HTTPException(
            status_code=exc.status_code, detail={"reason": exc.code, "message": exc.detail}
        ) from None
    except sqlite3.Error:
        raise HTTPException(status_code=503, detail="job_write_unavailable") from None
    finally:
        if release_here:
            _JOB_WRITE_SLOTS.release()


@app.post(
    "/jobs",
    dependencies=[Depends(_require_auth)],
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {"schema": RegisterJobPayload.model_json_schema()},
            },
        }
    },
)
async def accept_register_job(request: Request) -> dict[str, Any]:
    return await _bounded_job_write(request, RegisterJobPayload, register_job)


def report_assignment(payload: Disposition) -> dict[str, str]:
    db = get_db()
    if db is None:
        raise HTTPException(status_code=503, detail="assignment_database_unavailable")
    result = db.record_assignment_disposition(payload)
    _hint_turn_scheduler()
    return result


@app.post(
    "/assignments/disposition",
    dependencies=[Depends(_require_auth)],
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {"schema": Disposition.model_json_schema()},
            },
        }
    },
)
async def accept_assignment_disposition(request: Request) -> dict[str, str]:
    return await _bounded_job_write(request, Disposition, report_assignment)


@app.post("/jobs/{job_id}/result", dependencies=[Depends(_require_auth)])
async def consume_job_result(
    job_id: str,
    request: Request,
) -> JSONResponse:
    """Owning agent reads evidence and acknowledges only a terminal job.

    Four admitted requests, 2 KiB body, five-second body deadline and the
    queue's five-second write-lock budget. DB work stays off the event loop.
    """
    from src.control.turn_queue import TurnQueueError

    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", job_id):
        raise HTTPException(status_code=422, detail="invalid_job_id")
    if not _JOB_RESULT_SLOTS.acquire(blocking=False):
        raise HTTPException(status_code=429, detail="job_result_busy")
    release_here = True
    try:
        body = bytearray()
        async with asyncio.timeout(5):
            async for chunk in request.stream():
                if len(body) + len(chunk) > 2048:
                    raise HTTPException(status_code=413, detail="job_result_body_too_large")
                body.extend(chunk)
        try:
            payload = JobResultPayload.model_validate_json(body)
        except ValidationError:
            raise HTTPException(status_code=422, detail="invalid_job_result_request") from None

        def consume() -> JSONResponse:
            db = get_db()
            if db is None:
                raise HTTPException(status_code=503, detail="job_result_unavailable")
            turn = (
                {"turn_id": payload.turn_id, "turn_proof": payload.turn_proof}
                if payload.turn_id
                else {}
            )
            result = db.consume_job_result(job_id, payload.session_id, payload.node_id, **turn)
            _hint_turn_scheduler()
            return JSONResponse(result)

        future = asyncio.get_running_loop().run_in_executor(None, consume)

        def finished(done: asyncio.Future[JSONResponse]) -> None:
            _JOB_RESULT_SLOTS.release()
            if not done.cancelled():
                done.exception()  # observe failures even if the HTTP waiter left

        future.add_done_callback(finished)
        release_here = False
        # Match turn_admission's mutation ownership: HTTP cancellation cannot
        # release a permit or cancel a still-running SQLite transaction.
        return await asyncio.shield(future)
    except TimeoutError:
        raise HTTPException(status_code=408, detail="job_result_body_timeout") from None
    except PermissionError:
        raise HTTPException(status_code=403, detail="job_result_not_owned") from None
    except TurnQueueError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from None
    except (sqlite3.Error, ValueError):
        raise HTTPException(status_code=503, detail="job_result_unavailable") from None
    finally:
        if release_here:
            _JOB_RESULT_SLOTS.release()


@app.post(
    "/jobs/{job_id}/cancel",
    dependencies=[Depends(_require_auth)],
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {"schema": JobResultPayload.model_json_schema()},
            },
        }
    },
)
async def accept_job_cancel(job_id: str, request: Request) -> dict[str, JsonValue]:
    """Owning agent asks the worker to stop its job. Same caller identity as a result read."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", job_id):
        raise HTTPException(status_code=422, detail="invalid_job_id")

    def cancel(payload: JobResultPayload) -> dict[str, JsonValue]:
        db = get_db()
        if db is None:
            raise HTTPException(status_code=503, detail="job_cancel_unavailable")
        result = db.request_job_cancel(
            job_id,
            owner=(payload.session_id, payload.node_id),
            turn_id=payload.turn_id,
            turn_proof=payload.turn_proof,
        )
        _nudge_job_node(payload.node_id)
        return result

    try:
        return await _bounded_job_write(request, JobResultPayload, cancel)
    except PermissionError:
        raise HTTPException(status_code=403, detail="job_not_owned") from None


@app.post("/jobs/{job_id}/start", dependencies=[Depends(_require_auth)])
def start_job(job_id: str, payload: JobStartPayload) -> dict[str, str]:
    """Worker records PID/PGID for a spawned job."""
    db = get_db()
    if db is None:
        raise HTTPException(status_code=503, detail="Database unavailable")
    job = db.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail=f"Job {job_id!r} not found")
    if job.get("node_id") != payload.node_id:
        raise HTTPException(
            status_code=403,
            detail=f"Job {job_id!r} is owned by node {job.get('node_id')!r}",
        )
    db.start_job(
        job_id,
        payload.pid,
        payload.pgid,
        payload.log_path,
        started_epoch=payload.started_epoch,
        observed_command=payload.observed_command,
    )
    return {"status": "started", "job_id": job_id}


@app.post("/jobs/{job_id}/probe", dependencies=[Depends(_require_auth)])
def record_job_probe(job_id: str, payload: JobProbePayload) -> dict[str, str]:
    """Worker records its latest liveness/identity probe for a running job."""
    db = get_db()
    if db is None:
        raise HTTPException(status_code=503, detail="Database unavailable")
    job = db.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail=f"Job {job_id!r} not found")
    if job.get("node_id") != payload.node_id:
        raise HTTPException(
            status_code=403,
            detail=f"Job {job_id!r} is owned by node {job.get('node_id')!r}, not {payload.node_id!r}",
        )
    db.record_job_probe(
        job_id,
        observed_command=payload.observed_command,
        observed_started_epoch=payload.observed_started_epoch,
        probe_error=payload.probe_error,
        tail=payload.tail,
    )
    return {"status": "recorded", "job_id": job_id}


def report_job_done(job_id: str, payload: JobDonePayload) -> dict[str, str]:
    """Worker reports that a watched job reached terminal state."""
    db = get_db()
    if db is None:
        raise HTTPException(status_code=503, detail="Database unavailable")
    owns_job = db.job_node_matches(job_id, payload.node_id)
    if owns_job is None:
        raise HTTPException(status_code=404, detail=f"Job {job_id!r} not found")
    if not owns_job:
        raise HTTPException(
            status_code=403,
            detail="job_not_owned_by_node",
        )
    if payload.status == "lost":
        db.fail_job(
            job_id,
            payload.tail or "watched job process identity could not be verified",
            status="lost",
        )
    elif payload.status in ("cancelled", "timed_out"):
        db.fail_job(job_id, payload.tail, status=payload.status, exit_code=payload.exit_code)
    elif payload.exit_code == 0:
        db.complete_job(job_id, payload.exit_code, payload.tail)
    else:
        err = f"exit code {payload.exit_code}"
        if payload.tail:
            err = f"{err}: {payload.tail[:500]}"
        db.fail_job(job_id, err, exit_code=payload.exit_code)

    _hint_turn_scheduler()
    return {"status": "accepted", "job_id": job_id}


@app.post(
    "/jobs/{job_id}/done",
    dependencies=[Depends(_require_auth)],
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {"schema": JobDonePayload.model_json_schema()},
            },
        }
    },
)
async def accept_job_done(job_id: str, request: Request) -> dict[str, str]:
    """Acknowledge after the terminal job and any Manager inbox watch commit."""
    from .turn_queue import TurnQueueError

    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", job_id):
        raise HTTPException(status_code=422, detail="invalid_job_id")
    if not _JOB_DONE_SLOTS.acquire(blocking=False):
        raise HTTPException(status_code=429, detail="job_done_busy")
    release_here = True
    try:
        body = bytearray()
        async with asyncio.timeout(3):
            async for chunk in request.stream():
                if len(body) + len(chunk) > 32 * 1024:
                    raise HTTPException(status_code=413, detail="job_done_body_too_large")
                body.extend(chunk)
        try:
            payload = JobDonePayload.model_validate_json(body)
        except ValidationError:
            raise HTTPException(status_code=422, detail="invalid_job_done") from None

        future = asyncio.get_running_loop().run_in_executor(None, report_job_done, job_id, payload)

        def finished(done: asyncio.Future[dict[str, str]]) -> None:
            _JOB_DONE_SLOTS.release()
            if not done.cancelled():
                done.exception()

        future.add_done_callback(finished)
        release_here = False
        return await asyncio.shield(future)
    except (TimeoutError, ClientDisconnect):
        raise HTTPException(status_code=408, detail="job_done_body_incomplete") from None
    except (sqlite3.Error, TurnQueueError):
        raise HTTPException(status_code=503, detail="job_done_unavailable") from None
    finally:
        if release_here:
            _JOB_DONE_SLOTS.release()


@app.post("/sessions/{session_id}/proactive-turn", dependencies=[Depends(_require_auth)])
def report_proactive_turn(session_id: str, payload: ProactiveTurnPayload) -> dict[str, str]:
    """A worker reports an autonomous turn — the live SDK session continued on
    its own after a run_in_background job finished. Persist it as a first-class
    conversation turn and (if embedded) trigger the gateway's notification
    fan-out so the user is actively reached, not just updated on next load.

    With a ``proactive_id`` a repeat is the same turn: one row, and one
    notification from this process. A stored turn is not notified again, so one
    whose server stopped between the write and the hook stays in the transcript
    without a notification."""
    db = get_db()
    if db is None:
        raise HTTPException(status_code=503, detail="Database unavailable")
    session = db.get_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail=f"Session {session_id!r} not found")

    # [A74/P2-6] Ownership: a session pinned to a node may only receive proactive
    # turns from that node. Unpinned sessions (no machine_id) stay open to any
    # worker — a legit worker may execute any unpinned task, so nothing legit
    # breaks. The full identity fix rides on A71 per-node credentials.
    pinned = session.get("machine_id")
    if pinned and payload.node_id != pinned:
        raise HTTPException(
            status_code=403,
            detail=f"Session {session_id!r} is pinned to node {pinned!r}, not {payload.node_id!r}",
        )

    text = (payload.output or "").strip()
    if not text:
        # An autonomous turn that produced only tool activity / no user-facing
        # text — nothing to deliver. Acknowledge without creating an empty turn.
        return {"status": "empty", "session_id": session_id}

    identity = payload.proactive_id
    if identity:
        digest = hashlib.sha256(f"{session_id}\0{identity}".encode()).hexdigest()
        task_id = f"proactive_{digest[:24]}"
    else:
        task_id = f"proactive_{uuid.uuid4().hex[:12]}"
    machine_id = session.get("machine_id") or payload.node_id
    from .turn_queue import BackingStoreError

    unstored: BackingStoreError | None = None
    stored_now = False
    try:
        stored_now = db.record_proactive_turn(
            task_id=task_id,
            session_id=session_id,
            backend=payload.backend or session.get("backend") or "claude",
            machine_id=machine_id,
            reply_text=text,
            usage=payload.usage,
        )
        logger.info(
            "event=%s session_id=%s task_id=%s node=%s chars=%d",
            "proactive_turn_recorded" if stored_now else "proactive_turn_repeated",
            session_id,
            task_id,
            payload.node_id,
            len(text),
        )
    except BackingStoreError as e:
        # The user is still told below: the notification is then all that is left of it.
        unstored = e

    hook = _PROACTIVE_HOOK
    if identity and not ((unstored or stored_now) and _first_proactive_notice(task_id)):
        hook = None
    if hook is not None:
        try:
            hook(session_id, task_id, text, payload.backend_session_id)
        except Exception:
            logger.warning(
                "event=proactive_hook_failed session_id=%s task_id=%s",
                session_id,
                task_id,
                exc_info=True,
            )
    if unstored is not None:
        raise HTTPException(status_code=503, detail="proactive_turn_not_stored") from unstored
    return {"status": "accepted", "session_id": session_id, "task_id": task_id}


class JobsReadOut(BaseModel):
    """Versioned availability contract, while default /jobs remains an array."""

    jobs: list[dict[str, JsonValue]] = Field(max_length=1000)
    format: Literal["verified-v1"] = "verified-v1"


@app.get(
    "/jobs",
    dependencies=[Depends(_require_auth)],
    responses={
        200: {
            "model": list[dict[str, JsonValue]] | JobsReadOut,
            "description": "Legacy array by default; format=verified-v1 explicitly confirms the availability contract. Limit 1–1000; gateway callers use at most 50.",
        },
        429: {"description": "Concurrent jobs reads exhausted (jobs_busy)."},
        503: {"description": "Jobs authority unavailable (jobs_unavailable)."},
    },
)
def list_jobs(
    node_id: Annotated[str | None, Query(max_length=128)] = None,
    status: Annotated[
        str | None, Query(pattern="^(running|done|failed|lost|cancelled|timed_out)$")
    ] = None,
    session_id: Annotated[str | None, Query(max_length=128)] = None,
    ownership: str | None = None,
    limit: Annotated[int, Query(ge=1, le=1000)] = 20,
    format: Literal["legacy", "verified-v1"] = "legacy",
) -> JSONResponse:
    """Legacy success array; unavailable is never a successful empty authority."""
    if ownership not in (None, "all", "unowned"):
        raise HTTPException(status_code=400, detail="invalid_ownership")
    ownership_filter = None if ownership in (None, "all") else ownership
    if session_id and ownership_filter == "unowned":
        raise HTTPException(status_code=400, detail="session_id_conflicts_with_unowned")
    if not _JOBS_LIST_READ_SLOTS.acquire(blocking=False):
        raise HTTPException(status_code=429, detail="jobs_busy")
    try:
        db = get_db()
        if db is None:
            raise RuntimeError("jobs authority unavailable")
        with db.read_snapshot():
            rows = db.list_jobs(
                node_id=node_id,
                status=status,
                session_id=session_id,
                ownership=ownership_filter,
                limit=limit,
            )
            return JSONResponse(
                {"jobs": rows, "format": "verified-v1"} if format == "verified-v1" else rows
            )
    except Exception as exc:
        raise HTTPException(status_code=503, detail="jobs_unavailable") from exc
    finally:
        _JOBS_LIST_READ_SLOTS.release()


@app.get(
    "/jobs/completions",
    dependencies=[Depends(_require_auth)],
    responses={
        200: {
            "model": JobCompletionPage,
            "description": "Bounded eligible terminal snapshot page.",
        },
        429: {"description": "Concurrent completion reads exhausted."},
        503: {"description": "Completion authority unavailable."},
    },
)
def job_completions(
    after_id: str = Query("", max_length=128, pattern="^[A-Za-z0-9_-]*$"),
    limit: int = Query(25, ge=1, le=25),
) -> JSONResponse:
    """Compact, clock-independent completion sweep for explicit federation."""
    if not _JOB_COMPLETION_READ_SLOTS.acquire(blocking=False):
        raise HTTPException(status_code=429, detail="job_completion_busy")
    try:
        db = get_db()
        if db is None:
            raise HTTPException(status_code=503, detail="job_completion_unavailable")
        with db.read_snapshot():
            return JSONResponse(db.job_completion_page(after_id, limit))
    except (sqlite3.Error, ValueError):
        raise HTTPException(status_code=503, detail="job_completion_unavailable") from None
    finally:
        _JOB_COMPLETION_READ_SLOTS.release()


@app.get("/jobs/{job_id}", dependencies=[Depends(_require_auth)])
def get_job(job_id: str) -> dict[str, Any]:
    db = get_db()
    if db is None:
        raise HTTPException(status_code=503, detail="Database unavailable")
    job = db.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail=f"Job {job_id!r} not found")
    return {k: v for k, v in job.items() if k != "completion_enrolled"}
