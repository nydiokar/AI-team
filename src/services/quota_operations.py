"""Bounded provider operations shared by the carrier and local execution."""

from __future__ import annotations

import asyncio
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from src.services.quota_provider_registry import spec_for_provider
from src.services.quota_window_coordinator import (
    AdapterCapability,
    ClaudeGetUsageQuotaAdapter,
    CodexRateLimitsQuotaAdapter,
    QuotaBucket,
    QuotaPrincipal,
    QuotaSnapshot,
    _principal_hash,
)

QUOTA_ACTION = "quota_operation"
QUOTA_PROTOCOL = 1
QUOTA_BODY_LIMIT = 16 * 1024
QUOTA_CLAIM_PREFIX = "quota."
OperationKind = Literal["observe", "precheck", "activate", "verify", "settle"]


class QuotaOperation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: str = Field(max_length=32)
    revision: int = Field(ge=1)
    kind: OperationKind
    principal_hash: str = Field(default="", pattern=r"^([0-9a-f]{64})?$")
    prior_run: str = Field(default="", pattern=r"^([0-9a-f]{32})?$")
    model: str = Field(default="", max_length=80)
    timeout_sec: int = Field(default=90, ge=5, le=180)


class QuotaEvidence(BaseModel):
    principal: QuotaPrincipal
    capability: AdapterCapability
    buckets: list[QuotaBucket] = Field(max_length=32)
    snapshots: list[QuotaSnapshot] = Field(max_length=32)
    active: bool | None = None
    primary_eligible: bool = False

    def snapshot(self, bucket_id: str) -> dict[str, Any] | None:
        if not self.primary_eligible:
            return None
        for row in self.model_dump(mode="json")["snapshots"]:
            if row["bucket_id"] == bucket_id:
                return row
        return None


class QuotaReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ok: bool = False
    uncertain: bool = False
    error: str = Field(default="", max_length=96)
    usd: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    quiet: bool = True
    evidence: QuotaEvidence | None = None


class ClaudeQuotaOperations:
    def __init__(self, _backend: Any, model: str, timeout_sec: int) -> None:
        from config import config

        quota = config.quota
        self.key = quota.claude_principal_key
        self.adapter = ClaudeGetUsageQuotaAdapter(
            principal_key=self.key,
            cli_path=config.claude.sdk_cli_path,
            timeout_sec=min(quota.claude_get_usage_timeout_sec, timeout_sec),
            activation_model=model or quota.prewarm_model,
        )

    @property
    def primary_eligible(self) -> bool:
        return self.adapter.primary_prewarm_reading_valid

    async def activate(self, run_id: str) -> QuotaReceipt:
        result = await self.adapter.activate(run_id=run_id)
        error = str(result.get("error") or result.get("subtype") or "")[:96]
        if result.get("ok"):
            error = ""
        uncertain = error == "TimeoutError"
        return QuotaReceipt(
            ok=bool(result.get("ok")),
            error=error,
            usd=result.get("usd"),
            uncertain=uncertain,
            quiet=not uncertain,
        )

    async def quiet(self, run_id: str) -> bool:
        from src.services.claude_usage_control import claude_quota_turn_quiet

        return await asyncio.to_thread(claude_quota_turn_quiet, run_id)


class CodexQuotaOperations:
    primary_eligible = True

    def __init__(self, backend: Any, _model: str, timeout_sec: int) -> None:
        from config import config

        self.key = config.quota.codex_principal_key
        self.backend = backend
        self.timeout_sec = timeout_sec

        async def read_limits() -> dict[str, Any]:
            return await asyncio.to_thread(backend.read_account_rate_limits, 5.0)

        self.adapter = CodexRateLimitsQuotaAdapter(principal_key=self.key, read_limits=read_limits)

    async def activate(self, run_id: str) -> QuotaReceipt:
        from src.services.claude_usage_control import QUOTA_ACTIVATION_PROMPT

        result = await asyncio.to_thread(
            self.backend.prewarm_quota,
            run_id,
            QUOTA_ACTIVATION_PROMPT,
            self.timeout_sec,
        )
        return QuotaReceipt.model_validate({"quiet": not result.get("uncertain"), **result})

    async def quiet(self, run_id: str) -> bool:
        return await asyncio.to_thread(self.backend.quota_prewarm_quiet, run_id)


_PROVIDER_OPERATIONS: dict[str, type[ClaudeQuotaOperations] | type[CodexQuotaOperations]] = {
    "claude": ClaudeQuotaOperations,
    "codex": CodexQuotaOperations,
}


async def execute_quota_operation(
    run_id: str,
    operation: QuotaOperation,
    backends: dict[str, Any],
    *,
    local: bool = False,
) -> QuotaReceipt:
    spec = spec_for_provider(operation.provider)
    factory = _PROVIDER_OPERATIONS.get(operation.provider)
    if spec is None or factory is None:
        return QuotaReceipt(error="quota_capability_unsupported")
    backend = backends.get(spec.backend)
    if backend is None and (not local or not spec.local_observer):
        return QuotaReceipt(error="quota_backend_unavailable")
    runtime = factory(backend, operation.model, operation.timeout_sec)
    if operation.kind == "activate":
        key = runtime.key.strip()
        if not key or _principal_hash(operation.provider, key) != operation.principal_hash:
            return QuotaReceipt(error="quota_principal_mismatch")
        return await runtime.activate(run_id)

    adapter = runtime.adapter
    principal = await adapter.identify_principal()
    if operation.principal_hash and principal.principal_hash != operation.principal_hash:
        return QuotaReceipt(error="quota_principal_mismatch")
    buckets = (await adapter.discover_buckets())[:32]
    samples = [await adapter.observe(bucket.bucket_id) for bucket in buckets]
    capability = await adapter.capabilities()
    active = await adapter.detect_active_user_session()
    quiet = await runtime.quiet(operation.prior_run) if operation.kind == "settle" else True
    # The configured key stays on the carrier. The controller already indexes
    # historical telemetry by this provider-scoped hash.
    if runtime.key.strip():
        principal = QuotaPrincipal(
            principal.provider,
            principal.principal_hash,
            f"{principal.provider}-configured",
            principal.authentication_mode,
        )
    return QuotaReceipt(
        ok=True,
        quiet=quiet,
        evidence=QuotaEvidence(
            principal=principal,
            capability=capability,
            buckets=buckets,
            snapshots=samples,
            active=active,
            primary_eligible=runtime.primary_eligible,
        ),
    )


class ReportedQuotaAdapter:
    """Feed a carrier's immutable observation through the existing canonical ingest."""

    def __init__(self, evidence: QuotaEvidence) -> None:
        self.evidence = evidence
        self.provider = evidence.principal.provider

    async def capabilities(self) -> AdapterCapability:
        return self.evidence.capability

    async def identify_principal(self) -> QuotaPrincipal:
        return self.evidence.principal

    async def discover_buckets(self) -> list[QuotaBucket]:
        return self.evidence.buckets

    async def observe(self, bucket_id: str) -> QuotaSnapshot:
        return next(row for row in self.evidence.snapshots if row.bucket_id == bucket_id)

    async def detect_active_user_session(self) -> bool | None:
        return self.evidence.active
