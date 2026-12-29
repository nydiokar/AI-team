"""Read native status from the owning carrier's most recent heartbeat."""

import json
import os
import socket
from datetime import UTC, datetime

from pydantic import ValidationError

from config import config
from src.control.db import MeshDB
from src.core.interfaces import Session, SessionStatus
from src.core.native_session_status import (
    NATIVE_STATUS_MAX_AGE_SECONDS,
    NativeSessionReport,
    NativeSessionView,
)
from src.core.session_projection import SessionListProjection


def managed_carrier_node(machine_id: str | None) -> str:
    pinned = (machine_id or "").strip()
    if pinned and pinned != socket.gethostname():
        return pinned
    return (config.mesh.local_carrier_node_id or "").strip() or pinned


def native_session_views(
    db: MeshDB | None, sessions: list[Session] | list[SessionListProjection]
) -> dict[str, NativeSessionView]:
    if os.getenv("CLAUDE_NATIVE_SESSION_STATUS") != "1":
        return {}
    candidates = [
        session
        for session in sessions
        if session.backend == "claude"
        and session.status != SessionStatus.CLOSED
        and session.backend_session_id
    ]
    if not candidates:
        return {}

    nodes = {row["node_id"]: row for row in db.list_nodes()} if db is not None else {}
    now = datetime.now(UTC)
    snapshots: dict[str, tuple[str, dict[str, object]] | None] = {}
    views: dict[str, NativeSessionView] = {}
    for session in candidates:
        carrier = managed_carrier_node(session.machine_id)
        if carrier not in snapshots:
            snapshots[carrier] = _fresh_snapshot(nodes.get(carrier), now)
        snapshot = snapshots[carrier]
        views[session.session_id] = NativeSessionView()
        if snapshot is None:
            continue
        observed_at, reports = snapshot
        report = reports.get(session.session_id)
        if not isinstance(report, dict):
            continue
        try:
            status = NativeSessionReport.model_validate(report)
            views[session.session_id] = NativeSessionView(
                **status.model_dump(exclude={"activity_id"}), observed_at=observed_at
            )
        except ValidationError:
            continue
    return views


def active_native_target(db: MeshDB, session: Session) -> tuple[str, str] | None:
    if session.backend != "claude" or session.status == SessionStatus.CLOSED:
        return None
    carrier = managed_carrier_node(session.machine_id)
    snapshot = _fresh_snapshot(db.get_node(carrier), datetime.now(UTC))
    if snapshot is None:
        return None
    _, reports = snapshot
    report = reports.get(session.session_id)
    if not isinstance(report, dict):
        return None
    try:
        status = NativeSessionReport.model_validate(report)
    except ValidationError:
        return None
    if status.state in ("working", "needs_input") and status.activity_id:
        return carrier, status.activity_id
    return None


def _fresh_snapshot(
    node: dict[str, object] | None, now: datetime
) -> tuple[str, dict[str, object]] | None:
    if node is None or node.get("status") != "online":
        return None
    observed_at = node.get("live_state_updated_at")
    live_state = node.get("live_state")
    if not isinstance(observed_at, str) or not isinstance(live_state, str):
        return None
    try:
        timestamp = datetime.fromisoformat(observed_at)
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=UTC)
        if not 0 <= (now - timestamp).total_seconds() <= NATIVE_STATUS_MAX_AGE_SECONDS:
            return None
        snapshot = json.loads(live_state)
    except ValueError:
        return None
    if not isinstance(snapshot, dict) or snapshot.get("incarnation_id") != node.get(
        "incarnation_id"
    ):
        return None
    reports = snapshot.get("native_sessions")
    if isinstance(reports, dict):
        return observed_at, reports
    return None
