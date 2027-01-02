"""[A115] Gateway side of an agent capacity request: qualify, price, allocate.

Durable state and the decision live in ``src.control.agent_capacity``. This module
only decides where requested work may run and carries out decided requests through
the same session creation and managed admission every other producer uses.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from src.control import agent_capacity as capacity
from src.control.session_node_resolver import _json_list, _repo_paths_match
from src.control.turn_queue import (
    BackingStoreError,
    CarrierUnavailableError,
    MalformedTurnError,
    ScopeForbiddenError,
    TurnQueueError,
    UnknownModelError,
)
from src.services.session_service import STORE_FAILURES
from src.services.workflow_service import WorkflowService

logger = logging.getLogger(__name__)

# Refusals no later attempt can change.
_PERMANENT_STATUS = frozenset({403, 404, 410, 422})


def _qualified_model(db: Any, node: dict[str, Any], body: capacity.CapacityRequestBody) -> None:
    """The model must be one the chosen carrier itself advertises."""
    from config.models import unknown_model_detail

    refused: str | None = unknown_model_detail(body.backend, body.model)
    if refused:
        raise UnknownModelError(refused)
    try:
        catalog = json.loads(node.get("model_capabilities") or "{}").get(body.backend) or []
    except (AttributeError, TypeError, ValueError):
        catalog = []
    options = {str(m["name"]): m for m in catalog if isinstance(m, dict) and m.get("name")}
    if body.model not in options:
        raise MalformedTurnError(
            f"model is not offered for {body.backend} on that carrier; available: "
            + (", ".join(sorted(options)[:12]) or "none")
        )
    if body.effort:
        from config.models import validate_effort

        if validate_effort(body.backend, body.effort) is None:
            raise MalformedTurnError(f"effort is not supported by {body.backend}")


def resolve_placement(
    db: Any, source: Any, source_node: str, body: capacity.CapacityRequestBody
) -> capacity.CapacityPlacement:
    """Default to the requester's own carrier and repository. Anything else must be a
    repository the target carrier advertises, never an arbitrary host path."""
    node_id = body.node_id or source_node
    repo_path = body.repo_path or source.repo_path
    if body.backend not in db.node_managed_backends(node_id):
        raise CarrierUnavailableError(
            f"no live managed carrier '{node_id}' for backend '{body.backend}'"
        )
    node = db.get_node(node_id) or {}
    own_repo = node_id == source_node and repo_path == source.repo_path
    if not own_repo and not _repo_paths_match(_json_list(node.get("repos")), repo_path):
        raise MalformedTurnError("repo_path is not a repository that carrier advertises")
    _qualified_model(db, node, body)
    return capacity.CapacityPlacement(
        node_id=node_id, repo_path=repo_path, model=body.model, effort=body.effort
    )


def recent_spend_usd(db: Any) -> float | None:
    """Priced 24 h spend of agent-requested sessions; None if any of it is unpriced."""
    from src.services.pricing import TokenTotals, estimate_cost

    total = 0.0
    for row in db.capacity_token_usage(capacity.day_ago()):
        model = row.pop("model")
        cost = estimate_cost(model, TokenTotals(**row))
        if not cost.known or cost.usd_total is None:
            return None
        total += cost.usd_total
    return total


def request(
    orchestrator: Any, db: Any, raw: str, body: capacity.CapacityRequestBody
) -> dict[str, Any]:
    """Admit one request. A retry returns the first decision before qualification, so
    a carrier that went offline since cannot turn it into a refusal."""
    source_id = db.capacity_requester(raw)
    known = db.find_capacity(source_id, body)
    if known is not None:
        return known
    source = orchestrator.session_store.get(source_id, strict=True)
    if source is None:
        raise ScopeForbiddenError("requesting session no longer exists")
    placement = resolve_placement(db, source, orchestrator._managed_carrier_node(source), body)
    policy = capacity.read_policy()
    auto = policy.auto_approve and capacity.auto_approval_allowed(
        policy, body.backend, placement.model, recent_spend_usd(db)
    )
    receipt = db.request_capacity(raw, body, placement, policy, auto_approved=auto)
    if receipt["state"] == "awaiting_approval" and not receipt["idempotent_replay"]:
        WorkflowService().approval_requested(
            session_id=source_id, action=capacity.ACTION, requested_by=f"session:{source_id}"
        )
    return receipt


async def carry_out_decisions(orchestrator: Any, db: Any) -> int:
    """One pass over decided requests. Every step converges on a re-run, and one bad
    request never blocks the others."""
    started = 0
    for row in await asyncio.to_thread(db.capacity_effects):
        try:
            started += await _carry_out(orchestrator, db, row)
        except Exception as err:
            # Stays pending; bounded by attempts.
            logger.warning(
                "event=capacity_effect_failed id=%s err=%s", row["id"], err, exc_info=True
            )
    return started


async def _carry_out(orchestrator: Any, db: Any, row: dict[str, Any]) -> int:
    capacity_id = row["id"]
    if row["status"] != "approved":
        reason = (
            "the operator declined it"
            if row["status"] == "rejected"
            else "no decision was made before it expired"
        )
        await asyncio.to_thread(db.finish_capacity, capacity_id, reason, failed=False)
        return 0
    try:
        turn_id = await _allocate(orchestrator, db, row)
    except Exception as err:
        attempts = await asyncio.to_thread(db.capacity_attempt_failed, capacity_id, str(err))
        if attempts == 0:
            return 0  # the turn did commit; only a later step failed
        permanent = isinstance(err, TurnQueueError) and err.status_code in _PERMANENT_STATUS
        if permanent or attempts >= capacity.MAX_ALLOCATION_ATTEMPTS:
            # Close first: a crash in between re-runs this and converges.
            await asyncio.to_thread(
                orchestrator.session_service.close_session, row["payload"]["session_id"]
            )
            await asyncio.to_thread(db.finish_capacity, capacity_id, str(err), failed=True)
        logger.warning(
            "event=capacity_allocation_failed id=%s attempt=%d permanent=%s err=%s",
            capacity_id,
            attempts,
            permanent,
            err,
            exc_info=True,
        )
        return 0
    logger.info(
        "event=capacity_allocated id=%s requester=%s session=%s turn=%s",
        capacity_id,
        row["session_id"],
        row["payload"]["session_id"],
        turn_id,
    )
    return 1


def _ensure_session(orchestrator: Any, db: Any, row: dict[str, Any], owner: Any) -> None:
    """Get or create the request's one session, and prove the DB holds it exactly as
    approved. A crash inside creation can leave the row without its effort, so the
    stored row is checked, not taken on trust."""
    from src.core.interfaces import Session, SessionOrigin

    want = row["payload"]
    session_id = want["session_id"]
    existing = db.get_session(session_id)
    if existing is None:
        result = orchestrator.session_service.create_session(
            backend=want["backend"],
            repo_path=want["repo_path"],
            node_id=want["node_id"],
            model=want["model"],
            owner_user_id=owner,
            origin=SessionOrigin(channel="web", kind="subagent"),
            bind_chat=False,
            session_id=session_id,
        )
        if result.reason in STORE_FAILURES:
            raise BackingStoreError(result.detail, session_id=session_id)
        if result.reason == "unknown_model":
            raise UnknownModelError(result.detail)
        if not result.ok:
            raise MalformedTurnError(f"session refused: {result.reason}")
    elif existing["status"] in ("closed", "cancelled"):
        raise ScopeForbiddenError("the allocated session was closed before it started")

    def approve(session: Session) -> None:
        session.model = want["model"]
        session.effort = want["effort"]
        session.machine_id = want["node_id"]
        session.owner_user_id = owner

    orchestrator.session_store.mutate(session_id, approve)
    stored = db.get_session(session_id) or {}
    if (stored.get("model"), stored.get("effort"), stored.get("machine_id")) != (
        want["model"],
        want["effort"],
        want["node_id"],
    ):
        raise BackingStoreError("allocated session was not stored", session_id=session_id)
    db.enroll_session(session_id)


async def _allocate(orchestrator: Any, db: Any, row: dict[str, Any]) -> str:
    want = row["payload"]
    source = await asyncio.to_thread(db.get_session, row["session_id"])
    if source is None or source["status"] in ("closed", "cancelled"):
        raise ScopeForbiddenError("the requesting session is no longer active")
    await asyncio.to_thread(_ensure_session, orchestrator, db, row, source["owner_user_id"])
    return await orchestrator.admit_capacity_turn(
        capacity_id=row["id"],
        requester_session_id=row["session_id"],
        session_id=want["session_id"],
        turn_id=want["turn_id"],
        cwd=want["repo_path"],
        objective=want["objective"],
    )
