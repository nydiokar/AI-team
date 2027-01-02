"""Decide what becomes of open app runs, and clear old ones (#475).

The gateway's managed effects consumer calls :func:`settle_app_runs`. A run is
found from stored state only (``MeshDB.app_run_candidates``), whatever ended its
turn, so a restart at any point repeats safely. Validation runs here, outside any
write transaction; every write re-checks what was read.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from src.control.app_run_admission import session_inserter
from src.control.app_run_output import served_model_matches, valid_output
from src.control.app_runs import (
    LOST_ERROR_CLASSES,
    MAX_ATTEMPTS,
    NODE_SILENT_GAP_SEC,
    NODE_SILENT_GRACE_SEC,
    RETENTION_DAYS,
    AppRunCandidate,
    RunRefused,
)
from src.control.db import MeshDB
from src.control.turn_queue import TurnQueueError
from src.services.session_store import SessionStore

logger = logging.getLogger(__name__)

SETTLE_BATCH = 20
CLEAR_BATCH = 20
# One pass stops here and leaves the rest to the next, so validation cannot hold
# the effects consumer for long.
PASS_BUDGET_SEC = 2.0

# Codes of the turn that are also public codes of the run.
_KEPT_CODES = frozenset(
    {"policy_not_enforced", "invalid_output", "engine_error", "timed_out", "access_unavailable"}
)
_LIVE = ("claimed", "running", "recovery_required")


class NodeSilence:
    """Which silent nodes this process has watched for the whole grace period, over
    passes without a gap. One instance lives as long as the gateway process. The wall
    clock, so that a sleeping host shows up as a gap."""

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self.clock = clock
        self.since: dict[str, float] = {}
        self.last = 0.0

    def lost(self, silent: list[str]) -> list[str]:
        now = self.clock()
        if not 0 <= now - self.last <= NODE_SILENT_GAP_SEC:
            self.since = {}
        self.last = now
        self.since = {node: self.since.get(node, now) for node in silent}
        return [node for node, first in self.since.items() if now - first >= NODE_SILENT_GRACE_SEC]


def settle_app_runs(
    db: MeshDB,
    store: SessionStore,
    silence: NodeSilence,
    *,
    queue_timeout_sec: int,
    limit: int = SETTLE_BATCH,
) -> int:
    """Blocking. One bounded pass; how many runs changed."""
    started = time.monotonic()
    changed = 0
    lost_nodes = silence.lost(db.app_run_silent_nodes())
    for found in db.app_run_candidates(queue_timeout_sec, limit, lost_nodes):
        try:
            changed += _settle(db, store, found)
        except TurnQueueError as e:
            # The row stays as it is; a later pass reads it again.
            logger.warning("event=app_run_settle_failed run_id=%s code=%s", found.run_id, e.code)
        except Exception as e:  # one run must not stop the pass
            # The type only, no traceback: a message could quote the run's content.
            logger.exception(
                "event=app_run_settle_failed run_id=%s err=%s",
                found.run_id,
                type(e).__name__,
                exc_info=False,
            )
        if time.monotonic() - started >= PASS_BUDGET_SEC:
            break
    return changed


def _lost(found: AppRunCandidate) -> bool:
    if found.turn_status in (*_LIVE, "failed_node_offline"):
        return True
    return found.turn_status == "failed" and (found.error_class or "") in LOST_ERROR_CLASSES


def _settle(db: MeshDB, store: SessionStore, found: AppRunCandidate) -> bool:
    # A requested cancel decides every ending: no retry, never completed.
    if found.cancel_requested_at is not None:
        return _finish(db, found, "cancelled")
    status = found.turn_status
    if status in ("queued", "pending"):
        # Still waiting: a revoked key starts nothing. A working attempt may finish.
        code = "access_unavailable" if found.key_revoked else "timed_out"
        return _finish(db, found, "failed", code)
    if _lost(found):
        return _retry(db, store, found)
    if status == "completed":
        if found.output is None or not valid_output(found.output, found.output_schema):
            return _finish(db, found, "failed", "invalid_output")
        if not served_model_matches(found.backend, found.model, found.model_used or ""):
            return _finish(db, found, "failed", "policy_not_enforced")
        return _finish(db, found, "completed")
    if status == "failed":
        code = found.error_class or ""
        return _finish(db, found, "failed", code if code in _KEPT_CODES else "engine_error")
    if status in ("cancelled", "withdrawn"):
        if (found.withdrawn_by or "").endswith(":access_unavailable"):
            # Nothing ran: another node that offers the level may take it.
            return _retry(db, store, found, "access_unavailable")
        return _finish(db, found, "cancelled")
    return _finish(db, found, "failed", "engine_error")  # the turn is gone


def _finish(db: MeshDB, found: AppRunCandidate, status: str, code: str | None = None) -> bool:
    done = db.finish_app_run(found, status, code)
    if done:
        logger.info(
            "event=app_run_ended run_id=%s status=%s code=%s", found.run_id, status, code or "-"
        )
    return done


def _retry(
    db: MeshDB, store: SessionStore, found: AppRunCandidate, no_more: str = "node_lost"
) -> bool:
    """Try once more. ``no_more`` ends a run that gets no further attempt."""
    if found.attempt >= MAX_ATTEMPTS:
        return _finish(db, found, "failed", no_more)
    record = db.get_app_run(found.app, found.run_id)
    if record is None:
        return False
    created: list[str] = []
    insert = session_inserter(
        store, record.backend, record.model, record.access, db.app_run_read_root(found.run_id)
    )

    def insert_kept(conn: Any, node_id: str) -> str:
        created.append(insert(conn, node_id))
        return created[-1]

    try:
        retried = db.retry_app_run(found, insert_kept)
    except RunRefused as e:
        # The key is revoked, or no node can take it.
        code = "access_unavailable" if e.reason == "key_revoked" else no_more
        return _finish(db, found, "failed", code)
    if retried:
        store.mirror(created[-1])
        logger.info("event=app_run_retried run_id=%s", found.run_id)
    return retried


def clear_expired_app_runs(
    db: MeshDB, store: SessionStore, *, now: datetime | None = None, limit: int = CLEAR_BATCH
) -> int:
    """Blocking. Clear one bounded batch of runs that ended ``RETENTION_DAYS`` ago."""
    before = ((now or datetime.now(UTC)) - timedelta(days=RETENTION_DAYS)).isoformat()
    expired = db.expired_app_runs(before, limit)
    for run_id, sessions in expired:
        # Files first: after a crash here the run is still found and cleared again.
        for session_id in sessions:
            store.delete(session_id)
        db.clear_app_run(run_id)
    return len(expired)
