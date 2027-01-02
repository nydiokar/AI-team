"""
In-memory node registry for the task server.

Nodes register on startup, send heartbeats every 30s, and deregister on clean shutdown.
The registry marks nodes offline after `node_heartbeat_timeout_sec` seconds of silence
and persists state to the DB so the /nodes Telegram command works after restart.
"""

import asyncio
import json
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime

logger = logging.getLogger(__name__)


@dataclass
class NodeCapabilities:
    backends: list[str] = field(default_factory=list)
    max_concurrent: int = 2
    projects_root: str = ""
    repos: list[dict] = field(default_factory=list)  # [{name, path}] snapshot from worker
    # Backend-owned model descriptors: {backend: [{name, is_default, efforts}]}
    models: dict[str, list[dict]] = field(default_factory=dict)
    # [A82 Stage 3] Managed turn-queue capability as REGISTERED by the carrier.
    # Default legacy-only; protocol-1 rows are offered only for managed_backends.
    queue_protocols: list[int] = field(default_factory=lambda: [0])
    managed_backends: list[str] = field(default_factory=list)
    # [#475] Access levels each backend enforces, as REGISTERED. Missing ⇒ none.
    access_levels: dict[str, list[str]] = field(default_factory=dict)
    # [#475] Run protocol the carrier implements (``APP_RUN_PROTOCOL``). 0 ⇒ none.
    app_runs: int = 0


@dataclass
class NodeInfo:
    node_id: str
    tailscale_ip: str
    api_port: int
    capabilities: NodeCapabilities
    status: str = "online"  # online | offline
    last_heartbeat: datetime | None = None
    registered_at: datetime | None = None
    live_state: dict | None = None  # last heartbeat snapshot: slots, active_tasks
    live_state_updated_at: datetime | None = None
    incarnation_id: str | None = None  # minted by DB on every register; used by reaper

    @classmethod
    def from_dict(cls, d: dict) -> "NodeInfo":
        caps_raw = d.get("capabilities") or {}
        caps = NodeCapabilities(
            backends=list(caps_raw.get("backends") or []),
            max_concurrent=int(caps_raw.get("max_concurrent") or 2),
            projects_root=caps_raw.get("projects_root") or "",
            repos=list(caps_raw.get("repos") or []),
            models=dict(caps_raw.get("models") or {}),
        )
        return cls(
            node_id=d["node_id"],
            tailscale_ip=d.get("tailscale_ip") or "",
            api_port=int(d.get("api_port") or 9001),
            capabilities=caps,
        )

    def to_dict(self) -> dict:
        return {
            "node_id": self.node_id,
            "tailscale_ip": self.tailscale_ip,
            "api_port": self.api_port,
            "capabilities": {
                "backends": self.capabilities.backends,
                "max_concurrent": self.capabilities.max_concurrent,
                "projects_root": self.capabilities.projects_root,
                "repos": self.capabilities.repos,
                "models": self.capabilities.models,
            },
            "status": self.status,
            "last_heartbeat": self.last_heartbeat.isoformat() if self.last_heartbeat else None,
            "registered_at": self.registered_at.isoformat() if self.registered_at else None,
            "live_state": self.live_state,
            "live_state_updated_at": self.live_state_updated_at.isoformat()
            if self.live_state_updated_at
            else None,
            "incarnation_id": self.incarnation_id,
        }


class NodeRegistry:
    """Thread-safe in-memory registry of connected worker nodes.

    The background expiry loop runs inside the asyncio event loop that called
    `start()`. All public methods are safe to call from async context.
    """

    def __init__(self, heartbeat_timeout_sec: int = 90, notify_callback=None) -> None:
        self._nodes: dict[str, NodeInfo] = {}
        self._timeout_sec = heartbeat_timeout_sec
        # Optional async callable(node_id, failed_tasks) for Telegram notification
        self._notify = notify_callback
        self._expiry_task: asyncio.Task | None = None

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start(self) -> None:
        """Start background heartbeat expiry loop."""
        if self._expiry_task is None or self._expiry_task.done():
            self._expiry_task = asyncio.create_task(self._expiry_loop())

    def stop(self) -> None:
        if self._expiry_task and not self._expiry_task.done():
            self._expiry_task.cancel()

    # ------------------------------------------------------------------
    # Registration
    # ------------------------------------------------------------------

    def register(self, info: NodeInfo) -> None:
        now = datetime.now(tz=UTC)
        info.status = "online"
        info.last_heartbeat = now
        info.registered_at = now
        try:
            old_incarnation, new_incarnation = self._db_upsert(info)
        except Exception:
            # The saved row still has the old incarnation, so every claim of this worker
            # would be refused. An unknown node registers again with its next heartbeat.
            self._nodes.pop(info.node_id, None)
            raise
        self._nodes[info.node_id] = info
        # Sweep claims only when the worker process identity changed. A controller
        # restart also forces workers to re-register, but the worker process is
        # still alive and may still be executing its claimed task.
        self._carrier_back_online(info.node_id)
        if old_incarnation and new_incarnation and old_incarnation != new_incarnation:
            released = self._db_release_node_claims(info.node_id)
            if released:
                logger.warning(
                    "event=orphaned_claims_released node_id=%s old_incarnation=%s new_incarnation=%s count=%d task_ids=%s",
                    info.node_id,
                    old_incarnation,
                    new_incarnation,
                    len(released),
                    released,
                )
            dead_grants = self._db_release_superseded_managed_grants(info.node_id, new_incarnation)
            if dead_grants:
                self._note_managed_released(len(dead_grants))
                logger.warning(
                    "event=superseded_managed_grants_released node_id=%s new_incarnation=%s count=%d task_ids=%s",
                    info.node_id,
                    new_incarnation,
                    len(dead_grants),
                    dead_grants,
                )
        logger.info("event=node_registered node_id=%s ip=%s", info.node_id, info.tailscale_ip)

    def deregister(self, node_id: str) -> None:
        node = self._nodes.pop(node_id, None)
        if node:
            self._db_mark_offline(node_id)
            logger.info("event=node_deregistered node_id=%s", node_id)

    def heartbeat(
        self,
        node_id: str,
        live_state: dict | None = None,
        models: dict[str, list[dict]] | None = None,
        *,
        report_incarnation: str | None = None,
    ) -> bool:
        """Update last_heartbeat and optional live_state. Returns False if node is unknown."""
        node = self._nodes.get(node_id)
        if node is None:
            return False
        if report_incarnation is not None:
            self._db_heartbeat(node_id, live_state, models, report_incarnation=report_incarnation)
        now = datetime.now(tz=UTC)
        # [A82 pre-cutover rework, F6] offline / heartbeat-stale → online.
        returned = (
            node.status != "online"
            or node.last_heartbeat is None
            or (now - node.last_heartbeat).total_seconds() > self._timeout_sec
        )
        node.last_heartbeat = now
        node.status = "online"
        if live_state is not None:
            node.live_state = live_state
            node.live_state_updated_at = node.last_heartbeat
        if models is not None:
            node.capabilities.models = dict(models)
        if report_incarnation is None:
            self._db_heartbeat(node_id, live_state, models)
        if returned:
            self._carrier_back_online(node_id)
        return True

    # ------------------------------------------------------------------
    # Queries
    # ------------------------------------------------------------------

    def get(self, node_id: str) -> NodeInfo | None:
        return self._nodes.get(node_id)

    def list_all(self) -> list[NodeInfo]:
        return list(self._nodes.values())

    def is_empty(self) -> bool:
        return not bool(self._nodes)

    def list_capable(self, backend: str) -> list[NodeInfo]:
        """Return online nodes that support `backend`."""
        return [
            node
            for node in self._nodes.values()
            if node.status == "online" and backend in node.capabilities.backends
        ]

    @staticmethod
    def _live_state_age_sec(node: NodeInfo) -> float | None:
        if node.live_state_updated_at is None:
            return None
        updated = node.live_state_updated_at
        if updated.tzinfo is None:
            updated = updated.replace(tzinfo=UTC)
        return (datetime.now(tz=UTC) - updated).total_seconds()

    @classmethod
    def _fresh_slot_snapshot(
        cls,
        node: NodeInfo,
        max_live_state_age_sec: int,
    ) -> tuple[int, int] | None:
        """Return (used, total) for fresh live_state, or None when unknown/stale."""
        if not isinstance(node.live_state, dict):
            return None
        age = cls._live_state_age_sec(node)
        if age is None or age > max_live_state_age_sec:
            return None
        try:
            total = int(node.live_state.get("slots_total") or node.capabilities.max_concurrent or 0)
            used = int(node.live_state.get("slots_used") or 0)
        except (TypeError, ValueError):
            return None
        if total <= 0:
            return None
        return used, total

    def pick_capable(
        self,
        backend: str,
        *,
        max_live_state_age_sec: int = 90,
    ) -> NodeInfo | None:
        """Pick an online capable node, preferring fresh live_state with free slots."""
        candidates = self.list_capable(backend)
        if not candidates:
            return None

        fresh_available: list[tuple[float, int, NodeInfo]] = []
        unknown: list[NodeInfo] = []
        for index, node in enumerate(candidates):
            slots = self._fresh_slot_snapshot(node, max_live_state_age_sec)
            if slots is None:
                unknown.append(node)
                continue
            used, total = slots
            if used < total:
                fresh_available.append((used / total, index, node))

        if fresh_available:
            fresh_available.sort(key=lambda item: (item[0], item[1]))
            return fresh_available[0][2]
        if unknown:
            return unknown[0]
        return None

    # ------------------------------------------------------------------
    # Expiry loop
    # ------------------------------------------------------------------

    async def _expiry_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(15)
                await self._expire_stale_nodes()
        except asyncio.CancelledError:
            pass

    async def _expire_stale_nodes(self) -> None:
        now = datetime.now(tz=UTC)
        for node in list(self._nodes.values()):
            if node.status != "online":
                continue
            if node.last_heartbeat is None:
                continue
            age = (now - node.last_heartbeat).total_seconds()
            if age > self._timeout_sec:
                node.status = "offline"
                await asyncio.to_thread(self._db_mark_offline, node.node_id)
                logger.warning("event=node_offline node_id=%s age_s=%.0f", node.node_id, age)
                # Check for tasks that were claimed by this node and failed.
                # Run off-thread — these are blocking sqlite calls and would
                # otherwise stall the event loop (and FastAPI request handling).
                failed = await asyncio.to_thread(self._fail_offline_tasks, node.node_id)
                if self._notify and failed:
                    try:
                        await self._notify(node.node_id, failed)
                    except Exception as e:
                        logger.warning("event=notify_failed node_id=%s err=%s", node.node_id, e)

    def _fail_offline_tasks(self, node_id: str) -> list[str]:
        """Mark claimed tasks for an offline node as failed_node_offline. Returns task ids."""
        try:
            from src.control.db import get_db

            db = get_db()
            if db is None:
                return []
            rows = db.list_tasks(status="claimed")
            failed = []
            for row in rows:
                # [A82 Stage 3 rework 4, m4] fail_task is fenced to protocol-0
                # rows; a managed row it cannot change must not be reported
                # (or notified) as failed. Offline is not quiescence.
                if row.get("claimed_by") == node_id and int(row.get("queue_protocol") or 0) == 0:
                    # Reported (and notified) as failed only once that is stored; the
                    # stale-claim reaper takes what stays claimed.
                    if db.fail_task(
                        row["id"], f"node {node_id} went offline", status="failed_node_offline"
                    ):
                        failed.append(row["id"])
            return failed
        except Exception as e:
            logger.warning("event=fail_offline_tasks_err node_id=%s err=%s", node_id, e)
            return []

    # ------------------------------------------------------------------
    # DB helpers — best-effort, never raise
    # ------------------------------------------------------------------

    def _db_upsert(self, node: NodeInfo) -> tuple[str | None, str | None]:
        try:
            from src.control.db import db_open_failed, get_db
            from src.control.turn_queue import BackingStoreError

            db = get_db()
            if db is None and db_open_failed():
                raise BackingStoreError(
                    "node registration database unavailable", node_id=node.node_id
                )
            if db:
                old = db.get_node(node.node_id)
                old_incarnation = old.get("incarnation_id") if old else None
                if old_incarnation and old_incarnation != node.incarnation_id:
                    # Before the new incarnation is recorded: a failure or a crash in
                    # between then repeats this. Afterwards the worker's retry would no
                    # longer look like a restart, and its dead sessions stay "live".
                    lost = db.mark_driver_sessions_lost_for_node(node.node_id)
                    if lost:
                        logger.warning(
                            "event=driver_sessions_marked_lost node_id=%s old_incarnation=%s "
                            "new_incarnation=%s count=%d",
                            node.node_id,
                            old_incarnation,
                            node.incarnation_id,
                            lost,
                        )
                incarnation_id = db.upsert_node(
                    node_id=node.node_id,
                    tailscale_ip=node.tailscale_ip,
                    api_port=node.api_port,
                    backends=node.capabilities.backends,
                    max_concurrent=node.capabilities.max_concurrent,
                    status="online",
                    projects_root=node.capabilities.projects_root,
                    repos=node.capabilities.repos,
                    models=node.capabilities.models,
                    incarnation_id=node.incarnation_id,
                    # [A82 Stage 4a rework] persisted managed capability.
                    managed_backends=(
                        list(node.capabilities.managed_backends or [])
                        if 1 in set(node.capabilities.queue_protocols or [])
                        else []
                    ),
                    access_levels=(
                        dict(node.capabilities.access_levels)
                        if 1 in set(node.capabilities.queue_protocols or [])
                        else {}
                    ),
                    app_runs=(
                        node.capabilities.app_runs
                        if 1 in set(node.capabilities.queue_protocols or [])
                        else 0
                    ),
                )
                node.incarnation_id = incarnation_id
                return old_incarnation, incarnation_id
        except Exception as e:
            logger.warning("event=db_node_upsert_err node_id=%s err=%s", node.node_id, e)
            raise
        return None, node.incarnation_id

    def _db_heartbeat(
        self,
        node_id: str,
        live_state: dict | None = None,
        models: dict[str, list[dict]] | None = None,
        *,
        report_incarnation: str | None = None,
    ) -> None:
        try:
            from src.control.db import get_db

            db = get_db()
            if db:
                db.heartbeat_node(
                    node_id,
                    live_state=json.dumps(live_state) if live_state is not None else None,
                    model_capabilities=json.dumps(models) if models is not None else None,
                    report_incarnation=report_incarnation,
                )
            elif report_incarnation is not None:
                from src.control.turn_queue import BackingStoreError

                raise BackingStoreError("native heartbeat needs the node store")
        except Exception as e:
            if report_incarnation is not None:
                raise
            logger.debug("event=db_heartbeat_err node_id=%s err=%s", node_id, e)

    def _carrier_back_online(self, node_id: str) -> None:
        """[A82 pre-cutover rework, F6] Release the node's ``carrier_offline``
        holds and wake the turn scheduler (an in-process hint, effective only
        when this task server runs inside the gateway process; with a separate
        task-server process the cleared ``blocked_until`` is picked up by the
        gateway scheduler's ≤60 s safety-net pass). Best-effort: the backoff
        still bounds activation if this fails."""
        try:
            from src.control.db import get_db

            db = get_db()
            if db is None or not db.release_carrier_offline_holds(node_id):
                return
            from src.control.turn_scheduler import notify_turn_queue_changed

            notify_turn_queue_changed()
            logger.info("event=carrier_offline_holds_released node_id=%s", node_id)
        except Exception as e:
            logger.warning("event=carrier_offline_release_failed node_id=%s err=%s", node_id, e)

    def _note_managed_released(self, count: int) -> None:
        """[A82 Stage 7] Released superseded grants re-entered the waiting count:
        raise this process's allowance + hint its scheduler (effective only
        when the task server runs inside the gateway process). With a separate
        task-server process the gateway scheduler's DB refresh is the backstop."""
        try:
            from src.control.turn_scheduler import notify_managed_released

            notify_managed_released(count)
        except Exception as e:
            logger.warning("event=managed_release_note_failed count=%d err=%s", count, e)

    def _db_mark_offline(self, node_id: str) -> None:
        try:
            from src.control.db import get_db

            db = get_db()
            if db:
                db.mark_node_offline(node_id)
        except Exception as e:
            logger.debug("event=db_mark_offline_err node_id=%s err=%s", node_id, e)

    def _db_release_node_claims(self, node_id: str) -> list:
        try:
            from src.control.db import get_db

            db = get_db()
            if db:
                return db.release_node_claims(node_id)
        except Exception as e:
            logger.debug("event=db_release_node_claims_err node_id=%s err=%s", node_id, e)
        return []

    def _db_release_superseded_managed_grants(self, node_id: str, incarnation_id: str) -> list:
        try:
            from src.control.db import get_db

            db = get_db()
            if db:
                return db.release_superseded_managed_grants(node_id, incarnation_id)
        except Exception as e:
            logger.warning("event=db_release_superseded_grants_err node_id=%s err=%s", node_id, e)
        return []


# ---------------------------------------------------------------------------
# Module-level singleton — imported by task_server and orchestrator
# ---------------------------------------------------------------------------

_registry: NodeRegistry | None = None


def get_registry() -> NodeRegistry:
    """Return the singleton NodeRegistry, creating it on first call."""
    global _registry
    if _registry is None:
        try:
            from config import config as _cfg

            timeout = _cfg.mesh.node_heartbeat_timeout_sec
        except Exception:
            timeout = 90
        _registry = NodeRegistry(heartbeat_timeout_sec=timeout)
    return _registry
