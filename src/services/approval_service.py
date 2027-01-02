"""Approval gate (Move H) — the consumer M4 was missing.

M4 (``WorkflowService``) *emits* ``approval.requested``/``approval.granted`` but
nothing waited on them. This service is the missing consumer: it turns an
approval into a **durable record with a state machine**
(``pending → approved | rejected | expired``) and makes resolution the thing that
*triggers* the gated action.

Why durable, not a blocked coroutine
------------------------------------
The tempting design — ``await asyncio.Event()`` inside the dispatch path until a
human clicks — is wrong twice: it pins a worker slot for the entire human-response
window, and the in-memory event evaporates if the gateway restarts mid-wait (the
approval would be silently lost, violating the restart-resilience invariant). So
"blocks on the decision" is **logical**: the gated action is recorded pending and
NOT dispatched; ``resolve(approved)`` is what runs it. The pending row lives in
SQLite, so it survives restart and the pending queue rebuilds itself.

Separation of concerns
----------------------
- The OBJECT/QUEUE (state) lives in ``db.py`` (Move H table) — this service wraps it.
- The EVENTS stay on the stateless ``WorkflowService`` (CONTROL_CONTRACT §7:
  workflow steps emit events + call services, they don't own state). This service
  CALLS ``WorkflowService.approval_requested/approval_granted`` — it does not
  re-implement them.
- The DISPATCH callback is INJECTED (no orchestrator import) so there is no import
  cycle; the orchestrator/control layer wires "on approve, do X".
"""

from __future__ import annotations

import asyncio
import builtins
import logging
import sqlite3
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from src.control.request_keys import RequestKey
from src.control.turn_queue import BackingStoreError, OutcomeUnknownError
from src.services.session_service import CommandResult
from src.services.workflow_service import WorkflowService

logger = logging.getLogger(__name__)


# Called when an approval is APPROVED, with the approval row. May be sync or
# async; the resolver awaits it if it returns an awaitable. Optional — a service
# wired without one is a pure queue (the demo/queue case).
OnApprove = Callable[[dict[str, Any]], Awaitable[None] | None]


def _not_stored(err: Exception) -> CommandResult:
    """The request or decision did not reach the store. Nothing was changed, unless the
    reason is ``outcome_unknown``: then list the approvals before asking again."""
    logger.warning("event=approval_not_stored err=%s", err)
    unknown = isinstance(err, OutcomeUnknownError)
    reason = OutcomeUnknownError.code if unknown else "approval_store_unavailable"
    return CommandResult(False, reason=reason, detail=str(err)[:300])


class ApprovalService:
    """Durable approval gate over the ``approvals`` table + workflow events."""

    def __init__(
        self,
        db,
        workflow: WorkflowService | None = None,
        on_approve: OnApprove | None = None,
    ) -> None:
        self._db = db
        self._workflow = workflow or WorkflowService()
        self._on_approve = on_approve

    # -- request -----------------------------------------------------------

    def request(
        self,
        *,
        action: str,
        session_id: str | None = None,
        task_id: str | None = None,
        risk: str = "medium",
        reversible: bool = True,
        requested_by: str = "",
        payload: dict[str, Any] | None = None,
        expires_at: str | None = None,
        case_id: str | None = None,
        request_key: RequestKey | None = None,
    ) -> CommandResult:
        """Record a pending approval and emit ``approval.requested``.

        ``case_id`` links the approval directly to a Case's ledger when the
        gated action has no ``task_id`` to derive one from (e.g. a Case-level
        decision like crash-respawn) — see ``_record_approval_flow``.

        A repeat of ``request_key`` returns the approval made the first time and
        emits nothing; the key with another body raises ``RequestKeyReused``.

        Returns CommandResult(ok, reason) with the new id in ``reason`` is wrong —
        ``reason`` is for codes; the id rides on the returned approval dict via
        ``get``. Callers that need the id read it from the emitted event or the
        pending list. We surface it on the result's session-free envelope by
        returning the id in a dedicated attribute through ``get`` after create.
        """
        if not action:
            return CommandResult(False, reason="missing_action")
        approval_id = f"appr_{uuid.uuid4().hex[:12]}"
        try:
            flow_run_id = case_id or self._case_of_task(task_id)
            stored_id = self._db.create_approval(
                approval_id=approval_id,
                action=action,
                session_id=session_id,
                task_id=task_id,
                risk=risk,
                reversible=reversible,
                requested_by=requested_by,
                payload=payload,
                expires_at=expires_at,
                flow_run_id=flow_run_id,
                **({} if request_key is None else {"request_key": request_key}),
            )
        except (BackingStoreError, sqlite3.Error) as e:
            return _not_stored(e)
        if request_key is not None and stored_id != approval_id:
            return CommandResult(True, reason=stored_id)
        # Emit the M4 event via the stateless workflow service (one source of
        # truth for the event name + correlation).
        if session_id:
            self._workflow.approval_requested(
                session_id=session_id,
                action=action,
                task_id=task_id,
                requested_by=requested_by,
            )
        # [A29] Append `approval.requested` to the Case's history (deferred A26 seam).
        # Best-effort/isolated: the approval and its Case link are already stored.
        self._record_approval_flow(
            approval_id=approval_id,
            task_id=task_id,
            case_id=flow_run_id,
            event_type="approval.requested",
            actor="system",
            to_state="pending",
        )
        # The id is what the caller needs; carry it in reason ONLY here where it
        # is an identifier, not an error (documented exception).
        return CommandResult(True, reason=approval_id)

    def _case_of_task(self, task_id: str | None) -> str | None:
        runs = self._db.list_flow_runs(task_id=task_id, limit=1) if task_id else []
        return runs[0].get("flow_run_id") if runs else None

    # -- substrate seam (A29) ---------------------------------------------

    def _record_approval_flow(
        self,
        *,
        approval_id: str,
        task_id: str | None,
        event_type: str,
        actor: str,
        to_state: str | None = None,
        case_id: str | None = None,
    ) -> None:
        """Best-effort Work-substrate record for an approval lifecycle change.

        Links the approval to the case that owns its task (via the task's
        flow_run), or directly to ``case_id`` when the gated action is a
        Case-level decision with no owning task, and appends an append-only
        case event. Fully isolated: any failure logs and returns — an approval must
        resolve/persist regardless. SHADOW only — nothing reads these rows to
        drive execution. Missing task/flow/case_id ⇒ no-op (never inferred)."""
        try:
            flow_run_id = case_id or self._case_of_task(task_id)
            if not flow_run_id:
                return
            # Idempotent link (unique-keyed); safe to repeat across request/resolve.
            self._db.create_flow_link(
                flow_run_id,
                "approval",
                approval_id,
                "approval",
                created_by="system",
            )
            self._db.append_flow_event(
                flow_run_id,
                event_type,
                actor,
                to_state=to_state,
                entity_type="approval",
                entity_id=approval_id,
            )
        except Exception as e:
            logger.warning(
                "event=approval_flow_record_failed approval_id=%s type=%s err=%s",
                approval_id,
                event_type,
                e,
            )

    # -- resolve -----------------------------------------------------------

    async def resolve(
        self, approval_id: str, decision: str, resolved_by: str = ""
    ) -> CommandResult:
        """Approve or reject a pending approval.

        ``decision`` ∈ {"approved","rejected"}. The DB transition is guarded
        (only pending → terminal), so a concurrent double-resolve yields exactly
        one winner; the loser gets ``already_resolved``. On approve, the injected
        ``on_approve`` callback fires (this is the "trigger the gated action"
        step) AFTER the state is committed, so a crash between commit and dispatch
        leaves a recoverable approved-but-not-dispatched row rather than a
        dispatched-but-pending one.

        ``approval_store_unavailable`` means nothing was decided. Once the decision is
        stored the answer is ok, also when the action itself then fails: ``detail`` is
        ``action_failed``, and repeating the decision would not repeat the action.
        ``already_resolved`` carries the stored decision in ``detail``, so a caller that
        lost the first answer can tell its own decision from someone else's.
        """
        if decision not in ("approved", "rejected"):
            return CommandResult(False, reason="invalid_decision")

        def decide() -> tuple[CommandResult | None, dict[str, Any]]:
            """``(refusal, row as read)``: the read, the guarded transition and the
            re-read of a lost race. Blocking."""
            existing = self._db.get_approval(approval_id)
            if existing is None:
                return CommandResult(False, reason="not_found"), {}
            if existing.get("status") == "pending":
                if self._db.resolve_approval(approval_id, decision, resolved_by):
                    return None, existing
                # Lost a race with a concurrent resolve.
                existing = self._db.get_approval(approval_id) or existing
            stored = str(existing.get("status") or "")
            return CommandResult(False, reason="already_resolved", detail=stored), {}

        try:
            refused, existing = await asyncio.to_thread(decide)
        except (BackingStoreError, sqlite3.Error) as e:
            return _not_stored(e)
        if refused is not None:
            return refused

        # Emit approval.granted (granted=False for a rejection) via the workflow
        # service — same event name M4 declared, decision carried as `granted`.
        session_id = existing.get("session_id")
        if session_id:
            self._workflow.approval_granted(
                session_id=session_id,
                action=existing.get("action", ""),
                granted=(decision == "approved"),
                task_id=existing.get("task_id"),
                approver=resolved_by,
            )

        # [A29] Append the terminal `approval.resolved` case event (deferred A26
        # seam). Actor is the operator who decided; to_state carries the decision.
        # Best-effort/isolated/flag-guarded — never affects the gate. case_id (if
        # any) travels in the payload for Case-level approvals with no task_id.
        resolved_case_id = None
        try:
            import json as _json

            resolved_case_id = _json.loads(existing.get("payload") or "{}").get("case_id")
        # guard-unknown-ok: names the Case for the history line only
        except Exception:
            resolved_case_id = None
        await asyncio.to_thread(
            self._record_approval_flow,
            approval_id=approval_id,
            task_id=existing.get("task_id"),
            case_id=resolved_case_id,
            event_type="approval.resolved",
            actor="operator",
            to_state=decision,
        )

        if decision == "approved" and self._on_approve is not None:
            row = {**existing, "status": decision, "resolved_by": resolved_by}
            try:
                result = self._on_approve(row)
                if result is not None and hasattr(result, "__await__"):
                    await result
            # guard-unknown-ok: the decision is stored; the answer names the failed action
            except Exception:
                logger.exception("event=approved_action_failed approval_id=%s", approval_id)
                return CommandResult(True, detail="action_failed")

        return CommandResult(True)

    # -- reads -------------------------------------------------------------

    def pending(self, limit: int = 50) -> builtins.list[dict[str, Any]]:
        return self._db.list_approvals(status="pending", limit=limit)

    def list(self, status: str | None = None, limit: int = 50) -> builtins.list[dict[str, Any]]:
        return self._db.list_approvals(status=status, limit=limit)

    def for_case(self, case_id: str, action: str) -> builtins.list[dict[str, Any]]:
        return self._db.list_case_approvals(case_id, action)

    def get(self, approval_id: str) -> dict[str, Any] | None:
        return self._db.get_approval(approval_id)
