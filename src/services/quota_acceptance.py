"""Read-only production acceptance over the durable prewarm ledger."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from typing import Any

from src.services.quota_policy_store import QuotaPolicyStore

EXPECTED_CYCLES = 5


def _verdict(store: QuotaPolicyStore, now: datetime) -> str | None:
    at = now.timestamp()
    with store.store._write() as conn:
        row = conn.execute("SELECT * FROM quota_acceptance WHERE id=1").fetchone()
        if row is None:
            conn.execute("INSERT INTO quota_acceptance(id,providers) VALUES (1,'{}')")
            row = conn.execute("SELECT * FROM quota_acceptance WHERE id=1").fetchone()
        if row["verdict"]:
            return row["verdict"] if row["delivery"] == "pending" else None
        enabled = {
            provider: policy
            for provider, (_, policy) in store.policies().items()
            if policy.prewarm_enabled
        }
        providers = json.loads(row["providers"])
        started = row["started"]
        deadline = row["deadline"]
        if not providers and not enabled:
            return None
        if started is None:
            started = at
            deadline = (now + timedelta(days=7)).timestamp()
        for provider, policy in enabled.items():
            providers.setdefault(
                provider,
                {"principal": policy.principal_hash, "node": policy.node_id, "started": at},
            )
        conn.execute(
            "UPDATE quota_acceptance SET started=?,deadline=?,providers=? WHERE id=1",
            (started, deadline, json.dumps(providers, sort_keys=True)),
        )
        verdict = []
        complete = True
        passed = True
        for provider, binding in providers.items():
            attempts = conn.execute(
                """SELECT outcome, reset_at FROM quota_attempts
                   WHERE provider=? AND principal=? AND node=? AND started>=? AND started<=?
                     AND ended IS NOT NULL AND ended<=?
                   ORDER BY started LIMIT ?""",
                (
                    provider,
                    binding["principal"],
                    binding["node"],
                    binding["started"],
                    deadline,
                    deadline,
                    EXPECTED_CYCLES,
                ),
            ).fetchall()
            opened = sum(a["outcome"] == "opened" and a["reset_at"] is not None for a in attempts)
            verdict.append(
                f"{provider}: {opened}/{EXPECTED_CYCLES} verified, {len(attempts)} settled"
            )
            complete &= len(attempts) >= EXPECTED_CYCLES
            passed &= opened == EXPECTED_CYCLES
        if complete or at >= deadline:
            title = "PASS" if passed else "FAIL"
            message = "Quota prewarming acceptance — " + title + "\n" + "\n".join(verdict)
            conn.execute("UPDATE quota_acceptance SET verdict=? WHERE id=1", (message,))
            return message
    return None


def _claim_delivery(store: QuotaPolicyStore) -> bool:
    with store.store._write() as conn:
        return bool(
            conn.execute(
                "UPDATE quota_acceptance SET delivery='sending' WHERE id=1 AND delivery='pending' AND verdict IS NOT NULL",
            ).rowcount
        )


def _finish_delivery(store: QuotaPolicyStore, status: str) -> None:
    with store.store._write() as conn:
        conn.execute(
            "UPDATE quota_acceptance SET delivery=? WHERE id=1 AND delivery='sending'", (status,)
        )


async def check_quota_acceptance(store: QuotaPolicyStore, notifier: Any, now: datetime) -> None:
    verdict = await asyncio.to_thread(_verdict, store, now)
    if verdict is None or notifier is None or not notifier.quota_acceptance_channel_ready():
        return
    if not await asyncio.to_thread(_claim_delivery, store):
        return
    try:
        message_id = await notifier.notify_quota_acceptance(verdict)
    except Exception:
        # Telegram sendMessage has no idempotency key. A lost reply can mean
        # delivery succeeded, so the durable sending marker fences resends.
        await asyncio.to_thread(_finish_delivery, store, "delivery_uncertain")
    else:
        await asyncio.to_thread(_finish_delivery, store, f"sent:{message_id}")
