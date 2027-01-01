"""
Gateway-side router for repo inspection ops.

The problem this solves: read-only repo commands (/session_dirs, /git_status,
/commit, ...) used to run on the gateway's own filesystem. After the mesh split
the gateway runs on the VPS while the repo lives on a worker node, so those
commands silently reported "no directories" / "not a git repository" — they
were inspecting the wrong machine.

`NodeInspector` makes the gateway canonical: every inspection runs against the
node that *owns the session*, never against whatever box the gateway happens to
run on.

Routing rule
------------
A session is "remote" iff its ``machine_id`` matches an online node in the
registry. In that case the op is dispatched as an ``inspect`` mesh task pinned
to that node (the worker picks it up, runs it locally, posts the result) and we
poll the DB for the result. Otherwise — no mesh, a ``__local__`` session, or a
``machine_id`` that is simply this host — the op runs locally, exactly as
before. This is self-correcting across the VPS migration: it follows wherever
the owning worker actually is.

Honesty floor
-------------
If a session is pinned to a node that is *not* online, we do not fall back to
the local filesystem (that is what produced the misleading output in the first
place). We return an explicit error naming the offline node.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
import uuid
from typing import Any

from src.core.session_projection import session_columns

logger = logging.getLogger(__name__)

# Inspection ops are fast and local on the worker. If a worker does not pick the
# task up within this window, something is wrong (offline mid-flight, overloaded
# poll loop) — surface it rather than hanging the Telegram command.
_INSPECT_TIMEOUT_SEC = 30
_POLL_INTERVAL_SEC = 1.0


class InspectError(Exception):
    """Raised when an inspection cannot be completed (offline node, timeout, DB down)."""


def nudge_node_direct(node_id: str, db: Any) -> bool:
    """POST /nudge to a worker node directly over Tailscale. Returns True on success.

    Canonical implementation — shared by :class:`NodeInspector` and the
    orchestrator so the HTTP nudge logic lives in exactly one place.  Callers
    that need an awaitable wrapper use :func:`_nudge_worker`; sync callers
    (e.g. ``asyncio.to_thread`` contexts in the orchestrator) call this directly.
    """
    import urllib.request

    try:
        row = db.get_node(node_id)
        if not row:
            return False
        tailscale_ip = row.get("tailscale_ip") or ""
        api_port = row.get("api_port") or 0
        if not tailscale_ip or not api_port:
            logger.debug("event=nudge_skipped node_id=%s reason=no_address", node_id)
            return False
        url = f"http://{tailscale_ip}:{api_port}/nudge"
        req = urllib.request.Request(url, method="POST", data=b"")
        with urllib.request.urlopen(req, timeout=2):
            pass
        logger.debug("event=nudge_sent node_id=%s", node_id)
        return True
    except Exception as e:
        logger.debug("event=nudge_failed node_id=%s err=%s", node_id, e)
        return False


async def _nudge_worker(node_id: str, db: Any) -> None:
    """Fire-and-forget async wrapper: wake the worker after an inspect enqueue.

    Eliminates the worker's adaptive backoff (up to 30 s on an idle node).
    Failures are swallowed — the poll loop handles the case where the nudge
    doesn't arrive.
    """
    await asyncio.to_thread(nudge_node_direct, node_id, db)


def node_status(node_id: str) -> str | None:
    """Canonical "is this a registered mesh node, and what is its status?" lookup.

    Returns the node's status (``"online"`` / ``"offline"``) or ``None`` when the
    id is not a registered worker node.

    The mesh DB is the source of truth: the task server writes every
    registration / heartbeat / offline transition to it, and the gateway can
    always read it. The in-memory ``NodeRegistry`` only exists in whichever
    process runs the task server, so in the split deployment
    (``MESH_EMBEDDED_SERVER=false`` — gateway and task-server are separate
    containers) the gateway's registry is permanently empty. The registry is
    kept only as a fallback for when the DB is unavailable.

    The gateway's own hostname self-registration (see
    ``db._is_gateway_self_node``) is liveness plumbing, not a worker, so it is
    never reported as a node.
    """
    try:
        from src.control.db import _is_gateway_self_node, get_db

        db = get_db()
        row = db.get_node(node_id) if db is not None else None
        if row is not None:
            return None if _is_gateway_self_node(row) else str(row.get("status") or "offline")
    except Exception as e:
        logger.warning("event=node_status_db_failed node_id=%s err=%s", node_id, e)
    try:
        from src.control.node_registry import get_registry

        info = get_registry().get(node_id)
    except Exception:
        return None
    return info.status if info is not None else None


def session_node(session: Any) -> str | None:
    """Return the node_id a session is pinned to, or None if it runs locally.

    Canonical "where does this session's repo live?" predicate, shared by every
    gateway code path that must decide local vs. remote (inspection, uploads).

    A session is remote iff mesh is enabled and its ``machine_id`` is a
    *registered* node (online OR offline) per :func:`node_status`. A
    ``machine_id`` that is just this host's hostname is not a registered node →
    local. This is what makes the decision survive the VPS migration and the
    Docker controller split: it tracks the durable registry, not the gateway
    process's memory or hostname.
    """
    machine_id = getattr(session, "machine_id", "") or ""
    if not machine_id:
        return None
    try:
        from config import config

        if not config.mesh.enabled:
            return None
    except Exception:
        return None
    return machine_id if node_status(machine_id) is not None else None


class NodeInspector:
    """Runs repo inspection ops against the node that owns a session."""

    def is_remote(self, session: Any) -> str | None:
        """Return the owning node_id if the session lives on an online remote
        node, else None (meaning: run locally). Raises InspectError when the
        owning node is registered but offline — the honesty floor.
        """
        node_id = session_node(session)
        if node_id is None:
            return None
        if node_status(node_id) != "online":
            raise InspectError(
                f"Session lives on node '{node_id}', which is offline. "
                "Its filesystem can't be read until it reconnects."
            )
        return node_id

    async def run(
        self, session: Any, op: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Execute an inspection op for `session`. Returns the op result dict.

        Raises InspectError on offline node / dispatch failure / timeout.
        """
        params = params or {}
        repo_path = getattr(session, "repo_path", "") or ""

        # Reads the node row; may raise InspectError for an offline node.
        node_id = await asyncio.to_thread(self.is_remote, session)
        if node_id is None:
            # Local path — byte-identical to the worker path via the shared module.
            from src.services.inspect_ops import run_inspect_op

            return await asyncio.to_thread(run_inspect_op, op, repo_path, params)

        return await self._run_remote(session, node_id, op, repo_path, params)

    async def _run_remote(
        self,
        session: Any,
        node_id: str,
        op: str,
        repo_path: str,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        from src.control.db import get_db

        db = get_db()
        if db is None:
            raise InspectError("Mesh DB unavailable; cannot reach the worker node.")

        # mesh_tasks.session_id is a FK into sessions; if the session isn't
        # mirrored yet the enqueue would be silently dropped. Ensure it exists
        # so remote inspection never depends on a prior shadow-write having run.
        try:
            session_id = getattr(session, "session_id", "")
            if session_id and await asyncio.to_thread(db.get_session, session_id) is None:
                # Inserts only: the row is looked at again under the write lock.
                await asyncio.to_thread(
                    db.write_session,
                    session_id,
                    lambda row: None if row else session_columns(session),
                )
        except Exception:
            pass

        task_id = f"inspect_{uuid.uuid4().hex[:12]}"
        payload = {
            "task_id": task_id,
            "action": "inspect",
            "session": {
                "session_id": getattr(session, "session_id", ""),
                "repo_path": repo_path,
                "machine_id": node_id,
                "backend": getattr(session, "backend", "claude"),
            },
            "metadata": {"op": op, "repo_path": repo_path, "params": params},
        }
        from src.control.turn_queue import BackingStoreError, OutcomeUnknownError

        try:
            await asyncio.to_thread(
                db.enqueue_task,
                task_id,
                getattr(session, "session_id", None),
                node_id,  # machine_id pin → only this node claims it
                getattr(session, "backend", "claude"),
                "inspect",
                payload,
            )
        except OutcomeUnknownError as e:
            try:
                recorded = await asyncio.to_thread(db.get_task, task_id)
            except sqlite3.Error:
                raise InspectError("Inspection queue outcome unknown") from e
            if recorded is None:
                raise InspectError("Inspection not queued after commit failure") from e
        except BackingStoreError as e:
            raise InspectError(f"Inspection not queued: {e}") from e

        # Nudge the worker so it polls immediately instead of waiting out its
        # backoff window (up to 30s on an idle node). Best-effort: failures are
        # logged at DEBUG and we fall through to the normal poll loop.
        asyncio.ensure_future(_nudge_worker(node_id, db))

        deadline = time.time() + _INSPECT_TIMEOUT_SEC
        first = True
        while True:
            row = await asyncio.to_thread(db.get_task, task_id)
            if row is None:
                if first:
                    raise InspectError("Inspect task vanished from the queue before dispatch.")
            else:
                status = row.get("status", "pending")
                if status == "completed":
                    return self._extract_result(row)
                if status in ("failed", "failed_node_offline"):
                    raise InspectError(
                        row.get("error") or f"Inspection {status} on node '{node_id}'."
                    )
            first = False
            if time.time() >= deadline:
                # Mark the task failed so the reaper doesn't loop on it forever.
                try:
                    # Only a still-open row: a result that just arrived stays.
                    await asyncio.to_thread(
                        db.fail_task,
                        task_id,
                        f"inspect timed out waiting for node '{node_id}'",
                        status="failed",
                        only_if_open=True,
                    )
                except Exception:
                    pass
                raise InspectError(
                    f"Node '{node_id}' did not answer the inspection within "
                    f"{_INSPECT_TIMEOUT_SEC}s (offline or busy)."
                )
            await asyncio.sleep(_POLL_INTERVAL_SEC)

    @staticmethod
    def _extract_result(row: dict[str, Any]) -> dict[str, Any]:
        import json

        raw = row.get("result")
        try:
            result = json.loads(raw) if isinstance(raw, str) else (raw or {})
        except Exception:
            result = {}
        inspect = result.get("inspect")
        if isinstance(inspect, dict):
            return inspect
        # Worker returned success but no inspect payload — treat as an error so
        # the caller never silently shows empty/stale data.
        return {"error": "Worker returned no inspection result."}


_inspector: NodeInspector | None = None


def get_inspector() -> NodeInspector:
    global _inspector
    if _inspector is None:
        _inspector = NodeInspector()
    return _inspector
