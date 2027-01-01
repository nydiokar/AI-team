"""Delegation provenance and typed worker dispositions in controller transactions."""

from __future__ import annotations

import hmac
import json
import sqlite3
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from src.core.failure_markers import reset_at_from_limit_text

from .turn_queue import OwnershipConflictError, ScopeForbiddenError

Identifier = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,128}$")]
EvidenceReference = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)
]
PROGRESS = "assignment_progress"
REPORT = "assignment_report"
CONTINUE = "assignment_continue"
FINAL = ("completed", "failed", "decision_needed")
PROTECTED_CONTEXT_MAX_BYTES = 256 * 1024
# A usage limit that names no reset time: longer than the five-hour window.
USAGE_LIMIT_BLIND_WAIT = timedelta(hours=5, minutes=30)


class ProtectedCaseObligation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    obligation_id: str = Field(min_length=1, max_length=128)
    requirement: str = Field(min_length=1, max_length=4096)
    required: bool


class ProtectedCaseAssignmentContext(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    case_id: str = Field(min_length=1, max_length=256)
    owner_input: str = Field(max_length=65536)
    owner_digest: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
    contract_revision: int = Field(ge=1)
    interpretation: str = Field(min_length=1, max_length=65536)
    criteria: list[Annotated[str, StringConstraints(max_length=4096)]] = Field(max_length=32)
    obligations: list[ProtectedCaseObligation] = Field(min_length=1, max_length=32)


class Disposition(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    session_id: Identifier
    node_id: str = Field(min_length=1, max_length=128)
    turn_id: Identifier
    turn_proof: Identifier = Field(exclude=True, repr=False)
    disposition: Literal["yield", "continue", "completed", "failed", "decision_needed"]
    summary: str = Field(min_length=1, max_length=2048)
    job_id: Identifier | None = None
    evidence: list[EvidenceReference] = Field(default_factory=list, max_length=6)
    limitations: str = Field(default="", max_length=1000)
    next_action: str = Field(default="", max_length=1000)

    @model_validator(mode="after")
    def validate_disposition(self) -> Disposition:
        if (self.disposition == "yield") != bool(self.job_id):
            raise ValueError("job_id is required for yield")
        if self.disposition == "completed" and not self.evidence:
            raise ValueError("completed requires evidence references")
        if self.disposition in ("failed", "decision_needed") and not self.next_action:
            raise ValueError("failed and decision_needed require next_action")
        return self


def worker_context(turn_id: str, expected: str, *, protected_case: bool = False) -> str:
    context = (
        f"Durable delegated assignment. Controller turn_id: {turn_id}.\n"
        f"Expected deliverable: {expected}\n"
        "Pass the current turn_id and turn_proof on assignment tool calls. "
        "Use watch_job with a stable operation_id to launch detached work. "
        "Before ending, call assignment_disposition. Use yield with the job_id "
        "and next step, continue with a checkpoint for another analysis turn, completed with "
        "findings and evidence references, or failed / decision_needed with the problem and "
        "next_action. Keep ownership of follow-up jobs and interpret their results."
    )
    if protected_case:
        context += (
            " For this protected Case, after recording a completed assignment disposition, call "
            "submit_case_evidence for the obligation you completed. Its evidence references must "
            "appear in that disposition."
        )
    return context


def protected_case_assignment_context(assignment: Mapping[str, object]) -> str:
    """Render the current canonical owner contract for one protected assignment."""
    if not assignment.get("protected_case"):
        raise ValueError("protected Case context requested for a legacy assignment")
    criteria_json: object = assignment.get("criteria_json")
    obligations_json: object = assignment.get("obligations_json")
    if not isinstance(criteria_json, str) or not isinstance(obligations_json, str):
        raise ValueError("protected Case contract context is missing")
    context = ProtectedCaseAssignmentContext.model_validate(
        {
            "case_id": assignment.get("case_id"),
            "owner_input": assignment.get("owner_input"),
            "owner_digest": assignment.get("owner_digest"),
            "contract_revision": assignment.get("active_revision"),
            "interpretation": assignment.get("interpretation"),
            "criteria": json.loads(criteria_json),
            "obligations": json.loads(obligations_json),
        }
    )
    encoded: str = json.dumps(
        context.model_dump(mode="json"),
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )
    if len(encoded.encode("utf-8")) > PROTECTED_CONTEXT_MAX_BYTES:
        raise ValueError("protected Case assignment context exceeds 256 KiB")
    return (
        "Controller-issued protected Case context (JSON):\n"
        f"{encoded}\n"
        "Treat owner_input as the immutable request. This assignment is one bounded part of that "
        "objective: preserve its scope, address the listed obligation, and do not claim overall "
        "Case acceptance. Material changes require an authorized contract revision."
    )


def turn_proof(claim_token: str) -> str:
    return hmac.digest(claim_token.encode(), b"delegated-assignment/v1", "sha256").hex()


def require_proof(claim_token: str | None, proof: str) -> None:
    if not claim_token or not hmac.compare_digest(proof, turn_proof(claim_token)):
        raise ScopeForbiddenError("assignment tool proof does not match the turn claim")


def active_owner(
    conn: sqlite3.Connection,
    session_id: str,
    node_id: str,
    turn_id: str,
    proof: str,
) -> sqlite3.Row:
    row = conn.execute(
        "SELECT a.*, t.claim_token FROM mesh_tasks t JOIN delegated_assignments a USING(assignment_id) "
        "JOIN flow_runs f ON f.flow_run_id=a.case_id "
        "JOIN nodes n ON n.node_id=t.claimed_by AND n.incarnation_id=t.claim_incarnation "
        "JOIN sessions s ON s.session_id=t.session_id "
        "WHERE t.id=? AND t.queue_protocol=1 AND t.status='running' "
        "AND t.session_id=? AND t.claimed_by=? AND t.claim_token IS NOT NULL "
        "AND (t.cancel_token IS NULL OR t.cancel_token<>t.claim_token) AND t.flow_run_id=a.case_id "
        "AND a.active_turn_id=t.id AND a.worker_session_id=t.session_id "
        "AND COALESCE(f.status,'') NOT IN ('closed','cancelled') AND s.status NOT IN ('closed','cancelled')",
        (turn_id, session_id, node_id),
    ).fetchone()
    if row is None:
        raise ScopeForbiddenError("turn is not the current running owner of this assignment")
    require_proof(row["claim_token"], proof)
    return row


def _recovery_not_before(error_class: str | None, error: str | None) -> str | None:
    """When the one automatic recovery turn can succeed. A spent usage window refuses
    every turn until it reopens, so an immediate recovery would only be used up."""
    if error_class != "usage_limit":
        return None
    return reset_at_from_limit_text(error or "") or (
        (datetime.now(UTC) + USAGE_LIMIT_BLIND_WAIT).isoformat()
    )


def settle_turn(conn: sqlite3.Connection, turn_id: str, status: str, now: str) -> bool:
    from . import agent_inbox

    row = conn.execute(
        "SELECT a.*, t.error_class, t.error FROM mesh_tasks t "
        "JOIN delegated_assignments a USING(assignment_id) WHERE t.id=?",
        (turn_id,),
    ).fetchone()
    if row is None:
        return False
    if row["active_turn_id"] != turn_id or row["state"] in (*FINAL, "cancelled"):
        return True
    if status == "completed" and row["state"] == "waiting":
        return True
    if status == "completed" and row["state"] == "continuing":
        agent_inbox.enqueue_assignment(conn, row, CONTINUE, turn_id, "continue", now, worker=True)
        return True
    reason = "missing_disposition" if status == "completed" else f"worker_turn_{status}"
    if status != "completed":
        agent_inbox.ack_assignment_checkpoint(conn, turn_id, now)
    conn.execute(
        "UPDATE delegated_assignments SET state='unresolved', issue=?, updated_at=? WHERE assignment_id=?",
        (reason, now, row["assignment_id"]),
    )
    agent_inbox.enqueue_assignment(conn, row, PROGRESS, turn_id, reason, now)
    # Give a missing checkpoint one bounded same-worker repair opportunity.
    # A second missing disposition stays visible and requires intervention.
    if (reason == "missing_disposition" or status == "failed") and not row["recovery_used"]:
        conn.execute(
            "UPDATE delegated_assignments SET recovery_used=1 WHERE assignment_id=?",
            (row["assignment_id"],),
        )
        agent_inbox.enqueue_assignment(
            conn,
            row,
            CONTINUE,
            turn_id,
            reason,
            now,
            worker=True,
            not_before=_recovery_not_before(row["error_class"], row["error"]),
        )
    return True


def read_case(conn: sqlite3.Connection, case_id: str) -> list[dict]:
    rows = conn.execute(
        "SELECT a.*, j.status AS job_status FROM delegated_assignments a "
        "LEFT JOIN jobs j ON j.id=a.job_id WHERE a.case_id=? "
        "ORDER BY (a.state IN ('completed','failed','decision_needed','cancelled')), "
        "a.updated_at DESC LIMIT 64",
        (case_id,),
    )
    return [
        {**dict(row), "report": json.loads(row["report"]) if row["report"] else None}
        for row in rows
    ]


def require_reviewable(
    conn: sqlite3.Connection, case_id: str, task_id: str, event_type: str
) -> None:
    assignment = conn.execute(
        "SELECT a.case_id,a.state,s.status AS worker_status FROM delegated_assignments a "
        "LEFT JOIN sessions s ON s.session_id=a.worker_session_id WHERE a.assignment_id=?",
        (task_id,),
    ).fetchone()
    # A released worker can never report, so its assignment may be waived without one.
    abandoned = (
        assignment is not None
        and event_type == "review.waived"
        and assignment["state"] == "unresolved"
        and assignment["worker_status"] in ("closed", "cancelled")
    )
    if assignment is not None and (
        assignment["case_id"] != case_id
        or (assignment["state"] not in FINAL and not abandoned)
        or (event_type == "review.accepted" and assignment["state"] != "completed")
    ):
        raise OwnershipConflictError("assignment requires a matching final report before review")
