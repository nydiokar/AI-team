"""Bounded Home activity over canonical sessions.

No provider calls or writes. Session counts include the full open population;
only previews are capped. Managed activity follows the turn ledger, not stale BUSY.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from src.control.db import MeshDB

ActivityState = Literal["running", "queued", "waiting", "failed", "idle"]


class ActivitySession(BaseModel):
    session_id: str
    backend: str
    state: ActivityState
    summary: str
    repo_path: str


class NodeActivity(BaseModel):
    counts: dict[ActivityState, int] = Field(
        default_factory=lambda: {
            "running": 0,
            "queued": 0,
            "waiting": 0,
            "failed": 0,
            "idle": 0,
        }
    )
    sessions: list[ActivitySession] = Field(default_factory=list)


def node_activity(db: MeshDB, node_ids: list[str]) -> dict[str, NodeActivity]:
    if not node_ids:
        return {}
    # One SQL read for all nodes; full counts + three previews per state. The
    # open-turn partial index keeps historical mesh_tasks out of the join.
    marks: str = ",".join("?" for _ in node_ids)
    rows = (
        db._conn()
        .execute(
            f"""
        WITH queue AS (
            SELECT session_id,
                   MAX(status IN ('pending','claimed','running')) AS active,
                   MAX(status = 'recovery_required') AS recovery,
                   MAX(status = 'queued') AS queued
            FROM mesh_tasks
            WHERE queue_protocol = 1 AND status IN
                ('queued','pending','claimed','running','recovery_required')
            GROUP BY session_id
        ), activity AS (
            SELECT s.session_id, s.machine_id, s.backend, substr(s.repo_path,1,512) AS repo_path,
                   substr(COALESCE(NULLIF(s.last_summary,''), s.last_user_message),1,160) AS summary,
                   s.updated_at,
                   CASE
                     WHEN s.turn_queue_enrolled = 1 AND q.recovery = 1 THEN 'failed'
                     WHEN s.turn_queue_enrolled = 1 AND q.active = 1 THEN 'running'
                     WHEN s.status IN ('error','pinned_node_offline') THEN 'failed'
                     WHEN s.turn_queue_enrolled = 1 AND q.queued = 1 THEN 'queued'
                     WHEN s.turn_queue_enrolled = 0 AND s.status IN
                          ('busy','paused_pinned_node_offline') THEN 'running'
                     WHEN s.status = 'awaiting_input' THEN 'waiting'
                     ELSE 'idle'
                   END AS state
            FROM sessions s LEFT JOIN queue q ON q.session_id = s.session_id
            WHERE s.status != 'closed' AND s.machine_id IN ({marks})
              AND s.session_id NOT IN (SELECT session_id FROM inference_run_attempts)
        ), ranked AS (
            SELECT *, COUNT(*) OVER (PARTITION BY machine_id,state) AS count,
                   ROW_NUMBER() OVER (PARTITION BY machine_id,state
                                      ORDER BY updated_at DESC,session_id) AS rank
            FROM activity
        ) SELECT * FROM ranked WHERE rank <= 3
    """,
            node_ids,
        )
        .fetchall()
    )
    result: dict[str, NodeActivity] = {node_id: NodeActivity() for node_id in node_ids}
    for row in rows:
        session: ActivitySession = ActivitySession.model_validate(dict(row))
        activity: NodeActivity = result[row["machine_id"]]
        activity.counts[session.state] = row["count"]
        activity.sessions.append(session)
    return result
