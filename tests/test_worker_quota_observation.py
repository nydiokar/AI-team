"""Provider adapter evidence and activation boundaries (no provider access)."""

from datetime import timedelta

import pytest

from config import config
from src.services.quota_operations import QuotaOperation, execute_quota_operation
from src.services.quota_window_coordinator import _principal_hash, utc_now


class CodexRuntime:
    def __init__(self, limits):
        self.limits = limits
        self.turn_count = 0

    def read_account_rate_limits(self, timeout):
        assert timeout == 5
        return self.limits

    def prewarm_quota(self, run_id, prompt, timeout):
        self.turn_count += 1
        return {"ok": False, "uncertain": True}


@pytest.mark.asyncio
async def test_codex_worker_uses_allowlisted_rate_limits_and_no_raw_account_key(monkeypatch):
    monkeypatch.setattr(config.quota, "codex_principal_key", "test-account")
    expiry = utc_now() + timedelta(hours=4)
    backend = CodexRuntime(
        {
            "plan_type": "plus",
            "primary": {
                "used_percent": 36.0,
                "window_minutes": 300,
                "resets_at": int(expiry.timestamp()),
            },
            "credits": {"private": "do-not-export"},
        }
    )
    op = QuotaOperation(provider="codex", revision=1, kind="observe")
    receipt = await execute_quota_operation("a" * 32, op, {"codex": backend})
    assert receipt.evidence.snapshot("codex_five_hour")["used_percent"] == 36.0
    assert receipt.evidence.principal.principal_hash == _principal_hash("codex", "test-account")
    assert "do-not-export" not in receipt.model_dump_json()
    assert "test-account" not in receipt.model_dump_json()
    assert backend.turn_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "limits",
    [
        {"plan_type": "plus"},
        {
            "primary": {"used_percent": 36, "window_minutes": 300},
        },
    ],
)
async def test_missing_or_malformed_counter_is_never_an_inactive_window(limits):
    op = QuotaOperation(provider="codex", revision=1, kind="precheck")
    receipt = await execute_quota_operation("a" * 32, op, {"codex": CodexRuntime(limits)})
    sample = receipt.evidence.snapshot("codex_five_hour")
    assert sample["used_percent"] is None
    assert sample["telemetry_quality"] == "unavailable"


@pytest.mark.asyncio
async def test_unknown_account_prevents_turn_and_timeout_requires_settlement(monkeypatch):
    backend = CodexRuntime({})
    op = QuotaOperation(
        provider="codex",
        revision=1,
        kind="activate",
        principal_hash=_principal_hash("codex", "test-account"),
    )
    monkeypatch.setattr(config.quota, "codex_principal_key", "")
    refused = await execute_quota_operation("a" * 32, op, {"codex": backend})
    assert refused.error == "quota_principal_mismatch"
    assert backend.turn_count == 0

    monkeypatch.setattr(config.quota, "codex_principal_key", "test-account")
    receipt = await execute_quota_operation("a" * 32, op, {"codex": backend})
    assert receipt.uncertain and not receipt.quiet
    assert backend.turn_count == 1
