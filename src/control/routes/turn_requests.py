"""Managed turn-queue routes (A82) — admit, list, edit, withdraw, pause/resume, enroll,
recovery.

Mounted by ``control_api.build_control_api``; route map: docs/backend/ARCHITECTURE.md "Turn
requests (A82 managed turn queue)". Module-level helpers are looked up as ``core.<name>`` so
tests that monkeypatch ``control_api`` keep reaching these handlers.
"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Security
from fastapi.responses import JSONResponse
from fastapi.security import APIKeyHeader, HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field

from src.control import control_api as core
from src.control.agent_capacity import CapacityRequestBody

# [A82 Stage 5] Authorization scheme of the scoped agent sender capability.
from src.control.agent_sender import SENDER_AUTH_SCHEME as _SENDER_AUTH_SCHEME
from src.control.control_api import (
    InstructionBody,
    TurnQueueControlOut,
    TurnRecoveryResolveBody,
    TurnRequestDetailOut,
    TurnRequestEditBody,
    TurnRequestPageOut,
    TurnRequestReceiptOut,
    TurnRequestSummaryOut,
    logger,
)


# --- OpenAPI response models (documentation only; handlers return JSONResponse,
# so FastAPI passes the body through untouched — see routes/_responses.py) -----
class TurnRecoveryResolveOut(BaseModel):
    ok: bool
    task_id: str
    status: str


class TurnEnrollmentOut(BaseModel):
    ok: bool
    session_id: str
    enrolled: bool
    changed: bool


class NativeRecoveryApprovalBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=0, strict=True)


class RecoveryAttentionItem(BaseModel):
    task_id: str
    session_id: str | None
    backend: str | None
    status: str
    started_at: str
    state: str
    native_state: str
    reason: str
    partial: str | None
    observed_at: str | None
    approved_at: str | None
    revision: int | None
    requested_decision: str | None
    no_native_session: bool = Field(
        description="Nothing can be verified: a decision resolves the attempt at once."
    )


class RecentRecoveryDecision(BaseModel):
    task_id: str
    session_id: str | None
    status: str
    reason: str
    partial: str
    resolved_at: str
    resolved_by: str
    result_preview: str | None
    late_preview: str | None


class RecoveryAttentionPage(BaseModel):
    items: list[RecoveryAttentionItem]
    next: str | None
    recent: list[RecentRecoveryDecision]


class MeshPeerOut(BaseModel):
    session_id: str
    backend: str
    model: str | None
    role: str | None
    session_status: str
    updated_at: str
    held: bool
    name: str | None = None
    open_turns: int
    title: str | None
    project: str
    carrier_ready: bool


class MeshPeerPage(BaseModel):
    peers: list[MeshPeerOut]
    next_cursor: str | None


class CapacityRequestOut(BaseModel):
    request_id: str
    operation_id: str
    state: str = Field(
        description="awaiting_approval, allocating, admitted, refused, expired or failed"
    )
    reason: str | None
    decided_by: str | None
    session_id: str | None
    turn_id: str | None
    turn_status: str | None
    expires_at: str
    idempotent_replay: bool


_RECOVERY_READ_SLOTS = threading.BoundedSemaphore(4)
_MESH_SENDER_HEADER = APIKeyHeader(
    name="Authorization",
    scheme_name=_SENDER_AUTH_SCHEME,
    description="Use the carrier-issued session credential as AITeamSender <capability>.",
    auto_error=False,
)


async def _as_mesh_sender[Result](
    authorization: str | None, operation: Callable[[Any, str], Result]
) -> Result:
    """Run one bounded DB operation under a session's mesh credential."""
    from src.control.turn_admission import run_turn_mutation_async
    from src.control.turn_queue import BackingStoreError, InvalidCredentialError, TurnQueueError

    scheme, _, capability = (authorization or "").partition(" ")
    raw = capability.strip()
    try:
        if scheme.lower() != _SENDER_AUTH_SCHEME.lower() or not 0 < len(raw) <= 256:
            raise InvalidCredentialError("a session credential is required")
        db = core._db()
        if db is None:
            raise BackingStoreError("mesh database unavailable")
        return await run_turn_mutation_async(lambda: operation(db, raw))
    except TurnQueueError as err:
        http = core._turn_queue_http(err)
        if http.status_code == 401:
            http.headers = {"WWW-Authenticate": _SENDER_AUTH_SCHEME}
        raise http


def build_router(
    orchestrator: Any, *, require_auth: Callable[..., Any], bearer: HTTPBearer
) -> APIRouter:
    router = APIRouter()

    @router.get("/api/agent/peers", responses={200: {"model": MeshPeerPage}})
    async def api_mesh_peers(
        after: str = Query("", max_length=256, pattern=r"^[A-Za-z0-9_.:\-]*$"),
        authorization: str | None = Security(_MESH_SENDER_HEADER),
    ) -> JSONResponse:
        def read(db: Any, capability: str) -> dict[str, Any]:
            page = db.mesh_peers(capability, after)
            live = db.live_managed_backends()
            for peer in page["peers"]:
                node = orchestrator._managed_carrier_node(SimpleNamespace(**peer))
                peer["carrier_ready"] = peer["backend"] in live.get(node, ())
            return page

        result = await _as_mesh_sender(authorization, read)
        return JSONResponse(MeshPeerPage.model_validate(result).model_dump())

    @router.post(
        "/api/agent/capacity-requests",
        status_code=202,
        responses={202: {"model": CapacityRequestOut, "description": "Durable receipt."}},
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {"schema": CapacityRequestBody.model_json_schema()}
                },
            }
        },
    )
    async def api_request_capacity(
        request: Request,
        authorization: str | None = Security(_MESH_SENDER_HEADER),
    ) -> JSONResponse:
        """An agent asks for a new agent. The gateway decides, allocates and reports;
        the caller never creates a session. Authenticated before the body is parsed."""
        from src.services import capacity_allocation

        await _as_mesh_sender(authorization, lambda db, raw: db.capacity_requester(raw))
        body = core._parse_json_model(
            CapacityRequestBody, await request.body(), request.headers.get("content-type")
        )
        result = await _as_mesh_sender(
            authorization,
            lambda db, raw: capacity_allocation.request(orchestrator, db, raw, body),
        )
        if result["state"] == "allocating":
            from src.control.turn_scheduler import notify_turn_queue_changed

            notify_turn_queue_changed()
        return JSONResponse(CapacityRequestOut(**result).model_dump(), status_code=202)

    @router.get("/api/agent/capacity-requests", responses={200: {"model": CapacityRequestOut}})
    async def api_capacity_request_status(
        operation_id: str = Query(min_length=1, max_length=256),
        authorization: str | None = Security(_MESH_SENDER_HEADER),
    ) -> JSONResponse:
        result = await _as_mesh_sender(
            authorization, lambda db, raw: db.capacity_status(raw, operation_id)
        )
        return JSONResponse(CapacityRequestOut(**result).model_dump())

    @router.get(
        "/api/recovery-attention",
        dependencies=[Depends(require_auth)],
        responses={200: {"model": RecoveryAttentionPage}},
    )
    def api_recovery_attention(after: str = Query(default="", max_length=128)) -> JSONResponse:
        if not _RECOVERY_READ_SLOTS.acquire(blocking=False):
            raise HTTPException(status_code=429, detail={"reason": "recovery_inbox_busy"})
        try:
            db = core._db()
            if db is None:
                raise HTTPException(status_code=503, detail={"reason": "db_unavailable"})
            rows = db.list_native_recoveries(after, 26)
            page = RecoveryAttentionPage(
                items=rows[:25],
                next=rows[24]["task_id"] if len(rows) > 25 else None,
                recent=db.list_recent_native_resolutions() if not after else [],
            )
            return JSONResponse(page.model_dump(mode="json"))
        except sqlite3.Error as exc:
            raise HTTPException(status_code=503, detail={"reason": "db_unavailable"}) from exc
        finally:
            _RECOVERY_READ_SLOTS.release()

    @router.post(
        "/api/turn-requests/{task_id}/approve-recovery",
        dependencies=[Depends(require_auth)],
        responses={200: {"model": TurnRecoveryResolveOut}},
    )
    async def api_approve_native_recovery(
        task_id: str, body: NativeRecoveryApprovalBody
    ) -> JSONResponse:
        from src.control.turn_admission import run_turn_mutation_async
        from src.control.turn_queue import TurnQueueError, emit_turn_queue_changed

        db = core._db()
        if db is None:
            raise HTTPException(status_code=503, detail={"reason": "db_unavailable"})
        try:
            session_id = await run_turn_mutation_async(
                lambda: db.approve_native_recovery(task_id, body.revision)
            )
        except TurnQueueError as exc:
            raise HTTPException(status_code=exc.status_code, detail={"reason": exc.code}) from exc
        except sqlite3.Error as exc:
            raise HTTPException(status_code=503, detail={"reason": "db_unavailable"}) from exc
        emit_turn_queue_changed(
            session_id, "recovery_required", turn_id=task_id, status="recovery_required"
        )
        return JSONResponse({"ok": True, "task_id": task_id, "status": "recovery_required"})

    @router.post(
        "/api/turn-requests/{task_id}/resolve-recovery",
        dependencies=[Depends(require_auth)],
        responses={
            200: {
                "model": TurnRecoveryResolveOut,
                "description": "The held managed turn's new resolved status.",
            }
        },
    )
    def api_resolve_turn_recovery(
        task_id: str, body: TurnRecoveryResolveBody, request: Request
    ) -> JSONResponse:
        """[A82 Stage 3 rework] Operator exit for every held managed state.

        * ``claimed`` (never started) → ``requeue`` only: token-fenced release
          to pending (prompt preserved, token cleared).
        * ``running`` / ``recovery_required`` → ``failed``/``cancelled`` only,
          with ``acknowledge_uncertain``: the row enters recovery (if running)
          and is resolved through the Stage-2 ``resolve_recovery`` with the
          operator decision recorded as evidence. Never ``completed`` (no
          result) and never requeued after start (double-execution risk).
        No claim token is needed or returned."""
        from src.control.turn_queue import TurnQueueError, emit_turn_queue_changed

        db = core._db()
        if db is None:
            raise HTTPException(status_code=503, detail={"ok": False, "reason": "db_unavailable"})
        row = db.get_task(task_id)
        if not row or int(row.get("queue_protocol") or 0) != 1:
            raise HTTPException(status_code=404, detail={"ok": False, "reason": "no_managed_turn"})
        status = str(row.get("status") or "")
        token = row.get("claim_token") or ""
        decided_by: str = core._operator_or_agent(request)
        note: str = body.note if decided_by == "operator" else f"{decided_by}: {body.note}"
        try:
            if status == "claimed":
                if body.decision != "requeue":
                    raise HTTPException(
                        status_code=409,
                        detail={"ok": False, "reason": "unstarted_turn_requeue_only"},
                    )
                if not db.release_turn(task_id, token):
                    raise HTTPException(
                        status_code=409, detail={"ok": False, "reason": "state_changed"}
                    )
                from src.control.turn_scheduler import notify_managed_released

                notify_managed_released(
                    1
                )  # [A82 Stage 6 F1 / Stage 7] waiting count rose: count it + refresh
                emit_turn_queue_changed(
                    row.get("session_id"), "released", turn_id=task_id, status="pending"
                )
                return JSONResponse({"ok": True, "task_id": task_id, "status": "pending"})
            if status in ("running", "recovery_required"):
                if body.decision == "requeue":
                    raise HTTPException(
                        status_code=409,
                        detail={"ok": False, "reason": "started_turn_cannot_requeue"},
                    )
                if not body.acknowledge_uncertain:
                    raise HTTPException(
                        status_code=409, detail={"ok": False, "reason": "acknowledgement_required"}
                    )
                if row.get("backend") == "opencode-server":
                    if status != "recovery_required" or body.native_revision is None:
                        raise HTTPException(
                            status_code=409, detail={"reason": "native_quiescence_required"}
                        )
                    session_id, outcome = db.request_native_resolution(
                        task_id, body.native_revision, body.decision, note
                    )
                    held = outcome == "recovery_required"
                    if not held:
                        from src.control.turn_scheduler import notify_turn_queue_changed

                        notify_turn_queue_changed()  # the session's queue is released
                    emit_turn_queue_changed(
                        session_id,
                        "recovery_required" if held else "resolved",
                        turn_id=task_id,
                        status=outcome,
                    )
                    return JSONResponse({"ok": True, "task_id": task_id, "status": outcome})
                if status == "running":
                    db.enter_recovery(task_id, token, reason=f"{decided_by}: {body.note}"[:500])
                evidence = {
                    "source": "operator",
                    "decided_by": decided_by,
                    "task_id": task_id,
                    "quiescent": True,
                    "terminal": True,
                    "terminal_status": body.decision,
                    "acknowledged_uncertain": True,
                    "note": body.note,
                }
                res = db.resolve_recovery(task_id, token, evidence, resolved_status=body.decision)
                from src.control.turn_scheduler import notify_turn_queue_changed

                notify_turn_queue_changed()  # [A82 Stage 4a] slot freed
                emit_turn_queue_changed(
                    row.get("session_id"),
                    "resolved",
                    turn_id=task_id,
                    status=str(res.resolved_status),
                )
                return JSONResponse({"ok": True, "task_id": task_id, "status": res.resolved_status})
        except TurnQueueError as e:
            raise HTTPException(
                status_code=getattr(e, "status_code", 409), detail={"ok": False, "reason": e.code}
            )
        except sqlite3.Error as exc:
            raise HTTPException(status_code=503, detail={"reason": "db_unavailable"}) from exc
        raise HTTPException(
            status_code=409, detail={"ok": False, "reason": "not_resolvable", "status": status}
        )

    async def _turn_request_principal(
        request: Request,
        creds: HTTPAuthorizationCredentials | None = Security(bearer),
    ) -> Any | None:
        """[A82 Stage 5] The admission resource's two auth scopes (packet §3.13).
        ``Authorization: AITeamSender <capability>`` ⇒ a scoped agent sender,
        validated against THIS target before the body is parsed (returns the
        canonical ``SenderIdentity``). Anything else ⇒ the unchanged operator
        bearer check (returns None). A shared bearer is never an agent
        identity and a capability never authenticates an operator."""
        scheme, _, value = (request.headers.get("authorization") or "").partition(" ")
        if scheme.strip().lower() == _SENDER_AUTH_SCHEME.lower():
            sender = await core._validate_agent_sender(
                value.strip(), str(request.path_params.get("session_id") or "")
            )
            request.state.caller = await asyncio.to_thread(core._named_agent, sender.session_id)
            return sender
        await require_auth(request, creds)
        return None

    @router.post(
        "/api/sessions/{session_id}/turn-requests",
        status_code=202,
        responses={
            202: {
                "model": TurnRequestReceiptOut,
                "description": "Admission receipt for the queued turn "
                "(the handler responds 202 Accepted).",
            }
        },
    )
    async def api_create_turn_request(
        session_id: str,
        request: Request,
        sender: Any | None = Depends(_turn_request_principal),
    ) -> JSONResponse:
        """Acknowledge a managed instruction only after canonical admission.
        The body (byte-capped by ``BodyCapMiddleware``) is read and validated
        only after authentication: unauthenticated input is 401, never 422."""
        from src.control.turn_queue import TurnAdmission

        body = core._parse_turn_request_body(
            await request.body(), request.headers.get("content-type")
        )

        session = await asyncio.to_thread(core._session_for_turn, orchestrator, session_id)
        if session is None:
            if sender is not None:  # validated just now; vanished ⇒ out of scope
                raise HTTPException(
                    status_code=403, detail={"ok": False, "reason": "scope_forbidden"}
                )
            raise HTTPException(
                status_code=404, detail={"ok": False, "reason": "session_not_found"}
            )
        if sender is not None:
            idem = request.headers.get("idempotency-key")
            if idem is not None and idem != body.operation_id:
                raise HTTPException(
                    status_code=422, detail={"ok": False, "reason": "operation_id_mismatch"}
                )
        protected_actor_identity: str | None = None
        if sender is None and session.case_role == "manager":
            protected_actor_identity = core._web_owner_actor_identity(
                request.headers.get("authorization", ""),
            )
        if not await core._session_turn_queue_enrolled(session_id):
            raise HTTPException(
                status_code=409, detail={"ok": False, "reason": "session_not_enrolled"}
            )
        speaks_for_owner: bool = core._speaks_for_owner(request)
        if sender is not None:
            admitted = await core._submit_agent_instruction(orchestrator, body, session, sender)
        else:
            admitted = await core._submit_managed_instruction(
                orchestrator,
                InstructionBody(description=body.body),
                session,
                body.operation_id,
                principal=None if speaks_for_owner else core.AUTOMATION_PRINCIPAL,
                protected_actor_identity=protected_actor_identity,
            )
        if not isinstance(admitted, TurnAdmission):
            raise HTTPException(
                status_code=503, detail={"ok": False, "reason": "admission_receipt_missing"}
            )
        # [A82 Stage 6] The receipt reads the COMMITTED row (a replay reports the
        # current status/revision, e.g. after an edit) — never the request.
        db = core._db()
        row: dict[str, Any] | None = None
        if db is not None:
            try:
                row = await asyncio.to_thread(db.get_turn_request, str(admitted))
            except Exception:  # noqa: BLE001 — committed; the receipt falls back to the admission
                row = None
        receipt = TurnRequestReceiptOut(
            turn_id=str(admitted),
            task_id=str(admitted),
            status=str((row or {}).get("status") or admitted.status),
            revision=int((row or {}).get("revision") or admitted.revision),
            queue_sequence=(row or {}).get("queue_sequence", admitted.queue_sequence),
            queue_position=(row or {}).get("queue_position"),
            accepted_at=(row or {}).get("created_at"),
            idempotent_replay=bool(admitted.idempotent_replay),
        )
        if sender is not None:
            receipt.source = "agent"
            receipt.sender_session_id = sender.session_id
        else:
            # [A82 Stage 6 F5b] server-derived, never the request
            receipt.source = "operator" if speaks_for_owner else "automation"
        return JSONResponse(receipt.model_dump(), status_code=202)

    def _require_queue_db() -> Any:
        db = core._db()
        if db is None:
            raise HTTPException(status_code=503, detail={"ok": False, "reason": "db_unavailable"})
        return db

    async def _turn_mutation_http(db: Any, task_id: str, err: Exception) -> HTTPException:
        """[A82 Stage 6] A refused queue mutation; a 409 (stale revision or
        consumption race) carries a SAFE current summary so the client refetches
        instead of overwriting (design §4)."""
        http = core._turn_queue_http(err)
        if http.status_code == 409:
            try:
                row = await asyncio.to_thread(db.get_turn_request, task_id)
            except Exception:  # noqa: BLE001 — the 409 itself stays truthful
                row = None
            if row is not None:
                http.detail = {
                    **http.detail,
                    "current": TurnRequestSummaryOut.from_row(
                        {
                            **row,
                            "preview": str(row.get("body") or "")[:2048]
                            .encode("utf-8")[:2048]
                            .decode("utf-8", errors="ignore"),
                        },
                    ).model_dump(),
                }
        return http

    def _if_match_revision(raw: str) -> int:
        """[A82 Stage 6 F5c] The expected revision from ``If-Match``: a bare
        ``3`` or a strong entity-tag ``"3"``. A weak tag (``W/"3"``) never
        matches under the strong comparison If-Match requires (RFC 9110
        §13.1.1) ⇒ 412; anything else ⇒ 422."""
        tag: str = raw.strip()
        if tag.startswith("W/"):
            raise HTTPException(
                status_code=412, detail={"ok": False, "reason": "weak_etag_never_matches"}
            )
        if len(tag) >= 2 and tag[0] == tag[-1] == '"':
            tag = tag[1:-1]
        if not (tag.isascii() and tag.isdigit()) or int(tag) < 1:
            raise HTTPException(status_code=422, detail={"ok": False, "reason": "invalid_if_match"})
        return int(tag)

    async def _operator_human_turn(db: Any, task_id: str) -> dict[str, Any]:
        row = await asyncio.to_thread(db.get_turn_request, task_id)
        if row is None:
            raise HTTPException(status_code=404, detail={"ok": False, "reason": "turn_not_found"})
        if row["turn_source"] not in ("human", "operator") or row["turn_kind"] != "instruction":
            raise HTTPException(status_code=403, detail={"ok": False, "reason": "not_human_turn"})
        return row

    @router.get(
        "/api/sessions/{session_id}/turn-requests",
        dependencies=[Depends(require_auth)],
        response_model=TurnRequestPageOut,
    )
    def api_list_turn_requests(
        session_id: str,
        cursor: int = Query(0, ge=0),
        limit: int = Query(50, ge=1, le=100),
    ) -> TurnRequestPageOut:
        """Cursor page (run order) of the session's open managed turns."""
        from src.control.turn_queue import TurnQueueError

        db = _require_queue_db()
        try:
            page: dict[str, Any] = db.list_turn_requests(
                session_id, after_sequence=cursor, limit=limit
            )
        except TurnQueueError as err:
            raise core._turn_queue_http(err)
        return TurnRequestPageOut.model_validate(
            {
                **page,
                "turns": [TurnRequestSummaryOut.from_row(t) for t in page["turns"]],
            }
        )

    @router.get(
        "/api/turn-requests/{task_id}",
        dependencies=[Depends(require_auth)],
        response_model=TurnRequestDetailOut,
    )
    def api_get_turn_request(task_id: str) -> TurnRequestDetailOut:
        from src.control.turn_queue import TurnQueueError

        db = _require_queue_db()
        try:
            row = db.get_turn_request(task_id)
        except TurnQueueError as err:
            raise core._turn_queue_http(err)
        if row is None:
            raise HTTPException(status_code=404, detail={"ok": False, "reason": "turn_not_found"})
        return TurnRequestDetailOut.from_row(row)

    @router.patch(
        "/api/turn-requests/{task_id}",
        dependencies=[Depends(require_auth)],
        response_model=TurnRequestDetailOut,
    )
    async def api_edit_turn_request(
        task_id: str,
        request: Request,
        body: TurnRequestEditBody,
        if_match: str = Header(alias="If-Match", max_length=64),
    ) -> TurnRequestDetailOut:
        """Conditional edit of a QUEUED human turn (expected revision in
        If-Match). Sequence, recipient, source and Case never change."""
        from src.control.turn_admission import run_turn_mutation_async
        from src.control.turn_queue import TurnQueueError, emit_turn_queue_changed
        from src.control.turn_scheduler import notify_turn_queue_changed

        if not core._speaks_for_owner(request):
            # The turn stays the owner's in the chat, so nobody else may write it. An agent
            # can still withdraw the turn, which is recorded under its own name.
            raise HTTPException(status_code=403, detail={"ok": False, "reason": "owner_required"})
        revision: int = _if_match_revision(if_match)
        db = _require_queue_db()
        row = await _operator_human_turn(db, task_id)
        try:
            await run_turn_mutation_async(
                lambda: db.revise_turn(
                    task_id, revision, body=body.body, actor=core._operator_or_agent(request)
                ),
            )
        except TurnQueueError as err:
            raise await _turn_mutation_http(db, task_id, err)
        notify_turn_queue_changed()
        emit_turn_queue_changed(row["session_id"], "edited", turn_id=task_id, status="queued")
        current = await asyncio.to_thread(db.get_turn_request, task_id)
        return TurnRequestDetailOut.from_row(current or row)

    @router.post(
        "/api/turn-requests/{task_id}/withdraw",
        dependencies=[Depends(require_auth)],
        response_model=TurnRequestSummaryOut,
    )
    async def api_withdraw_turn_request(
        task_id: str,
        request: Request,
        if_match: str = Header(alias="If-Match", max_length=64),
    ) -> TurnRequestSummaryOut:
        """Withdraw ONLY this queued human turn (auditable; never a deletion and
        never an execution failure). Its written Case lineage is voided."""
        from src.control.turn_admission import run_turn_mutation_async
        from src.control.turn_queue import TurnQueueError, emit_turn_queue_changed
        from src.control.turn_scheduler import notify_turn_queue_changed

        revision: int = _if_match_revision(if_match)
        db = _require_queue_db()
        row = await _operator_human_turn(db, task_id)
        try:
            await run_turn_mutation_async(
                lambda: db.withdraw_turn(
                    task_id, revision, actor=core._operator_or_agent(request), void_lineage=True
                ),
            )
        except TurnQueueError as err:
            raise await _turn_mutation_http(db, task_id, err)
        void = getattr(orchestrator, "_void_withdrawn_lineage", None)
        if callable(void):
            try:
                await asyncio.to_thread(void, task_id)
            except Exception as e:  # noqa: BLE001 — stays `void`; the scheduler sweep re-runs it
                logger.warning("event=managed_void_lineage_deferred task_id=%s err=%s", task_id, e)
        notify_turn_queue_changed()
        emit_turn_queue_changed(row["session_id"], "withdrawn", turn_id=task_id, status="withdrawn")
        current = await asyncio.to_thread(db.get_turn_request, task_id)
        return TurnRequestSummaryOut.from_row({**(current or row), "preview": ""})

    async def _set_queue_paused(session_id: str, paused: bool) -> TurnQueueControlOut:
        from src.control.turn_admission import set_queue_paused_async
        from src.control.turn_queue import TurnQueueError

        db = _require_queue_db()
        try:
            state = await set_queue_paused_async(db, session_id, paused)
        except TurnQueueError as err:
            raise core._turn_queue_http(err)
        return TurnQueueControlOut.model_validate(state)

    @router.post(
        "/api/sessions/{session_id}/turn-requests/pause",
        dependencies=[Depends(require_auth)],
        response_model=TurnQueueControlOut,
    )
    async def api_pause_turn_requests(session_id: str) -> TurnQueueControlOut:
        """Persist an operator queue pause (survives restart). Nothing queued
        activates until an explicit resume; the active turn is not touched."""
        return await _set_queue_paused(session_id, True)

    @router.post(
        "/api/sessions/{session_id}/turn-requests/resume",
        dependencies=[Depends(require_auth)],
        response_model=TurnQueueControlOut,
    )
    async def api_resume_turn_requests(session_id: str) -> TurnQueueControlOut:
        """Clear ONLY the operator pause / operator-stop hold. Recovery, Case,
        provider-deadline and approval gates keep holding."""
        return await _set_queue_paused(session_id, False)

    @router.post(
        "/api/sessions/{session_id}/turn-requests/enroll",
        dependencies=[Depends(require_auth)],
        responses={
            200: {
                "model": TurnEnrollmentOut,
                "description": "Enrollment state after the operation.",
            }
        },
    )
    async def api_enroll_turn_queue(session_id: str) -> JSONResponse:
        """[A82 Stage 7] Operator enrollment onto the managed turn queue (design
        §10 step 6). Enrollment is permanent after the cutover; typed
        refusal (409 + reason) for a busy / closed session, legacy work, or a
        carrier without managed capability; 503 without the canonical DB."""
        from src.control.turn_queue import TurnQueueError

        enroll = getattr(orchestrator, "enroll_session_turn_queue", None)
        if not callable(enroll):
            raise HTTPException(
                status_code=503, detail={"ok": False, "reason": "enrollment_unavailable"}
            )
        try:
            changed = await enroll(session_id)
        except TurnQueueError as err:
            raise core._turn_queue_http(err)
        return JSONResponse(
            {"ok": True, "session_id": session_id, "enrolled": True, "changed": bool(changed)}
        )

    @router.post(
        "/api/sessions/{session_id}/turn-requests/unenroll",
        dependencies=[Depends(require_auth)],
        responses={
            200: {
                "model": TurnEnrollmentOut,
                "description": "Enrollment state after the operation.",
            }
        },
    )
    async def api_unenroll_turn_queue(session_id: str) -> JSONResponse:
        """[A82 Stage 7] Rollback exit (design §10 step 8): remove enrollment only
        when no waiting/active/recovery managed obligation remains (409
        ``managed_obligation_remaining`` otherwise). Not flag-gated."""
        from src.control.turn_queue import TurnQueueError

        unenroll = getattr(orchestrator, "unenroll_session_turn_queue", None)
        if not callable(unenroll):
            raise HTTPException(
                status_code=503, detail={"ok": False, "reason": "enrollment_unavailable"}
            )
        try:
            changed = await unenroll(session_id)
        except TurnQueueError as err:
            raise core._turn_queue_http(err)
        return JSONResponse(
            {"ok": True, "session_id": session_id, "enrolled": False, "changed": bool(changed)}
        )

    return router
