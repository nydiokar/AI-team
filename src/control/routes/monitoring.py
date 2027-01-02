"""Monitoring routes — health, tasks, artifacts, turns, events (+ SSE), nodes, mesh, jobs,
catalogs.

Mounted by ``control_api.build_control_api``; route map: docs/backend/ARCHITECTURE.md
"Monitoring — tasks, turns, events, mesh". Module-level helpers are looked up as
``core.<name>`` so tests that monkeypatch ``control_api`` keep reaching these handlers.
"""

from __future__ import annotations

import ipaddress
import json
import sqlite3
import threading
import urllib.error
import urllib.request
from collections.abc import Awaitable, Callable
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi import Path as PathParam
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field

from config import config
from src.control import control_api as core
from src.control.backend_auth_cache import BackendAuthCache
from src.control.control_api import (
    _ID_STR_MAX,
    logger,
)
from src.control.jobs_read_model import JobsUnavailableError, list_controller_jobs
from src.control.node_inspector import nudge_node_direct
from src.control.turn_queue import TurnNotFoundError, TurnQueueError
from src.core import observability
from src.core.build_info import build_info

_HOME_READ_SLOTS = threading.BoundedSemaphore(4)
_JOBS_READ_SLOTS = threading.BoundedSemaphore(4)
_JOB_CANCEL_SLOTS = threading.BoundedSemaphore(4)
_BACKEND_USAGE_READ_SLOTS = threading.BoundedSemaphore(4)


class _BoundedAuthRoute(APIRoute):
    """Bound simultaneous auth requests, including parsing and worker waits."""

    _slots = threading.BoundedSemaphore(8)

    def get_route_handler(self) -> Callable[[Request], Awaitable[Response]]:
        handler = super().get_route_handler()

        async def bounded(request: Request) -> Response:
            if "/backend-auth/" not in request.url.path and "/claude-auth/" not in request.url.path:
                return await handler(request)
            if not self._slots.acquire(blocking=False):
                return JSONResponse({"detail": "backend_auth_busy"}, status_code=429)
            try:
                return await handler(request)
            finally:
                self._slots.release()

        return bounded


# --- Response schemas (documentation only) ---------------------------------
# These models document each handler's 200 success shape for the generated API
# reference; they are attached via ``responses={200: {"model": ...}}`` and do
# NOT filter or alter runtime output. DB-row payloads with variable columns are
# typed as ``list[dict]`` / ``dict`` rather than enumerating columns.


class GovernorOut(BaseModel):
    sdk_max_turns: int | None = None
    sdk_max_budget_usd: float | None = None


class TurnQueueStatusOut(BaseModel):
    coverage_ok: bool | None = None


class BuildOut(BaseModel):
    version: str
    git_sha: str


class HealthOut(BaseModel):
    status: str
    governor: GovernorOut
    turn_queue: TurnQueueStatusOut
    build: BuildOut


class TurnQueueCoverageOut(BaseModel):
    checked: bool
    coverage_ok: bool | None = None
    managed_carrier_missing: list[dict] = []
    retired_backend_sessions: int | None = None


class TaskSections(BaseModel):
    attention: list[dict] | None = None
    running: list[dict] | None = None
    queued: list[dict] | None = None
    failed: list[dict] | None = None
    recent: list[dict] | None = None


class TasksOut(BaseModel):
    tasks: list[dict] | None = None
    sections: TaskSections | None = None


class NodesOut(BaseModel):
    nodes: list[dict]


class ClaudeAuthInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    login_id: str = Field(min_length=32, max_length=32, pattern=r"^[0-9a-f]{32}$")
    input: str = Field(default="", max_length=4096)
    offset: int = Field(default=0, ge=0, le=2**31 - 1)


class ClaudeAuthOut(BaseModel):
    backend: str | None = None
    state: str | None = None
    checked_at: str | None = None
    login_verified_at: str | None = None
    input_supported: bool = False
    login_id: str | None = None
    status: str | None = None
    active: bool = False
    output: str = ""
    offset: int = 0
    done: bool = False
    authenticated: bool | None = None
    error: str | None = None
    exit_code: int | None = None
    truncated: bool = False
    ok: bool | None = None


def _node_for_claude_auth(node_id: str) -> dict[str, Any] | None:
    """Read one node's current address/liveness without scanning every node."""
    try:
        from src.control.node_registry import get_registry

        registry = get_registry()
        if not registry.is_empty():
            info = registry.get(node_id)
            if info is None:
                return None
            node = info.to_dict()
            node["live"] = info.status == "online"
            return node
    except Exception:
        pass
    db = core._db()
    if db is None:
        return None
    node = db.get_node(node_id)
    if node is not None:
        core._annotate_node_liveness(node)
    return node


def _auth_backends(node: dict[str, object]) -> list[str]:
    capabilities = node.get("capabilities")
    value = capabilities.get("backends") if isinstance(capabilities, dict) else None
    if value is None:
        value = node.get("backends", [])
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return []
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []


class ArtifactsOut(BaseModel):
    artifacts: list[dict]


class ArtifactOut(BaseModel):
    artifact: dict
    files: list[dict]


class EventsOut(BaseModel):
    events: list[dict]
    offset: int


class TurnsOut(BaseModel):
    turns: list[dict]


class TurnOut(BaseModel):
    # A bare decoded turn row with variable columns; open schema.
    model_config = ConfigDict(extra="allow")


class TurnDiagnosticsOut(BaseModel):
    turn: dict
    invocations: list[dict]
    model_requests: list[dict]
    processes: list[dict]


class TurnGraphOut(BaseModel):
    turn_id: str
    nodes: list[dict]
    edges: list[dict]
    coverage: dict
    data_quality: list


class TurnEventsOut(BaseModel):
    events: list[dict]


class BackendsUsageOut(BaseModel):
    telemetry_available: bool
    backends: list[dict]
    limits_source: str | None = None
    limits_reason: str


class ProjectOut(BaseModel):
    name: str
    path: str


class ProjectsOut(BaseModel):
    projects: list[ProjectOut]


class ModelsOut(BaseModel):
    backend: str | None = None
    node_id: str
    models: Any


class JobCancelOut(BaseModel):
    job_id: str
    label: str
    node_id: str
    status: str
    cancel_requested: bool


class JobsOut(BaseModel):
    running: list[dict]
    recent: list[dict]


class MeshHealthHistoryOut(BaseModel):
    recent: list[dict]


class MeshReconcileOut(BaseModel):
    total: int
    pending: int
    reconciled: int
    invalid: int
    oldest_pending_at: str | None = None
    latest_reconciled_at: str | None = None


class MeshHealthOut(BaseModel):
    current: dict
    history: MeshHealthHistoryOut
    reconcile: MeshReconcileOut


def build_router(orchestrator: Any, *, require_auth: Callable[..., Any]) -> APIRouter:
    router = APIRouter(route_class=_BoundedAuthRoute)
    claude_auth_rpc_slots = threading.BoundedSemaphore(8)
    auth_cache = BackendAuthCache()

    def claude_auth_rpc(
        node_id: str,
        action: str,
        payload: dict[str, object],
        backend: str = "claude",
        legacy: bool = True,
        refresh: bool = False,
    ) -> dict[str, object]:
        """Proxy the fixed Claude auth RPC to one registered tailnet worker."""
        if backend not in ("claude", "codex"):
            raise HTTPException(status_code=422, detail="backend_unsupported")
        node = _node_for_claude_auth(node_id)
        if node is None:
            raise HTTPException(status_code=404, detail="node_not_found")
        if not node.get("live"):
            raise HTTPException(status_code=409, detail="node_offline")
        if backend not in _auth_backends(node):
            raise HTTPException(status_code=409, detail=f"{backend}_backend_unavailable")
        try:
            ip = ipaddress.ip_address(str(node.get("tailscale_ip") or ""))
        except ValueError as exc:
            raise HTTPException(status_code=409, detail="node_address_unavailable") from exc
        if not core._is_tailnet(str(ip)):
            raise HTTPException(status_code=409, detail="node_address_not_tailnet")
        token = core._worker_token()
        if not token:
            raise HTTPException(status_code=503, detail="worker_auth_unavailable")
        try:
            port = int(node.get("api_port") or 9001)
        except (ValueError, TypeError) as exc:
            raise HTTPException(status_code=409, detail="node_address_unavailable") from exc
        if not 1 <= port <= 65535:
            raise HTTPException(status_code=409, detail="node_address_unavailable")
        cache_key = json.dumps([node_id, backend, node.get("incarnation_id"), str(ip), port])
        body = json.dumps(payload).encode("utf-8")
        host = f"[{ip.compressed}]" if ip.version == 6 else ip.compressed
        path = "claude-auth" if legacy else f"backend-auth/{backend}"
        url = f"http://{host}:{port}/{path}/{action}"

        def send() -> dict[str, object]:
            request = urllib.request.Request(
                url,
                data=None if action == "status" else body,
                method="GET" if action == "status" else "POST",
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            )
            try:
                with urllib.request.urlopen(
                    request, timeout=6 if action in ("status", "poll") else 3
                ) as response:
                    raw = response.read(524_289)
                    if len(raw) > 524_288:
                        raise HTTPException(status_code=502, detail="worker_response_too_large")
            except urllib.error.HTTPError as exc:
                detail = "worker_rpc_failed"
                if exc.code == 401:
                    detail = "worker_auth_mismatch"
                elif exc.code == 404:
                    detail = "worker_auth_route_unavailable"
                elif exc.code == 400:
                    detail = "worker_rejected_request"
                    try:
                        error = json.loads(exc.read(8193))
                        reason = error.get("reason") if isinstance(error, dict) else None
                        if isinstance(reason, str) and reason in {
                            "login_in_progress",
                            "login_not_found",
                            "login_expired",
                            "login_finished",
                            "backend_missing",
                            "pty_unavailable",
                            "backend_start_failed",
                            "login_input_timeout",
                            "login_unavailable",
                            "input_not_supported",
                            "invalid_input",
                            "invalid_offset",
                            "backend_mismatch",
                            "backend_unsupported",
                        }:
                            detail = reason
                    except (ValueError, OSError):
                        pass
                exc.close()
                logger.warning(
                    "event=backend_auth_rpc_failed node=%s backend=%s action=%s reason=%s status=%s",
                    node_id,
                    backend,
                    action,
                    detail,
                    exc.code,
                )
                raise HTTPException(
                    status_code=409 if exc.code in (400, 401, 404) else 502, detail=detail
                ) from exc
            except (OSError, TimeoutError) as exc:
                logger.warning(
                    "event=backend_auth_rpc_failed node=%s backend=%s action=%s reason=worker_unreachable error=%s",
                    node_id,
                    backend,
                    action,
                    type(exc).__name__,
                )
                raise HTTPException(status_code=502, detail="worker_unreachable") from exc
            try:
                result = json.loads(raw)
            except (ValueError, UnicodeDecodeError) as exc:
                raise HTTPException(status_code=502, detail="worker_invalid_response") from exc
            if not isinstance(result, dict):
                raise HTTPException(status_code=502, detail="worker_invalid_response")
            if action == "status" and result.get("state") not in (
                "signed_in",
                "signed_out",
                "unavailable",
            ):
                raise HTTPException(status_code=502, detail="worker_invalid_response")
            if action in ("start", "poll") and (
                result.get("status") not in ("running", "exited")
                or not isinstance(result.get("login_id"), str)
            ):
                raise HTTPException(status_code=502, detail="worker_invalid_response")
            if action in ("start", "poll"):
                login_id = result["login_id"]
                if len(login_id) != 32 or any(c not in "0123456789abcdef" for c in login_id):
                    raise HTTPException(status_code=502, detail="worker_invalid_response")
            if action == "poll" and (
                not isinstance(result.get("output"), str)
                or type(result.get("offset")) is not int
                or not 0 <= result["offset"] <= 2**31 - 1
                or (
                    result.get("authenticated") is not None
                    and type(result["authenticated"]) is not bool
                )
            ):
                raise HTTPException(status_code=502, detail="worker_invalid_response")
            return result

        if not claude_auth_rpc_slots.acquire(blocking=False):
            raise HTTPException(status_code=429, detail="claude_auth_busy")
        try:
            if action == "status":
                return auth_cache.read(cache_key, send, refresh=refresh)
            if action == "start":
                auth_cache.invalidate(cache_key)
            result = send()
            if action == "poll" and result.get("status") == "exited":
                authenticated = result.get("authenticated")
                result.update(
                    auth_cache.verified(
                        cache_key, authenticated if isinstance(authenticated, bool) else None
                    )
                )
            return result
        except TimeoutError as exc:
            raise HTTPException(status_code=504, detail="backend_auth_check_busy") from exc
        finally:
            claude_auth_rpc_slots.release()

    @router.get(
        "/health",
        responses={
            200: {
                "model": HealthOut,
                "description": "Liveness + SDK governor ceilings, carrier-coverage flag, and build identity.",
            }
        },
    )
    def health() -> dict[str, Any]:
        # [A53] Surface the effective SDK-driver governor ceilings so the operator
        # can verify the turn/cost cap is actually configured (read-only). None ⇒
        # no cap enforced ⇒ legacy unbounded session.
        # [A62] Same registry → env → no-cap resolution the SDK driver uses.
        governor: dict[str, Any] = {"sdk_max_turns": None, "sdk_max_budget_usd": None}
        try:
            from src.control.db import sdk_governor_ceilings

            governor.update(sdk_governor_ceilings())
        except Exception:
            pass
        # [A82 Stage 8a, review F4] Unauthenticated probe: only whether every
        # open session's (carrier, backend) has a live managed carrier, from the
        # gateway's periodic check (no DB read). None ⇒ not checked yet. The
        # node ids / pins / counts live behind auth: /api/turn-queue/coverage.
        missing = getattr(orchestrator, "_managed_carrier_missing", None)
        coverage_ok = (not missing) if isinstance(missing, list) else None
        return {
            "status": "ok",
            "governor": governor,
            "turn_queue": {"coverage_ok": coverage_ok},
            "build": build_info().model_dump(),
        }

    @router.get(
        "/api/turn-queue/coverage",
        dependencies=[Depends(require_auth)],
        responses={
            200: {
                "model": TurnQueueCoverageOut,
                "description": "Latest managed-carrier coverage check + open retired-backend session count.",
            }
        },
    )
    def api_turn_queue_coverage() -> dict[str, Any]:
        """[A82 Stage 8a, review F4] The latest managed-carrier coverage check:
        (carrier, pin, backend, sessions) groups no live managed carrier covers
        and the open retired-backend session count. Read from the gateway's
        cached check (startup + periodic); ``checked`` False until it ran."""
        missing = getattr(orchestrator, "_managed_carrier_missing", None)
        retired = getattr(orchestrator, "_retired_backend_sessions", None)
        checked = isinstance(missing, list)
        return {
            "checked": checked,
            "coverage_ok": (not missing) if checked else None,
            "managed_carrier_missing": missing if checked else [],
            "retired_backend_sessions": retired if isinstance(retired, int) else None,
        }

    @router.get(
        "/api/tasks",
        dependencies=[Depends(require_auth)],
        responses={
            200: {
                "model": TasksOut,
                "description": "Flat {tasks:[...]} by default; {sections:{...}} when sectioned=true.",
            }
        },
    )
    def api_tasks(
        limit: int = Query(50, ge=1, le=500),
        sectioned: bool = Query(False),
    ) -> JSONResponse:
        """Task list. Default = flat ``{tasks:[...]}`` (UI-2 shape, unchanged).

        ``?sectioned=true`` (Move G′) returns the supervised lifecycle: each task
        gains a derived ``ui_state`` + ``section``, grouped into
        ``{sections: {attention, running, queued, failed, recent}}``. The supervised state
        overlays the owning session's status onto the raw mesh status (e.g. an
        in-flight task whose session AWAITING_INPUT → ``waiting_for_input``), which
        the flat mesh status alone cannot express.
        """
        db = core._db()
        tasks = db.list_tasks(limit=limit) if db is not None else []
        if not sectioned:
            return JSONResponse({"tasks": tasks})

        from src.core.task_lifecycle import derive_task_state, section_for_state

        # One bounded read → {session_id: session_status} for the overlay. Avoids
        # an N-query join; missing sessions (oneoff / pruned) overlay as None.
        session_status: dict[str, str] = {}
        try:
            for v in orchestrator.session_service.list_views(limit=500):
                d = v.to_dict()
                if d.get("session_id"):
                    session_status[d["session_id"]] = d.get("status")
        except Exception as e:
            logger.warning("control_api_tasks_session_overlay_failed err=%s", e)

        sections: dict[str, list[dict[str, Any]]] = {
            "attention": [],
            "running": [],
            "queued": [],
            "failed": [],
            "recent": [],
        }
        for t in tasks:
            sess_status = session_status.get(t.get("session_id")) if t.get("session_id") else None
            ui_state = derive_task_state(t.get("status", ""), sess_status)
            section = section_for_state(ui_state)
            t = {**t, "ui_state": ui_state, "section": section}
            sections[section].append(t)
        return JSONResponse({"sections": sections})

    @router.get(
        "/api/nodes",
        dependencies=[Depends(require_auth)],
        responses={200: {"model": NodesOut, "description": "Live mesh execution nodes."}},
    )
    def api_nodes(activity: bool = False) -> JSONResponse:
        if not activity:
            return JSONResponse({"nodes": core._live_nodes()})
        if not _HOME_READ_SLOTS.acquire(blocking=False):
            raise HTTPException(status_code=429, detail="node_activity_busy")
        try:
            from src.control.home_status import node_activity

            nodes = core._live_nodes()
            db = core._db()
            if db is None:
                raise HTTPException(status_code=503, detail="db_unavailable")
            summaries = node_activity(db, [n["node_id"] for n in nodes])
            return JSONResponse(
                {
                    "nodes": [
                        {**node, "activity": summaries[node["node_id"]].model_dump()}
                        for node in nodes
                    ]
                }
            )
        except sqlite3.Error:
            raise HTTPException(status_code=503, detail="node_activity_unavailable")
        finally:
            _HOME_READ_SLOTS.release()

    @router.get(
        "/api/nodes/{node_id}/backend-auth/{backend}/status",
        dependencies=[Depends(require_auth)],
        responses={200: {"model": ClaudeAuthOut}},
    )
    def backend_auth_status(node_id: str, backend: str, refresh: bool = False) -> dict[str, object]:
        return claude_auth_rpc(node_id, "status", {}, backend, False, refresh)

    @router.post(
        "/api/nodes/{node_id}/backend-auth/{backend}/start",
        dependencies=[Depends(require_auth)],
        responses={200: {"model": ClaudeAuthOut}},
    )
    def backend_auth_start(node_id: str, backend: str) -> dict[str, object]:
        return claude_auth_rpc(node_id, "start", {}, backend, False)

    @router.post(
        "/api/nodes/{node_id}/backend-auth/{backend}/poll",
        dependencies=[Depends(require_auth)],
        responses={200: {"model": ClaudeAuthOut}},
    )
    def backend_auth_poll(node_id: str, backend: str, body: ClaudeAuthInput) -> dict[str, object]:
        return claude_auth_rpc(
            node_id, "poll", {"login_id": body.login_id, "offset": body.offset}, backend, False
        )

    @router.post(
        "/api/nodes/{node_id}/backend-auth/{backend}/input",
        dependencies=[Depends(require_auth)],
        responses={200: {"model": ClaudeAuthOut}},
    )
    def backend_auth_input(node_id: str, backend: str, body: ClaudeAuthInput) -> dict[str, object]:
        if not body.input or len(body.input.encode("utf-8")) > 4096:
            raise HTTPException(status_code=422, detail="invalid_input")
        return claude_auth_rpc(
            node_id, "input", {"login_id": body.login_id, "input": body.input}, backend, False
        )

    @router.post(
        "/api/nodes/{node_id}/backend-auth/{backend}/cancel",
        dependencies=[Depends(require_auth)],
        responses={200: {"model": ClaudeAuthOut}},
    )
    def backend_auth_cancel(node_id: str, backend: str, body: ClaudeAuthInput) -> dict[str, object]:
        return claude_auth_rpc(node_id, "cancel", {"login_id": body.login_id}, backend, False)

    @router.post(
        "/api/nodes/{node_id}/claude-auth/start",
        dependencies=[Depends(require_auth)],
        responses={200: {"model": ClaudeAuthOut}},
    )
    def claude_auth_start(node_id: str) -> dict[str, object]:
        return claude_auth_rpc(node_id, "start", {})

    @router.post(
        "/api/nodes/{node_id}/claude-auth/poll",
        dependencies=[Depends(require_auth)],
        responses={200: {"model": ClaudeAuthOut}},
    )
    def claude_auth_poll(node_id: str, body: ClaudeAuthInput) -> dict[str, object]:
        return claude_auth_rpc(node_id, "poll", {"login_id": body.login_id, "offset": body.offset})

    @router.post(
        "/api/nodes/{node_id}/claude-auth/input",
        dependencies=[Depends(require_auth)],
        responses={200: {"model": ClaudeAuthOut}},
    )
    def claude_auth_input(node_id: str, body: ClaudeAuthInput) -> dict[str, object]:
        if len(body.input.encode("utf-8")) > 4096:
            raise HTTPException(status_code=422, detail="invalid_input")
        return claude_auth_rpc(node_id, "input", {"login_id": body.login_id, "input": body.input})

    @router.post(
        "/api/nodes/{node_id}/claude-auth/cancel",
        dependencies=[Depends(require_auth)],
        responses={200: {"model": ClaudeAuthOut}},
    )
    def claude_auth_cancel(node_id: str, body: ClaudeAuthInput) -> dict[str, object]:
        return claude_auth_rpc(node_id, "cancel", {"login_id": body.login_id})

    # --- artifacts / files (UI-4) -----------------------------------------
    # The phone review loop: "what did the agent change?" Reads the on-disk
    # results/<task_id>.json artifacts via the pure src.control.artifacts helpers
    # (confined to results_dir — path-traversal rejected like the SPA resolver).

    @router.get(
        "/api/artifacts",
        dependencies=[Depends(require_auth)],
        responses={200: {"model": ArtifactsOut, "description": "Newest-first artifact summaries."}},
    )
    def api_artifacts(limit: int = Query(50, ge=1, le=500)) -> JSONResponse:
        """Newest-first artifact summaries. Canonical source is mesh_tasks (DB);
        falls back to results/*.json only when the DB is unavailable."""
        from src.control import artifacts as _artifacts
        from src.control.db import get_db

        rows = _artifacts.list_artifacts_db(get_db(), limit=limit)
        if rows is None:
            rows = _artifacts.list_artifacts(core._results_dir(), limit=limit)
        return JSONResponse({"artifacts": rows})

    @router.get(
        "/api/artifacts/{task_id}",
        dependencies=[Depends(require_auth)],
        responses={
            200: {
                "model": ArtifactOut,
                "description": "One artifact header + normalized changed files.",
            }
        },
    )
    def api_artifact(task_id: str) -> JSONResponse:
        """One artifact's full header + normalized changed files (RemoteFile rows).

        Canonical source is mesh_tasks (DB); falls back to the results/*.json file
        only when the DB has no such task. 404 (``not_found``) on a missing id OR a
        path-traversal escape — the confined file read collapses both to None."""
        from src.control import artifacts as _artifacts
        from src.control.db import get_db

        artifact = _artifacts.get_artifact_db(get_db(), task_id)
        if artifact is None:
            artifact = _artifacts.get_artifact(core._results_dir(), task_id)
        if artifact is None:
            raise HTTPException(status_code=404, detail="not_found")
        return JSONResponse(
            {
                "artifact": artifact,
                "files": _artifacts.to_remote_files(artifact),
            }
        )

    @router.get(
        "/api/events",
        dependencies=[Depends(require_auth)],
        responses={
            200: {
                "model": EventsOut,
                "description": "Live event deltas; pass offset back as since.",
            }
        },
    )
    def api_events(
        since: int = Query(0, ge=0),
        limit: int = Query(100, ge=1, le=1000),
    ) -> JSONResponse:
        """Live event deltas. Pass the returned ``offset`` back as ``since``.

        ``since=0`` returns the tail (cold start). Gap recovery is NOT a replay —
        the client refreshes state from the read endpoints instead.
        """
        data = observability.read_recent_events(limit=limit, since_offset=since)
        return JSONResponse(data)

    @router.get(
        "/api/turns",
        dependencies=[Depends(require_auth)],
        responses={200: {"model": TurnsOut, "description": "Turn telemetry rows (filterable)."}},
    )
    def api_turns(
        session_id: str | None = None,
        status: str | None = None,
        backend: str | None = None,
        limit: int = Query(100, ge=1, le=1000),
    ) -> JSONResponse:
        store = core._telemetry_store()
        turns = (
            store.list_turns(
                session_id=session_id,
                status=status,
                backend=backend,
                limit=limit,
            )
            if store is not None
            else []
        )
        return JSONResponse({"turns": turns})

    # REVISIT (2026-10-05): no UI caller yet (tests only); meant for worker diagnostics.
    @router.get(
        "/api/turns/{turn_id}",
        dependencies=[Depends(require_auth)],
        responses={
            200: {"model": TurnOut, "description": "A single decoded turn row (open schema)."}
        },
    )
    def api_turn_detail(turn_id: str) -> JSONResponse:
        store = core._telemetry_store()
        turn = store.get_turn(turn_id) if store is not None else None
        if turn is None:
            raise HTTPException(status_code=404, detail="turn_not_found")
        return JSONResponse(turn)

    # REVISIT (2026-10-05): no UI caller yet (tests only); meant for worker diagnostics.
    @router.get(
        "/api/turns/{turn_id}/diagnostics",
        dependencies=[Depends(require_auth)],
        responses={
            200: {
                "model": TurnDiagnosticsOut,
                "description": "Turn + invocations, model requests, and processes.",
            }
        },
    )
    def api_turn_diagnostics(turn_id: str) -> JSONResponse:
        store = core._telemetry_store()
        diagnostics = store.diagnostics(turn_id) if store is not None else None
        if diagnostics is None:
            raise HTTPException(status_code=404, detail="turn_not_found")
        return JSONResponse(diagnostics)

    @router.get(
        "/api/turns/{turn_id}/graph",
        dependencies=[Depends(require_auth)],
        responses={
            200: {"model": TurnGraphOut, "description": "Turn execution graph: nodes + edges."}
        },
    )
    def api_turn_graph(turn_id: str, expand_tools: bool = False) -> JSONResponse:
        store = core._telemetry_store()
        graph = store.graph(turn_id, expand_tools=expand_tools) if store is not None else None
        if graph is None:
            raise HTTPException(status_code=404, detail="turn_not_found")
        return JSONResponse(graph)

    @router.get(
        "/api/turns/{turn_id}/events",
        dependencies=[Depends(require_auth)],
        responses={200: {"model": TurnEventsOut, "description": "Event rows for a single turn."}},
    )
    def api_turn_events(
        turn_id: str,
        after: str | None = None,
        limit: int = Query(500, ge=1, le=5000),
    ) -> JSONResponse:
        store = core._telemetry_store()
        if store is None or store.get_turn(turn_id) is None:
            raise HTTPException(status_code=404, detail="turn_not_found")
        return JSONResponse({"events": store.list_events(turn_id, after=after, limit=limit)})

    # --- flows (A23) — read-only FlowRun record surface -------------------
    # "let me see the flows": the first payoff of the durable state machine —
    # state you can query, not grep. READ ONLY: nothing here mutates a flow or
    # drives a transition (those are the orchestrator's write path, not an API).
    # Honest fields: every value is served exactly as the DB holds it, so a NULL
    # §11 column serializes as JSON null — never a fabricated default.

    def stream(since: int, request: Request) -> StreamingResponse:
        return StreamingResponse(
            core.event_stream_frames(since=since, is_disconnected=request.is_disconnected),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @router.get("/api/events/stream")
    async def api_events_stream(
        request: Request,
        since: int = Query(0, ge=0),
        token: str | None = Query(default=None),
    ) -> StreamingResponse:
        """Server-Sent Events stream of the event log (U4).

        Tails ``events.ndjson`` via the same ``read_recent_events`` reader the poll
        uses, so it sees ALL events — including remote worker events that only land
        in the shared file (the forward-compatible seam for the future broker-backed
        bus; see CONTROL_SURFACE_UNIFICATION §12). Auth is via the ``token`` query
        param because the browser ``EventSource`` API cannot set an Authorization
        header. Each frame: ``data: {"events": [...], "offset": N}``.
        """
        if not core._dashboard_token():
            raise HTTPException(status_code=500, detail="DASHBOARD_TOKEN not configured")
        scheme, _, credential = (request.headers.get("authorization") or "").partition(" ")
        if token is None and scheme.casefold() == core._SENDER_AUTH_SCHEME.casefold():
            await core._agent_caller(credential.strip())
            return stream(since, request)
        supplied = token or core._bearer_from_header(request)
        if not supplied or not core._token_accepted(supplied):
            raise HTTPException(status_code=401, detail="Invalid token")
        core._bearer_caller(request, supplied)
        return stream(since, request)

    # ----------------------------------------------------------------------
    # Write surface (U3) — thin adapters over the same services Telegram calls.
    # ----------------------------------------------------------------------

    @router.get(
        "/api/backends/usage",
        dependencies=[Depends(require_auth)],
        responses={
            200: {
                "model": BackendsUsageOut,
                "description": "Honest per-backend account/usage view; null + reason for unprovable limits.",
            },
            429: {"description": "Concurrent backend-usage reads are at capacity."},
        },
    )
    def api_backends_usage() -> JSONResponse:
        """Honest per-backend account/usage view. Emits ONLY provable facts
        (configured/observed model, recent token usage from telemetry) and returns
        null + a reason for limits/reset/identity, which no backend proves. Never
        fabricates quota data."""
        from config import config as _cfg
        from src.backends.registry import valid_backend_names
        from src.services.backend_usage import build_backend_usage

        if not _BACKEND_USAGE_READ_SLOTS.acquire(blocking=False):
            raise HTTPException(status_code=429, detail="backend_usage_busy")
        try:
            view = build_backend_usage(
                _cfg,
                valid_backends=list(valid_backend_names()),
                telemetry_store=core._telemetry_store(),
            )
            return JSONResponse(view)
        finally:
            _BACKEND_USAGE_READ_SLOTS.release()

    # --- A65 cost monitoring: explorer / case usage / top spenders / projects ---

    @router.get(
        "/api/projects",
        dependencies=[Depends(require_auth)],
        responses={200: {"model": ProjectsOut, "description": "Discoverable repos for a node."}},
    )
    def api_projects(
        node_id: str = Query("__local__"),
        limit: int = Query(20, ge=1, le=50),
    ) -> JSONResponse:
        """Discoverable repos for a node. Drives the web repo picker (parity with
        the Telegram /session_new guided wizard). Local: scans WORKER_PROJECTS_ROOT /
        PathResolver root. Remote: reads the node's advertised repos from the DB."""
        projects = core._list_projects_for_node(node_id, limit=limit)
        return JSONResponse({"projects": projects})

    @router.get(
        "/api/models",
        dependencies=[Depends(require_auth)],
        responses={
            200: {
                "model": ModelsOut,
                "description": "Model catalog for a node; models is a list (single backend) or dict keyed by backend.",
            }
        },
    )
    def api_models(
        backend: str | None = Query(default=None),
        node_id: str = Query("__local__"),
    ) -> JSONResponse:
        """Return the catalog advertised by the selected execution node."""
        from config.models import BACKEND_MODELS
        from config.models import available_options as _options

        node_models: dict[str, list[dict[str, Any]]] = {}
        if node_id != "__local__":
            db = core._db()
            row = db.get_node(node_id) if db is not None else None
            if row:
                try:
                    node_models = json.loads(row.get("model_capabilities") or "{}")
                except (TypeError, ValueError):
                    node_models = {}

        def _advertised_by_nodes(model_backend: str) -> list[dict[str, Any]]:
            """Fallback for the gateway's own node: use a live worker catalog.

            Prefer the configured local carrier, which owns the local execution
            path. Otherwise prefer the specialized node so the local view cannot
            go stale because an older multi-backend node answered first.
            """
            db = core._db()
            if db is None:
                return []
            candidates: list[tuple[int, int, str, list[dict[str, Any]]]] = []
            for row in db.list_nodes(status="online"):
                try:
                    caps = json.loads(row.get("model_capabilities") or "{}")
                except (TypeError, ValueError):
                    continue
                rows = caps.get(model_backend) if isinstance(caps, dict) else None
                if isinstance(rows, list) and rows:
                    raw_backends = row.get("backends") or []
                    if isinstance(raw_backends, str):
                        try:
                            raw_backends = json.loads(raw_backends)
                        except (TypeError, ValueError):
                            raw_backends = []
                    backends = set(raw_backends) if isinstance(raw_backends, list) else set()
                    is_local_carrier = int(
                        str(row.get("node_id") or "") == config.mesh.local_carrier_node_id
                    )
                    specialized = int(
                        model_backend in ("opencode", "opencode-server")
                        and "opencode" not in backends
                    )
                    candidates.append(
                        (
                            -is_local_carrier,
                            -specialized,
                            str(row.get("node_id") or ""),
                            list(rows),
                        )
                    )
            if not candidates:
                return []
            candidates.sort()
            return candidates[0][3]

        def serialize(model_backend: str) -> list[dict[str, Any]]:
            # An executing node is authoritative for its own catalog. The
            # gateway's "__local__" view uses its own discovery; when the
            # control-plane image has no OpenCode CLI, it falls back to a live
            # worker's advertisement instead of showing a stale static list.
            if node_id != "__local__" and model_backend in node_models:
                return list(node_models.get(model_backend) or [])
            local = _options(model_backend)
            if not local and model_backend in ("opencode", "opencode-server"):
                return _advertised_by_nodes(model_backend)
            return [
                {
                    "name": o.name,
                    "is_default": o.is_default,
                    "efforts": list(o.supported_efforts or []),
                }
                for o in local
            ]

        if backend:
            return JSONResponse(
                {
                    "backend": backend,
                    "node_id": node_id,
                    "models": serialize(backend),
                }
            )
        result = {}
        for be in BACKEND_MODELS:
            result[be] = serialize(be)
        return JSONResponse({"node_id": node_id, "models": result})

    @router.get(
        "/api/jobs",
        dependencies=[Depends(require_auth)],
        responses={
            200: {
                "model": JobsOut,
                "description": "Watched jobs: running + recent (all statuses).",
            },
            429: {"description": "Concurrent jobs-read limit reached (jobs_busy)."},
            503: {"description": "Selected jobs authority unavailable (jobs_unavailable)."},
        },
    )
    def api_jobs(
        limit: int = Query(20, ge=1, le=50),
        session_id: str | None = Query(default=None, max_length=_ID_STR_MAX),
        ownership: str | None = Query(default=None, pattern="^(all|unowned)$"),
    ) -> JSONResponse:
        ownership_filter = None if ownership in (None, "all") else ownership
        if session_id and ownership_filter == "unowned":
            raise HTTPException(status_code=400, detail="session_id_conflicts_with_unowned")
        if not _JOBS_READ_SLOTS.acquire(blocking=False):
            raise HTTPException(status_code=429, detail="jobs_busy")
        try:
            list_watched_jobs = getattr(orchestrator, "list_watched_jobs", None)
            if callable(list_watched_jobs):
                return JSONResponse(
                    list_watched_jobs(
                        limit=limit,
                        session_id=session_id,
                        ownership=ownership_filter,
                    )
                )
            if config.mesh.jobs_read_mode == "federated":
                # A compatibility read needs its union/reconciliation facade.
                # Never silently substitute controller-only results for it.
                raise JobsUnavailableError("jobs_unavailable")
            return JSONResponse(
                list_controller_jobs(
                    core._db(),
                    limit=limit,
                    session_id=session_id,
                    ownership=ownership_filter,
                )
            )
        except (JobsUnavailableError, sqlite3.Error):
            raise HTTPException(status_code=503, detail="jobs_unavailable") from None
        finally:
            _JOBS_READ_SLOTS.release()

    @router.post(
        "/api/jobs/{job_id}/cancel",
        dependencies=[Depends(require_auth)],
        responses={
            200: {
                "model": JobCancelOut,
                "description": "Stop requested. The job ends when its worker reports it; "
                "a job that has already ended keeps its result.",
            },
            404: {"description": "No such job (job_not_found)."},
            409: {"description": "Not cancellable, or the worker is too old."},
            429: {"description": "Concurrent cancel limit reached (job_cancel_busy)."},
            503: {"description": "Jobs authority unavailable (jobs_unavailable)."},
        },
    )
    def api_cancel_job(
        job_id: Annotated[str, PathParam(pattern=r"^[A-Za-z0-9_-]{1,128}$")],
    ) -> JSONResponse:
        if not _JOB_CANCEL_SLOTS.acquire(blocking=False):
            raise HTTPException(status_code=429, detail="job_cancel_busy")
        try:
            db = core._db()
            if db is None:
                raise HTTPException(status_code=503, detail="jobs_unavailable")
            result = db.request_job_cancel(job_id, owner=None)
            # Best effort, at most two seconds: the worker also polls.
            nudge_node_direct(str(result["node_id"]), db)
            return JSONResponse(result)
        except TurnNotFoundError:
            raise HTTPException(status_code=404, detail="job_not_found") from None
        except TurnQueueError as exc:
            raise HTTPException(
                status_code=exc.status_code, detail={"reason": exc.code, "message": exc.detail}
            ) from None
        except sqlite3.Error:
            raise HTTPException(status_code=503, detail="jobs_unavailable") from None
        finally:
            _JOB_CANCEL_SLOTS.release()

    @router.get(
        "/api/mesh/health",
        dependencies=[Depends(require_auth)],
        responses={
            200: {"model": MeshHealthOut, "description": "Mesh health trend + reconcile backlog."}
        },
    )
    def api_mesh_health(request: Request, limit: int = Query(24, ge=1, le=200)) -> JSONResponse:
        """Read-only mesh health trend and reconcile backlog for the Web UI."""
        db = core._db()
        current: dict[str, Any] = {}
        recent: list[dict[str, Any]] = []
        if db is not None:
            try:
                current = db.stats()
                recent = db.list_mesh_health_samples(limit=limit)
            except Exception as e:
                logger.warning("control_api_mesh_health_failed err=%s", e)
        from src.services.session_metadata import MetadataRuntime, queue_health

        runtime = getattr(orchestrator, "session_metadata_runtime", None)
        if (
            db is not None
            and isinstance(runtime, MetadataRuntime)
            and core._owner_or_agent_itself(request)
        ):
            try:
                current["session_metadata"] = {**runtime.model_dump(), **queue_health(db)}
            except sqlite3.Error:
                current["session_metadata"] = {"queue": "unavailable", **runtime.model_dump()}
        reconcile_status = getattr(orchestrator, "mesh_reconcile_status", None)
        reconcile = (
            reconcile_status()
            if callable(reconcile_status)
            else {
                "total": 0,
                "pending": 0,
                "reconciled": 0,
                "invalid": 0,
                "oldest_pending_at": None,
                "latest_reconciled_at": None,
            }
        )
        return JSONResponse(
            {
                "current": current,
                "history": {"recent": recent},
                "reconcile": reconcile,
            }
        )

    return router
