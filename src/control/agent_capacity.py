"""[A115] Durable requests from a managed agent for NEW agent capacity.

A request IS an ``approvals`` row (``action='agent_capacity'``) under an id derived
from (source session, operation id), so a retry finds the same decision. There is
no second task or lifecycle table:

* the decision is the row's own ``status`` (pending / approved / rejected / expired);
* ``effect_state`` says whether that decision still has to be carried out;
* the work is ONE managed turn under a deterministic id in a deterministic session.
  Its admission transaction also marks the effect ``done``, so a crash between
  session creation and turn admission resumes and cannot allocate twice.

The requester never receives session-creation authority: the gateway allocates.
Functions taking ``conn`` run inside the caller's transaction.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from datetime import UTC, datetime, timedelta
from typing import Any

from pydantic import BaseModel, Field, field_validator

from .agent_inbox import KIND_CAPACITY
from .turn_queue import (
    CapacityError,
    OwnershipConflictError,
    ScopeForbiddenError,
    TurnNotFoundError,
)

ACTION = "agent_capacity"
TURN_KIND = "capacity"
TURN_SOURCE = "agent_capacity"
TURN_PREFIX = "capturn"
MAX_OBJECTIVE_BYTES = 16 * 1024
MAX_MESH_DEPTH = 4
MAX_ALLOCATION_ATTEMPTS = 20
REQUESTS_PER_HOUR = 10
SWEEP_LIMIT = 10


class CapacityRequestBody(BaseModel):
    """What an agent may ask for. The model is always explicit: a backend default
    must never decide the cost of work somebody else approves."""

    model_config = {"extra": "forbid"}

    operation_id: str = Field(min_length=1, max_length=256)
    objective: str = Field(min_length=1)
    backend: str = Field(min_length=1, max_length=64, pattern=r"^[a-z0-9\-]+$")
    model: str = Field(min_length=1, max_length=128)
    effort: str | None = Field(default=None, min_length=1, max_length=32)
    node_id: str | None = Field(default=None, min_length=1, max_length=256)
    repo_path: str | None = Field(default=None, min_length=1, max_length=1024)

    @field_validator("objective")
    @classmethod
    def _objective_bytes(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("objective is blank")
        if len(value.encode("utf-8")) > MAX_OBJECTIVE_BYTES:
            raise ValueError("objective exceeds 16 KiB UTF-8")
        return value


class CapacityPlacement(BaseModel):
    """The qualified target the gateway resolved from the request."""

    node_id: str
    repo_path: str
    model: str
    effort: str | None = None


class CapacityPolicy(BaseModel):
    max_open: int
    max_open_per_source: int
    ttl_sec: int
    auto_approve: bool = False
    auto_models: frozenset[str] = frozenset()
    auto_max_usd: float = 0.0


def _env_number(name: str, default: float) -> float:
    try:
        return max(0.0, float(os.environ.get(name, "") or default))
    except ValueError:
        return default


def read_policy() -> CapacityPolicy:
    """Operator-owned limits. Autonomous approval needs the runtime flag AND a model
    allowlist AND a dollar ceiling; anything missing leaves the operator in charge."""
    from .db import runtime_flag_enabled

    models = os.environ.get("AGENT_CAPACITY_AUTO_MODELS", "")
    return CapacityPolicy(
        max_open=int(_env_number("AGENT_CAPACITY_MAX_OPEN", 4)),
        max_open_per_source=int(_env_number("AGENT_CAPACITY_MAX_OPEN_PER_SOURCE", 2)),
        ttl_sec=int(_env_number("AGENT_CAPACITY_REQUEST_TTL_SEC", 24 * 3600)),
        auto_approve=runtime_flag_enabled("AGENT_CAPACITY_AUTO_APPROVE"),
        auto_models=frozenset(m.strip() for m in models.split(",") if m.strip()),
        auto_max_usd=_env_number("AGENT_CAPACITY_AUTO_MAX_USD", 0.0),
    )


def _digest(*parts: str) -> str:
    return hashlib.sha256("\0".join(parts).encode("utf-8")).hexdigest()


def notice_id(capacity_id: str) -> str:
    return f"{KIND_CAPACITY}:{capacity_id}"


def request_id(source_session_id: str, operation_id: str) -> str:
    return f"cap_{_digest(source_session_id, operation_id)[:32]}"


def allocated_session_id(capacity_id: str) -> str:
    return _digest(capacity_id, "session")[:12]


def _request_hash(body: CapacityRequestBody) -> str:
    """Of the caller's own words: placement may resolve differently on a retry."""
    return _digest(json.dumps(body.model_dump(), sort_keys=True))


def _row(conn: sqlite3.Connection, capacity_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM approvals WHERE id = ? AND action = ?", (capacity_id, ACTION)
    ).fetchone()


def _view(conn: sqlite3.Connection, row: sqlite3.Row, *, replay: bool = False) -> dict[str, Any]:
    """The one requester-facing reading of a request."""
    payload = json.loads(row["payload"])
    state = {
        "pending": "awaiting_approval",
        "approved": "allocating",
        "rejected": "refused",
        "expired": "expired",
    }.get(row["status"], row["status"])
    turn = None
    if row["effect_state"] == "failed":
        state = "failed"
    elif row["effect_state"] == "done" and row["status"] == "approved":
        state = "admitted"
        turn = conn.execute(
            "SELECT id, status FROM mesh_tasks WHERE id = ?", (payload["turn_id"],)
        ).fetchone()
    return {
        "request_id": row["id"],
        "operation_id": payload["operation_id"],
        "state": state,
        "reason": row["effect_error"],
        "decided_by": row["resolved_by"],
        "session_id": payload["session_id"] if turn else None,
        "turn_id": turn["id"] if turn else None,
        "turn_status": turn["status"] if turn else None,
        "expires_at": row["expires_at"],
        "idempotent_replay": replay,
    }


def find(
    conn: sqlite3.Connection, source_session_id: str, body: CapacityRequestBody
) -> dict[str, Any] | None:
    """An earlier request under this operation id; a changed request is a conflict."""
    row = _row(conn, request_id(source_session_id, body.operation_id))
    if row is None:
        return None
    if json.loads(row["payload"])["request_hash"] != _request_hash(body):
        raise OwnershipConflictError(
            "operation id reused with a different capacity request", request_id=row["id"]
        )
    return _view(conn, row, replay=True)


def status(conn: sqlite3.Connection, source_session_id: str, operation_id: str) -> dict[str, Any]:
    row = _row(conn, request_id(source_session_id, operation_id))
    if row is None:
        raise TurnNotFoundError("no capacity request under this operation id")
    return _view(conn, row)


def _open_requests(conn: sqlite3.Connection, source_session_id: str | None) -> int:
    """Undecided, being allocated, or allocated and not yet closed."""
    return int(
        conn.execute(
            "SELECT COUNT(*) FROM approvals a LEFT JOIN sessions s "
            "ON s.session_id = json_extract(a.payload, '$.session_id') "
            "WHERE a.action = 'agent_capacity' AND (? IS NULL OR a.session_id = ?) AND ("
            "a.status = 'pending' "
            "OR (a.status = 'approved' AND a.effect_state = 'pending') "
            "OR (a.status = 'approved' AND a.effect_state = 'done' AND s.status != 'closed'))",
            (source_session_id, source_session_id),
        ).fetchone()[0]
    )


def submit(
    conn: sqlite3.Connection,
    *,
    source_session_id: str,
    mesh_depth: int,
    body: CapacityRequestBody,
    placement: CapacityPlacement,
    policy: CapacityPolicy,
    auto_approved: bool,
    now: str,
) -> dict[str, Any]:
    """Insert the request (strict: a failed write raises, it is never acknowledged)."""
    replay = find(conn, source_session_id, body)
    if replay is not None:
        return replay
    if mesh_depth > MAX_MESH_DEPTH:
        raise ScopeForbiddenError("mesh delegation depth exhausted")
    at = datetime.fromisoformat(now)
    recent = conn.execute(
        "SELECT COUNT(*) FROM approvals WHERE action = 'agent_capacity' "
        "AND session_id = ? AND created_at >= ?",
        (source_session_id, (at - timedelta(hours=1)).isoformat()),
    ).fetchone()[0]
    if int(recent) >= REQUESTS_PER_HOUR:
        raise CapacityError("capacity request rate limit reached", retry_after=600)
    if _open_requests(conn, source_session_id) >= policy.max_open_per_source:
        raise CapacityError(
            "this session already has its limit of open capacity requests; reuse an "
            "agent it brought in, or ask the operator to close one",
            cap=policy.max_open_per_source,
            retry_after=600,
        )
    if _open_requests(conn, None) >= policy.max_open:
        raise CapacityError(
            "fleet limit of agent-requested sessions reached", cap=policy.max_open, retry_after=600
        )
    capacity_id = request_id(source_session_id, body.operation_id)
    session_id = allocated_session_id(capacity_id)
    from .db import producer_turn_id

    payload = {
        **body.model_dump(),
        **placement.model_dump(),
        "session_id": session_id,
        "turn_id": producer_turn_id(capacity_id, session_id, 1, prefix=TURN_PREFIX),
        "mesh_depth": mesh_depth,
        "request_hash": _request_hash(body),
    }
    conn.execute(
        "INSERT INTO approvals (id, session_id, action, risk, reversible, status, requested_by, "
        "resolved_by, resolved_at, payload, created_at, expires_at, effect_state) "
        "VALUES (?, ?, ?, 'medium', 1, ?, ?, ?, ?, ?, ?, ?, 'pending')",
        (
            capacity_id,
            source_session_id,
            ACTION,
            "approved" if auto_approved else "pending",
            f"session:{source_session_id}",
            "policy:auto" if auto_approved else None,
            now if auto_approved else None,
            json.dumps(payload),
            now,
            (at + timedelta(seconds=policy.ttl_sec)).isoformat(),
        ),
    )
    row = _row(conn, capacity_id)
    assert row is not None
    return _view(conn, row)


def expire(conn: sqlite3.Connection, now: str) -> int:
    return conn.execute(
        "UPDATE approvals SET status = 'expired', resolved_by = 'system_expiry', resolved_at = ? "
        "WHERE effect_state = 'pending' AND status = 'pending' AND action = ? AND expires_at <= ?",
        (now, ACTION, now),
    ).rowcount


def undelivered(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Decisions whose effect has not been carried out, oldest first."""
    rows = conn.execute(
        "SELECT * FROM approvals WHERE effect_state = 'pending' "
        "AND status IN ('approved', 'rejected', 'expired') AND action = ? "
        "ORDER BY effect_attempts, resolved_at, id LIMIT ?",
        (ACTION, SWEEP_LIMIT),
    ).fetchall()
    return [{**dict(r), "payload": json.loads(r["payload"])} for r in rows]


def finish_without_work(
    conn: sqlite3.Connection, capacity_id: str, reason: str, *, failed: bool
) -> tuple[str, str] | None:
    """Close the effect of a request that starts no agent. Returns (requester,
    outcome) exactly once, for the notice written in the same transaction."""
    row = conn.execute(
        "UPDATE approvals SET effect_state = ?, effect_error = ? "
        "WHERE id = ? AND action = ? AND effect_state = 'pending' RETURNING session_id, status",
        ("failed" if failed else "done", reason[:300], capacity_id, ACTION),
    ).fetchone()
    return (row["session_id"], "failed" if failed else row["status"]) if row else None


def record_attempt(conn: sqlite3.Connection, capacity_id: str, error: str) -> int:
    row = conn.execute(
        "UPDATE approvals SET effect_attempts = effect_attempts + 1, effect_error = ? "
        "WHERE id = ? AND effect_state = 'pending' RETURNING effect_attempts",
        (error[:300], capacity_id),
    ).fetchone()
    return int(row[0]) if row else 0


def consume_for_turn(
    conn: sqlite3.Connection, capacity_id: str | None, session_id: str, requester: str | None
) -> int:
    """Bind an approved request to the turn being admitted, in that transaction.
    Returns the delegation depth the work inherits."""
    row = conn.execute(
        "UPDATE approvals SET effect_state = 'done', effect_error = NULL "
        "WHERE id = ? AND action = ? AND status = 'approved' AND effect_state = 'pending' "
        "AND session_id = ? AND json_extract(payload, '$.session_id') = ? "
        "RETURNING json_extract(payload, '$.mesh_depth')",
        (capacity_id, ACTION, requester, session_id),
    ).fetchone()
    if row is None:
        raise ScopeForbiddenError("capacity turn has no approved request")
    return int(row[0])


def notice_depth(conn: sqlite3.Connection, message_ids: list[str]) -> int:
    """A refusal wakes the requester at the depth it asked from, never at zero."""
    ids = [m.partition(":")[2] for m in message_ids if m.startswith(f"{KIND_CAPACITY}:")]
    if not ids:
        return 0
    depth = conn.execute(
        "SELECT MAX(json_extract(payload, '$.mesh_depth')) FROM approvals "
        f"WHERE id IN ({', '.join('?' for _ in ids)})",
        ids,
    ).fetchone()[0]
    return max(0, int(depth or 1) - 1)


def notices(conn: sqlite3.Connection, message_ids: list[str]) -> list[str]:
    """Wake text for requests that ended without starting an agent."""
    out: list[str] = []
    for message_id in message_ids:
        row = _row(conn, message_id.partition(":")[2])
        if row is None:
            continue
        view = _view(conn, row)
        out.append(
            f"Capacity request {view['operation_id']!r} ended without a new agent: "
            f"{view['state']} ({view['reason'] or 'no reason recorded'}). "
            "Continue with existing peers or your own work."
        )
    return out


def auto_approval_allowed(
    policy: CapacityPolicy, backend: str, model: str, recent_usd: float | None
) -> bool:
    """Bounded autonomy. ``recent_usd`` is None when any spend could not be priced,
    which cannot prove the ceiling holds, so the operator decides."""
    return (
        policy.auto_approve
        and f"{backend}/{model}" in policy.auto_models
        and policy.auto_max_usd > 0
        and recent_usd is not None
        and recent_usd < policy.auto_max_usd
    )


def day_ago(now: datetime | None = None) -> str:
    return ((now or datetime.now(tz=UTC)) - timedelta(days=1)).isoformat()
