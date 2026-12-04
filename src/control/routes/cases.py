"""Manager / Case routes — boot a Manager, open/close/review Cases, waits, spec/decompose,
operator controls.

Mounted by ``control_api.build_control_api``; route map: docs/backend/ARCHITECTURE.md "2b.
Manager / Case surface". Module-level helpers are looked up as ``core.<name>`` so tests that
monkeypatch ``control_api`` keep reaching these handlers.
"""
from __future__ import annotations

import asyncio
import sqlite3
import threading
from typing import Any, Callable, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Path, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.requests import ClientDisconnect

from config import config
from src.control import control_api as core
from src.control.routes._responses import CommandResult
from src.control.turn_queue import TurnQueueError
from src.control.turn_scheduler import notify_turn_queue_changed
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


# --- OpenAPI response models (documentation only) ----------------------------
# Describe the success body of the flagship case endpoints in the generated
# OpenAPI spec. Handlers return ``JSONResponse`` directly (declared via
# ``responses=``), so nothing is re-serialised or filtered at runtime.
class OpenCaseOut(BaseModel):
    ok: bool
    case_id: str


class CloseCaseOut(BaseModel):
    """Structured close decision. ``ok:false`` with a ``reason`` is a refusal
    (unmet criteria, open child work, pending approval) — a normal 200 signal,
    not an HTTP error."""
    ok: bool
    closed: bool
    reason: Optional[str] = None


class RecordReviewOut(BaseModel):
    ok: bool
    event_type: str
    event_id: str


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
    verdict: str
    reason: Optional[str]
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
    event_id: Optional[int] = None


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
    link_ids: list[Optional[int]]


class WorkerBrief(BaseModel):
    task_id: str
    finished: bool
    outcome: Optional[str]
    latest_review: Optional[ReviewSummary]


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
    status: Optional[str]
    current_stage: Optional[str]
    completion_criteria: list[dict]
    round_cap: int
    rounds_used: int
    rounds_remaining: int
    workers: list[WorkerBrief]
    worker_session_ids: list[str]
    latest_review: Optional[ReviewSummary]
    open_waits: list[str]
    ready_waits: list[str]
    wait_groups: list[WaitGroupBrief]


class CaseBriefOut(CommandResult):
    brief: CaseBrief


class InterruptCaseOut(CommandResult):
    cancelled_tasks: list[str]
    already: bool
    status: str


class OrphanCandidate(BaseModel):
    case_id: str
    manager_session_id: Optional[str]
    manager_status: Optional[str]
    reason: str
    disposition: str


class OrphanCleaned(OrphanCandidate):
    result: dict


class OrphanSweepOut(CommandResult):
    dry_run: bool
    scanned: int
    candidates: list[OrphanCandidate]
    cleaned: list[OrphanCleaned]
    skipped: int
    expired_approvals: int


class SetCaseStateOut(CommandResult):
    changed: Optional[bool] = None
    status: str
    cancelled_tasks: Optional[list[str]] = None
    already: Optional[bool] = None


class CaseResumeStateOut(BaseModel):
    case_id: str
    paused: bool
    pause: Optional[dict]
    quota: dict
    manager_session_id: Optional[str]
    manager_session_status: Optional[str]
    recommended_mode: str
    estimate: Optional[dict]
    pending_approval: Optional[dict]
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

    @router.post(
        "/api/manager",
        responses={200: {"model": ManagerInvokeOut,
                         "description": "The invoked Manager session + its first Case/task."}},
    )
    async def api_manager(
        body: ManagerInvokeBody,
        idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
    ) -> JSONResponse:
        """[A38] Invoke a Manager: create a Case-owning session, open one Case, and
        deliver the objective as its first assignment. Translates an admission block
        to a clean 409, like /api/instructions."""
        from src.control.turn_queue import TurnQueueError
        from src.orchestrator import HarnessAdmissionBlocked

        async with idem_guard_async("manager", idempotency_key) as cached:
            if cached is not None:
                return JSONResponse(cached)

            try:
                result = await orchestrator.invoke_manager(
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
            except HarnessAdmissionBlocked as blocked:
                raise core._harness_blocked_http(blocked)
            except TurnQueueError as refused:
                # [A82 pre-cutover rework, F2] Typed managed refusal (503 when
                # no carrier); invoke_manager already left nothing open.
                raise core._turn_queue_http(refused)

            if not result.get("ok"):
                reason = result.get("reason") or "manager_invoke_failed"
                raise HTTPException(status_code=_REASON_STATUS.get(reason, 400), detail={"ok": False, "reason": reason})

            idem_put("manager", idempotency_key, result)
            return JSONResponse(result)

    @router.post(
        "/api/cases",
        responses={200: {"model": OpenCaseOut, "description": "The opened Case id."}},
    )
    def api_open_case(body: CaseOpenBody) -> JSONResponse:
        """[M3.3] Open a NEW Case on an existing Manager session — the seam that lets
        a single persistent Manager session run many Cases (open → dispatch → review →
        close → open the next) without spawning a fresh session each time. Returns
        ``{ok, case_id}``; 404 for an unknown session, 400 on a Case-birth failure."""
        session = orchestrator.session_service.store.get(body.session_id)
        if session is None:
            raise HTTPException(status_code=404, detail={"ok": False, "reason": "session_not_found"})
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
        responses={200: {"model": CloseCaseOut,
                         "description": "Structured close decision (ok:false is a "
                                        "refusal, not an error)."}},
    )
    def api_close_case(case_id: str, body: CaseCloseBody) -> JSONResponse:
        """[A38] Authoritative Case closure (A37 ``close_case``) — the Manager's
        Decision surface. Returns the structured ``{ok, closed, reason}``: a
        REFUSAL (``ok:false`` with a human ``reason`` — unmet criteria, open child
        work, pending approval, unknown case) is a normal 200 decision signal the
        Manager must act on, NOT an HTTP error. ``close_case`` never raises."""
        result = orchestrator.close_case(
            case_id,
            outcome=body.outcome,
            actor="manager",
            criteria_reconciliation=body.criteria_reconciliation,
            continuation_plan=body.continuation_plan,
            exhaustion_attestation=body.exhaustion_attestation,
            resolve_pending_approvals=body.resolve_pending_approvals,
        )
        return JSONResponse(result)

    @router.post(
        "/api/cases/{case_id}/review",
        responses={200: {"model": RecordReviewOut,
                         "description": "The recorded review flow-event."}},
    )
    def api_record_review(
        case_id: str,
        body: CaseReviewBody,
        idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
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
        with idem_guard("record_review", idempotency_key) as cached:
            if cached is not None:
                return JSONResponse(cached)
            try:
                result = orchestrator.record_review(
                    case_id, verdict=body.verdict, reason=body.reason,
                    task_id=body.task_id, actor="manager",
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
        "/api/cases/{case_id}/waits/reconcile",
        responses={200: {"model": ReconcileWorkerWaitsOut,
                         "description": "The Case's inbox: resolved (finished) + pending (running)."}},
    )
    def api_reconcile_worker_waits(case_id: str) -> JSONResponse:
        """[A46 → A104 shim, D5] What the agent inbox holds for this Case, in the
        legacy shape: ``resolved`` = finished, not yet consumed; ``pending`` = still
        running. A read of ``pending_for`` — no flag gate (it writes nothing)."""
        result = orchestrator.reconcile_worker_waits(case_id, actor="manager")
        return JSONResponse(result)

    @router.get(
        "/api/agent/inbox",
        responses={200: {"model": AgentInboxOut,
                         "description": "One session's inbox: resolved child completions + pending requests."}},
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
        responses={200: {"model": ArmWaitGroupOut,
                         "description": "The armed wait-group acknowledgement."}},
    )
    def api_arm_wait_group(case_id: str, body: CaseWaitGroupBody) -> JSONResponse:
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
        result = orchestrator.arm_wait_group(
            case_id, body.wait_group_id, cond, body.member_task_ids, actor="manager",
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
        responses={200: {"model": PublishArtifactOut,
                         "description": "The published artifact link + event."}},
    )
    def api_publish_artifact(case_id: str, body: CasePublishArtifactBody) -> JSONResponse:
        """[A56/M4] Publish a durable artifact onto a Case (``artifact`` flow_link +
        ``artifact.published`` event)."""
        result = orchestrator.publish_artifact(
            case_id, body.artifact_id, kind=body.kind, title=body.title,
            uri=body.uri, actor="manager", metadata=body.metadata,
        )
        return JSONResponse(result)

    @router.post(
        "/api/cases/{case_id}/spec",
        responses={200: {"model": PublishSpecOut,
                         "description": "The authored spec link + event."}},
    )
    def api_publish_spec(case_id: str, body: CaseSpecBody) -> JSONResponse:
        """[A56/M4] Author a spec onto a Case as durable evidence (``spec.authored``)."""
        result = orchestrator.publish_spec(
            case_id, body.spec_id, body.body, title=body.title, actor="manager",
        )
        return JSONResponse(result)

    @router.post(
        "/api/cases/{case_id}/spec-review",
        responses={200: {"model": RecordSpecReviewOut,
                         "description": "The scored spec verdict + the review event."}},
    )
    def api_record_spec_review(case_id: str, body: CaseSpecReviewBody) -> JSONResponse:
        """[A56/M4] Score a spec against R1 by a SEPARATE plan-reviewer seat; the
        verdict (accepted|rework_requested) is computed from the scores, not trusted.
        Records ``spec.review_scored`` + the canonical ``review.*`` event."""
        result = orchestrator.record_spec_review(
            case_id, body.spec_id, body.scores, reviewer=body.reviewer, reason=body.reason,
        )
        return JSONResponse(result)

    @router.post(
        "/api/cases/{case_id}/decompose",
        responses={200: {"model": DecomposeCaseOut,
                         "description": "The expanded task-DAG (keys, order, link ids)."}},
    )
    def api_decompose_case(case_id: str, body: CaseDecomposeBody) -> JSONResponse:
        """[A56/M4] Expand an APPROVED objective into a task-DAG of N ``task_attached``
        links on ONE Case (no orphan flow_runs). REFUSES (422 with a structured reason)
        unless the spec's latest scored review PASSED and the DAG is acyclic/well-formed."""
        result = orchestrator.decompose_case(
            case_id, body.spec_id, body.tasks, actor="manager",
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

        try:
            async with asyncio.timeout(1):
                async for chunk in request.stream():
                    if chunk:
                        raise HTTPException(status_code=413, detail="assignment_resume_body_not_empty")

            def resume() -> JSONResponse:
                db = core._db()
                if db is None:
                    raise HTTPException(status_code=503, detail="assignment_database_unavailable")
                result = db.resume_assignment(case_id, assignment_id, session_id)
                notify_turn_queue_changed()
                return JSONResponse(result)

            return await run_turn_mutation_async(resume)
        except (TimeoutError, ClientDisconnect):
            raise HTTPException(status_code=408, detail="assignment_resume_body_incomplete") from None
        except TurnQueueError as exc:
            raise core._turn_queue_http(exc) from exc
        except sqlite3.Error:
            raise HTTPException(status_code=503, detail="assignment_database_unavailable") from None

    @router.get(
        "/api/cases/{case_id}/brief",
        responses={200: {"model": CaseBriefOut,
                         "description": "The full working state of a Case from the DB alone."}},
    )
    def api_get_case_brief(case_id: str) -> JSONResponse:
        """[A54/M3.4 Job 2] The full working state of a Case from the DB ALONE — the
        Manager's single 'where am I on this Case' read for reconstructing after a
        context reset. Read-only (no flag gate — a pure read is always byte-identical
        whether the continuation feature is on or off). 404 for an unknown Case."""
        result = orchestrator.get_case_brief(case_id)
        if not result.get("ok"):
            raise HTTPException(status_code=404, detail=result.get("reason") or "case_not_found")
        return JSONResponse(result)

    @router.post(
        "/api/cases/{case_id}/interrupt",
        responses={200: {"model": InterruptCaseOut,
                         "description": "Interrupt result: cancelled tasks + resulting status."}},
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
        responses={200: {"model": OrphanSweepOut,
                         "description": "Orphan-sweep result: scanned/candidates/cleaned counts."}},
    )
    async def api_sweep_orphaned_cases(body: CaseOrphanSweepBody) -> JSONResponse:
        """Block stale open Cases that have no active Manager session.

        Service boundary checklist: bounded scan (limit 1..500), tiny JSON body,
        no unbounded payload reads, malformed body rejected by Pydantic, DB
        unavailable returns a structured error, and writes reuse ``interrupt_case``
        so cancellation/status/audit behaviour stays on the existing Case path.
        """
        result = await orchestrator.sweep_orphaned_cases(
            limit=body.limit,
            dry_run=body.dry_run,
            reason=body.reason or "manager_session_unavailable",
            close_terminal_orphans=body.close_terminal_orphans,
        )
        if not result.get("ok"):
            raise HTTPException(status_code=503, detail=result)
        return JSONResponse(result)

    @router.post(
        "/api/cases/{case_id}/state",
        responses={200: {"model": SetCaseStateOut,
                         "description": "Case state-change result (branch-specific fields optional)."}},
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
        responses={200: {"model": CaseResumeStateOut,
                         "description": "Quota-pause status, resume cost estimate, pending decision."}},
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
        return JSONResponse(orchestrator.case_resume_state(case_id))

    @router.post(
        "/api/cases/{case_id}/resume",
        responses={200: {"model": CaseResumeOut,
                         "description": "The resumed Case: mode + the (re)entered Manager session."}},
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
            case_id, mode=body.mode, actor="operator",
        )
        if not result.get("ok"):
            code = {
                "case_not_found": 404, "db_unavailable": 503,
                "no_manager_link": 409, "manager_busy": 409,
                "resume_in_flight": 409, "case_terminal": 409,
            }.get(str(result.get("reason") or ""), 500)
            raise HTTPException(status_code=code, detail=result)
        return JSONResponse(result)

    @router.post(
        "/api/cases/{case_id}/operator-close",
        responses={200: {"model": OperatorCloseOut,
                         "description": "Structured operator-close decision (ok:false is a refusal)."}},
    )
    def api_operator_close_case(case_id: str, body: CaseOperatorCloseBody) -> JSONResponse:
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
            raise HTTPException(
                status_code=503,
                detail={"ok": False, "closed": False, "reason": "db_unavailable"},
            )
        if body.waive_completion_criteria:
            row = db.get_flow_run(case_id)
            criteria = _parse_completion_criteria(row.get("completion_criteria")) if row else []
            if criteria:
                reconciliation = [
                    {"criterion": c, "status": "waived", "reason": note}
                    for c in criteria
                ]
        result = orchestrator.close_case(
            case_id,
            actor="operator",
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
                    "operator",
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
