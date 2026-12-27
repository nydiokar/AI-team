"""One controller-owned scheduler for periodic quota reads and prewarming."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from datetime import datetime, timedelta
from typing import Any

from src.services.quota_operations import (
    QUOTA_ACTION,
    QUOTA_BODY_LIMIT,
    QUOTA_PROTOCOL,
    QuotaOperation,
    QuotaReceipt,
    ReportedQuotaAdapter,
    execute_quota_operation,
)
from src.services.quota_policy_store import (
    QUIET_OBSERVE_INTERVAL_SEC,
    PolicyConflict,
    QuotaPolicy,
    QuotaPolicyStore,
    QuotaPolicyUpdate,
)
from src.services.quota_provider_registry import QUOTA_PROVIDER_SPECS
from src.services.quota_window_coordinator import (
    _EXHAUSTED_SETTLE_SEC,
    QuotaAdapterStatus,
    QuotaWindowCoordinator,
    normalize_utc,
    utc_iso,
    utc_now,
)
from src.services.quota_window_prewarmer import (
    CODEX_RESET_TOLERANCE,
    CODEX_WINDOW_LENGTH,
    PrewarmDecision,
    codex_projected_reset,
    usable_window,
)

logger = logging.getLogger(__name__)
LOCAL_NODE = "local"


def node_quota_capabilities(node: dict[str, Any]) -> dict[str, Any]:
    raw = node.get("live_state") or {}
    live = json.loads(raw) if isinstance(raw, str) else raw
    backends = node.get("backends") or []
    if isinstance(backends, str):
        backends = json.loads(backends)
    if live.get("canary") or live.get("incarnation_id") != node.get("incarnation_id"):
        return {"backends": backends}
    return {**live, "backends": backends}


class QuotaScheduler:
    def __init__(
        self,
        coordinator: QuotaWindowCoordinator,
        db: Any,
        backends: dict[str, Any],
        *,
        local_execution: bool,
        notifier: Any,
    ) -> None:
        self.coordinator = coordinator
        self.policies = QuotaPolicyStore(coordinator.store)
        self.db = db
        self.backends = backends
        self.local_execution = local_execution
        self.notifier = notifier
        self._task: asyncio.Task[None] | None = None
        self._local: dict[str, asyncio.Task[None]] = {}

    async def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop())

    def _fence_interrupted_notification(self) -> None:
        # A previous process may have sent the message before losing the reply.
        with self.policies.store._write() as conn:
            conn.execute(
                "UPDATE quota_acceptance SET delivery='delivery_uncertain' WHERE delivery='sending'"
            )

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)
        self._task = None
        # The local provider owns its submitted operation through settlement.
        if self._local:
            await asyncio.gather(*self._local.values(), return_exceptions=True)

    async def _loop(self) -> None:
        notification_fenced = False
        while True:
            try:
                if not notification_fenced:
                    await asyncio.to_thread(self._fence_interrupted_notification)
                    notification_fenced = True
                await self.tick()
                await self.coordinator.prune_once_daily()
            except Exception:
                logger.warning("event=quota_scheduler_tick_failed", exc_info=True)
            await asyncio.sleep(5)

    async def tick(self, now: datetime | None = None) -> None:
        now = now or utc_now()
        nodes = await asyncio.to_thread(self.db.list_nodes, "online") if self.db is not None else []
        await asyncio.to_thread(self._migrate_legacy, nodes, now)
        policies = await asyncio.to_thread(self.policies.policies)
        capable = {row["node_id"]: node_quota_capabilities(row) for row in nodes}
        legacy_backends = {
            backend
            for cap in capable.values()
            if cap.get("quota_protocol") != QUOTA_PROTOCOL
            for backend in cap.get("backends", [])
        }
        for provider, (revision, policy) in policies.items():
            try:
                await self._provider_tick(provider, revision, policy, now, capable, legacy_backends)
            except Exception:
                logger.warning(
                    "event=quota_provider_tick_failed provider=%s", provider, exc_info=True
                )
        await asyncio.to_thread(self._mirror_transport)
        await self._watch_acceptance(now)

    def _mirror_transport(self) -> None:
        for row in self.policies.transport_outcomes():
            if self.db is not None and row["node"] != LOCAL_NODE:
                task = self.db.get_task(row["id"])
                if task:
                    if row["receipt"] is None:
                        if task["status"] in ("claimed", "pending") and not self.db.cancel_task(
                            row["id"],
                            "quota_operation_ended",
                        ):
                            continue
                    else:
                        receipt = QuotaReceipt.model_validate_json(row["receipt"])
                        if task["status"] != ("completed" if receipt.ok else "failed"):
                            if receipt.ok:
                                self.db.complete_task(row["id"], {"success": True})
                            else:
                                self.db.fail_task(
                                    row["id"],
                                    receipt.error or "quota_operation_failed",
                                    result={"success": False},
                                )
                            task = self.db.get_task(row["id"])
                            if task and task["status"] != ("completed" if receipt.ok else "failed"):
                                continue
            self.policies.acknowledge_transport(row["id"], row["receipt"])

    def _migrate_legacy(self, nodes: list[dict[str, Any]], now: datetime) -> None:
        from config import config
        from src.control.db import runtime_flag_enabled
        from src.services.quota_window_coordinator import _principal_hash

        current = self.policies.policies()
        legacy_prewarm = runtime_flag_enabled("QUOTA_PREWARM_ENABLED")
        cfg = config.quota
        claude_backend = QUOTA_PROVIDER_SPECS["claude"].backend
        claude_nodes = {
            row["node_id"]: cap
            for row in nodes
            if claude_backend in (cap := node_quota_capabilities(row)).get("backends", [])
        }
        if not self.policies.legacy_prewarm_retired():
            # Capture old live writers before starting the handoff. A carrier
            # going offline after that must not make its live legacy process
            # disappear from the cutover requirement.
            with self.coordinator.store._write() as conn:
                row = conn.execute(
                    "SELECT value FROM quota_policy_meta WHERE key='legacy:fleet'"
                ).fetchone()
                expected = set(json.loads(row["value"])) if row else set()
                old = (
                    {
                        node
                        for node, cap in claude_nodes.items()
                        if cap.get("quota_protocol") != QUOTA_PROTOCOL
                    }
                    if legacy_prewarm
                    else set()
                )
                if old - expected:
                    expected.update(old)
                    conn.execute(
                        """INSERT INTO quota_policy_meta VALUES ('legacy:fleet',?)
                           ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
                        (json.dumps(sorted(expected)),),
                    )
                upgraded = {
                    node
                    for node, cap in claude_nodes.items()
                    if cap.get("quota_protocol") == QUOTA_PROTOCOL
                }
                if (
                    (self.local_execution or bool(claude_nodes))
                    and upgraded == claude_nodes.keys()
                    and expected <= upgraded
                ):
                    conn.execute(
                        "INSERT OR IGNORE INTO quota_policy_meta VALUES ('legacy:cutover','legacy_carriers_retired')",
                    )
        for provider, spec in QUOTA_PROVIDER_SPECS.items():
            if provider in current or not spec.observable:
                continue
            candidates = {}
            old_capable = False
            for row in nodes:
                cap = node_quota_capabilities(row)
                if spec.backend not in cap.get("backends", []):
                    continue
                if cap.get("quota_protocol") != QUOTA_PROTOCOL:
                    old_capable = True
                    continue
                if cap.get("quota_legacy_observe") or spec.legacy_prewarm and legacy_prewarm:
                    candidates[row["node_id"]] = (
                        bool(cap.get("quota_legacy_observe")),
                        cap.get("quota_principals", {}).get(provider, ""),
                    )
            if self.local_execution and spec.local_observer:
                key = getattr(cfg, f"{provider}_principal_key", "")
                candidates[LOCAL_NODE] = (
                    self.coordinator.enabled,
                    _principal_hash(provider, key) if key else "",
                )
            if provider == "codex":
                candidates = {node: binding for node, binding in candidates.items() if binding[1]}
            if not candidates or (
                spec.legacy_prewarm
                and legacy_prewarm
                and (old_capable or not self.policies.legacy_prewarm_retired())
            ):
                continue
            prewarm = spec.legacy_prewarm and legacy_prewarm
            if prewarm:
                candidates = {node: binding for node, binding in candidates.items() if binding[1]}
                if not candidates:
                    self._migration_status(provider, "legacy_prewarm_requires_explicit_account")
                    continue
            if len(candidates) != 1:
                self._migration_status(provider, "multiple_legacy_runtimes")
                continue
            node, (observe, principal) = next(iter(candidates.items()))
            try:
                self.policies.replace(
                    provider,
                    QuotaPolicyUpdate(
                        expected_revision=0,
                        policy=QuotaPolicy(
                            observation_enabled=observe,
                            prewarm_enabled=prewarm,
                            node_id=node,
                            principal_hash=principal,
                            observe_interval_sec=cfg.observe_interval_sec,
                            min_interval_sec=cfg.prewarm_min_interval_sec,
                            max_per_day=cfg.prewarm_max_per_day,
                            delay_after_reset_sec=cfg.prewarm_delay_after_reset_sec,
                            max_activation_percent=cfg.prewarm_max_activation_percent,
                            circuit_cooldown_sec=cfg.prewarm_circuit_cooldown_sec,
                            circuit_cooldown_max_sec=cfg.prewarm_circuit_cooldown_max_sec,
                            model=cfg.prewarm_model if spec.legacy_prewarm else "",
                        ),
                    ),
                    legacy_warm_until=(
                        max(
                            (now + timedelta(days=1)).replace(
                                hour=0, minute=0, second=0, microsecond=0
                            ),
                            now + timedelta(seconds=cfg.prewarm_min_interval_sec),
                        ).timestamp()
                        if prewarm
                        else 0
                    ),
                )
            except (PolicyConflict, ValueError):
                self._migration_status(provider, "legacy_policy_conflict")
                continue
            self._migration_status(provider, "migrated")

    def _migration_status(self, provider: str, reason: str) -> None:
        key = f"legacy:{provider}"
        row = (
            self.coordinator.store._conn()
            .execute(
                "SELECT value FROM quota_policy_meta WHERE key=?",
                (key,),
            )
            .fetchone()
        )
        if row and row["value"] == reason:
            return
        with self.coordinator.store._write() as conn:
            conn.execute(
                "INSERT INTO quota_policy_meta VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, reason),
            )

    async def _provider_tick(
        self,
        provider: str,
        revision: int,
        policy: QuotaPolicy,
        now: datetime,
        capable: dict[str, dict[str, Any]],
        legacy_backends: set[str],
    ) -> None:
        ps = self.policies
        spec = QUOTA_PROVIDER_SPECS[provider]
        active = await asyncio.to_thread(ps.active, provider)
        online = (
            self.local_execution and (spec.local_observer or spec.backend in self.backends)
            if policy.node_id == LOCAL_NODE
            else capable.get(policy.node_id, {}).get("quota_protocol") == QUOTA_PROTOCOL
            and spec.backend in capable[policy.node_id].get("backends", [])
        )
        if active:
            op = QuotaOperation.model_validate_json(active["request"])
            if active["phase"] == "received" or active["expires"] <= now.timestamp():
                await self._consume(active, op, policy, revision, now)
            elif active["phase"] == "queued" and online:
                await self._dispatch(active, op)
            return
        if not online:
            return
        unsettled = await asyncio.to_thread(ps.unsettled, provider)
        if unsettled:
            if unsettled["resume_at"] <= now.timestamp():
                result = await asyncio.to_thread(ps.operation, unsettled["id"])
                reported = bool(result and result["receipt"])
                receipt = QuotaReceipt.model_validate_json(result["receipt"]) if reported else None
                needs_settlement = receipt is None or not receipt.quiet
                await asyncio.to_thread(
                    ps.reserve,
                    provider,
                    revision,
                    policy,
                    "settle" if needs_settlement else "verify",
                    now,
                    prior_run=unsettled["id"],
                )
            return
        if provider == "codex" and not policy.principal_hash:
            return
        schedule = await asyncio.to_thread(ps.schedule, provider, policy)
        legacy_retired = not spec.legacy_prewarm or (
            spec.backend not in legacy_backends
            and await asyncio.to_thread(ps.legacy_prewarm_retired)
        )
        if (
            policy.prewarm_enabled
            and schedule["next_prewarm"] <= now.timestamp()
            and legacy_retired
        ):
            await asyncio.to_thread(ps.reserve, provider, revision, policy, "precheck", now)
        elif policy.observation_enabled and schedule["next_observe"] <= now.timestamp():
            await asyncio.to_thread(ps.reserve, provider, revision, policy, "observe", now)

    async def _dispatch(self, row: dict[str, Any], op: QuotaOperation) -> None:
        run_id = row["id"]
        if row["node"] == LOCAL_NODE:
            if run_id not in self._local and await asyncio.to_thread(
                self.policies.claim,
                run_id,
                LOCAL_NODE,
                utc_now(),
            ):
                task = asyncio.create_task(self._execute_local(run_id, op))
                self._local[run_id] = task
                task.add_done_callback(lambda _: self._local.pop(run_id, None))
        elif self.db is not None and not await asyncio.to_thread(self.db.get_task, run_id):
            await asyncio.to_thread(
                self.db.enqueue_task,
                run_id,
                None,
                row["node"],
                QUOTA_PROVIDER_SPECS[op.provider].backend,
                QUOTA_ACTION,
                op.model_dump(),
            )

    async def _execute_local(self, run_id: str, op: QuotaOperation) -> None:
        try:
            receipt = await execute_quota_operation(run_id, op, self.backends, local=True)
            if len(receipt.model_dump_json().encode()) > QUOTA_BODY_LIMIT:
                receipt = QuotaReceipt(error="quota_receipt_too_large")
            await asyncio.to_thread(self.policies.record, run_id, LOCAL_NODE, receipt, utc_now())
        except Exception:
            logger.warning(
                "event=quota_local_execution_failed provider=%s", op.provider, exc_info=True
            )

    async def _consume(
        self,
        row: dict[str, Any],
        op: QuotaOperation,
        policy: QuotaPolicy,
        revision: int,
        now: datetime,
    ) -> None:
        receipt = QuotaReceipt.model_validate_json(row["receipt"]) if row["receipt"] else None
        if op.provider != "codex" and receipt and receipt.evidence:
            coordinator = QuotaWindowCoordinator(
                store=self.coordinator.store,
                adapters=[ReportedQuotaAdapter(receipt.evidence)],
                enabled=True,
            )
            # Existing telemetry normalization/status/history and stale preservation.
            await asyncio.to_thread(lambda: asyncio.run(coordinator.observe_once()))
        activate = await asyncio.to_thread(self._advance, row, op, policy, revision, now, receipt)
        if activate is not None:
            await asyncio.to_thread(
                self.policies.reserve,
                op.provider,
                revision,
                policy,
                "activate",
                now,
                context=activate,
            )

    def _advance(
        self,
        row: dict[str, Any],
        op: QuotaOperation,
        policy: QuotaPolicy,
        revision: int,
        now: datetime,
        receipt: QuotaReceipt | None,
    ) -> dict[str, Any] | None:
        ps = self.policies
        spec = QUOTA_PROVIDER_SPECS[op.provider]
        at = now.timestamp()
        sample = (
            receipt.evidence.snapshot(spec.prewarm_bucket) if receipt and receipt.evidence else None
        )
        context = None
        with ps.store._write() as conn:
            phase = conn.execute(
                "SELECT phase FROM quota_operations WHERE id=?", (row["id"],)
            ).fetchone()[0]
            if phase != row["phase"] or phase not in ("queued", "claimed", "received"):
                return None
            live_revision = conn.execute(
                "SELECT revision FROM quota_policies WHERE provider=?", (op.provider,)
            ).fetchone()[0]
            conn.execute(
                "UPDATE quota_operations SET phase=?,finished=COALESCE(finished,?) WHERE id=?",
                (
                    "uncertain"
                    if receipt is None and op.kind == "activate" and phase == "claimed"
                    else "done",
                    at,
                    row["id"],
                ),
            )
            if live_revision != revision:
                return None
            if (
                op.provider == "codex"
                and op.revision == revision
                and policy.principal_hash
                and receipt
                and receipt.evidence
            ):
                evidence = receipt.evidence
                cap = evidence.capability
                ps.store.upsert_principal(evidence.principal, transaction=conn)
                for bucket in evidence.buckets:
                    ps.store.upsert_bucket(
                        bucket, evidence.principal.principal_hash, transaction=conn
                    )
                for reading in evidence.snapshots:
                    ps.store.insert_snapshot(reading, transaction=conn)
                ps.store.set_adapter_status(
                    QuotaAdapterStatus(
                        provider=op.provider,
                        enabled=cap.can_observe,
                        status="ready" if cap.can_observe else "unavailable",
                        reason="" if cap.can_observe else cap.notes,
                        adapter_version=cap.adapter_version,
                        schema_version=cap.schema_version,
                        last_checked_at=now,
                    ),
                    transaction=conn,
                )
            warm = ps.prewarmer(op.provider, policy, now)
            if op.kind in ("observe", "precheck"):
                if revision != op.revision:
                    return None
                if spec.anchored and usable_window(sample, now):
                    warm.note_anchor_drift(sample)
                if op.kind == "observe":
                    prewarm_due = None
                    if (
                        op.provider == "codex"
                        and policy.prewarm_enabled
                        and codex_projected_reset(sample)
                    ):
                        schedule = ps.schedule(op.provider, policy)
                        if schedule["reason"] == "window_already_open":
                            prewarm_due = min(at, schedule["next_prewarm"])
                    ps.save_schedule(
                        conn,
                        op.provider,
                        op.principal_hash,
                        warm,
                        observe_due=at + self._observe_delay(conn, policy, receipt, now),
                        prewarm_due=prewarm_due,
                    )
                else:
                    blocked = ""
                    if op.provider == "codex":
                        sample, blocked = self._codex_precheck(
                            conn, op, policy, now, sample, receipt
                        )
                    if blocked:
                        decision = PrewarmDecision(
                            action="skip_no_telemetry",
                            reason=blocked,
                            next_check_at=now + timedelta(seconds=policy.observe_interval_sec),
                        )
                    else:
                        decision = warm.decide(sample)
                    wake = warm._delay_until(decision.next_check_at)
                    ps.save_schedule(
                        conn,
                        op.provider,
                        op.principal_hash,
                        warm,
                        prewarm_due=at + wake,
                        reason=decision.reason,
                    )
                    if decision.action == "activate":
                        context = {
                            "before": sample,
                            "half_open": decision.reason == "circuit_half_open",
                        }
            elif op.kind == "activate":
                conn.execute("UPDATE quota_attempts SET resume_at=? WHERE id=?", (at, row["id"]))
            else:
                self._verify(conn, op, policy, now, warm, sample, receipt)
        return context

    def _observe_delay(
        self,
        conn: sqlite3.Connection,
        policy: QuotaPolicy,
        receipt: QuotaReceipt | None,
        now: datetime,
    ) -> float:
        """Poll less often while nothing moves; any change or doubt keeps the policy interval."""
        base = policy.observe_interval_sec
        readings = receipt.evidence.snapshots if receipt and receipt.evidence else []
        if not readings:
            return base
        delay = float(max(base, QUIET_OBSERVE_INTERVAL_SEC))
        for reading in readings:
            key = (reading.provider, reading.principal_hash, reading.bucket_id)
            latest = self.policies.store.latest_snapshot(*key)
            observed = normalize_utc(latest["observed_at"]) if latest else None
            # The Codex idle proof needs closely spaced readings.
            if latest is None or observed is None or codex_projected_reset(latest):
                return base
            # A precheck can run seconds before this poll; compare across a real gap.
            previous = conn.execute(
                """SELECT * FROM snapshots
                   WHERE provider=? AND principal_hash=? AND bucket_id=? AND observed_at<=?
                   ORDER BY observed_at DESC, created_at DESC LIMIT 1""",
                (*key, utc_iso(observed - timedelta(seconds=base / 2))),
            ).fetchone()
            if previous is None or latest["used_percent"] is None:
                return base
            if any(
                latest[field] != previous[field]
                for field in ("used_percent", "limit_reached", "telemetry_quality")
            ):
                return base
            reset, previous_reset = (
                normalize_utc(latest["reset_at"]),
                normalize_utc(previous["reset_at"]),
            )
            if reset is None or previous_reset is None:
                if reset is not previous_reset:
                    return base
                continue
            if abs(reset - previous_reset) > CODEX_RESET_TOLERANCE:
                return base
            until_reset = (reset - now).total_seconds()
            if until_reset > 0:
                delay = min(delay, until_reset + _EXHAUSTED_SETTLE_SEC)
        return max(float(base), delay)

    def _codex_precheck(
        self,
        conn: sqlite3.Connection,
        op: QuotaOperation,
        policy: QuotaPolicy,
        now: datetime,
        sample: dict[str, Any] | None,
        receipt: QuotaReceipt | None,
    ) -> tuple[dict[str, Any] | None, str]:
        if sample is None or not usable_window(sample, now):
            return None, (sample or {}).get("unavailable_reason") or (
                receipt.error if receipt else ""
            )
        if not codex_projected_reset(sample):
            if sample["reset_at"] is not None:
                return sample, ""
            if sample["used_percent"] != 0:
                return None, "codex_reset_missing_with_usage"
        else:
            observed_at = normalize_utc(sample["observed_at"])
            reset_at = normalize_utc(sample["reset_at"])
            assert observed_at is not None and reset_at is not None
            previous_rows = conn.execute(
                """SELECT * FROM snapshots
                   WHERE provider='codex' AND principal_hash=? AND bucket_id=? AND observed_at<?
                   ORDER BY observed_at DESC LIMIT 4""",
                (op.principal_hash, sample["bucket_id"], utc_iso(observed_at)),
            )
            for previous in previous_rows:
                if not codex_projected_reset(dict(previous)):
                    return None, "codex_idle_unconfirmed"
                previous_at = normalize_utc(previous["observed_at"])
                previous_reset = normalize_utc(previous["reset_at"])
                assert previous_at is not None and previous_reset is not None
                spacing = observed_at - previous_at
                if spacing < timedelta(seconds=45):
                    # Observe and precheck may both run just seconds apart.
                    continue
                if (
                    spacing <= timedelta(seconds=policy.observe_interval_sec + 180)
                    and abs(reset_at - previous_reset - spacing) <= CODEX_RESET_TOLERANCE
                ):
                    break
                return None, "codex_idle_unconfirmed"
            else:
                return None, "codex_idle_unconfirmed"
        weekly = (
            receipt.evidence.snapshot("codex_seven_day") if receipt and receipt.evidence else None
        )
        weekly_reset = normalize_utc(weekly["reset_at"]) if weekly else None
        if (
            weekly is None
            or not usable_window(weekly, now)
            or weekly_reset is None
            or weekly_reset <= now
        ):
            return None, (weekly or {}).get(
                "unavailable_reason"
            ) or "codex_weekly_quota_unavailable"
        if weekly["limit_reached"] or weekly["used_percent"] >= 100:
            return None, "codex_weekly_quota_exhausted"
        # Feed the idle interpretation into the existing gates, including the
        # claim-time check. Keep provider observations intact in the quota store.
        return {**sample, "reset_at": None}, ""

    def _verify(
        self,
        conn: Any,
        op: QuotaOperation,
        policy: QuotaPolicy,
        now: datetime,
        warm: Any,
        sample: dict[str, Any] | None,
        receipt: QuotaReceipt | None,
    ) -> None:
        at = now.timestamp()
        attempt = conn.execute(
            "SELECT * FROM quota_attempts WHERE id=? AND ended IS NULL", (op.prior_run,)
        ).fetchone()
        if attempt is None:
            return
        original = conn.execute(
            "SELECT * FROM quota_operations WHERE id=?", (op.prior_run,)
        ).fetchone()
        result = (
            QuotaReceipt.model_validate_json(original["receipt"]) if original["receipt"] else None
        )
        data = json.loads(attempt["context"])
        if not (result and result.quiet or receipt and receipt.quiet and receipt.ok):
            conn.execute(
                "UPDATE quota_attempts SET resume_at=?, outcome='uncertain' WHERE id=?",
                (at + policy.observe_interval_sec, op.prior_run),
            )
            return
        reset_at = normalize_utc((sample or {}).get("reset_at"))
        finished_at = datetime.fromtimestamp(
            original["finished"] or attempt["started"], tz=now.tzinfo
        )
        if op.provider == "codex" and reset_at is not None:
            started_at = datetime.fromtimestamp(attempt["started"], tz=now.tzinfo)
            anchor = reset_at - CODEX_WINDOW_LENGTH
            if (
                codex_projected_reset(sample)
                or not started_at - CODEX_RESET_TOLERANCE
                <= anchor
                <= finished_at + CODEX_RESET_TOLERANCE
            ):
                sample = None
                reset_at = None
        if (
            result
            and result.ok
            and (not usable_window(sample, now) or not reset_at or reset_at <= now)
        ):
            if not data.get("verification_delayed"):
                data["verification_delayed"] = True
                conn.execute(
                    "UPDATE quota_attempts SET resume_at=?,context=? WHERE id=?",
                    (at + policy.verify_delay_sec, json.dumps(data), op.prior_run),
                )
                return
        result_data = (
            result or QuotaReceipt(uncertain=True, error="quota_result_unavailable")
        ).model_dump()
        spec = QUOTA_PROVIDER_SPECS[op.provider]
        decision = warm.finish_attempt(
            data["before"],
            sample,
            result_data,
            verified_since=finished_at,
            half_open=data["half_open"],
            uncertain_if_unverified=not spec.anchored,
        )
        conn.execute(
            "UPDATE quota_attempts SET ended=?,outcome=?,reset_at=? WHERE id=?",
            (
                at,
                decision.reason,
                decision.reset_at.isoformat() if decision.reset_at else None,
                op.prior_run,
            ),
        )
        self.policies.save_schedule(
            conn,
            op.provider,
            op.principal_hash,
            warm,
            prewarm_due=at + warm._delay_until(decision.next_check_at),
            reason=decision.reason,
        )

    def read_status(self) -> dict[str, Any]:
        from src.control.db import runtime_flag_enabled

        data = self.policies.status(utc_now())
        nodes = self.db.list_nodes("online") if self.db is not None else []
        reachable = [(row["node_id"], node_quota_capabilities(row)) for row in nodes]
        legacy_warm = runtime_flag_enabled("QUOTA_PREWARM_ENABLED")
        for provider, status in data["providers"].items():
            spec = QUOTA_PROVIDER_SPECS[provider]
            status["available_runtimes"] = [
                {
                    "node_id": node,
                    "quota_protocol": cap.get("quota_protocol", 0),
                    "principal_hash": cap.get("quota_principals", {}).get(provider, ""),
                }
                for node, cap in reachable
                if spec.backend in cap.get("backends", [])
            ]
            if spec.legacy_prewarm:
                status["legacy_prewarm_enabled"] = bool(
                    legacy_warm
                    and not self.policies.legacy_prewarm_retired()
                    and (not status["revision"] or status["policy"]["prewarm_enabled"])
                )
        return data

    async def _watch_acceptance(self, now: datetime) -> None:
        from src.services.quota_acceptance import check_quota_acceptance

        await check_quota_acceptance(self.policies, self.notifier, now)
