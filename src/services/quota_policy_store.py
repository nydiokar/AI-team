"""Transactional policy, schedule and activation ledger on the canonical quota DB."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from src.services.quota_operations import OperationKind, QuotaOperation, QuotaReceipt
from src.services.quota_provider_registry import spec_for_provider
from src.services.quota_window_coordinator import QuotaWindowStore, normalize_utc, utc_now
from src.services.quota_window_prewarmer import PrewarmState, QuotaWindowPrewarmer

#: Wait between polls while consecutive readings are identical. It stays below the
#: 15-minute stale limit on worker readings, leaving room for a slow (90s) read.
QUIET_OBSERVE_INTERVAL_SEC = 780

POLICY_DDL = """
CREATE TABLE IF NOT EXISTS quota_policies (
    provider TEXT PRIMARY KEY, revision INTEGER NOT NULL, policy TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS quota_policy_meta (
    key TEXT PRIMARY KEY, value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS quota_schedule (
    provider TEXT NOT NULL, principal TEXT NOT NULL, state TEXT NOT NULL DEFAULT '{}',
    next_observe REAL NOT NULL DEFAULT 0, next_prewarm REAL NOT NULL DEFAULT 0,
    reason TEXT NOT NULL DEFAULT '', PRIMARY KEY (provider, principal)
);
CREATE TABLE IF NOT EXISTS quota_operations (
    id TEXT PRIMARY KEY, provider TEXT NOT NULL, node TEXT NOT NULL,
    request TEXT NOT NULL, created REAL NOT NULL, expires REAL NOT NULL,
    phase TEXT NOT NULL, context TEXT NOT NULL DEFAULT '{}', started REAL,
    receipt TEXT, finished REAL, incarnation TEXT, mirrored INTEGER NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS quota_one_operation
    ON quota_operations(provider) WHERE phase IN ('queued', 'claimed', 'received');
CREATE INDEX IF NOT EXISTS quota_operation_history
    ON quota_operations(provider, created DESC);
CREATE TABLE IF NOT EXISTS quota_attempts (
    id TEXT PRIMARY KEY REFERENCES quota_operations(id), provider TEXT NOT NULL,
    principal TEXT NOT NULL, revision INTEGER NOT NULL, node TEXT NOT NULL,
    started REAL NOT NULL, ended REAL, outcome TEXT, reset_at TEXT, context TEXT NOT NULL,
    resume_at REAL NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS quota_one_attempt_per_account
    ON quota_attempts(provider, principal) WHERE ended IS NULL;
CREATE INDEX IF NOT EXISTS quota_attempt_history
    ON quota_attempts(provider, principal, started DESC);
CREATE TABLE IF NOT EXISTS quota_acceptance (
    id INTEGER PRIMARY KEY CHECK(id = 1), started REAL, deadline REAL,
    providers TEXT, verdict TEXT, delivery TEXT NOT NULL DEFAULT 'pending'
);
"""


class QuotaPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    observation_enabled: bool = False
    prewarm_enabled: bool = False
    node_id: str = Field(default="", pattern=r"^[a-zA-Z0-9._:-]{0,128}$")
    principal_hash: str = Field(default="", pattern=r"^([0-9a-f]{64})?$")
    observe_interval_sec: int = Field(default=300, ge=60, le=21600)
    min_interval_sec: int = Field(default=3600, ge=60, le=86400)
    max_per_day: int = Field(default=8, ge=1, le=24)
    delay_after_reset_sec: int = Field(default=120, ge=0, le=3600)
    verify_delay_sec: int = Field(default=90, ge=0, le=600)
    max_consecutive_failures: int = Field(default=3, ge=1, le=10)
    max_activation_percent: float = Field(default=2, gt=0, le=100, allow_inf_nan=False)
    circuit_cooldown_sec: int = Field(default=3600, ge=60, le=86400)
    circuit_cooldown_max_sec: int = Field(default=21600, ge=60, le=86400)
    model: str = Field(default="", max_length=80, pattern=r"^[a-zA-Z0-9._:-]*$")
    timeout_sec: int = Field(default=90, ge=5, le=180)


class CurrentCodexWindow(BaseModel):
    principal_hash: str
    bucket_id: str
    window_duration_seconds: int
    observed_at: datetime
    expires_at: datetime
    used_percent: float
    reset_at: datetime | None
    limit_reached: bool


class QuotaPolicyUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    expected_revision: int = Field(ge=0)
    policy: QuotaPolicy


class PolicyConflict(RuntimeError):
    pass


class QuotaPolicyStore:
    def __init__(self, store: QuotaWindowStore) -> None:
        self.store = store

    def policies(self) -> dict[str, tuple[int, QuotaPolicy]]:
        return {
            row["provider"]: (row["revision"], QuotaPolicy.model_validate_json(row["policy"]))
            for row in self.store._conn().execute("SELECT * FROM quota_policies")
        }

    def replace(
        self,
        provider: str,
        update: QuotaPolicyUpdate,
        *,
        legacy_warm_until: float = 0,
    ) -> int:
        spec = spec_for_provider(provider)
        policy = update.policy
        if (
            spec is None
            or provider != spec.provider
            or not spec.observable
            or (policy.prewarm_enabled and not spec.prewarm_bucket)
        ):
            raise PolicyConflict("quota_capability_unsupported")
        if (
            (policy.prewarm_enabled or policy.observation_enabled)
            and not policy.node_id
            or (policy.prewarm_enabled or provider == "codex" and policy.observation_enabled)
            and not policy.principal_hash
        ):
            raise PolicyConflict("quota_binding_required")
        if policy.circuit_cooldown_max_sec < policy.circuit_cooldown_sec:
            raise PolicyConflict("quota_invalid_cooldown")
        with self.store._write() as conn:
            current = conn.execute(
                "SELECT revision, policy FROM quota_policies WHERE provider=?", (provider,)
            ).fetchone()
            expected = update.expected_revision
            if (current["revision"] if current else 0) != expected:
                raise PolicyConflict("quota_revision_conflict")
            if current and current["policy"] == policy.model_dump_json():
                return expected
            if conn.execute(
                """SELECT 1 FROM quota_attempts WHERE provider=? AND ended IS NULL
                   AND (node<>? OR principal<>?)""",
                (provider, policy.node_id, policy.principal_hash),
            ).fetchone():
                raise PolicyConflict("quota_attempt_unsettled")
            revision = expected + 1
            conn.execute(
                """INSERT INTO quota_policies VALUES (?, ?, ?)
                   ON CONFLICT(provider) DO UPDATE SET revision=excluded.revision, policy=excluded.policy""",
                (provider, revision, policy.model_dump_json()),
            )
            conn.execute(
                "UPDATE quota_operations SET phase='cancelled', finished=? WHERE provider=? AND phase='queued'",
                (utc_now().timestamp(), provider),
            )
            conn.execute(
                "INSERT OR IGNORE INTO quota_schedule(provider,principal) VALUES (?,?)",
                (provider, policy.principal_hash),
            )
            conn.execute(
                "UPDATE quota_schedule SET next_observe=0,next_prewarm=? WHERE provider=? AND principal=?",
                (legacy_warm_until, provider, policy.principal_hash),
            )
            return revision

    def status(self, now: datetime) -> dict[str, Any]:
        from src.services.quota_provider_registry import QUOTA_PROVIDER_SPECS

        policies = self.policies()
        providers = {}
        for provider, spec in QUOTA_PROVIDER_SPECS.items():
            revision, policy = policies.get(provider, (0, QuotaPolicy()))
            state = self.schedule(provider, policy)
            warm = self.prewarmer(provider, policy, now)
            warm._roll_day(now)
            sample = (
                self.store.latest_snapshot(provider, policy.principal_hash, spec.prewarm_bucket)
                if policy.principal_hash and spec.prewarm_bucket
                else None
            )
            providers[provider] = {
                "revision": revision,
                "policy": policy.model_dump(),
                "capabilities": {
                    "observation": spec.observable,
                    "prewarm": bool(spec.prewarm_bucket),
                    "unsupported_reason": spec.unsupported_reason,
                },
                "state": warm.read_status(sample=sample),
                "reason": state["reason"],
                "next_observe": state["next_observe"],
                "next_prewarm": state["next_prewarm"],
                "pending_operation": (self.active(provider) or {}).get("id"),
                "unsettled_attempt": (self.unsettled(provider) or {}).get("id"),
            }
        conn = self.store._conn()
        migrations = dict(conn.execute("SELECT key,value FROM quota_policy_meta"))
        watcher = conn.execute("SELECT * FROM quota_acceptance WHERE id=1").fetchone()
        acceptance = dict(watcher) if watcher else {}
        acceptance["providers"] = json.loads(acceptance.get("providers") or "{}")
        acceptance["state"] = (
            "verdict_recorded"
            if acceptance.get("verdict")
            else "monitoring"
            if acceptance.get("started")
            else "waiting_for_enabled_policy"
        )
        return {"providers": providers, "migration": migrations, "acceptance": acceptance}

    def current_codex_windows(self, now: datetime) -> list[CurrentCodexWindow]:
        """Read both buckets for the selected account in one SQLite snapshot."""
        rows = self.store._conn().execute(
            """
            WITH selected AS (
                SELECT policy, json_extract(policy, '$.principal_hash') AS principal
                FROM quota_policies WHERE provider='codex'
                  AND (json_extract(policy, '$.observation_enabled')
                       OR json_extract(policy, '$.prewarm_enabled'))
            ), windows(bucket_id, seconds) AS (
                VALUES ('codex_five_hour', 18000), ('codex_seven_day', 604800)
            )
            SELECT s.*, selected.policy, windows.seconds FROM selected CROSS JOIN windows
            JOIN snapshots AS s ON s.rowid = (
                SELECT rowid FROM snapshots
                WHERE provider='codex' AND principal_hash=selected.principal
                  AND bucket_id=windows.bucket_id
                  AND raw_status='codex_app_server_rate_limits'
                ORDER BY observed_at DESC, created_at DESC LIMIT 1
            )
            WHERE selected.principal <> ''
            """
        )
        current: list[CurrentCodexWindow] = []
        for row in rows:
            observed = normalize_utc(row["observed_at"])
            reset = normalize_utc(row["reset_at"])
            used = row["used_percent"]
            if (
                observed is None
                or observed > now
                or used is None
                or not 0 <= used <= 100
                or row["window_duration_seconds"] != row["seconds"]
                or not (
                    row["telemetry_quality"] == "authoritative"
                    and reset is not None
                    or row["telemetry_quality"] == "partial"
                    and row["unavailable_reason"] == "quota_bucket_incomplete"
                )
            ):
                continue
            policy = QuotaPolicy.model_validate_json(row["policy"])
            interval = max(policy.observe_interval_sec, QUIET_OBSERVE_INTERVAL_SEC)
            expires = observed + timedelta(seconds=interval + 60)
            spent = bool(row["limit_reached"]) or used >= 100
            if reset is not None:
                expires = reset if spent else min(reset, expires)
            if now >= expires:
                continue
            current.append(
                CurrentCodexWindow(
                    principal_hash=row["principal_hash"],
                    bucket_id=row["bucket_id"],
                    window_duration_seconds=row["seconds"],
                    observed_at=observed,
                    expires_at=expires,
                    used_percent=used,
                    reset_at=reset,
                    limit_reached=spent,
                )
            )
        return current

    def schedule(self, provider: str, policy: QuotaPolicy) -> dict[str, Any]:
        row = (
            self.store._conn()
            .execute(
                "SELECT * FROM quota_schedule WHERE provider=? AND principal=?",
                (provider, policy.principal_hash),
            )
            .fetchone()
        )
        return (
            dict(row)
            if row
            else {"state": "{}", "next_observe": 0, "next_prewarm": 0, "reason": ""}
        )

    def active(self, provider: str) -> dict[str, Any] | None:
        row = (
            self.store._conn()
            .execute(
                "SELECT * FROM quota_operations WHERE provider=? AND phase IN ('queued','claimed','received')",
                (provider,),
            )
            .fetchone()
        )
        return dict(row) if row else None

    def unsettled(self, provider: str) -> dict[str, Any] | None:
        row = (
            self.store._conn()
            .execute(
                "SELECT * FROM quota_attempts WHERE provider=? AND ended IS NULL",
                (provider,),
            )
            .fetchone()
        )
        return dict(row) if row else None

    def reserve(
        self,
        provider: str,
        revision: int,
        policy: QuotaPolicy,
        kind: OperationKind,
        now: datetime,
        *,
        context: dict[str, Any] | None = None,
        prior_run: str = "",
    ) -> str | None:
        operation = QuotaOperation(
            provider=provider,
            revision=revision,
            kind=kind,
            principal_hash=policy.principal_hash,
            prior_run=prior_run,
            model=policy.model,
            timeout_sec=policy.timeout_sec,
        )
        run_id = uuid4().hex
        at = now.timestamp()
        with self.store._write() as conn:
            if not self._authorized(conn, operation, policy.node_id):
                return None
            if conn.execute(
                "SELECT 1 FROM quota_operations WHERE provider=? AND phase IN ('queued','claimed','received')",
                (provider,),
            ).fetchone():
                return None
            conn.execute(
                """INSERT INTO quota_operations(id,provider,node,request,created,expires,phase,context)
                   VALUES (?,?,?,?,?,?,'queued',?)""",
                (
                    run_id,
                    provider,
                    policy.node_id,
                    operation.model_dump_json(),
                    at,
                    at + 180,
                    json.dumps(context or {}),
                ),
            )
        return run_id

    def operation(self, run_id: str) -> dict[str, Any] | None:
        row = (
            self.store._conn()
            .execute("SELECT * FROM quota_operations WHERE id=?", (run_id,))
            .fetchone()
        )
        return dict(row) if row else None

    def legacy_prewarm_retired(self) -> bool:
        return bool(
            self.store._conn()
            .execute(
                "SELECT 1 FROM quota_policy_meta WHERE key='legacy:cutover'",
            )
            .fetchone()
        )

    def legacy_observation_allowed(self, provider: str) -> bool:
        provider = provider.strip().lower()
        return provider != "codex" and (
            self.store._conn()
            .execute(
                "SELECT 1 FROM quota_policies WHERE provider=?",
                (provider,),
            )
            .fetchone()
            is None
        )

    def _authorized(
        self, conn: sqlite3.Connection, op: QuotaOperation, node: str
    ) -> QuotaPolicy | None:
        row = conn.execute(
            "SELECT * FROM quota_policies WHERE provider=?", (op.provider,)
        ).fetchone()
        if row is None or row["revision"] != op.revision:
            return None
        policy = QuotaPolicy.model_validate_json(row["policy"])
        enabled = (
            (policy.observation_enabled if op.kind == "observe" else policy.prewarm_enabled)
            if op.kind not in ("settle", "verify")
            else True
        )
        if enabled and policy.node_id == node and policy.principal_hash == op.principal_hash:
            return policy
        return None

    def claim(self, run_id: str, node: str, now: datetime, *, incarnation: str = "") -> bool:
        at = now.timestamp()
        with self.store._write() as conn:
            row = conn.execute("SELECT * FROM quota_operations WHERE id=?", (run_id,)).fetchone()
            if (
                row is None
                or row["phase"] != "queued"
                or row["node"] != node
                or row["expires"] <= at
            ):
                return False
            op = QuotaOperation.model_validate_json(row["request"])
            policy = self._authorized(conn, op, node)
            if policy is None:
                return False
            if op.kind == "activate":
                if (
                    conn.execute(
                        "SELECT count(*) FROM quota_attempts WHERE ended IS NULL",
                    ).fetchone()[0]
                    >= 2
                    or conn.execute(
                        "SELECT 1 FROM quota_attempts WHERE provider=? AND ended IS NULL",
                        (op.provider,),
                    ).fetchone()
                ):
                    return False
                context = json.loads(row["context"])
                warm = self.prewarmer(op.provider, policy, now)
                # Re-run all gates at the actual admission instant, including the
                # evidence freshness and the UTC day rollover since queueing.
                decision = warm.decide(context.get("before"))
                if decision.action != "activate":
                    return False
                warm.state.last_activation_at = now
                warm.state.activations_today += 1
                self.save_schedule(conn, op.provider, op.principal_hash, warm)
                conn.execute(
                    """INSERT INTO quota_attempts(id,provider,principal,revision,node,started,context)
                       VALUES (?,?,?,?,?,?,?)""",
                    (run_id, op.provider, op.principal_hash, op.revision, node, at, row["context"]),
                )
            conn.execute(
                "UPDATE quota_operations SET phase='claimed', started=?, expires=?, incarnation=? WHERE id=?",
                (at, at + op.timeout_sec + 120, incarnation, run_id),
            )
            return True

    def record(
        self,
        run_id: str,
        node: str,
        receipt: QuotaReceipt,
        now: datetime,
        *,
        incarnation: str = "",
    ) -> bool:
        encoded = receipt.model_dump_json()
        with self.store._write() as conn:
            row = conn.execute(
                "SELECT phase,node,receipt,request,incarnation FROM quota_operations WHERE id=?",
                (run_id,),
            ).fetchone()
            if row is None or row["node"] != node or row["incarnation"] != incarnation:
                return False
            if row["receipt"] is not None:
                return row["receipt"] == encoded
            op = QuotaOperation.model_validate_json(row["request"])
            if row["phase"] == "done" and op.kind != "activate":
                return True  # stale delivery of an expired read
            if row["phase"] not in ("claimed", "uncertain"):
                return False
            if receipt.evidence:
                evidence = receipt.evidence
                principal = evidence.principal
                pairs = {(b.provider, b.principal_hash, b.bucket_id) for b in evidence.buckets}
                readings = {(s.provider, s.principal_hash, s.bucket_id) for s in evidence.snapshots}
                if (
                    op.kind == "activate"
                    or principal.provider != op.provider
                    or evidence.capability.provider != op.provider
                    or op.principal_hash
                    and principal.principal_hash != op.principal_hash
                    or pairs != readings
                    or len(pairs) != len(evidence.buckets)
                    or len(readings) != len(evidence.snapshots)
                    or any(p != op.provider or k != principal.principal_hash for p, k, _ in pairs)
                ):
                    return False
            conn.execute(
                """UPDATE quota_operations SET phase=CASE WHEN phase='uncertain' THEN phase ELSE 'received' END,
                   receipt=?, finished=?, mirrored=0 WHERE id=?""",
                (encoded, now.timestamp(), run_id),
            )
            return True

    def transport_outcomes(self) -> list[dict[str, Any]]:
        return [
            dict(row)
            for row in self.store._conn().execute(
                """SELECT id,node,receipt FROM quota_operations
               WHERE mirrored=0 AND phase IN ('done','cancelled','uncertain')
               ORDER BY finished LIMIT 16""",
            )
        ]

    def acknowledge_transport(self, run_id: str, receipt: str | None) -> None:
        with self.store._write() as conn:
            conn.execute(
                "UPDATE quota_operations SET mirrored=1 WHERE id=? AND receipt IS ?",
                (run_id, receipt),
            )

    def prewarmer(self, provider: str, policy: QuotaPolicy, now: datetime) -> QuotaWindowPrewarmer:
        warm = QuotaWindowPrewarmer(
            coordinator=None,
            provider=provider,
            enabled=policy.prewarm_enabled,
            min_interval_sec=policy.min_interval_sec,
            max_per_day=policy.max_per_day,
            delay_after_reset_sec=policy.delay_after_reset_sec,
            poll_interval_sec=policy.observe_interval_sec,
            verify_delay_sec=policy.verify_delay_sec,
            max_consecutive_failures=policy.max_consecutive_failures,
            max_activation_percent=policy.max_activation_percent,
            circuit_cooldown_sec=policy.circuit_cooldown_sec,
            circuit_cooldown_max_sec=policy.circuit_cooldown_max_sec,
            now=lambda: now,
        )
        warm.state = _STATE.validate_json(self.schedule(provider, policy)["state"])
        return warm

    def save_schedule(
        self,
        conn: sqlite3.Connection,
        provider: str,
        principal: str,
        warm: QuotaWindowPrewarmer,
        *,
        observe_due: float | None = None,
        prewarm_due: float | None = None,
        reason: str | None = None,
    ) -> None:
        conn.execute(
            """INSERT OR IGNORE INTO quota_schedule(provider,principal) VALUES (?,?)""",
            (provider, principal),
        )
        conn.execute(
            """UPDATE quota_schedule SET state=?, next_observe=COALESCE(?,next_observe),
               next_prewarm=COALESCE(?,next_prewarm), reason=COALESCE(?,reason)
               WHERE provider=? AND principal=?""",
            (
                _STATE.dump_json(warm.state).decode(),
                observe_due,
                prewarm_due,
                reason,
                provider,
                principal,
            ),
        )


_STATE = TypeAdapter(PrewarmState)
