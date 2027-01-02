"""Session routes — list/create, instructions, transcript/timeline/usage, lifecycle ops,
uploads, cache heartbeats.

Mounted by ``control_api.build_control_api``; route map: docs/backend/ARCHITECTURE.md
"Sessions". Module-level helpers are looked up as ``core.<name>`` so tests that monkeypatch
``control_api`` keep reaching these handlers.
"""

from __future__ import annotations

import asyncio
import os
import sqlite3
import threading
import uuid
from collections.abc import Callable
from contextlib import nullcontext
from datetime import UTC
from typing import Any, Literal

from fastapi import (
    APIRouter,
    Depends,
    Header,
    HTTPException,
    Path,
    Query,
    Request,
)
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, ConfigDict
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import FormData
from starlette.datastructures import UploadFile as FormFile
from starlette.requests import ClientDisconnect

from src.control import control_api as core
from src.control.body_cap import BodyReadTimeout, BodyTooLarge, capped_receive
from src.control.control_api import (
    _ID_STR_MAX,
    _REASON_STATUS,
    PRINCIPAL_HEADER,
    BindBody,
    CacheHeartbeatBody,
    CreateSessionBody,
    EffortBody,
    InspectBody,
    InstructionBody,
    KeepSessionBody,
    ModelBody,
    logger,
)
from src.control.request_keys import RequestKey, RequestKeyRecord
from src.control.routes import _request_keys as request_keys
from src.control.routes._responses import CommandResult, TokenTotals
from src.control.turn_admission import run_bounded_async
from src.control.turn_queue import BackingStoreError, CapacityError
from src.core.native_session_status import NativeSessionView
from src.services.session_metadata import display_metadata, update_metadata
from src.services.session_metadata_provider import valid_display_text
from src.services.session_search import (
    MAX_QUERY_CHARS,
    InvalidCursorError,
    SessionFilter,
    SessionQuery,
    search_sessions,
)
from src.services.session_service import CommandResult as CommandResultRecord
from src.services.session_store import SessionListRead

_METADATA_WRITE_SLOTS = threading.BoundedSemaphore(4)
# Keep and effort save the whole session: never two at once.
_SESSION_FLAG_LOCK = threading.Lock()
_UPLOAD_SLOTS = threading.BoundedSemaphore(4)
_UPLOAD_IDLE_SEC: float = 15.0
_UPLOAD_READ_TOTAL_SEC: float = 600.0
# Multipart framing plus the instruction field, on top of the file limit.
_UPLOAD_ENVELOPE_BYTES: int = 2 * 1024 * 1024
_UPLOAD_OPENAPI: dict[str, Any] = {
    "requestBody": {
        "required": True,
        "content": {
            "multipart/form-data": {
                "schema": {
                    "type": "object",
                    "required": ["file"],
                    "properties": {
                        "file": {"type": "string", "format": "binary"},
                        "instruction": {"type": "string"},
                    },
                }
            }
        },
    }
}
_SESSIONS_READ_SLOTS = threading.BoundedSemaphore(4)
_SEARCH_READ_SLOTS = threading.BoundedSemaphore(4)
_USAGE_READ_SLOTS = threading.BoundedSemaphore(4)
_TRANSCRIPT_READ_SLOTS = threading.BoundedSemaphore(4)


# --- OpenAPI response models (documentation only) ----------------------------
# These describe the success body of the flagship list/create endpoints in the
# generated OpenAPI spec. Handlers return ``JSONResponse`` directly, so FastAPI
# passes the response through untouched — declaring these via ``responses=``
# documents the shape WITHOUT re-serialising (no field is ever filtered out).
class SessionReasonOut(BaseModel):
    kind: str
    confidence: str
    detail: str | None = None


class TurnQueueOut(BaseModel):
    queued: int
    active_turn_id: str | None = None
    active_status: str | None = None
    paused: bool
    hold: str | None = None


class NavigationMetadataOut(BaseModel):
    title: str | None = None
    summary: str | None = None
    manual: bool = False
    kind: Literal["fallback", "missing"] | None = None
    editable: bool = False


class NavigationMetadataChange(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    action: Literal["rename", "regenerate"]
    title: str | None = None


class SessionOut(BaseModel):
    session_id: str
    backend: str
    repo_path: str
    status: str
    machine_id: str
    backend_session_id: str
    last_backend_session_id: str
    model: str | None = None
    effort: str | None = None
    default_model: str | None = None
    model_replacement: str | None = None
    last_task_id: str
    last_summary: str
    navigation_metadata: NavigationMetadataOut | None = None
    last_files_modified: list[str]
    needs_input: bool
    is_active: bool
    origin_channel: str
    origin_kind: str
    updated_at: str
    continued_from: str | None = None
    keep_pinned: bool
    keep_note: str
    agent_name: str | None = None
    reason: SessionReasonOut | None = None
    turn_queue: TurnQueueOut | None = None
    native_status: NativeSessionView | None = None


class SessionListOut(BaseModel):
    sessions: list[SessionOut]
    read_state: str | None = None


class SessionSearchHit(SessionOut):
    section: SessionFilter


class SessionFacetOut(BaseModel):
    name: str
    count: int


class SessionSearchOut(BaseModel):
    sessions: list[SessionSearchHit]
    total: int
    counts: dict[str, int]
    section_counts: dict[str, int]
    projects: list[SessionFacetOut]
    backends: list[SessionFacetOut]
    next_cursor: str | None = None
    indexing: int = 0


class SessionDetailOut(BaseModel):
    session: SessionOut


class CreateSessionOut(BaseModel):
    ok: bool
    reason: str | None = None
    session: SessionOut | None = None


class SessionMutationOut(CommandResult):
    """The ``{ok, reason}`` lifecycle envelope plus the mutated session view
    (``None`` on a structured refusal)."""

    session: SessionOut | None = None


class CacheHeartbeatsOut(BaseModel):
    ok: bool
    heartbeats: list[dict]


class CacheHeartbeatStartOut(BaseModel):
    ok: bool
    heartbeat: dict


class CacheHeartbeatStopOut(BaseModel):
    ok: bool
    stopped: int


class MessagesOut(BaseModel):
    messages: list[dict]


class TimelineOut(BaseModel):
    items: list[dict]
    next_cursor: str | None = None
    generated_at: str
    coverage: dict
    context_fill: dict
    context_economics: dict
    reason: dict | None = None


class CostEstimate(BaseModel):
    known: bool
    model_priced: str | None = None
    reason: str | None = None
    currency: str
    usd_total: float | None = None
    usd_input: float | None = None
    usd_output: float | None = None
    usd_cache_write: float | None = None
    usd_cache_read: float | None = None
    rates: dict | None = None


class UsageOut(BaseModel):
    session_id: str
    model: str | None = None
    tokens: TokenTotals
    cost: CostEstimate
    provider_cost: dict
    usage_state: Literal["pending", "partial", "recorded", "unavailable"]
    usage_reason: Literal["in_flight", "incomplete_coverage", "no_counters"] | None = None


class InstructionsOut(BaseModel):
    ok: bool
    task_id: str
    assignment_id: str | None = None
    session: SessionOut | None = None


class StopOut(BaseModel):
    ok: bool
    cancelled: bool
    task_id: str | None = None


class CompactOut(BaseModel):
    ok: bool
    output: str
    errors: list
    queued: bool | None = None
    task_id: str | None = None
    status: str | None = None


class UploadOut(BaseModel):
    ok: bool
    filename: str
    size: int
    path: str
    delivery: str
    task_id: str | None = None
    instruction: str | None = None
    staged_file: dict | None = None


class InspectOut(BaseModel):
    """Arbitrary node-inspector payload — shape is backend-defined, so extra
    keys pass through untouched."""

    model_config = ConfigDict(extra="allow")


async def _write_session_flag(fn: Callable[[], CommandResultRecord]) -> CommandResultRecord:
    """Run one keep/effort store write off the event loop, in the session
    metadata write pool. A cancelled request keeps its slot until ``fn`` returns."""

    def serialized() -> CommandResultRecord:
        with _SESSION_FLAG_LOCK:
            return fn()

    try:
        return await run_bounded_async(_METADATA_WRITE_SLOTS, "session write", serialized)
    except CapacityError as err:
        raise core._turn_queue_http(err) from None


def _upload_limit() -> tuple[int, int]:
    """``(upload_max_mb, request body cap in bytes)``; 0 means unlimited."""
    from config import config as cfg

    max_mb: int = getattr(cfg.telegram, "upload_max_mb", 0)
    if max_mb <= 0:
        return 0, 0
    return max_mb, max_mb * 1024 * 1024 + _UPLOAD_ENVELOPE_BYTES


def _form_error(kind: str, field: str, message: str) -> RequestValidationError:
    return RequestValidationError(
        [{"type": kind, "loc": ("body", field), "msg": message, "input": None}]
    )


async def _read_upload_form(request: Request) -> FormData:
    """Parse one file and its instruction while the bytes are counted and timed.
    File data over 1 MiB spools to the temp directory, never to the heap."""
    max_mb, cap = _upload_limit()
    too_large = core._upload_error(413, "file_too_large", f"Over the {max_mb} MB limit")
    declared: str = request.headers.get("content-length", "")
    if cap and declared.isdigit() and int(declared) > cap:
        raise too_large
    media_type: str = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    if media_type != "multipart/form-data":
        # Never parse anything else: the urlencoded parser buffers without limit.
        raise _form_error("missing", "file", "Field required")
    limited = Request(
        request.scope,
        capped_receive(
            request.receive, cap, idle_sec=_UPLOAD_IDLE_SEC, total_sec=_UPLOAD_READ_TOTAL_SEC
        ),
    )
    try:
        return await limited.form(max_files=1, max_fields=4)
    except BodyTooLarge:
        raise too_large from None
    except BodyReadTimeout:
        raise core._upload_error(408, "body_read_timeout") from None
    except OSError as exc:
        logger.error("event=web_upload_spool_failed error=%s", exc)
        raise core._upload_error(
            503, "upload_staging_unavailable", "Gateway could not buffer the file."
        ) from exc
    except ClientDisconnect:
        raise HTTPException(status_code=400, detail="There was an error parsing the body") from None


async def _receive_upload(
    orchestrator: Any, session_id: str, request: Request
) -> tuple[Any, FormData, FormFile, str | None]:
    """The session and the validated form. The caller closes the form."""
    session = await asyncio.to_thread(core._session_for_turn, orchestrator, session_id)
    if session is None:
        raise core._upload_error(404, "session_not_found")
    if not session.repo_path:
        raise core._upload_error(400, "no_repo_path")
    form = await _read_upload_form(request)
    try:
        file = form.get("file")
        instruction = form.get("instruction")
        if file is None:
            raise _form_error("missing", "file", "Field required")
        if not isinstance(file, FormFile):
            raise _form_error("value_error", "file", "Value error, Expected UploadFile")
        if instruction is not None and not isinstance(instruction, str):
            raise _form_error("string_type", "instruction", "Input should be a valid string")
    except BaseException:
        await form.close()
        raise
    return session, form, file, instruction


async def _store_then_close(
    orchestrator: Any,
    session: Any,
    form: FormData,
    file: FormFile,
    instruction: str | None,
    source: str,
) -> dict[str, Any]:
    try:
        return await core._store_session_upload(
            orchestrator,
            session,
            file.filename or "upload",
            file.file,
            instruction=instruction,
            source=source,
        )
    finally:
        await form.close()


def build_router(
    orchestrator: Any,
    *,
    require_auth: Callable[..., Any],
    idem_put: Callable[..., Any],
    idem_guard: Callable[..., Any],
    idem_guard_async: Callable[..., Any],
) -> APIRouter:
    router = APIRouter(dependencies=[Depends(require_auth)])

    def session_entries(request: Request, db: Any, read: SessionListRead) -> list[dict[str, Any]]:
        """Serialize a bounded read as session views, with titles for the dashboard only."""
        # [A83] Reason evidence remains on the batched read path.
        views = orchestrator.session_service.list_views(db=db, read_result=read)
        sessions = [v.to_dict() for v in views]
        if db is not None and read.source == "database" and core._owner_or_agent_itself(request):
            editable = os.getenv("SESSION_METADATA_ENABLED") == "1"
            metadata = display_metadata(db, [v.session_id for v in views])
            for entry in sessions:
                navigation = metadata.get(entry["session_id"])
                if editable or navigation:
                    entry["navigation_metadata"] = {
                        **(
                            navigation
                            or {
                                "title": None,
                                "summary": None,
                                "manual": False,
                                "kind": "missing",
                            }
                        ),
                        "editable": editable,
                    }
        return sessions

    @router.get(
        "/api/sessions",
        responses={
            200: {
                "model": SessionListOut,
                "description": "Known sessions, most-recent first. read_state marks JSON fallback or skipped malformed rows; these do not establish a current complete inventory.",
            },
            429: {"description": "Concurrent sessions-read limit reached (sessions_busy)."},
            503: {"description": "Session read unavailable (sessions_unavailable)."},
        },
    )
    def api_sessions(
        request: Request,
        limit: int = Query(200, ge=1, le=1000),
        keep_pinned: bool | None = Query(default=None),
        app_runs: bool = Query(default=False),
    ) -> JSONResponse:
        if not _SESSIONS_READ_SLOTS.acquire(blocking=False):
            raise HTTPException(status_code=429, detail="sessions_busy")
        try:
            try:
                db = core._db()
                with db.read_snapshot() if db is not None else nullcontext():
                    read = orchestrator.session_service.store.read_summaries(
                        limit=limit, keep_pinned=keep_pinned, app_runs=app_runs
                    )
                    sessions = session_entries(request, db, read)
            except Exception as e:
                logger.warning("control_api_sessions_failed err=%s", e)
                raise HTTPException(status_code=503, detail="sessions_unavailable") from None
            from config import config
            from src.control import controller_state

            fallback: bool = read.source == "json" and (
                config.mesh.shadow_write or controller_state.active() is not None
            )
            if fallback or read.partial:
                return JSONResponse(
                    {"sessions": sessions, "read_state": "partial" if read.partial else "fallback"}
                )
            return JSONResponse({"sessions": sessions})
        finally:
            _SESSIONS_READ_SLOTS.release()

    @router.get(
        "/api/sessions/search",
        responses={
            200: {
                "model": SessionSearchOut,
                "description": "One page over the complete session history. Text matches every term, best match first; without text, sessions are ordered by section and last activity. Filters are a union. `counts` ignore `status`, so each filter shows what it adds; `indexing` above zero means that some prompt previews are still unread and the request can be repeated. Titles and summaries are searched only for the dashboard credential.",
            },
            422: {"description": "Invalid filter, limit or cursor (invalid_cursor)."},
            429: {"description": "Concurrent search limit reached (session_search_busy)."},
            503: {"description": "Session search unavailable (session_search_unavailable)."},
        },
    )
    def api_search_sessions(
        request: Request,
        q: str = Query(default="", max_length=MAX_QUERY_CHARS),
        status: list[SessionFilter] = Query(default_factory=list, max_length=5),
        project: str | None = Query(default=None, min_length=1, max_length=255),
        backend: str | None = Query(default=None, min_length=1, max_length=64),
        limit: int = Query(50, ge=1, le=100),
        cursor: str | None = Query(default=None, min_length=1, max_length=1024),
        app_runs: bool = Query(default=False),
    ) -> JSONResponse:
        if not _SEARCH_READ_SLOTS.acquire(blocking=False):
            raise HTTPException(status_code=429, detail="session_search_busy")
        try:
            db = core._db()
            if db is None:
                raise HTTPException(status_code=503, detail="session_search_unavailable")
            page = search_sessions(
                db,
                SessionQuery(
                    text=q,
                    filters=frozenset(status),
                    project=project,
                    backend=backend,
                    limit=limit,
                    cursor=cursor,
                    navigation=core._owner_or_agent_itself(request),
                    app_runs=app_runs,
                ),
            )
            with db.read_snapshot():
                read = orchestrator.session_service.store.read_summaries(
                    limit=limit, session_ids=page.ids
                )
                if read.source != "database":
                    raise HTTPException(status_code=503, detail="session_search_unavailable")
                entries = {e["session_id"]: e for e in session_entries(request, db, read)}
            return JSONResponse(
                {
                    **page.model_dump(exclude={"ids", "sections"}),
                    "sessions": [
                        {**entries[sid], "section": page.sections[sid]}
                        for sid in page.ids
                        if sid in entries
                    ],
                }
            )
        except InvalidCursorError:
            raise HTTPException(status_code=422, detail="invalid_cursor") from None
        except (sqlite3.Error, BackingStoreError) as e:
            logger.warning("control_api_session_search_failed err=%s", e)
            raise HTTPException(status_code=503, detail="session_search_unavailable") from None
        finally:
            _SEARCH_READ_SLOTS.release()

    @router.get(
        "/api/sessions/{session_id}",
        responses={
            200: {"model": SessionDetailOut, "description": "One session, whatever its age."},
            404: {"description": "Unknown session (session_not_found)."},
            429: {"description": "Concurrent sessions-read limit reached (sessions_busy)."},
            503: {"description": "Session read unavailable (sessions_unavailable)."},
        },
    )
    def api_session(
        request: Request, session_id: str = Path(min_length=1, max_length=_ID_STR_MAX)
    ) -> JSONResponse:
        if not _SESSIONS_READ_SLOTS.acquire(blocking=False):
            raise HTTPException(status_code=429, detail="sessions_busy")
        try:
            db = core._db()
            with db.read_snapshot() if db is not None else nullcontext():
                read = orchestrator.session_service.store.read_summaries(
                    limit=1, session_ids=[session_id]
                )
                entries = session_entries(request, db, read)
        except (sqlite3.Error, BackingStoreError) as e:
            logger.warning("control_api_session_failed err=%s", e)
            raise HTTPException(status_code=503, detail="sessions_unavailable") from None
        finally:
            _SESSIONS_READ_SLOTS.release()
        if not entries:
            if read.partial or (db is not None and read.source != "database"):
                raise HTTPException(status_code=503, detail="sessions_unavailable")
            raise HTTPException(status_code=404, detail="session_not_found")
        return JSONResponse({"session": entries[0]})

    @router.post(
        "/api/sessions/{session_id}/navigation-metadata",
        responses={
            200: {"model": CommandResult, "description": "Navigation metadata change committed."},
            413: {"description": "Request exceeds 1024 bytes."},
            429: {"description": "Concurrent navigation metadata write limit reached."},
            503: {"description": "Controller metadata store unavailable."},
        },
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {"schema": NavigationMetadataChange.model_json_schema()},
                },
            }
        },
    )
    async def api_update_navigation_metadata(
        request: Request,
        session_id: str = Path(min_length=1, max_length=_ID_STR_MAX),
    ) -> JSONResponse:
        if not core._owner_or_agent_itself(request):
            raise HTTPException(status_code=403, detail="dashboard_credential_required")
        if os.getenv("SESSION_METADATA_ENABLED") != "1":
            raise HTTPException(status_code=404, detail="navigation_metadata_disabled")
        if not _METADATA_WRITE_SLOTS.acquire(blocking=False):
            raise HTTPException(status_code=429, detail="navigation_metadata_busy")

        def mutate(command: NavigationMetadataChange) -> bool:
            try:
                db = core._db()
                if db is None:
                    raise HTTPException(status_code=503, detail="navigation_metadata_unavailable")
                return update_metadata(
                    db,
                    session_id,
                    title=command.title,
                    regenerate=command.action == "regenerate",
                )
            except (BackingStoreError, sqlite3.Error):
                raise HTTPException(
                    status_code=503, detail="navigation_metadata_unavailable"
                ) from None
            finally:
                _METADATA_WRITE_SLOTS.release()

        dispatched = False
        try:
            raw = bytearray()
            async with asyncio.timeout(3):
                async for chunk in request.stream():
                    if len(raw) + len(chunk) > 1024:
                        raise HTTPException(status_code=413, detail="payload_too_large")
                    raw.extend(chunk)
            try:
                command = NavigationMetadataChange.model_validate_json(raw)
            except ValueError:
                raise HTTPException(status_code=422, detail="invalid_navigation_metadata") from None
            if command.title is not None and (
                command.action != "rename" or not valid_display_text(command.title, 60)
            ):
                raise HTTPException(status_code=422, detail="invalid_navigation_title")
            work = asyncio.get_running_loop().run_in_executor(None, mutate, command)
            dispatched = True
            if not await asyncio.shield(work):
                raise HTTPException(status_code=404, detail="session_not_found")
            return JSONResponse({"ok": True})
        except TimeoutError:
            raise HTTPException(
                status_code=408, detail="navigation_metadata_body_timeout"
            ) from None
        except ClientDisconnect:
            raise HTTPException(
                status_code=400, detail="navigation_metadata_body_incomplete"
            ) from None
        finally:
            if not dispatched:
                _METADATA_WRITE_SLOTS.release()

    @router.get(
        "/api/cache-heartbeats",
        responses={
            200: {"model": CacheHeartbeatsOut, "description": "Active cache-keepalive heartbeats."}
        },
    )
    def api_cache_heartbeats(
        session_id: str | None = Query(default=None, max_length=_ID_STR_MAX),
        limit: int = Query(100, ge=1, le=500),
    ) -> JSONResponse:
        db = core._db()
        if db is None:
            raise HTTPException(status_code=503, detail={"ok": False, "reason": "db_unavailable"})
        return JSONResponse(
            {
                "ok": True,
                "heartbeats": db.list_cache_heartbeats(session_id=session_id, limit=limit),
            }
        )

    @router.post(
        "/api/sessions/{session_id}/cache-heartbeat",
        responses={
            200: {
                "model": CacheHeartbeatStartOut,
                "description": "Cache-keepalive heartbeat started.",
            }
        },
    )
    def api_enable_cache_heartbeat(session_id: str, body: CacheHeartbeatBody) -> JSONResponse:
        db = core._db()
        if db is None:
            raise HTTPException(status_code=503, detail={"ok": False, "reason": "db_unavailable"})
        session = orchestrator.session_store.get(session_id)
        if session is None:
            raise HTTPException(
                status_code=404, detail={"ok": False, "reason": "session_not_found"}
            )
        expires_at = None
        if body.duration_sec:
            from datetime import datetime, timedelta

            expires_at = (datetime.now(UTC) + timedelta(seconds=body.duration_sec)).isoformat()
        hb = db.ensure_cache_heartbeat_owner(
            session_id,
            reason="manual",
            owner_type="operator",
            owner_id="manual",
            expected_runtime_sec=body.duration_sec,
            expires_at=expires_at,
            max_beats=body.max_beats,
        )
        if hb is None:
            raise HTTPException(
                status_code=409, detail={"ok": False, "reason": "cache_heartbeat_not_enabled"}
            )
        return JSONResponse({"ok": True, "heartbeat": hb})

    @router.delete(
        "/api/sessions/{session_id}/cache-heartbeat",
        responses={
            200: {
                "model": CacheHeartbeatStopOut,
                "description": "Cache-keepalive heartbeat(s) stopped.",
            }
        },
    )
    def api_stop_cache_heartbeat(session_id: str) -> JSONResponse:
        db = core._db()
        if db is None:
            raise HTTPException(status_code=503, detail={"ok": False, "reason": "db_unavailable"})
        changed = 0
        for hb in db.list_cache_heartbeats(session_id=session_id, limit=20):
            if str(hb.get("status") or "") in {"observe_only", "active"}:
                changed += (
                    1
                    if db.stop_cache_heartbeat(str(hb.get("id") or ""), "operator_disabled")
                    else 0
                )
        return JSONResponse({"ok": True, "stopped": changed})

    @router.get(
        "/api/sessions/{session_id}/messages",
        responses={
            200: {"model": MessagesOut, "description": "Transcript messages for the session."},
            503: {"description": "Transcript read at capacity or retained history unavailable."},
        },
    )
    def api_session_messages(
        session_id: str,
        limit: int = Query(200, ge=1, le=1000),
    ) -> JSONResponse:
        """The session's real conversation, from the session record's task_history
        (src.control.transcript) — full per-turn user_message → result_summary,
        oldest→newest. 404 only on a path-traversal escape; a session with no turns
        yet returns ``{"messages": []}`` (a real empty conversation)."""
        from src.control import transcript as _transcript

        if not _TRANSCRIPT_READ_SLOTS.acquire(blocking=False):
            raise HTTPException(status_code=503, detail={"ok": False, "reason": "read_at_capacity"})
        try:
            turns = _transcript.get_transcript(
                core._results_dir(), core._sessions_dir(), session_id, limit=limit
            )
            if turns is None:
                raise HTTPException(status_code=404, detail="not_found")
            return JSONResponse({"messages": turns})
        except _transcript.TranscriptRecoveryUnavailable:
            raise HTTPException(
                status_code=503, detail={"ok": False, "reason": "transcript_recovery_unavailable"}
            ) from None
        finally:
            _TRANSCRIPT_READ_SLOTS.release()

    @router.get(
        "/api/sessions/{session_id}/timeline",
        responses={
            200: {
                "model": TimelineOut,
                "description": "Paginated session timeline with coverage/context-fill.",
            }
        },
    )
    def api_session_timeline(
        session_id: str = Path(min_length=1, max_length=_ID_STR_MAX),
        limit: int = Query(50, ge=1, le=200),
        cursor: str | None = Query(default=None, max_length=64),
    ) -> JSONResponse:
        """Durable, bounded session activity timeline.

        Service boundary checklist:
        - concurrency: four shared usage/timeline slots through serialization;
          at N=100 four execute, the rest receive 429.
        - memory: per-source reads are capped, endpoint limit is 1..200.
        - request size: path id plus bounded query params only.
        - timeout/degraded: shared ten-second cooperative SQLite budget;
          native IO/socket deadline deferral remains in CONTEXT.md. DB/telemetry
          failures degrade through coverage fields, not fabricated states.
        - malformed input: bad cursors normalize to the first page.
        - backing resources: unavailable DB returns empty durable response with
          unavailable coverage.
        """
        if not _USAGE_READ_SLOTS.acquire(blocking=False):
            raise HTTPException(status_code=429, detail="session_timeline_busy")
        try:
            db = core._db()
            with db.read_snapshot() if db is not None else nullcontext():
                session = orchestrator.session_service.store.get(session_id)
                session_row = core._session_payload(session) if session is not None else None
                # [A83] Derive the session's secondary reason on the read path (batched;
                # zero reads for BUSY/terminal — never on a timer, #145/#147) and attach
                # it to the timeline head + response.
                session_reason = None
                if db is not None and session is not None:
                    try:
                        from src.core.session_reason import derive_session_reasons

                        derived = derive_session_reasons(db, [session]).get(session_id)
                        session_reason = derived.to_dict() if derived is not None else None
                    except Exception as e:
                        logger.warning("control_api_timeline_reason_failed err=%s", e)
                from src.control.session_timeline import build_session_timeline

                response = build_session_timeline(
                    db=db,
                    telemetry_store=core._telemetry_store(),
                    session_id=session_id,
                    session_row=session_row,
                    session_reason=session_reason,
                    limit=limit,
                    cursor=cursor,
                )
                return JSONResponse(response.model_dump(mode="json"))
        except sqlite3.Error:
            raise HTTPException(status_code=503, detail="session_timeline_unavailable") from None
        finally:
            _USAGE_READ_SLOTS.release()

    @router.get(
        "/api/sessions/{session_id}/usage",
        responses={
            200: {
                "model": UsageOut,
                "description": "Token totals, availability and USD cost estimate for the session.",
            },
            429: {"description": "Concurrent usage-read limit reached."},
            503: {"description": "Usage store unavailable."},
        },
    )
    def api_session_usage(
        session_id: str = Path(min_length=1, max_length=_ID_STR_MAX),
    ) -> JSONResponse:
        """Per-session token totals + approximate USD cost.

        Aggregates authoritative per-request token columns (llm_model_requests,
        de-duplicated) via the existing batched query — so it is inherently
        backfilled for any session with recorded telemetry (no N+1). Cost is
        estimated honestly: an un-priceable model yields ``cost.known=false`` +
        a reason, never a fabricated number.

        Four concurrent reads, a shared ten-second cooperative SQLite budget,
        constant-size aggregates/response and no request body. At N=100 only
        four reads execute; malformed paths cannot alter parameterized SQL.
        Backing-store failure returns 503, saturation 429. Native IO/socket
        deadlines retain the existing read-boundary deferral in CONTEXT.md.
        """
        from src.services.pricing import TokenTotals, estimate_cost

        if not _USAGE_READ_SLOTS.acquire(blocking=False):
            raise HTTPException(status_code=429, detail="session_usage_busy")
        try:
            try:
                db = core._db()
                if db is None:
                    raise RuntimeError("usage store unavailable")
                with db.read_snapshot():
                    raw = db.get_session_token_totals([session_id]).get(session_id, {})
                    provider_cost = db.session_provider_cost(session_id)
                    active = session_id in db.live_task_sessions([session_id])
                    incomplete = (
                        bool(raw) and not active and db.session_usage_incomplete(session_id)
                    )
                    session = orchestrator.session_service.store.get(session_id)
                    view = core._session_payload(session) if session is not None else None
            except Exception as e:
                logger.warning("session_usage_totals_failed session_id=%s err=%s", session_id, e)
                raise HTTPException(status_code=503, detail="session_usage_unavailable") from None
            model = (view.get("model") or view.get("default_model")) if view else None
            state = (
                ("partial" if active or incomplete else "recorded")
                if raw
                else ("pending" if active else "unavailable")
            )
            reason = (
                "in_flight"
                if active
                else ("incomplete_coverage" if incomplete else "no_counters" if not raw else None)
            )
            totals = TokenTotals(
                input=int(raw.get("input", 0) or 0),
                output=int(raw.get("output", 0) or 0),
                cache_read=int(raw.get("cache_read", 0) or 0),
                cache_creation=int(raw.get("cache_creation", 0) or 0),
            )
            totals.total = totals.input + totals.output + totals.cache_read + totals.cache_creation
            cost = estimate_cost(model if raw else None, totals)
            return JSONResponse(
                {
                    "session_id": session_id,
                    "model": model,
                    "usage_state": state,
                    "usage_reason": reason,
                    "tokens": totals.model_dump(),
                    "cost": cost.model_dump(),
                    "provider_cost": provider_cost,
                }
            )
        finally:
            _USAGE_READ_SLOTS.release()

    # [A82 Stage 8b] Single admission authority: an enrolled session turn goes
    # through core._submit_managed_instruction (the SAME authority as POST
    # /api/sessions/{id}/turn-requests). This route keeps its own
    # 200 {ok, task_id, session} envelope and the fields only it carries
    # (target_files / case_id / upload_attachment + the PRINCIPAL_HEADER
    # automation label). The legacy (BUSY) non-enrolled execution branch was
    # deleted at the convergence cutoff — a non-enrolled session turn is refused.
    @router.post(
        "/api/instructions",
        responses={
            200: {
                "model": InstructionsOut,
                "description": "Instruction accepted; a turn task was enqueued.",
            }
        },
    )
    async def api_instructions(
        body: InstructionBody,
        request: Request,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        principal: str | None = Header(default=None, alias=PRINCIPAL_HEADER),
    ) -> JSONResponse:
        """Submit an instruction. With session_id it mirrors the Telegram session
        path (session → BUSY, source=web_session); otherwise a one-off."""
        # The task-harness Level-3 admission gate (orchestrator._enqueue_task)
        # RAISES `HarnessAdmissionBlocked` rather than returning a task_id, so a
        # blocked task can never be mistaken for an accepted one. Translate it to a
        # clean 409 here (not an opaque 500) and, crucially, undo the optimistic
        # BUSY write on the session so it is not stranded with no in-flight task.
        from src.control.turn_queue import TurnQueueError
        from src.orchestrator import HarnessAdmissionBlocked

        if body.expected_deliverable is not None and (
            not body.expected_deliverable.strip()
            or not body.case_id
            or not body.session_id
            or not body.requester_session_id
            or body.parent_flow_run_id
            or (principal or "").strip().lower() != core.AUTOMATION_PRINCIPAL
        ):
            raise HTTPException(status_code=422, detail="delegation_requires_manager_case_dispatch")

        if body.expected_deliverable is not None:
            from config import config
            from src.control.db import runtime_flag_enabled

            if not await run_in_threadpool(runtime_flag_enabled, "DELEGATED_ASSIGNMENTS_ENABLED"):
                raise HTTPException(
                    status_code=503, detail="delegated_assignment_admission_disabled"
                )
            interval = int(getattr(config.mesh, "case_continuation_tick_interval_sec", 30) or 0)
            if (
                config.mesh.jobs_read_mode != "controller"
                or not config.mesh.enabled
                or interval <= 0
            ):
                raise HTTPException(
                    status_code=503,
                    detail="assignment_requires_shared_controller_and_wake_dispatcher",
                )

        caller = core._caller(request)
        if not core._speaks_for_owner(request):
            # A message that is not the owner's is never shown or treated as theirs.
            principal = core.AUTOMATION_PRINCIPAL
        if caller is not None and caller.kind == "agent":
            if body.requester_session_id and body.requester_session_id != caller.id:
                raise HTTPException(
                    status_code=403, detail={"ok": False, "reason": "requester_is_not_the_caller"}
                )
        protected_actor_identity: str | None = None
        if body.case_id:
            from src.control.db import get_db

            db = get_db()
            if db is None:
                raise HTTPException(status_code=503, detail="Case authority store unavailable")
            case = await asyncio.to_thread(db.get_flow_run, body.case_id)
            if case is not None and case.get("protected_case"):
                capability = getattr(request.state, "case_capability", None)
                if (
                    capability is None
                    or capability.case_id != body.case_id
                    or capability.role != "manager"
                    or "dispatch" not in capability.actions
                    or not body.session_id
                    or not body.requester_session_id
                    or capability.session_id != body.requester_session_id
                    or not body.expected_deliverable
                    or body.parent_flow_run_id
                    or (principal or "").strip().lower() != core.AUTOMATION_PRINCIPAL
                    or not idempotency_key
                    or len(idempotency_key) > 256
                ):
                    raise HTTPException(
                        status_code=403,
                        detail="Protected Case dispatch requires a scoped Manager assignment and idempotency key",
                    )
                protected_actor_identity = capability.principal_id
        elif body.session_id:
            session = await asyncio.to_thread(
                orchestrator.session_service.store.get, body.session_id
            )
            authorization = request.headers.get("authorization", "")
            owner_actor = core._web_owner_actor_identity(authorization)
            if (
                owner_actor is not None
                and session is not None
                and session.case_role == "manager"
                and (principal or "").strip().lower() != core.AUTOMATION_PRINCIPAL
            ):
                protected_actor_identity = owner_actor

        # Durable assignments replay from the admission ledger, including
        # validation of the original payload and the surviving assignment id.
        cached_key = None if body.expected_deliverable is not None else idempotency_key
        async with idem_guard_async("instructions", cached_key) as cached:
            if cached is not None:
                return JSONResponse(cached)

            session = None
            if body.session_id:
                session = await asyncio.to_thread(
                    core._session_for_turn, orchestrator, body.session_id
                )
                if session is None:
                    raise HTTPException(status_code=404, detail="session_not_found")
                if await core._session_turn_queue_enrolled(session.session_id):
                    # [A82 Stage 4a] Enrolled ⇒ managed admission. Acceptance is
                    # durable before this returns and does NOT write BUSY /
                    # last_user_message / last_task_id (queued is not busy).
                    task_id = await core._submit_managed_instruction(
                        orchestrator,
                        body,
                        session,
                        idempotency_key,
                        principal,
                        protected_actor_identity=protected_actor_identity,
                    )
                    session = (
                        await asyncio.to_thread(
                            orchestrator.session_service.store.get, session.session_id
                        )
                        or session
                    )
                    resp = {
                        "ok": True,
                        "task_id": str(task_id),
                        "session": await asyncio.to_thread(
                            core._session_payload, session, with_queue=True
                        ),
                    }
                    if body.expected_deliverable is not None:
                        resp["assignment_id"] = str(task_id)
                    idem_put("instructions", cached_key, resp)
                    return JSONResponse(resp)
                # [A82 Stage 8b] Legacy session execution is retired at the
                # convergence cutoff: a non-enrolled session turn has no pathway
                # (its turns could only fail), so refuse with a typed 409 before
                # any side effect. The old optimistic-BUSY legacy branch that used
                # to follow was deleted here — in production it was already
                # unreachable (this refusal always fired first).
                try:
                    orchestrator.refuse_unenrolled_session_turn(session.session_id, enrolled=False)
                except TurnQueueError as err:
                    raise core._turn_queue_http(err)
            else:
                try:
                    task_id = await orchestrator.submit_instruction(
                        description=body.description,
                        cwd=body.cwd,
                        target_files=body.target_files,
                        source="web_oneoff",
                        parent_flow_run_id=body.parent_flow_run_id,
                        join_case_id=body.case_id,
                        extra_metadata=core._instruction_extra_metadata(body),
                    )
                except HarnessAdmissionBlocked as blocked:
                    raise core._harness_blocked_http(blocked)

            # Only the one-off path gets here: it has no session.
            resp = {"ok": True, "task_id": task_id, "session": None}
            idem_put("instructions", cached_key, resp)
            return JSONResponse(resp)

    @router.post(
        "/api/sessions",
        responses={
            200: {
                "model": CreateSessionOut,
                "description": "The created/continued session, wrapped in the command envelope.",
            }
        },
    )
    def api_create_session(
        body: CreateSessionBody,
        request: Request,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> JSONResponse:
        if body.case_id:
            from src.control.db import get_db

            db = get_db()
            if db is None:
                raise HTTPException(status_code=503, detail="Case authority store unavailable")
            case = db.get_flow_run(body.case_id)
            if case is not None and case.get("protected_case"):
                capability = getattr(request.state, "case_capability", None)
                if (
                    capability is None
                    or capability.case_id != body.case_id
                    or capability.role != "manager"
                    or "dispatch" not in capability.actions
                ):
                    raise HTTPException(
                        status_code=403,
                        detail="Protected worker session creation requires Manager dispatch authority",
                    )
        key = request_keys.request_key("session", request, idempotency_key, body)
        # The lock makes a concurrent repeat wait; the stored key is what answers it.
        with idem_guard("create_session", request_keys.lock_name(key)):
            from src.control.session_node_resolver import resolve_unpinned_session_node
            from src.core.interfaces import SessionOrigin

            node_id = (
                body.node_id
                or resolve_unpinned_session_node(
                    backend=body.backend,
                    repo_path=body.repo_path,
                )
                or "__local__"
            )

            session_id: str | None = None
            if key is not None:
                # Chosen before the insert, so that a repeat can find the session.
                session_id = uuid.uuid4().hex[:12]
                stored = request_keys.reserve(key, session_id)
                if stored is not None:
                    return _repeat_create_session(key, stored)

            result = orchestrator.session_service.create_session(
                backend=body.backend,
                repo_path=body.repo_path,
                model=body.model,
                node_id=node_id,
                origin=SessionOrigin(channel="web", kind="user"),
                role_boot=body.role_boot,
                continued_from=body.continued_from,
                bind_chat=False,
                session_id=session_id,
            )
            env = core._command_envelope(result)
            if not result.ok:
                if key is not None and result.reason in request_keys.NOTHING_CHANGED:
                    request_keys.release(key)
                raise HTTPException(status_code=_REASON_STATUS.get(result.reason, 400), detail=env)
            if key is not None:
                request_keys.complete(key, env)
            return JSONResponse(env)

    def _repeat_create_session(key: RequestKey, stored: RequestKeyRecord) -> JSONResponse:
        """The stored answer; for a reservation left unfinished, the session if it was
        made. Never a second create."""
        if stored.state == "completed":
            return JSONResponse(stored.answer)
        try:
            session = orchestrator.session_service.store.get(str(stored.resource_id), strict=True)
        except BackingStoreError as exc:
            raise request_keys.store_unavailable() from exc
        if session is None:
            raise request_keys.unfinished()
        env = core._command_envelope(CommandResultRecord(True, session=session))
        request_keys.complete(key, env)
        return JSONResponse(env)

    # REVISIT (2026-10-05): no caller; the web origin only echoes - validate what it is for.
    @router.post(
        "/api/sessions/{session_id}/bind",
        responses={
            200: {
                "model": SessionMutationOut,
                "description": "Session bound; returns the updated session view.",
            }
        },
    )
    def api_bind_session(session_id: str, body: BindBody) -> JSONResponse:
        if body.chat_id is None:
            # Web has no chat binding today; verify the session exists and echo it.
            session = orchestrator.session_service.store.get(session_id)
            if session is None:
                raise HTTPException(status_code=404, detail="session_not_found")
            return JSONResponse(
                {"ok": True, "reason": "", "session": core._session_payload(session)}
            )
        result = orchestrator.session_service.bind_active(body.chat_id, session_id)
        env = core._command_envelope(result)
        if not result.ok:
            raise HTTPException(status_code=_REASON_STATUS.get(result.reason, 400), detail=env)
        return JSONResponse(env)

    @router.post(
        "/api/sessions/{session_id}/stop",
        responses={
            200: {"model": StopOut, "description": "Active turn cancel requested (if any)."}
        },
    )
    async def api_stop_session(session_id: str) -> JSONResponse:
        from src.control.turn_admission import run_turn_mutation_async
        from src.control.turn_queue import TurnQueueError

        if len(session_id) > 128:
            raise HTTPException(status_code=400, detail="invalid_session_id")

        async def stop() -> JSONResponse:
            try:
                # Keep the permit until the actual DB/nudge work finishes, even
                # if the HTTP waiter disconnects. Reuse queue mutation admission.
                stopped = await run_turn_mutation_async(lambda: _stop_managed(session_id))
            except TurnQueueError as err:
                raise core._turn_queue_http(err)
            if isinstance(stopped, JSONResponse):
                return stopped
            # Legacy: ``_cancel_task_off_loop`` keeps the asyncio state on the loop.
            cancelled = False
            if stopped:
                cancelled = bool(await orchestrator._cancel_task_off_loop(stopped))
                if cancelled:
                    # Status write lives on the service (parity with Telegram /session_cancel).
                    await asyncio.to_thread(orchestrator.session_service.mark_cancelled, session_id)
            return JSONResponse({"ok": True, "cancelled": cancelled, "task_id": stopped})

        # A requested cancel is followed by its status write, waiter or not.
        return await asyncio.shield(stop())

    def _stop_managed(session_id: str) -> JSONResponse | str:
        """The answer for an enrolled session, else the legacy task id to cancel."""
        session = orchestrator.session_service.store.get(session_id)
        if session is None:
            raise HTTPException(status_code=404, detail="session_not_found")
        # [A82 Stage 4b] Enrolled: stop = cancel the turn owning the ACTIVE slot
        # (ledger truth, never last_task_id); the turn row, not a whole-session
        # CANCELLED save, is the truth. None ⇒ legacy (unchanged below).
        from src.control.turn_queue import TurnQueueError

        stop_managed = getattr(orchestrator, "stop_managed_session_turn", None)
        try:
            # [A82 Stage 6] "Stop active" = a PERSISTENT operator queue pause,
            # committed BEFORE the cancel (freeing the slot can never launch the
            # next queued instruction), then cancel ONLY the active turn. Waiting
            # work stays visible and paused until the explicit resume route (a
            # new admission does not clear it — design §7). Same service as
            # Telegram's stop (``pause_queue=True``).
            managed = stop_managed(session, pause_queue=True) if callable(stop_managed) else None
        except TurnQueueError as err:
            raise core._turn_queue_http(err)
        if managed is not None:
            return JSONResponse({"ok": True, "cancelled": managed[0], "task_id": managed[1]})
        return session.last_task_id

    @router.post(
        "/api/sessions/{session_id}/compact",
        responses={200: {"model": CompactOut, "description": "Context compaction run or queued."}},
    )
    async def api_compact_session(session_id: str, request: Request) -> JSONResponse:
        session = await asyncio.to_thread(orchestrator.session_service.store.get, session_id)
        if session is None:
            raise HTTPException(status_code=404, detail="session_not_found")
        from src.control.turn_queue import TurnQueueError

        # [A82 Stage 4b] Idempotency-Key = the managed compaction's durable
        # operation id (only consulted for an enrolled session).
        idem = (request.headers.get("Idempotency-Key") or "").strip()[:256] or None
        try:
            options: dict[str, Any] = {"operation_id": idem} if idem else {}
            if not core._speaks_for_owner(request):
                options["for_owner"] = False
            result = await orchestrator.compact_session(session_id, **options)
        except TurnQueueError as err:
            raise core._turn_queue_http(err)
        body: dict[str, Any] = {
            "ok": bool(getattr(result, "success", False)),
            "output": getattr(result, "output", ""),
            "errors": list(getattr(result, "errors", []) or []),
        }
        managed = getattr(result, "parsed_output", None)
        if isinstance(managed, dict) and managed.get("managed"):
            body.update(
                {"queued": True, "task_id": managed.get("task_id"), "status": managed.get("status")}
            )
        return JSONResponse(body)

    @router.post(
        "/api/sessions/{session_id}/close",
        responses={
            200: {
                "model": SessionMutationOut,
                "description": "Session closed; returns the updated session view.",
            }
        },
    )
    async def api_close_session(session_id: str) -> JSONResponse:
        # backend.close may block (local backend) → off-thread, like Telegram.
        import asyncio

        result = await asyncio.to_thread(
            orchestrator.session_service.close_session,
            session_id,
            backends=getattr(orchestrator, "_backends", {}),
        )
        env = core._command_envelope(result)
        if not result.ok:
            raise HTTPException(status_code=_REASON_STATUS.get(result.reason, 400), detail=env)
        return JSONResponse(env)

    @router.post(
        "/api/sessions/{session_id}/restore",
        responses={
            200: {
                "model": SessionMutationOut,
                "description": "Session restored; returns the updated session view.",
            }
        },
    )
    def api_restore_session(session_id: str) -> JSONResponse:
        result = orchestrator.session_service.restore_session(session_id)
        env = core._command_envelope(result)
        if not result.ok:
            raise HTTPException(status_code=_REASON_STATUS.get(result.reason, 400), detail=env)
        return JSONResponse(env)

    @router.post(
        "/api/sessions/{session_id}/keep",
        responses={
            200: {
                "model": SessionMutationOut,
                "description": "Keep-pin updated; returns the updated session view.",
            }
        },
    )
    async def api_keep_session(session_id: str, request: Request) -> JSONResponse:
        """Set the operator keep marker and searchable note.

        This is not mesh affinity pinning. It only persists operator intent for
        later retrieval and survives close because it is ordinary session metadata.

        Service boundary checklist:
        - concurrency: store work runs off the event loop, one write at a time,
          with at most four admitted (429 beyond); last write wins.
        - memory/request size: 4096-byte cap applied as the body streams; note max
          4000 chars.
        - timeout: 5s body read; local store/DB persistence has no hard deadline.
        - malformed input: bad JSON/types return 422 with a stable reason.
        - backing resources: missing session returns 404; DB shadow-write failures
          follow existing SessionStore JSON-first persistence behavior.
        """
        raw = await request.body()  # capped by BodyCapMiddleware before this point
        try:
            body = KeepSessionBody.model_validate_json(raw)
        except Exception:
            raise HTTPException(
                status_code=422, detail={"ok": False, "reason": "invalid_keep_payload"}
            )
        result = await _write_session_flag(
            lambda: orchestrator.session_service.set_keep(
                session_id,
                keep_pinned=body.keep_pinned,
                keep_note=body.keep_note or "",
            )
        )
        env = core._command_envelope(result)
        if not result.ok:
            raise HTTPException(status_code=_REASON_STATUS.get(result.reason, 400), detail=env)
        return JSONResponse(env)

    @router.post(
        "/api/sessions/{session_id}/model",
        responses={
            200: {
                "model": SessionMutationOut,
                "description": "Session model updated; returns the updated session view.",
            }
        },
    )
    def api_set_model(session_id: str, body: ModelBody) -> JSONResponse:
        result = orchestrator.session_service.set_model(session_id, body.model)
        env = core._command_envelope(result)
        if not result.ok:
            raise HTTPException(status_code=_REASON_STATUS.get(result.reason, 400), detail=env)
        return JSONResponse(env)

    @router.post(
        "/api/sessions/{session_id}/effort",
        responses={
            200: {
                "model": SessionMutationOut,
                "description": "Session effort updated; returns the updated session view.",
            }
        },
    )
    async def api_set_effort(session_id: str, request: Request) -> JSONResponse:
        raw = await request.body()  # capped by BodyCapMiddleware before this point
        try:
            body = EffortBody.model_validate_json(raw)
        except Exception:
            raise HTTPException(status_code=422, detail={"ok": False, "reason": "invalid_effort"})
        result = await _write_session_flag(
            lambda: orchestrator.session_service.set_effort(session_id, body.effort)
        )
        env = core._command_envelope(result)
        if not result.ok:
            raise HTTPException(status_code=_REASON_STATUS.get(result.reason, 400), detail=env)
        return JSONResponse(env)

    # --- approvals (Move H) — durable approval gate -----------------------

    @router.post(
        "/api/sessions/{session_id}/upload",
        responses={
            200: {"model": UploadOut, "description": "File staged/delivered to the session."}
        },
        openapi_extra=_UPLOAD_OPENAPI,
    )
    async def api_upload_file(session_id: str, request: Request) -> JSONResponse:
        """Upload a file to the session's uploads/ directory.

        Local sessions write directly to session.repo_path/uploads/. Remote mesh
        sessions mirror Telegram caption semantics: staged files ride as task
        metadata so the owning worker pulls them before backend execution.

        The body is not a declared parameter so that authentication and admission
        run before any of it is read.

        Service boundary checklist:
        - concurrency: four uploads, held until the store work ends; 429 beyond.
        - memory: per upload, file data past 1 MiB spools to the temp directory;
          at most four 1 MiB form fields; under 32 MiB of heap at the worst.
        - request size: upload_max_mb plus framing, counted as received; 0 means
          unlimited, bounded then by the temp directory and the read deadline.
        - timeout: 15s without a byte or 600s in total for the body.
        - malformed input: the same 400/422 as a declared multipart body.
        - backing resources: an unwritable temp or staging directory is a 503.
        """
        if not _UPLOAD_SLOTS.acquire(blocking=False):
            raise HTTPException(
                status_code=429,
                detail={"ok": False, "reason": "concurrency_limit_reached"},
                headers={"Retry-After": "1"},
            )
        handed_over: bool = False
        try:
            session, form, file, instruction = await _receive_upload(
                orchestrator, session_id, request
            )
            # With the body in, the store task owns the slot: it runs to completion
            # even if this request is cancelled, so nothing is left half-staged.
            source = "web_session" if core._speaks_for_owner(request) else "automation_session"
            stored = asyncio.ensure_future(
                _store_then_close(orchestrator, session, form, file, instruction, source)
            )
            stored.add_done_callback(lambda _done: _UPLOAD_SLOTS.release())
            handed_over = True
            return JSONResponse(await asyncio.shield(stored))
        finally:
            if not handed_over:
                _UPLOAD_SLOTS.release()

    @router.get(
        "/api/uploads/{file_id}",
        response_class=FileResponse,
        responses={
            200: {"content": {"application/octet-stream": {}}, "description": "The uploaded file."},
            404: {"description": "Unknown file, or past its retention."},
        },
    )
    def api_get_upload(file_id: str) -> FileResponse:
        """An uploaded file, so the chat can show what a message was sent with."""
        from src.control.staged_uploads import staged_file

        path = staged_file(core._upload_staging_root(), file_id)
        if path is None:
            raise core._upload_error(404, "upload_not_found")
        # Uploads are untrusted and share the UI's origin: always a plain download.
        return FileResponse(
            path,
            filename=path.name,
            media_type="application/octet-stream",
            headers={
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "private, max-age=86400, immutable",
            },
        )

    # --- inspect / jobs / git (U3.5 tier 2 — thin wraps over existing services) ---

    @router.post(
        "/api/sessions/{session_id}/inspect",
        responses={200: {"model": InspectOut, "description": "Arbitrary node-inspector payload."}},
    )
    async def api_inspect(session_id: str, body: InspectBody) -> JSONResponse:
        """Run a repo inspection op routed to the session's owning node — the same
        NodeInspector path Telegram uses. Read-only."""
        session = await asyncio.to_thread(orchestrator.session_service.store.get, session_id)
        if session is None:
            raise HTTPException(status_code=404, detail="session_not_found")
        params = {
            k: v
            for k, v in {
                "path": body.path,
                "limit": body.limit,
                "sort_by_recent": body.sort_by_recent,
            }.items()
            if v is not None
        }
        from src.control.node_inspector import InspectError, get_inspector

        try:
            result = await get_inspector().run(session, body.op, params)
        except InspectError as e:
            raise HTTPException(status_code=400, detail=str(e))
        return JSONResponse(result)

    return router
