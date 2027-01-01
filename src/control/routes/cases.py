"""Manager / Case routes — boot a Manager, open/close/review Cases, waits, spec/decompose,
operator controls.

Mounted by ``control_api.build_control_api``; route map: docs/backend/ARCHITECTURE.md "2b.
Manager / Case surface". Module-level helpers are looked up as ``core.<name>`` so tests that
monkeypatch ``control_api`` keep reaching these handlers.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import threading
import uuid
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Path, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.requests import ClientDisconnect

from config import config
from src.control import control_api as core
from src.control.control_api import (
    _REASON_STATUS,
    CaseCloseBody,
    CaseDecomposeBody,
    CaseInterruptBody,
    CaseOpenBody,
    CaseOperatorCloseBody,
    CaseOrphanSweepBody,
    CasePublishArtifactBody,
    CaseResumeBody,
    CaseReviewBody,
    CaseSpecBody,
    CaseSpecReviewBody,
    CaseStateBody,
    CaseWaitGroupBody,
    ManagerInvokeBody,
    logger,
)
from src.control.db import (
    CaseCapabilityRecord,
    CaseClaimInput,
    CaseObligationInput,
    ScopeForbiddenError,
)
from src.control.request_keys import RequestKey, RequestKeyRecord
from src.control.routes import _request_keys as request_keys
from src.control.routes._responses import CommandResult
from src.control.turn_queue import BackingStoreError, TurnQueueError
from src.control.turn_scheduler import notify_turn_queue_changed
from src.core.interfaces import SessionStatus


# --- OpenAPI response models (documentation only) ----------------------------
# Describe the success body of the flagship case endpoints in the generated
# OpenAPI spec. Handlers return ``JSONResponse`` directly (declared via
# ``responses=``), so nothing is re-serialised or filtered at runtime.
class OpenCaseOut(BaseModel):
    ok: bool
    case_id: str


# Manager invoke refusals decided before a Session or Case exists.
NOTHING_CHANGED: frozenset[str] = request_keys.NOTHING_CHANGED | {"manager_backend_unsupported"}


def close_unavailable() -> HTTPException:
    """The database could not check or record a close; the Case was not closed."""
    return HTTPException(
        status_code=503, detail={"ok": False, "closed": False, "reason": "db_unavailable"}
    )


class CloseCaseOut(BaseModel):
    """Structured close decision. ``ok:false`` with a ``reason`` is a refusal
    (unmet criteria, open child work, pending approval) — a normal 200 signal,
    not an HTTP error."""

    ok: bool
    closed: bool
    reason: str | None = None


class RecordReviewOut(BaseModel):
    ok: bool
    event_type: str
    event_id: str


class ProtectedSubmissionBody(BaseModel):
    obligation_id: str = Field(min_length=1, max_length=128)
    task_id: str = Field(min_length=1, max_length=256)
    claims: list[CaseClaimInput] = Field(min_length=1, max_length=32)


class ProtectedSubmissionReviewBody(BaseModel):
    receipt_id: str = Field(min_length=1, max_length=128)
    verdict: str = Field(min_length=1, max_length=32)
    inspected_digests: dict[str, str] = Field(min_length=1, max_length=64)
    challenge: dict[str, Any] = Field(default_factory=dict)


class ProtectedClosureReviewBody(BaseModel):
    receipt_id: str = Field(min_length=1, max_length=128)
    verdict: str = Field(min_length=1, max_length=32)
    challenge: dict[str, Any] = Field(min_length=1, max_length=16)


class ProtectedContractRevisionBody(BaseModel):
    expected_revision: int = Field(ge=1)
    interpretation: str = Field(min_length=1, max_length=65536)
    obligations: list[CaseObligationInput] = Field(min_length=1, max_length=32)
    completion_criteria: list[str] = Field(default_factory=list, max_length=32)


class ProtectedEvidenceOut(BaseModel):
    case_id: str
    submission_id: str
    revision: int
    reference_id: str
    kind: str
    source_id: str
    content: str
    digest: str
    read_id: str


class ProtectedSubmissionOut(BaseModel):
    ok: bool
    submission_id: str
    revision: int


class ProtectedSubmissionDetailOut(BaseModel):
    ok: bool
    submission: dict[str, Any]


class ProtectedReceiptOut(BaseModel):
    ok: bool
    receipt_id: str
    revision: int


class ProtectedContractRevisionOut(BaseModel):
    ok: bool
    case_id: str
    revision: int


# --- Reusable sub-shapes -----------------------------------------------------
class WaitOutcome(BaseModel):
    task_id: str
    outcome: str


class PendingTask(BaseModel):
    task_id: str


class WatchedJobWait(BaseModel):
    job_id: str
    case_id: str
    state: str
    outcome: str | None = None


class ReviewSummary(BaseModel):
    verdict: str | None
    reason: str | None
    event_type: str


# --- Per-endpoint success envelopes (documentation only) ---------------------
class ManagerInvokeOut(CommandResult):
    session_id: str
    case_id: str
    task_id: str


class ReconcileWorkerWaitsOut(CommandResult):
    resolved: list[WaitOutcome]
    pending: list[PendingTask]
    watched_jobs: list[WatchedJobWait] = Field(default_factory=list)


class InboxResolvedEntry(BaseModel):
    task_id: str
    outcome: str
    case_id: str


class AgentInboxOut(CommandResult):
    session_id: str
    resolved: list[InboxResolvedEntry]
    pending: list[PendingTask]
    watched_jobs: list[WatchedJobWait] = Field(default_factory=list)


class ArmWaitGroupOut(CommandResult):
    event_id: int | None = None


class JobWatchOut(CommandResult):
    state: str | None = None


class AssignmentResumeOut(BaseModel):
    status: str
    assignment_id: str


class PublishArtifactOut(CommandResult):
    link_id: int
    event_id: str
    artifact_id: str


class PublishSpecOut(CommandResult):
    link_id: int
    event_id: str
    artifact_id: str
    spec_id: str


class RecordSpecReviewOut(CommandResult):
    spec_id: str
    verdict: str
    passed: bool
    total: int
    max: int
    threshold: int
    critical_zero: bool
    missing: list[str]
    out_of_range: list[str]
    event_id: str
    event_type: str


class DecomposeCaseOut(CommandResult):
    task_keys: list[str]
    order: list[str]
    link_ids: list[int | None]


class WorkerBrief(BaseModel):
    task_id: str
    finished: bool
    outcome: str | None
    latest_review: ReviewSummary | None


class WaitGroupBrief(BaseModel):
    wait_group_id: str
    condition: str
    members: list[str]
    satisfied: bool
    presented_task_ids: list[str]
    retire: bool


class CaseBrief(BaseModel):
    case_id: str
    objective: str
    status: str | None
    current_stage: str | None
    completion_criteria: list[dict]
    round_cap: int
    rounds_used: int
    rounds_remaining: int
    workers: list[WorkerBrief]
    worker_session_ids: list[str]
    latest_review: ReviewSummary | None
    open_waits: list[str]
    ready_waits: list[str]
    wait_groups: list[WaitGroupBrief]
    assignments: list[dict]
    # Present only for a protected Case.
    acceptance: dict | None = None


class CaseBriefOut(CommandResult):
    brief: CaseBrief


class InterruptCaseOut(CommandResult):
    cancelled_tasks: list[str]
    already: bool
    status: str


class OrphanCandidate(BaseModel):
    case_id: str
    manager_session_id: str | None
    manager_status: str | None
    reason: str
    disposition: str


class OrphanCleaned(OrphanCandidate):
    result: dict


class OrphanSweepOut(CommandResult):
    dry_run: bool
    scanned: int
    candidates: list[OrphanCandidate]
    cleaned: list[OrphanCleaned]
    refused: list[OrphanCleaned]
    skipped: int
    expired_approvals: int


class SetCaseStateOut(CommandResult):
    changed: bool | None = None
    status: str
    cancelled_tasks: list[str] | None = None
    already: bool | None = None


class CaseResumeStateOut(BaseModel):
    case_id: str
    paused: bool
    pause: dict | None
    quota: dict
    manager_session_id: str | None
    manager_session_status: str | None
    recommended_mode: str
    estimate: dict | None
    pending_approval: dict | None
    auto: bool
    enabled: bool
    modes: list[str]


class CaseResumeOut(CommandResult):
    reason: str
    case_id: str
    mode: str
    session_id: str


class OperatorCloseOut(CommandResult):
    closed: bool


def build_router(
    orchestrator: Any,
    *,
    require_auth: Callable[..., Any],
    idem_put: Callable[..., Any],
    idem_guard: Callable[..., Any],
    idem_guard_async: Callable[..., Any],
) -> APIRouter:
    router = APIRouter(dependencies=[Depends(require_auth)])
    job_watch_slots = threading.BoundedSemaphore(4)
    case_write_slots = threading.BoundedSemaphore(4)
    case_review_slots = threading.BoundedSemaphore(2)
    case_evidence_slots = threading.BoundedSemaphore(4)
    orphan_sweep_slot = threading.BoundedSemaphore(1)

    def dashboard_operator(request: Request) -> str | None:
        authorization: str = request.headers.get("authorization", "")
        if not core._is_explicit_dashboard_credential(authorization):
            return None
        return "operator:web:" + hashlib.sha256(authorization.encode("utf-8")).hexdigest()[:24]

    def case_store() -> Any:
        from src.control.db import get_db

        db = get_db()
        if db is None:
            raise HTTPException(status_code=503, detail="Case store unavailable")
        return db

    def protected_case_db(case_id: str) -> Any:
        db = case_store()
        case = db.get_flow_run(case_id)
        if case is None or not case.get("protected_case"):
            raise HTTPException(status_code=404, detail="Protected Case not found")
        return db

    def is_protected_case(case_id: str) -> bool:
        case = case_store().get_flow_run(case_id)
        return bool(case and case.get("protected_case"))

    def require_case_capability(request: Request, case_id: str, role: str, action: str) -> Any:
        case = case_store().get_flow_run(case_id)
        if case is None:
            raise HTTPException(status_code=404, detail="Case not found")
        if not case.get("protected_case"):
            if role != "manager":
                raise HTTPException(status_code=404, detail="Protected Case not found")
            # Legacy Cases retain their existing bearer-authenticated route
            # behavior; this synthetic identity is never accepted for protected
            # Cases, whose authority comes only from the claim capability.
            session_id = request.query_params.get("session_id")
            return CaseCapabilityRecord(
                capability_id="legacy-bearer",
                case_id=case_id,
                session_id=session_id,
                principal_id=session_id or "manager",
                role="manager",
                actions=[action],
                assignment_id=None,
                submission_id=None,
                revision=None,
                expires_at="",
            )
        capability = getattr(request.state, "case_capability", None)
        if (
            capability is None
            or capability.case_id != case_id
            or capability.role != role
            or action not in capability.actions
        ):
            raise HTTPException(status_code=403, detail="Protected Case capability required")
        return capability

    @router.post(
        "/api/manager",
        responses={
            200: {
                "model": ManagerInvokeOut,
                "description": "The invoked Manager session + its first Case/task.",
            }
        },
    )
    async def api_manager(
        body: ManagerInvokeBody,
        request: Request,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> JSONResponse:
        """[A38] Invoke a Manager: create a Case-owning session, open one Case, and
        deliver the objective as its first assignment. Translates an admission block
        to a clean 409, like /api/instructions."""
        from src.control.turn_queue import TurnQueueError
        from src.orchestrator import HarnessAdmissionBlocked

        manager_cache_key: str | None = idempotency_key
        # A protected invoke has its own durable identity; any other stores its key.
        key: RequestKey | None = None
        if not config.mesh.protected_cases_enabled:
            key = request_keys.request_key("manager", request, idempotency_key, body)
            manager_cache_key = request_keys.lock_name(key)
        if config.mesh.protected_cases_enabled:
            if not body.objective.strip() or len(body.objective.encode("utf-8")) > 8192:
                raise HTTPException(
                    status_code=422,
                    detail="Protected Case objective must be nonempty and at most 8 KiB",
                )
            if not idempotency_key or len(idempotency_key) > 256:
                raise HTTPException(
                    status_code=422,
                    detail="Protected Case admission requires a bounded Idempotency-Key",
                )
            authorization: str = request.headers.get("authorization", "")
            if not core._is_explicit_dashboard_credential(authorization):
                raise HTTPException(
                    status_code=403,
                    detail="Protected Case admission requires an explicit dashboard credential",
                )
            if body.backend.casefold() == "opencode":
                raise HTTPException(
                    status_code=409,
                    detail="Protected Manager identity is not isolated for the OpenCode backend",
                )
            body_digest: str = hashlib.sha256(
                json.dumps(
                    body.model_dump(mode="json"),
                    ensure_ascii=False,
                    separators=(",", ":"),
                    sort_keys=True,
                ).encode("utf-8"),
            ).hexdigest()
            credential_digest: str = hashlib.sha256(authorization.encode("utf-8")).hexdigest()
            manager_cache_key = hashlib.sha256(
                f"{credential_digest}:{idempotency_key}:{body_digest}".encode(),
            ).hexdigest()

        async with idem_guard_async("manager", manager_cache_key) as cached:
            if cached is not None:
                return JSONResponse(cached)

            # Set with ``key``: names the session before the invoke creates it.
            new_session_id: str = ""
            try:
                invoke_args = dict(
                    objective=body.objective,
                    repo_path=body.repo_path,
                    backend=body.backend,
                    model=body.model,
                    node_id=body.node_id or "__local__",
                    completion_criteria=body.completion_criteria,
                    context_refs=body.context_refs,
                    branch=body.branch,
                    continued_from=body.continued_from,
                    continue_inline=body.continue_inline,
                    continues=body.continues,
                )
                if config.mesh.protected_cases_enabled:
                    operator_identity: str = (
                        "operator:web:"
                        + hashlib.sha256(
                            authorization.encode("utf-8"),
                        ).hexdigest()[:24]
                    )
                    invoke_args["protected_owner"] = {
                        "actor_identity": operator_identity,
                        "source_kind": "web",
                        "source_ref": idempotency_key,
                        "invocation_id": idempotency_key,
                    }
                if key is not None:
                    new_session_id = uuid.uuid4().hex[:12]
                    stored = await asyncio.to_thread(request_keys.reserve, key, new_session_id)
                    if stored is not None:
                        return await asyncio.to_thread(repeat_manager_invoke, key, stored)
                    invoke_args["new_session_id"] = new_session_id
                result = await orchestrator.invoke_manager(**invoke_args)
            except HarnessAdmissionBlocked as blocked:
                if key is not None:
                    await asyncio.to_thread(release_if_abandoned, key, new_session_id)
                raise core._harness_blocked_http(blocked)
            except TurnQueueError as refused:
                # [A82 pre-cutover rework, F2] Typed managed refusal (503 when
                # no carrier); invoke_manager already left nothing open.
                if key is not None:
                    await asyncio.to_thread(release_if_abandoned, key, new_session_id)
                raise core._turn_queue_http(refused)

            if not result.get("ok"):
                reason = result.get("reason") or "manager_invoke_failed"
                if key is not None and reason in NOTHING_CHANGED:
                    await asyncio.to_thread(request_keys.release, key)
                detail = {"detail": result["detail"]} if result.get("detail") else {}
                raise HTTPException(
                    status_code=_REASON_STATUS.get(reason, 400),
                    detail={"ok": False, "reason": reason, **detail},
                )

            if key is not None:
                await asyncio.to_thread(request_keys.complete, key, result)
            elif config.mesh.protected_cases_enabled:
                idem_put("manager", manager_cache_key, result)
            return JSONResponse(result)

    def release_if_abandoned(key: RequestKey, session_id: str) -> None:
        """Release the key of a refused invoke only when its undo is confirmed: no
        session, or one that is closed and holds no Case. Unreadable keeps the key."""
        try:
            session = orchestrator.session_service.store.get(session_id, strict=True)
        except BackingStoreError as exc:
            logger.warning("event=request_key_kept session_id=%s err=%s", session_id, exc)
            return
        if session is None or (
            session.status == SessionStatus.CLOSED and not session.current_case_id
        ):
            request_keys.release(key)

    def repeat_manager_invoke(key: RequestKey, stored: RequestKeyRecord) -> JSONResponse:
        """The stored answer; a reservation left unfinished is never invoked again."""
        if stored.state == "completed":
            return JSONResponse(stored.answer)
        try:
            session = orchestrator.session_service.store.get(str(stored.resource_id), strict=True)
        except BackingStoreError as exc:
            raise request_keys.store_unavailable() from exc
        if session is None:
            raise request_keys.unfinished()
        raise request_keys.unfinished(
            session_id=session.session_id, case_id=session.current_case_id
        )

    @router.post(
        "/api/cases",
        responses={200: {"model": OpenCaseOut, "description": "The opened Case id."}},
    )
    def api_open_case(body: CaseOpenBody, request: Request) -> JSONResponse:
        """[M3.3] Open a NEW Case on an existing Manager session — the seam that lets
        a single persistent Manager session run many Cases (open → dispatch → review →
        close → open the next) without spawning a fresh session each time. Returns
        ``{ok, case_id}``; 404 for an unknown session, 400 on a Case-birth failure."""
        if config.mesh.protected_cases_enabled:
            capability = getattr(request.state, "case_birth_capability", None)
            if (
                capability is None
                or capability.role != "manager"
                or "open" not in capability.actions
                or capability.session_id != body.session_id
                or body.role != "manager"
            ):
                raise HTTPException(
                    status_code=403,
                    detail="Protected Case birth requires this Manager's active trusted owner turn",
                )
            if body.round_cap is not None:
                raise HTTPException(
                    status_code=422,
                    detail="round_cap is not supported for protected Case birth",
                )
            try:
                db = case_store()
                case_id = db.open_protected_case_from_birth_capability(
                    body.objective,
                    body.session_id,
                    capability_id=capability.capability_id,
                    completion_criteria=body.completion_criteria,
                )
            except ScopeForbiddenError as exc:
                raise HTTPException(status_code=403, detail=str(exc)) from exc
            except TurnQueueError as exc:
                raise core._turn_queue_http(exc) from exc
            except ValueError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            return JSONResponse({"ok": True, "case_id": case_id})
        session = orchestrator.session_service.store.get(body.session_id)
        if session is None:
            raise HTTPException(
                status_code=404, detail={"ok": False, "reason": "session_not_found"}
            )
        case_id = orchestrator.open_case(
            body.objective,
            body.session_id,
            role=body.role or "manager",
            completion_criteria=body.completion_criteria,
            round_cap=body.round_cap,
        )
        if not case_id:
            raise HTTPException(status_code=400, detail={"ok": False, "reason": "open_case_failed"})
        return JSONResponse({"ok": True, "case_id": case_id})

    @router.post(
        "/api/cases/{case_id}/close",
        responses={
            200: {
                "model": CloseCaseOut,
                "description": "Structured close decision (ok:false is a refusal, not an error).",
            }
        },
    )
    def api_close_case(case_id: str, body: CaseCloseBody, request: Request) -> JSONResponse:
        """[A38] Authoritative Case closure (A37 ``close_case``) — the Manager's
        Decision surface. Returns the structured ``{ok, closed, reason}``: a
        REFUSAL (``ok:false`` with a human ``reason`` — unmet criteria, open child
        work, pending approval, unknown case) is a normal 200 decision signal the
        Manager must act on, NOT an HTTP error. An unavailable database is one: 503
        with ``reason: db_unavailable``, and the Case was not closed."""
        from src.control.db import get_db

        db = get_db()
        try:
            case_row = db.get_flow_run(case_id) if db is not None else None
        except sqlite3.Error as exc:
            raise close_unavailable() from exc
        actor: str = "manager"
        if case_row and case_row.get("protected_case"):
            capability = require_case_capability(request, case_id, "manager", "close")
            if body.outcome != "closed":
                raise HTTPException(
                    status_code=403,
                    detail="Protected Case cancellation requires operator authority",
                )
            actor = capability.principal_id
        result = orchestrator.close_case(
            case_id,
            outcome=body.outcome,
            actor=actor,
            criteria_reconciliation=body.criteria_reconciliation,
            continuation_plan=body.continuation_plan,
            resolve_pending_approvals=body.resolve_pending_approvals,
        )
        if result.get("reason") == "db_unavailable":
            raise close_unavailable()
        return JSONResponse(result)

    @router.post(
        "/api/cases/{case_id}/review",
        responses={
            200: {"model": RecordReviewOut, "description": "The recorded review flow-event."}
        },
    )
    def api_record_review(
        case_id: str,
        body: CaseReviewBody,
        request: Request,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> JSONResponse:
        """[M3.2] Record a Manager review verdict (accepted|rework_requested|waived)
        as the canonical ``review.*`` flow_event on the Case audit trail. Mirrors
        ``api_close_case``."""
        from src.control.db import REVIEW_VERDICT_EVENT_TYPES

        if body.verdict not in REVIEW_VERDICT_EVENT_TYPES:
            raise HTTPException(
                status_code=422,
                detail={"ok": False, "reason": "invalid_verdict"},
            )
        from src.control.db import get_db

        db = get_db()
        case_row = db.get_flow_run(case_id) if db is not None else None
        actor: str = "manager"
        if case_row and case_row.get("protected_case"):
            capability = require_case_capability(request, case_id, "manager", "record_review")
            actor = capability.principal_id
        with idem_guard("record_review", idempotency_key) as cached:
            if cached is not None:
                return JSONResponse(cached)
            try:
                result = orchestrator.record_review(
                    case_id,
                    verdict=body.verdict,
                    reason=body.reason,
                    task_id=body.task_id,
                    actor=actor,
                )
            except TurnQueueError as exc:
                raise core._turn_queue_http(exc) from exc
            except Exception as exc:
                logger.exception(
                    "event=record_review_write_failed flow_run_id=%s task_id=%s verdict=%s",
                    case_id,
                    body.task_id,
                    body.verdict,
                )
                return JSONResponse(
                    status_code=503,
                    content={
                        "ok": False,
                        "reason": "review_write_failed",
                        "retryable": True,
                        "error": str(exc)[:500],
                    },
                )
            idem_put("record_review", idempotency_key, result)
        return JSONResponse(result)

    @router.post(
        "/api/cases/{case_id}/submissions",
        responses={200: {"model": ProtectedSubmissionOut}},
    )
    def api_submit_case_evidence(
        case_id: str,
        body: ProtectedSubmissionBody,
        request: Request,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> JSONResponse:
        """Record one immutable worker result against its assigned obligation."""
        capability = require_case_capability(request, case_id, "worker", "submit")
        if not capability.assignment_id or not capability.session_id or capability.revision is None:
            raise HTTPException(
                status_code=403, detail="Submission capability lacks assignment scope"
            )
        if not idempotency_key or len(idempotency_key) > 256:
            raise HTTPException(
                status_code=422, detail="Submission requires a bounded Idempotency-Key"
            )
        if not case_write_slots.acquire(blocking=False):
            raise HTTPException(status_code=429, detail="Protected Case write capacity reached")
        try:
            db = protected_case_db(case_id)
            submission_id = db.submit_case_evidence(
                case_id=case_id,
                submission_id=idempotency_key,
                obligation_id=body.obligation_id,
                revision=capability.revision,
                assignment_id=capability.assignment_id,
                task_id=body.task_id,
                submitter_id=capability.session_id,
                claims=body.claims,
            )
            return JSONResponse(
                {"ok": True, "submission_id": submission_id, "revision": capability.revision}
            )
        except ScopeForbiddenError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except TurnQueueError as exc:
            raise core._turn_queue_http(exc) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        finally:
            case_write_slots.release()

    @router.get(
        "/api/cases/{case_id}/submissions/{submission_id}",
        responses={200: {"model": ProtectedSubmissionDetailOut}},
    )
    def api_get_case_submission(case_id: str, submission_id: str, request: Request) -> JSONResponse:
        capability = getattr(request.state, "case_capability", None)
        if (
            capability is None
            or capability.case_id != case_id
            or capability.role not in {"manager", "reviewer"}
            or "read" not in capability.actions
        ):
            raise HTTPException(status_code=403, detail="Protected Case read capability required")
        db = protected_case_db(case_id)
        submission = db.get_case_submission(case_id, submission_id)
        if submission is None:
            raise HTTPException(status_code=404, detail="Submission not found")
        if (
            not submission["current"]
            or submission["revision"] != submission["active_revision"]
            or (capability.submission_id and capability.submission_id != submission_id)
            or (capability.revision is not None and capability.revision != submission["revision"])
        ):
            raise HTTPException(status_code=409, detail="Submission is stale")
        return JSONResponse({"ok": True, "submission": submission})

    @router.get(
        "/api/cases/{case_id}/submissions/{submission_id}/evidence/{ref_id}",
        response_model=ProtectedEvidenceOut,
    )
    def api_read_case_evidence(
        case_id: str,
        submission_id: str,
        ref_id: str,
        request: Request,
        revision: int = Query(..., ge=1),
    ) -> JSONResponse:
        capability = require_case_capability(request, case_id, "reviewer", "read_evidence")
        if capability.revision != revision or (
            capability.submission_id and capability.submission_id != submission_id
        ):
            raise HTTPException(
                status_code=403, detail="Evidence read is outside reviewer capability scope"
            )
        if not case_evidence_slots.acquire(blocking=False):
            raise HTTPException(status_code=429, detail="Evidence inspection capacity reached")
        try:
            db = protected_case_db(case_id)
            source, read_id = db.read_case_submission_evidence(
                case_id=case_id,
                submission_id=submission_id,
                revision=revision,
                session_id=capability.session_id,
                ref_id=ref_id,
            )
            return JSONResponse(
                {
                    "case_id": case_id,
                    "submission_id": submission_id,
                    "revision": revision,
                    "reference_id": source.reference_id,
                    "kind": source.kind,
                    "source_id": source.source_id,
                    "content": source.content,
                    "digest": source.digest,
                    "read_id": read_id,
                }
            )
        except ScopeForbiddenError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        finally:
            case_evidence_slots.release()

    @router.post(
        "/api/cases/{case_id}/submissions/{submission_id}/review",
        responses={200: {"model": ProtectedReceiptOut}},
    )
    def api_review_case_submission(
        case_id: str,
        submission_id: str,
        body: ProtectedSubmissionReviewBody,
        request: Request,
    ) -> JSONResponse:
        capability = require_case_capability(request, case_id, "reviewer", "review")
        if (
            capability.submission_id != submission_id
            or capability.revision is None
            or not capability.session_id
        ):
            raise HTTPException(
                status_code=403, detail="Review capability does not name this submission"
            )
        if not case_review_slots.acquire(blocking=False):
            raise HTTPException(status_code=429, detail="Independent review capacity reached")
        try:
            db = protected_case_db(case_id)
            receipt_id = db.record_case_review_receipt(
                case_id=case_id,
                receipt_id=body.receipt_id,
                submission_id=submission_id,
                revision=capability.revision,
                reviewer_id=capability.session_id,
                verdict=body.verdict,
                inspected_digests=body.inspected_digests,
                challenge=body.challenge,
            )
            return JSONResponse(
                {"ok": True, "receipt_id": receipt_id, "revision": capability.revision}
            )
        except ScopeForbiddenError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        finally:
            case_review_slots.release()

    @router.post(
        "/api/cases/{case_id}/closure-review",
        responses={200: {"model": ProtectedReceiptOut}},
    )
    def api_review_case_closure(
        case_id: str,
        body: ProtectedClosureReviewBody,
        request: Request,
    ) -> JSONResponse:
        capability = require_case_capability(request, case_id, "reviewer", "review_closure")
        if capability.revision is None or not capability.session_id:
            raise HTTPException(
                status_code=403, detail="Closure review capability lacks revision scope"
            )
        if not case_review_slots.acquire(blocking=False):
            raise HTTPException(status_code=429, detail="Independent review capacity reached")
        try:
            db = protected_case_db(case_id)
            receipt_id = db.record_case_closure_receipt(
                case_id=case_id,
                receipt_id=body.receipt_id,
                revision=capability.revision,
                reviewer_id=capability.session_id,
                verdict=body.verdict,
                challenge=body.challenge,
            )
            return JSONResponse(
                {"ok": True, "receipt_id": receipt_id, "revision": capability.revision}
            )
        except ScopeForbiddenError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        finally:
            case_review_slots.release()

    @router.post(
        "/api/cases/{case_id}/contract",
        responses={200: {"model": ProtectedContractRevisionOut}},
    )
    def api_revise_case_contract(
        case_id: str,
        body: ProtectedContractRevisionBody,
        request: Request,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> JSONResponse:
        capability = getattr(request.state, "case_capability", None)
        operator_identity: str = ""
        owner_turn_session_id: str | None = None
        owner_capability_id: str | None = None
        if capability is not None:
            if capability.case_id != case_id or "revise" not in capability.actions:
                raise HTTPException(status_code=403, detail="Contract revision capability required")
            if capability.role == "manager":
                operator_identity = capability.principal_id
                owner_turn_session_id = capability.session_id
                owner_capability_id = capability.capability_id
            elif capability.role == "operator":
                operator_identity = capability.principal_id
            else:
                raise HTTPException(status_code=403, detail="Contract revision capability required")
        elif core._is_explicit_dashboard_credential(request.headers.get("authorization")):
            operator_identity = (
                "operator:web:"
                + hashlib.sha256(
                    request.headers.get("authorization", "").encode("utf-8"),
                ).hexdigest()[:24]
            )
        else:
            raise HTTPException(
                status_code=403, detail="Contract revision requires an attributable operator"
            )
        if not idempotency_key or len(idempotency_key) > 256:
            raise HTTPException(
                status_code=422, detail="Contract revision requires a bounded Idempotency-Key"
            )
        if not case_write_slots.acquire(blocking=False):
            raise HTTPException(status_code=429, detail="Protected Case write capacity reached")
        try:
            db = protected_case_db(case_id)
            revision = db.revise_case_contract(
                case_id,
                expected_revision=body.expected_revision,
                interpretation=body.interpretation,
                obligations=body.obligations,
                actor_identity=operator_identity,
                authorization_ref=idempotency_key,
                completion_criteria=body.completion_criteria,
                owner_turn_session_id=owner_turn_session_id,
                owner_capability_id=owner_capability_id,
            )
            return JSONResponse({"ok": True, "case_id": case_id, "revision": revision})
        except ScopeForbiddenError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        finally:
            case_write_slots.release()

    @router.post(
        "/api/cases/{case_id}/waits/reconcile",
        responses={
            200: {
                "model": ReconcileWorkerWaitsOut,
                "description": "The Case's inbox: resolved (finished) + pending (running).",
            }
        },
    )
    def api_reconcile_worker_waits(case_id: str, request: Request) -> JSONResponse:
        """[A46 → A104 shim, D5] What the agent inbox holds for this Case, in the
        legacy shape: ``resolved`` = finished, not yet consumed; ``pending`` = still
        running. A read of ``pending_for`` — no flag gate (it writes nothing)."""
        capability = require_case_capability(request, case_id, "manager", "wait")
        result = orchestrator.reconcile_worker_waits(case_id, actor=capability.principal_id)
        return JSONResponse(result)

    @router.get(
        "/api/agent/inbox",
        responses={
            200: {
                "model": AgentInboxOut,
                "description": "One session's inbox: resolved child completions + pending requests.",
            }
        },
    )
    def api_agent_inbox(
        session_id: str = Query(..., min_length=1, max_length=128),
    ) -> JSONResponse:
        """What the agent inbox holds for ONE session (the caller's own id, passed by
        the whoami/check_inbox MCP tools from their process env): ``resolved`` =
        finished child completions waiting to be consumed; ``pending`` = requests it
        made still running. A session-keyed read of ``pending_for`` — the ONE pending
        source; writes nothing, no flag gate."""
        return JSONResponse(orchestrator.agent_inbox_view(session_id))

    @router.post(
        "/api/cases/{case_id}/wait-group",
        responses={
            200: {"model": ArmWaitGroupOut, "description": "The armed wait-group acknowledgement."}
        },
    )
    def api_arm_wait_group(case_id: str, body: CaseWaitGroupBody, request: Request) -> JSONResponse:
        """[M3.4] Arm a Manager wait-group so the Wake-Dispatcher autonomously
        re-enters this Case when the group is satisfied. Rejects a malformed
        condition (422) and bounds the member list (413) up front."""
        cond = (body.condition or "ANY").upper()
        if cond not in ("ANY", "ALL", "NAMED"):
            raise HTTPException(
                status_code=422,
                detail={"ok": False, "reason": "invalid_condition"},
            )
        if not body.member_task_ids:
            raise HTTPException(
                status_code=422,
                detail={"ok": False, "reason": "empty_member_task_ids"},
            )
        if len(body.member_task_ids) > 256:
            raise HTTPException(
                status_code=413,
                detail={"ok": False, "reason": "too_many_members"},
            )
        capability = require_case_capability(request, case_id, "manager", "wait")
        result = orchestrator.arm_wait_group(
            case_id,
            body.wait_group_id,
            cond,
            body.member_task_ids,
            actor=capability.principal_id,
        )
        return JSONResponse(result)

    @router.post("/api/cases/{case_id}/job-watches/{job_id}", response_model=JobWatchOut)
    async def api_watch_case_job(
        request: Request,
        case_id: str = Path(pattern=r"^[A-Za-z0-9_-]{1,128}$"),
        job_id: str = Path(pattern=r"^[A-Za-z0-9_-]{1,128}$"),
        session_id: str = Query(pattern=r"^[A-Za-z0-9_-]{1,128}$"),
    ) -> JSONResponse:
        """Subscribe the current Manager to a watched job in its own Case."""
        from src.control.db import get_db

        capability = require_case_capability(request, case_id, "manager", "watch")
        if capability.session_id != session_id:
            raise HTTPException(
                status_code=403, detail="Job watch session is outside Manager capability scope"
            )

        if config.mesh.jobs_read_mode != "controller":
            raise HTTPException(status_code=503, detail="job_watch_requires_shared_controller")
        interval = int(getattr(config.mesh, "case_continuation_tick_interval_sec", 30) or 0)
        if not config.mesh.enabled or interval <= 0:
            raise HTTPException(status_code=503, detail="job_watch_dispatcher_disabled")
        if not job_watch_slots.acquire(blocking=False):
            raise HTTPException(status_code=429, detail="job_watch_busy")
        release_here = True
        try:
            if request.headers.get("content-length") not in (None, "0"):
                raise HTTPException(status_code=413, detail="job_watch_body_not_empty")
            async with asyncio.timeout(1):
                async for chunk in request.stream():
                    if chunk:
                        raise HTTPException(status_code=413, detail="job_watch_body_not_empty")

            def subscribe() -> JSONResponse:
                db = get_db()
                if db is None:
                    raise HTTPException(status_code=503, detail="job_watch_unavailable")
                result = db.watch_case_job(case_id, job_id, session_id)
                if result.get("ok"):
                    notify_turn_queue_changed()
                return JSONResponse(result)

            future = asyncio.get_running_loop().run_in_executor(None, subscribe)

            def finished(done: asyncio.Future[JSONResponse]) -> None:
                job_watch_slots.release()
                if not done.cancelled():
                    done.exception()

            future.add_done_callback(finished)
            release_here = False
            return await asyncio.shield(future)
        except (TimeoutError, ClientDisconnect):
            raise HTTPException(status_code=408, detail="job_watch_body_incomplete") from None
        except (sqlite3.Error, TurnQueueError):
            raise HTTPException(status_code=503, detail="job_watch_unavailable") from None
        finally:
            if release_here:
                job_watch_slots.release()

    @router.post(
        "/api/cases/{case_id}/artifacts",
        responses={
            200: {
                "model": PublishArtifactOut,
                "description": "The published artifact link + event.",
            }
        },
    )
    def api_publish_artifact(
        case_id: str, body: CasePublishArtifactBody, request: Request
    ) -> JSONResponse:
        """[A56/M4] Publish a durable artifact onto a Case (``artifact`` flow_link +
        ``artifact.published`` event)."""
        capability = getattr(request.state, "case_capability", None)
        if is_protected_case(case_id) and (
            capability is None
            or capability.case_id != case_id
            or capability.role != "manager"
            or "publish_artifact" not in capability.actions
        ):
            raise HTTPException(
                status_code=403,
                detail="Protected Case artifact publication requires Manager authority",
            )
        result = orchestrator.publish_artifact(
            case_id,
            body.artifact_id,
            kind=body.kind,
            title=body.title,
            uri=body.uri,
            actor=capability.principal_id if capability is not None else "manager",
            metadata=body.metadata,
        )
        return JSONResponse(result)

    @router.post(
        "/api/cases/{case_id}/spec",
        responses={
            200: {"model": PublishSpecOut, "description": "The authored spec link + event."}
        },
    )
    def api_publish_spec(case_id: str, body: CaseSpecBody, request: Request) -> JSONResponse:
        """[A56/M4] Author a spec onto a Case as durable evidence (``spec.authored``)."""
        capability = getattr(request.state, "case_capability", None)
        if is_protected_case(case_id) and (
            capability is None
            or capability.case_id != case_id
            or capability.role != "manager"
            or "plan" not in capability.actions
        ):
            raise HTTPException(
                status_code=403, detail="Protected Case planning requires Manager authority"
            )
        result = orchestrator.publish_spec(
            case_id,
            body.spec_id,
            body.body,
            title=body.title,
            actor=capability.principal_id if capability is not None else "manager",
        )
        return JSONResponse(result)

    @router.post(
        "/api/cases/{case_id}/spec-review",
        responses={
            200: {
                "model": RecordSpecReviewOut,
                "description": "The scored spec verdict + the review event.",
            }
        },
    )
    def api_record_spec_review(case_id: str, body: CaseSpecReviewBody) -> JSONResponse:
        """[A56/M4] Score a spec against R1 by a SEPARATE plan-reviewer seat; the
        verdict (accepted|rework_requested) is computed from the scores, not trusted.
        Records ``spec.review_scored`` + the canonical ``review.*`` event."""
        result = orchestrator.record_spec_review(
            case_id,
            body.spec_id,
            body.scores,
            reviewer=body.reviewer,
            reason=body.reason,
        )
        return JSONResponse(result)

    @router.post(
        "/api/cases/{case_id}/decompose",
        responses={
            200: {
                "model": DecomposeCaseOut,
                "description": "The expanded task-DAG (keys, order, link ids).",
            }
        },
    )
    def api_decompose_case(case_id: str, body: CaseDecomposeBody, request: Request) -> JSONResponse:
        """[A56/M4] Expand an APPROVED objective into a task-DAG of N ``task_attached``
        links on ONE Case (no orphan flow_runs). REFUSES (422 with a structured reason)
        unless the spec's latest scored review PASSED and the DAG is acyclic/well-formed."""
        capability = getattr(request.state, "case_capability", None)
        if is_protected_case(case_id) and (
            capability is None
            or capability.case_id != case_id
            or capability.role != "manager"
            or "plan" not in capability.actions
        ):
            raise HTTPException(
                status_code=403, detail="Protected Case planning requires Manager authority"
            )
        result = orchestrator.decompose_case(
            case_id,
            body.spec_id,
            body.tasks,
            actor=capability.principal_id if capability is not None else "manager",
        )
        if not result.get("ok"):
            # A blocked decomposition (unapproved spec / cyclic / malformed DAG) is a
            # structured refusal, not a server error — 422 so the caller can react.
            raise HTTPException(status_code=422, detail=result)
        return JSONResponse(result)

    @router.post(
        "/api/cases/{case_id}/assignments/{assignment_id}/resume",
        responses={200: {"model": AssignmentResumeOut}},
    )
    async def api_resume_assignment(
        request: Request,
        case_id: str = Path(pattern=r"^[A-Za-z0-9_-]{1,128}$"),
        assignment_id: str = Path(pattern=r"^[A-Za-z0-9_-]{1,128}$"),
        session_id: str = Query(pattern=r"^[A-Za-z0-9_-]{1,128}$"),
    ) -> JSONResponse:
        from src.control.turn_admission import run_turn_mutation_async

        capability = require_case_capability(request, case_id, "manager", "resume_assignment")
        if capability.session_id != session_id:
            raise HTTPException(
                status_code=403,
                detail="Assignment recovery session is outside Manager capability scope",
            )

        try:
            async with asyncio.timeout(1):
                async for chunk in request.stream():
                    if chunk:
                        raise HTTPException(
                            status_code=413, detail="assignment_resume_body_not_empty"
                        )

            def resume() -> JSONResponse:
                db = core._db()
                if db is None:
                    raise HTTPException(status_code=503, detail="assignment_database_unavailable")
                result = db.resume_assignment(case_id, assignment_id, session_id)
                notify_turn_queue_changed()
                return JSONResponse(result)

            return await run_turn_mutation_async(resume)
        except (TimeoutError, ClientDisconnect):
            raise HTTPException(
                status_code=408, detail="assignment_resume_body_incomplete"
            ) from None
        except TurnQueueError as exc:
            raise core._turn_queue_http(exc) from exc
        except sqlite3.Error:
            raise HTTPException(status_code=503, detail="assignment_database_unavailable") from None

    @router.get(
        "/api/cases/{case_id}/brief",
        responses={
            200: {
                "model": CaseBriefOut,
                "description": "The full working state of a Case from the DB alone.",
            }
        },
    )
    def api_get_case_brief(case_id: str, request: Request) -> JSONResponse:
        """[A54/M3.4 Job 2] The full working state of a Case from the DB ALONE — the
        Manager's single 'where am I on this Case' read for reconstructing after a
        context reset. Read-only (no flag gate — a pure read is always byte-identical
        whether the continuation feature is on or off). 404 for an unknown Case."""
        from src.control.db import get_db

        db = get_db()
        case_row = db.get_flow_run(case_id) if db is not None else None
        if case_row and case_row.get("protected_case"):
            capability = getattr(request.state, "case_capability", None)
            if capability is not None and "read" not in capability.actions:
                raise HTTPException(
                    status_code=403, detail="Protected Case read capability required"
                )
            if capability is None and not core._is_explicit_dashboard_credential(
                request.headers.get("authorization"),
            ):
                raise HTTPException(
                    status_code=403, detail="Protected Case read capability required"
                )
        result = orchestrator.get_case_brief(case_id)
        if not result.get("ok"):
            raise HTTPException(status_code=404, detail=result.get("reason") or "case_not_found")
        return JSONResponse(result)

    @router.post(
        "/api/cases/{case_id}/interrupt",
        responses={
            200: {
                "model": InterruptCaseOut,
                "description": "Interrupt result: cancelled tasks + resulting status.",
            }
        },
    )
    async def api_interrupt_case(case_id: str, body: CaseInterruptBody) -> JSONResponse:
        """[A53] KILL path: cancel a Case's in-flight worker task(s), mark it
        blocked (resumable), record flow.interrupted, escalate once. NOT flag-gated
        — a safety valve must always be reachable. Idempotent. 404 for an unknown
        or already-terminal Case; 200 with ``{ok, cancelled_tasks, already}``."""
        reason = (body.reason or "operator_kill").strip()[:64] or "operator_kill"
        result = await orchestrator.interrupt_case(case_id, actor="operator", reason=reason)
        if not result.get("ok"):
            code = 404 if result.get("reason") in ("case_not_found", "case_closed") else 503
            raise HTTPException(status_code=code, detail=result)
        return JSONResponse(result)

    @router.post(
        "/api/cases/orphans/sweep",
        responses={
            200: {
                "model": OrphanSweepOut,
                "description": "Orphan-sweep result: scanned/candidates/cleaned counts.",
            }
        },
    )
    async def api_sweep_orphaned_cases(body: CaseOrphanSweepBody, request: Request) -> JSONResponse:
        """Block stale open Cases that have no active Manager session.

        Service boundary checklist: bounded scan (limit 1..500), tiny JSON body,
        no unbounded payload reads, malformed body rejected by Pydantic, DB
        unavailable returns a structured error, and writes reuse ``interrupt_case``
        so cancellation/status/audit behaviour stays on the existing Case path.
        """
        if not orphan_sweep_slot.acquire(blocking=False):
            raise HTTPException(status_code=429, detail="Case orphan sweep already running")
        try:
            result = await orchestrator.sweep_orphaned_cases(
                limit=body.limit,
                dry_run=body.dry_run,
                reason=body.reason or "manager_session_unavailable",
                close_terminal_orphans=body.close_terminal_orphans,
                protected_operator=dashboard_operator(request),
            )
        except (sqlite3.Error, TimeoutError) as exc:
            raise HTTPException(status_code=503, detail="Case orphan sweep unavailable") from exc
        finally:
            orphan_sweep_slot.release()
        if not result.get("ok"):
            raise HTTPException(status_code=503, detail=result)
        return JSONResponse(result)

    @router.post(
        "/api/cases/{case_id}/state",
        responses={
            200: {
                "model": SetCaseStateOut,
                "description": "Case state-change result (branch-specific fields optional).",
            }
        },
    )
    async def api_set_case_state(case_id: str, body: CaseStateBody) -> JSONResponse:
        """Operator Case state control for non-terminal Cases.

        Service boundary checklist: bounded tiny JSON body, no bulk reads, no
        unbounded payload, malformed state rejected with structured result,
        dependency failure returns 503, and writes go through orchestrator
        methods that reuse the established interrupt/unblock audit paths.
        """
        result = await orchestrator.set_case_state(
            case_id,
            state=body.state,
            actor="operator",
            reason=body.reason or "operator_state_change",
        )
        if not result.get("ok"):
            code = 404 if result.get("reason") == "case_not_found" else 409
            if result.get("reason") == "db_unavailable":
                code = 503
            raise HTTPException(status_code=code, detail=result)
        return JSONResponse(result)

    @router.get(
        "/api/cases/{case_id}/resume-state",
        responses={
            200: {
                "model": CaseResumeStateOut,
                "description": "Quota-pause status, resume cost estimate, pending decision.",
            }
        },
    )
    def api_case_resume_state(case_id: str) -> JSONResponse:
        """[quota-resume] Is this Case quota-paused, when does quota return, what
        would resuming cost, and is a decision already pending?

        Service boundary checklist: read-only; three bounded indexed reads (the
        pause event, the manager link, the session's last turn) keyed on one path
        id; no unbounded payload; no scarce resource held; a missing DB or absent
        quota instrument degrades to an honest ``paused=false`` / ``known=false``
        answer rather than a fabricated one.
        """
        try:
            return JSONResponse(orchestrator.case_resume_state(case_id))
        except BackingStoreError as exc:
            # The Manager's session could not be read; "missing" would be a guess.
            raise HTTPException(
                status_code=503, detail={"ok": False, "reason": "db_unavailable"}
            ) from exc

    @router.post(
        "/api/cases/{case_id}/resume",
        responses={
            200: {
                "model": CaseResumeOut,
                "description": "The resumed Case: mode + the (re)entered Manager session.",
            }
        },
    )
    async def api_case_resume(case_id: str, body: CaseResumeBody) -> JSONResponse:
        """[quota-resume] Resume a Case NOW — the operator's manual equivalent of
        the automatic quota-restore path, deliberately the SAME leased
        ``resume_case`` call so the two can never race into two Managers.

        This is a continuation, not a fork: same Case, same objective, existing
        waits re-armed. 409 on a refusal the operator can act on (a busy Manager,
        a resume already in flight, a terminal Case), 404 on an unknown Case.
        """
        result = await orchestrator.resume_case(
            case_id,
            mode=body.mode,
            actor="operator",
        )
        if not result.get("ok"):
            code = {
                "case_not_found": 404,
                "db_unavailable": 503,
                "no_manager_link": 409,
                "manager_busy": 409,
                "resume_in_flight": 409,
                "case_terminal": 409,
            }.get(str(result.get("reason") or ""), 500)
            raise HTTPException(status_code=code, detail=result)
        return JSONResponse(result)

    @router.post(
        "/api/cases/{case_id}/operator-close",
        responses={
            200: {
                "model": OperatorCloseOut,
                "description": "Structured operator-close decision (ok:false is a refusal).",
            }
        },
    )
    def api_operator_close_case(
        case_id: str,
        body: CaseOperatorCloseBody,
        request: Request,
    ) -> JSONResponse:
        """Manual operator close for stale/non-terminal Cases.

        Service boundary checklist: bounded tiny JSON body, one bounded DB row
        read, no unbounded payload, malformed body rejected by Pydantic, DB
        unavailable returns structured 503, and closure still goes through the
        existing authoritative ``close_case`` path.
        """
        from src.control.db import _parse_completion_criteria

        note = (body.reason or "operator_manual_cancel").strip()[:256] or "operator_manual_cancel"
        reconciliation = None
        db = core._db()
        if db is None:
            raise close_unavailable()
        try:
            case = db.get_flow_run(case_id)
        except sqlite3.Error as exc:
            raise close_unavailable() from exc
        actor: str = "operator"
        if case is not None and case.get("protected_case"):
            capability = getattr(request.state, "case_capability", None)
            explicit_actor: str | None = dashboard_operator(request)
            if (
                capability is not None
                and capability.case_id == case_id
                and capability.role == "operator"
                and "cancel" in capability.actions
            ):
                actor = capability.principal_id
            elif explicit_actor is not None:
                actor = explicit_actor
            else:
                raise HTTPException(
                    status_code=403,
                    detail="Protected Case cancellation requires operator authority",
                )
        if body.waive_completion_criteria:
            criteria = _parse_completion_criteria(case.get("completion_criteria")) if case else []
            if criteria:
                reconciliation = [
                    {"criterion": c, "status": "waived", "reason": note} for c in criteria
                ]
        result = orchestrator.close_case(
            case_id,
            actor=actor,
            outcome="cancelled",
            criteria_reconciliation=reconciliation,
        )
        if not result.get("ok"):
            reason = result.get("reason")
            code = 404 if reason and str(reason).startswith("unknown case") else 409
            if reason == "db_unavailable":
                code = 503
            raise HTTPException(status_code=code, detail=result)
        if result.get("closed"):
            try:
                db.append_flow_event(
                    case_id,
                    "case.operator_cancelled",
                    actor,
                    payload={"reason": note, "outcome": "cancelled"},
                )
            except Exception as exc:
                logger.warning(
                    "event=operator_close_audit_failed flow_run_id=%s err=%s",
                    case_id,
                    exc,
                )
        return JSONResponse(result)

    return router
