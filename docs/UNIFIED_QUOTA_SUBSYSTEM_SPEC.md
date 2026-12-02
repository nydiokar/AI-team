# Unified Provider Quota Subsystem — Implementation Specification

**Status:** revised implementation design; not yet implemented.  
**Repository baseline:** `feat/opencode-v2-foundation`, inspected 2026-12-01.  
**Purpose:** evolve quota observation and the existing Claude activation path into one extensible subsystem. This is not a Codex-specific warming design.

## Revised design — authoritative implementation contract

This section replaces the conflicting implementation proposals, gates and task
breakdown in §§1–12, which are retained below as historical context. It takes the
existing Claude prewarmer as the behavioral starting point and makes that cycle
shared. The assignment authorizes implementation for Claude and Codex; neither
provider is to be left observe-only merely because its adapter lacks activation.

### Existing behavior to preserve

`QuotaWindowPrewarmer` observes through its coordinator, looks up Claude's
`five_hour` bucket, skips a future reset, checks the UTC daily limit and minimum
interval, calls `ClaudeGetUsageQuotaAdapter.activate`, observes immediately and
once more after telemetry lag if necessary, then records the result and next wake.
Transient failures use a recoverable circuit with exponential cooldown; repeated
excess utilization or reset drift latch a circuit. The loop clamps its next wake
to 60 seconds–6 hours. Defaults are eight activations per UTC day, one hour
minimum interval, 120 seconds after reset, and a 90-second verification delay.
The worker supervisor reads `QUOTA_PREWARM_ENABLED` from the controller runtime
flags; the adapter sends one isolated Haiku turn with no tools or project settings,
a temporary working directory, a budget and a deadline. The current worker-local
store and in-memory counters do not survive restart as authoritative state. The
local gateway can also construct a prewarmer; this is a separate execution path.

### One control and decision cycle

1. Keep `QuotaWindowPrewarmer`'s observe → decide → activate → re-observe →
   verify algorithm and its existing caps, cooldown, drift and wake behavior as
   the shared implementation. Parameterize the bucket, provider and adapter;
   provider-specific window interpretation belongs to the adapter. Do not copy
   the loop for Codex or require a daily clock, timezone or approval workflow.
2. The controller owns one durable quota policy and run state in the existing
   quota store. A provider policy has independent `observation_enabled` and
   `prewarm_enabled` switches, the existing interval/budget/circuit settings,
   and an explicitly selected worker/account binding. A single authenticated
   quota configuration API writes revisioned policies; all operator clients use
   that API. New providers register an adapter, defaults and backend mapping;
   generic scheduling, persistence and control do not gain provider branches.
3. One controller scheduler evaluates due providers and serializes each
   provider/account's shared cycle. It delegates bounded provider operations to
   the worker that owns the runtime, and writes observations and results to the
   controller store. Reuse the existing managed task transport, ownership and
   result recovery where applicable; extend it only where a quota operation's
   lifecycle cannot be represented. Do not add a competing autonomous worker
   scheduler. Local execution uses this same cycle and durable authority.
4. Periodic observation and prewarming are independent: an enabled prewarm may
   perform its own necessary pre/post reads even when periodic observation is
   disabled. Disabling prewarming prevents new starts and cancels unclaimed work;
   an already submitted turn is settled and reported. An unavailable or stale
   controller policy prevents new actions, and a policy change fences queued
   work by revision. No live flag is enabled by deployment.

### Provider adapters

- **Claude:** reuse `ClaudeGetUsageQuotaAdapter` and the existing isolated
  `open_claude_window_with_minimal_turn`; its adapter selects `five_hour`,
  interprets its readings and verifies the reset. Preserve existing behavior and
  limits, except that unavailable telemetry must not be mistaken for a closed
  window and budgets/circuits must persist.
- **Codex:** reuse the worker's `CodexBackend.read_account_rate_limits` and its
  owned app-server. Implement a minimal isolated turn using the existing
  `CodexBackend.run_oneoff`/managed turn machinery where its configuration can
  enforce an empty temporary workspace, no tools or MCP, bounded output and a
  deadline. Inspect `_thread_config` and native lifecycle before selecting that
  seam: `run_oneoff` alone does not establish Claude-equivalent isolation. The
  adapter uses `codex_five_hour`, forces a fresh rate-limit read after the turn,
  and returns a bounded outcome. Reuse the same minimal prompt. A timeout after
  submission is uncertain, not proof the turn did not run; retain native
  ownership until it is settled. Do not claim a cost cap or cleanup guarantee
  that the Codex runtime cannot enforce.
- Codex exposes a duration and reset, but its anchored/sliding semantics are
  unknown. Do not assert they are anchored. An explicit enabled policy may make
  a bounded attempt when a valid primary reading has no future reset; report
  whether a subsequent provider reading actually demonstrates a reset. If it
  cannot demonstrate one, report `uncertain` and enforce the durable interval,
  budget and circuit before any later attempt. Missing, stale, malformed or
  unavailable telemetry is not a valid reading. A future reset skips activation.
  Apply drift checks only when the adapter can interpret the boundary; never
  fabricate window verification or usage cost.
- **Other backends:** register observation and activation separately. Expose a
  concrete unsupported reason when an operation truly has no implementation;
  disabled configuration is not an unsupported capability.

### Recovery, concurrency and migration

Persist each activation intent before provider submission, its UTC-day count,
last attempt, cooldown/circuit and outcome in the canonical store. Atomically
admit at most one attempt per provider/account, enforce the global bound, and
reuse the task ownership/fencing machinery. After a crash or lost response,
reconcile an uncertain submitted turn and observe before permitting another;
never assume lease expiry stopped a provider call. Persist latched circuits over
restart. Provider/account bindings are operator configured under today's shared
worker-token trust boundary, not cryptographic proof of node/account identity.
The adapter checks its configured principal before spending; unknown identity
blocks activation and is visible in status.

Migrate the existing Claude flag and configured limits once into the canonical
policy with conflict detection; do not silently enable Codex or change an
existing operator setting. Cut over the legacy worker supervisor and local gateway
prewarmer together so only one scheduler can issue work. Keep historical quota
data and its retention; the worker cache is not a second decision authority.
Preserve the existing observation and status API compatibility during migration.
If controller availability is lost, workers finish only already-submitted work
and do not start autonomous replacement cycles.

### Verification required before completion

Exercise the real configuration API → durable scheduling → worker dispatch →
registered adapter → post-observation → controller status path using deterministic
provider fakes for Claude and Codex, including each of the four independent
on/off combinations. Cover restart during and after submission, simultaneous
ticks, disable/revision races, worker/controller outage, malformed telemetry,
unknown principal, delayed verification, timeout, persisted budgets and circuits,
and the old scheduler cutover. Adapter tests must also prove the Codex isolation,
deadline and cleanup settings actually reach its native runtime. A fake proves
the integration, not real provider window semantics; report live verification
separately without manufacturing a paid turn or restarting a worker.

## Earlier review correction (historical; revised contract above takes precedence)

This section supersedes conflicting restrictions and assumed guarantees below. This
document is still a proposal; these corrections do not describe shipped behavior.

- Implement and expose independently controlled observation and prewarming for
  both Claude and Codex. The absence of `activate()` on the current Codex quota
  adapter proves only that it has not been implemented. The existing Codex
  app-server supports `thread/start` and `turn/start`; assess and use its bounded
  execution path for a minimal isolated activation. Do not label Codex incapable
  solely because its window semantics are unknown. Preserve that uncertainty and
  report verification as uncertain when the provider data cannot prove a window
  opened. An activation switch defaults off; an unsupported declaration requires
  evidence of an actual capability limitation.
- The existing worker bearer token is shared and `node_id` is self-reported.
  Neither it nor a hash of `CODEX_QUOTA_PRINCIPAL_KEY` proves a node or account
  identity. Describe account binding as operator-configured under the existing
  trusted-worker boundary until A71 provides stronger credentials; never claim
  cryptographic identity or cross-node authorization from these values.
- Assess the existing managed task poll/claim/start/result, fencing and recovery
  machinery before adding any quota-specific transport or lease protocol. Reuse
  it where its semantics fit; document concrete gaps before introducing another
  queue or lifecycle. A quota run that may have contacted a provider must not be
  automatically retried after an ambiguous failure.
- Observation disabled means periodic observation is disabled, not that an
  enabled activation can never obtain the bounded fresh evidence needed for a
  decision or verification. Such reads belong to the activation operation and
  must not silently restart the periodic observer.
- A missing reset is not proof of a closed window: the current prewarmer can
  reach activation with incomplete telemetry. Require provider-specific positive
  eligibility evidence and distinguish unavailable data from an inactive window.
  Persist budget, circuit and uncertain-run state across restarts.
- Define schedule-slot uniqueness independently of configuration revision: a
  revision change must not create another attempt for an already attempted slot.
  Make cancellation and claim mutually atomic; a configuration change cannot
  retract a provider request already started. Do not equate lease expiry with
  proof that an old worker stopped executing.
- The current task explicitly authorizes implementation, including Codex
  activation support. It does not by itself enable live flags, authorize worker
  restarts, establish provider terms, or prove that a paid request opened a quota
  window. Do not invent extra approval records or a morning schedule as a
  prerequisite for implementing the control surface.

## 1. Goals and non-goals

The subsystem must provide one controller-owned policy, schedule, execution ledger and read model for quota accounts, while provider-specific code remains next to the provider runtime that owns the credentials. Observation and activation are independently configurable. An unsupported capability is represented explicitly and never inferred from another provider.

Adding a provider/backend (for example Antigravity) should require a provider adapter and one provider/backend registration entry, plus tests and any provider-specific config validation. It must not require adding provider branches to the coordinator, scheduler, UI, CLI, or generic worker control flow.

This specification does not authorize synthetic provider requests, enable any current activation flag, change provider policy, restart a process, or claim that any provider's quota window is activation-worthy. Provider policy, window semantics, account binding, and owner authorization are gates described below.

## 2. Current state: verified repository facts

### 2.1 Observation and adapter registration

| Concern | Current implementation and evidence | Limitation relevant to unification |
|---|---|---|
| Provider/backend coverage | `src/services/quota_provider_registry.py`: `QUOTA_PROVIDER_SPECS`, `BACKEND_TO_QUOTA_PROVIDER`, `coverage_gaps()`, `observable_providers_for_backends()`. `tests/test_quota_provider_coverage.py` enforces explicit coverage. | Useful registration seam; it only describes observer kind, local-observer availability, and unsupported reason. Adding a capability currently requires editing other provider-dispatch branches. |
| Shared observation models | `src/services/quota_window_coordinator.py`: `QuotaPrincipal`, `QuotaBucket`, `QuotaSnapshot`, `AdapterCapability`, `QuotaAdapter` (`:108-176`). | `QuotaAdapter` supports identity, bucket discovery, observation, active-session detection and capabilities. It does not declare activation or scheduling semantics as a typed capability contract. |
| Provider observers | `ClaudeGetUsageQuotaAdapter` (`:1449`) uses the Claude SDK `get_usage` control request. `CodexRateLimitsQuotaAdapter` (`:1723`) maps Codex `account/rateLimits/read` primary/secondary limits. | Codex buckets are explicitly `WindowSemantics.UNKNOWN`; adapter has no activation. Claude and Codex both live in one large module rather than isolated provider packages. |
| Worker observation loop | `WorkerAgent._quota_observe_loop`, `_quota_observation_providers`, `_observe_quota_once`, `_build_quota_observation` (`src/worker/agent.py:2300-2412`) poll providers selected by registry and POST typed observations. `src/backends/codex_app_server.py` and `codex_native.py` read account rate limits without starting a turn. | Worker cadence is fixed interval from worker config; each provider adapter is selected by an `if` dispatch on observer strings. |
| Ingest | `POST /telemetry/quota-observation` (`src/control/task_server.py:730-783`) authenticates, caps payload at 16 KiB, limits concurrent ingestion to four, has a five-second body-read timeout, validates, then calls `ingest_worker_quota_observation()`. | This is an observation-only, one-way worker-to-controller seam. It does not accept config changes or activation outcomes/commands. |
| Coordinator | `QuotaWindowCoordinator` (`src/services/quota_window_coordinator.py:1965`) owns observation cadence, adapter status and event handlers. `build_quota_coordinator_from_config()` (`:2345`) chooses adapters and store. | Coordinator currently mixes local-observer construction with shared persistence/status. It is not the central activation-policy/schedule authority. |
| Persistence | `QuotaWindowStore` (`:602`) creates a versioned SQLite/WAL store with principals, buckets, snapshots, adapter status and coordinator events (`_DDL`, `:283-344`). Configured by `QuotaConfig.db_path` (`config/settings.py:355-390`), default `state/quota_windows.db`. | This same logical store exists separately on controller and worker. `docs/backend/DATABASE_AUTHORITY.md` §2 classifies the worker DB as a worker-local cache and controller DB as canonical for ingested observations. Snapshot history is archived/pruned; A93 notes the live prune-cycle gate. |
| Read surface | Bearer-protected `GET /api/quota-windows` (`src/control/routes/cost.py:379-419`) returns coordinator status, window states, `observed_usage`, and optional prewarmer status. UI reads it via `api.quotaWindows()` and `useQuotaWindows()` (`web/src/transport/apiClient.ts:827-830`, `web/src/hooks/useLiveData.ts:305-306`). | Read-only and status-shaped; there is no quota policy/schedule API. Codex also has a 15-minute turn-telemetry fallback (`docs/CODEX_QUOTA_OBSERVATION_DESIGN.md` §2, §4.5). |

### 2.2 Activation and scheduling

`QuotaWindowPrewarmer` (`src/services/quota_window_prewarmer.py:99`) is a separate, one-provider loop. It currently:

1. Calls coordinator observation, then reads the latest five-hour snapshot.
2. Skips if a reset timestamp indicates an open window, if its budget/minimum interval/circuit blocks, or if principal identity is unknown.
3. Calls an adapter's dynamically discovered `activate()` method, observes again, and waits once for telemetry lag before declaring failure.
4. Measures provider-reported utilization delta; opens circuits on repeated failures, excessive cost, or detected reset-boundary drift.
5. Keeps `PrewarmState` in memory. Restart recovery relies on fresh provider observation; activation counters/circuit state/history are not durable.

The default bucket is hardcoded as `five_hour` (`FIVE_HOUR_BUCKET`), and the code's comments, cost model and adapter are Claude-specific. `build_prewarmer_from_config()` has no provider/schedule arguments. `WorkerAgent._quota_prewarm_supervisor_loop()` returns immediately unless the worker has a Claude backend and re-reads `QUOTA_PREWARM_ENABLED`; `_build_quota_prewarmer()` builds a second local coordinator with `observe_locally=True` (`src/worker/agent.py:2465-2513`). The startup path also starts a coordinator/prewarmer in local execution (`TaskOrchestrator._build_quota_coordinator`, `_build_quota_prewarmer`, `start`, `stop` in `src/orchestrator.py:842-930, 5321-5327, 5426-5429`).

The scheduler is not a morning clock. It reacts to current telemetry and reset boundaries, with defaults including a 3,600-second minimum activation interval, at most eight activations/day, and a 120-second post-reset delay (`config/settings.py:364-380`; `QuotaWindowPrewarmer.decide/tick_once`). `docs/backend/ENV_FEATURE_FLAGS.md` says the current Claude prewarmer has no quiet hours.

### 2.3 Runtime configuration and authority

- `QUOTA_COORDINATOR_ENABLED` is a startup-scoped registry flag; `QUOTA_PREWARM_ENABLED` is live-scoped (`src/control/db.py:RUNTIME_FLAG_DEFINITIONS`, around lines 269-320). The latter description is specifically Claude-only.
- `/api/flags` is the canonical API for this generic flag registry (`src/control/routes/admin.py:168-236`). `scripts/ops_flag.sh` is a CLI client to those endpoints. Workers receive controller state through authenticated `GET /control/runtime-flags` and an in-memory revisioned snapshot (`src/control/task_server.py:951-986`, `src/worker/controller_state_client.py`).
- A88 (`docs/backend/DATABASE_AUTHORITY.md`) eliminated worker access to controller `mesh.db` for runtime flags, but documented an inconsistency: quota observation enablement still comes from worker startup environment/`WORKER_QUOTA_OBSERVE`, while controller coordinator construction reads its runtime flag. The worker's separate `quota_windows.db` is a classified private cache; the controller owns the canonical observation store.
- Quota-specific policy cannot safely be represented as a growing list of flat flags: it needs provider/account scoped structured values, nested schedule semantics, limits and revisions. `runtime_flags` is TEXT-valued and has primitive bool/int/float/str types (A62), not a natural structured policy model.
- There is no quota configuration/activation tool in `scripts/mcp_manager.py`; the authenticated API and `ops_flag.sh` are the existing control patterns. UI, CLI, and future agent tools should be clients of one quota API, not separate authorities.

### 2.4 Documentation/code mismatch

`docs/backend/QUOTA_WINDOW_COORDINATOR_PHASE1.md` says activation/warming are out of scope and no activation methods exist, but `QuotaWindowPrewarmer` and Claude activation are implemented. The same document's A61 audit verdict has accurate observe-only statements for the coordinator, but predates the separate worker prewarmer. `docs/CODEX_QUOTA_OBSERVATION_DESIGN.md` §10 contains a Codex-specific extension handoff recommending parameterizing/reusing `QuotaWindowPrewarmer`; this proposal supersedes that direction with a provider-agnostic control/execution contract. `docs/backend/ENV_FEATURE_FLAGS.md` and the registry descriptions still present Claude-only names and behavior. These documents must be reconciled as part of implementation, after the owner accepts the decisions in §11.

## 3. Architectural decision

Use the existing quota subsystem and existing worker/control-plane boundary. Do not add a generic orchestration framework, a second scheduler, a new worker configuration database, or an adapter for Codex activation as a special case.

**Controller owns policy, schedules, the canonical quota store, leases, run ledger, and API. Provider execution adapters live on workers that already own the matching provider runtime and account.** The controller never starts provider processes. It schedules eligible work and persists a leased command; an authenticated worker claims and executes it through the adapter registered for the provider. Worker observation remains provider-local and is ingested through the existing endpoint (extended with source/run correlation). Local-execution deployments use the same adapter contract and controller-owned coordinator in-process; they do not start a parallel worker scheduler.

This centralizes provider-independent decisions without centralizing provider credentials or assumptions. It also removes the present two-store activation decision and makes UI/CLI/tool configuration consistent. The worker-local quota DB may remain temporarily as a read-through diagnostic cache during migration, but it is not an authority and must be retired after the canonical path is verified.

## 4. Capability-aware provider contract

Replace the current observer-string branching with a provider adapter registry/factory keyed by quota owner. Keep `src/services/quota_provider_registry.py` as the exhaustive backend-to-provider coverage source, but make each provider registration refer to a factory and declared capability schema. Provider adapter code should be isolated (initially modules under `src/services/quota_adapters/`); do not move all existing code solely for aesthetic layering if an incremental extraction is safer.

Suggested contracts (Pydantic boundary models; exact Python names may follow existing naming conventions):

```python
class ProviderCapabilities(BaseModel):
    provider: str
    adapter_version: str
    schema_version: str
    observe: Literal["supported", "unsupported"]
    activate: Literal["supported", "unsupported"]
    active_session_detection: Literal["supported", "unsupported"]
    principal_modes: list[str]
    bucket_definitions: list[BucketCapability]
    policy_status: Literal["approved", "unreviewed", "prohibited"]
    unsupported_reasons: dict[str, str]

class QuotaProviderAdapter(Protocol):
    async def capabilities(self) -> ProviderCapabilities: ...
    async def identify_principal(self) -> QuotaPrincipal: ...
    async def observe(self, bucket_id: str) -> QuotaObservation: ...
    async def activate(self, request: ActivationRequest) -> ActivationReceipt: ...
    async def detect_active_user_session(self) -> bool | None: ...
```

`activate` is optional at runtime and must only be invoked if the capability explicitly reports supported. Capability declaration includes bucket/window semantics, maximum duration, reset certainty, available identity/auth modes, observation quality, activation side effects/cost class, provider-specific safe request shape, and whether active-session detection exists. Adapter discovery/registration must make unsupported operation reasons visible in the API. Provider-specific parsing, CLI/RPC calls and version compatibility checks stay inside that adapter. Generic orchestration must not parse terminal output or provider event payloads.

An observation must carry provider, stable opaque `principal_hash`, bucket ID, observation time, quality, provider-reported used/remaining values as applicable, reset metadata as applicable, semantic classification with confidence/evidence reference, `limit_reached` when supported, and unavailable reason. It must distinguish `unknown`, `not_applicable`, `unavailable`, and zero. Do not force all providers into used-percent plus one reset timestamp.

An activation receipt must carry an idempotency key, run ID, outcome (`succeeded`, `failed`, `uncertain`, `rejected`), start/end timestamps, bounded structured error class, adapter version, observed principal hash, and provider verification references. Never include credentials, prompts, raw account identifiers, repository path, or unbounded provider output.

The adapter contract is a proposal, not a claim that current Codex or any future provider supports activation. Antigravity or another backend can register observation without activation, or activation with unknown semantics; capability absence must remain safe and explicit.

## 5. Canonical configuration/control plane

### 5.1 Authority and persistence

Persist configuration, schedule cursors, activation leases and run records in the existing **controller-owned `state/quota_windows.db`**, using schema-versioned tables in `QuotaWindowStore`. Keep `snapshots`, `principals`, `buckets`, `adapter_status`, and bounded `coordinator_events`; extend the existing store rather than create a new state DB. It already owns quota policy-domain data and is the canonical observation store on the controller. Do not put structured quota configuration in worker-local files, `.env`, `runtime_flags`, or a second app DB.

`runtime_flags` remains available for system-wide bootstrap/kill behavior during migration. The existing flags are not allowed to become a competing per-provider policy surface. After successful migration, make the coordinator's infrastructure kill switch the only coarse override; retire `QUOTA_PREWARM_ENABLED` and replace its configuration payload with records described below. Keep env vars as initial bootstrap defaults/import inputs only, not live sources once the canonical record exists.

The controller API is the only supported writer. The quota tables are not edited by UI, CLI, MCP, or worker code directly. Worker observations and activation receipts arrive through authenticated task-server endpoints and are validated into the same canonical store. A worker retains only bounded pending delivery/claim state needed for transport/restart recovery; it never becomes a second schedule or policy authority.

### 5.2 Configuration model

Configuration is scoped to `(provider, principal_hash)`; no secret or raw provider account ID is accepted. `principal_hash` may be unknown during observation, but activation requires an explicit configured binding to a verified runtime principal. Proposed logical model:

```json
{
  "revision": 12,
  "provider": "claude",
  "principal_hash": "opaque-hash",
  "observation": {
    "enabled": true,
    "interval_sec": 300,
    "max_interval_sec": 21600,
    "reset_probe_lead_sec": 900
  },
  "activation": {
    "enabled": false,
    "schedule": {
      "kind": "daily_window",
      "timezone": "Europe/Vilnius",
      "start_local": "07:00",
      "end_local": "09:00",
      "days": ["mon", "tue", "wed", "thu", "fri", "sat", "sun"],
      "max_lateness_sec": 7200,
      "missed_run": "skip"
    },
    "eligible_bucket_ids": ["five_hour"],
    "limits": {
      "max_activations_per_local_day": 1,
      "min_interval_sec": 14400,
      "max_concurrent_per_principal": 1,
      "max_concurrent_global": 1,
      "max_utilization_delta_percent": 2.0
    },
    "required_window_semantics": ["anchored"],
    "require_active_session_false": true,
    "authorization": {
      "policy_review_id": null,
      "owner_approved_at": null,
      "owner_approved_by": null
    }
  }
}
```

This is a typed shape, not a default-on policy. `activation.enabled` defaults false for every provider/account. `policy_review_id`/approval fields must be server-owned audit records, not client-forgeable values. `schedule.kind` initially supports only `disabled`, `provider_reset` (existing Claude behavior, if it passes the applicable gates) and `daily_window`. Later schedule types require explicit design. Store times as local wall-clock input plus IANA zone; evaluate and persist all instants in UTC. Define DST behavior: ambiguous local times choose the earlier instant; nonexistent local times shift to the first valid instant; missed window skips after `max_lateness_sec`; timezone is required for daily schedules. Apply validation caps to days, intervals, lengths and numeric ranges.

Observation and activation are independent. Turning observation off cannot erase snapshots. Turning activation off immediately cancels unclaimed work and prevents new leases; an already-running activation is allowed to reach a bounded safe completion/report path unless operator emergency-stop policy says otherwise. Unsupported capabilities can be observed and configured for no activation; attempts to enable unsupported activation return `409 capability_unsupported` with adapter reason. Unknown or incomplete principal bindings cannot enable activation.

### 5.3 API and clients

Add authenticated quota configuration endpoints under the existing gateway Control API (`src/control/routes/cost.py` or a tightly scoped quota route module mounted by the same API):

- `GET /api/quota-config` — effective configuration, provider capabilities, revision, validation/eligibility blockers.
- `GET /api/quota-config/{provider}/{principal_hash}` — one scoped configuration and capabilities.
- `PUT /api/quota-config/{provider}/{principal_hash}` — full validated desired configuration; require `If-Match`/expected revision to prevent lost updates; return new revision and normalized config.
- `POST /api/quota-config/{provider}/{principal_hash}/activation/{run_id}/cancel` — cancel only queued/unclaimed activation. Running provider calls are not assumed cancellable.
- Keep `GET /api/quota-windows` as the observation/status compatibility read; extend it with `config_revision`, scheduler state, capability/eligibility reasons, next due time, lease and recent run summary. Do not make a status GET cause observations or renew freshness.

Use existing dashboard bearer auth for operator-facing `/api/*`; use existing authenticated worker task-server boundary (`WORKER_TOKEN`, with A71 per-node authorization when available) for worker endpoints:

- `GET /control/quota-work/claim` or equivalent bounded long-poll/poll response, scoped by authenticated `node_id`, advertised provider capabilities and principal binding; only one claim for an account at a time.
- `POST /control/quota-work/{run_id}/heartbeat` to renew a short lease while provider execution is bounded and alive.
- `POST /control/quota-work/{run_id}/result` for a typed activation receipt; idempotent by `(run_id, idempotency_key)`.
- Extend `/telemetry/quota-observation` schema additively with `run_id` and source/capability metadata where applicable; keep existing observation clients valid through a versioned optional field or explicit protocol version.

The quota UI, `ops_quota.sh` (or an extension of `ops_flag.sh` only if its typed CLI conventions fit), and a future Manager/operator MCP tool are thin clients of the same API and revision contract. None write SQLite directly. Agent tools may read status by default; configuration writes require explicit user intent and preserve the same audit identity/CAS checks as UI/CLI. Do not expose activation as an unconstrained free-form agent action; it is a policy-controlled scheduled operation, with a separate audited manual run only if the owner authorizes that product surface.

## 6. Provider-independent lifecycle and reliability

### 6.1 Eligibility

An activation may be leased only when all generic and adapter-specific gates pass:

1. Infrastructure coordinator and provider/account activation are both enabled; configuration revision is current.
2. Provider adapter advertises activation support, compatible schema/version and policy status `approved`; owner authorization record exists and is current.
3. Worker/runtime claims the exact configured principal hash. Unknown/mismatched identity blocks execution.
4. Required observation is recent and authoritative enough for that provider's policy. The chosen bucket is eligible under its provider-specific semantics; generic code does not assume all buckets are reset-based or startable.
5. Active-user/session state is false when required. Unknown is a blocker by default; an explicit owner-approved policy may define a different safe behavior.
6. No open window or other provider-specific state says activation is unnecessary or harmful; reset/used limits are interpreted by the adapter policy, not common guessed formulas.
7. Local-day budget, minimum interval, account/global concurrency, circuit state and schedule window permit a run.
8. No matching idempotency key/run is pending, running, uncertain, or already completed for this schedule slot.

Every failed gate has a stable machine reason surfaced in API/UI/CLI. Missing data is never evidence that a window is closed or usage is zero.

### 6.2 Central scheduling

One controller-owned scheduler evaluates persisted configuration and latest canonical observations. It creates durable due work and leases it to the worker owning the matching runtime. In local-execution deployments, the in-process runtime claims from the same scheduler contract. The task-server only serves the worker protocol and persists bounded mutations; it does not start a second scheduler.

Schedule evaluation is generic; readiness/meaning comes from provider capability and policy. `provider_reset` may be offered only where an adapter provides a trustworthy reset boundary and the policy says how to use it. `daily_window` handles operator wall-clock timing, such as a selected morning window. It means “at most one eligible attempt in this local interval,” not “force activation at the start.” If a current quota window makes activation unnecessary, it skips. It does not repeatedly activate to keep a window artificially alive. There is no implicit 07:00–09:00 default; schedule and timezone must be configured by the operator.

Use a unique durable schedule slot key such as `(provider, principal_hash, schedule_id, local_date, slot)` and an idempotency key derived from that slot plus config revision. The DB uniqueness constraint is the final duplicate guard. Store next due instant and local schedule date for diagnosis, but recalculate after timezone/config revision changes. Scheduler uses UTC clock internally and bounded wake intervals; it does not sleep indefinitely to one persisted deadline.

### 6.3 Lease and execution protocol

Persist the run record before dispatch: `queued → leased → running → succeeded | failed | uncertain | cancelled | expired`. Claim is atomic, short-transaction, authenticated and node/principal-scoped. It includes immutable config revision, bucket, schedule slot, idempotency key, capability version, observation reference, a hard deadline and bounded activation parameters. A lease has an expiry and fencing token; heartbeat cannot extend beyond the configured hard deadline. One active lease per principal and configured global concurrency cap.

Exactly-once provider side effects cannot be promised without provider idempotency. The safe contract is **at-most-one automatic attempt per schedule slot**. Persist `running` before invocation. On worker/process loss after `running`, mark outcome `uncertain`, re-observe first, and do not retry that slot automatically unless provider capability supplies a validated idempotency guarantee or an owner explicitly resolves it. This prevents a crash between provider action and receipt from causing a duplicate charge. A worker that cannot reach the controller may finish only a previously leased bounded command; it spools one bounded result locally and retries receipt delivery idempotently. It must not claim new work using cached configuration.

### 6.4 Verification and outcomes

The adapter owns execution and provider interpretation. The controller records pre-observation reference, the adapter's direct result, then the post-observation(s) and verification verdict. Success requires provider-specific declared evidence, not merely a successful CLI/RPC return. Telemetry may lag; the adapter/capability declares bounded verification delay/read count. If no proof appears within that bound, outcome is uncertain/failed per provider contract, and the slot is not silently retried. Store utilization delta only if the provider exposes comparable values before/after; otherwise report `not_measurable`, never infer a cost.

### 6.5 Failure, concurrency and resource bounds

- Observation: retain the existing four concurrent ingest slots, 16 KiB body limit, five-second body-read timeout, strict typed validation and last-good-snapshot behavior; document the existing SQLite busy-wait/native-I/O limitations. Any schema change must preserve those bounds.
- Config read/write: authenticated, bounded bodies (proposed maximum 32 KiB), four concurrent config mutations, revision CAS, strict enum/numeric/timezone validation, SQLite operations off the event loop, and structured `400/409/422/429/503` errors.
- Worker claim/result: bounded payloads (proposed 16 KiB), finite network/handler deadlines, four concurrent DB mutations per task-server process or existing shared mutation pool, per-node authorization when A71 is available, and idempotent retries. Claim requests are rate/batch bounded; do not make an unbounded “all due work” response.
- Provider calls: adapter-specific hard deadline and concurrency cap; one per principal by default. Memory is bounded by the maximum admitted requests and payload sizes. Unknown/unbounded adapter behavior blocks enablement.
- Backing-store failure: controller refuses new leases and config writes; observations/receipts receive retryable errors. Workers retain only bounded unsent receipts. No provider activation occurs on uncertain controller ownership/config.
- Circuits: distinguish recoverable transport/auth outage from non-recoverable policy/semantics/cost anomalies. Recoverable circuits allow at most one half-open observation or explicitly authorized trial; a non-recoverable circuit requires an audited operator reset after revalidation.

## 7. Persistence evolution

Extend the existing quota DB with (names illustrative):

- `quota_config(provider, principal_hash, revision, config_json, updated_at, updated_by)` — one row per scope, strict schema version.
- `quota_schedule_state(provider, principal_hash, schedule_id, next_due_at, last_slot_key, local_date, updated_at)` — rebuildable cursor; config remains canonical.
- `quota_activation_runs(run_id, provider, principal_hash, bucket_id, slot_key, idempotency_key, config_revision, state, lease_node_id, lease_token, lease_until, hard_deadline, started_at, finished_at, outcome, reason, before_snapshot_id, after_snapshot_id, receipt_json_bounded)`.
- Unique index on `idempotency_key`; unique active lease per `(provider, principal_hash)` using transactional checks/index strategy; indexes for due queued work and recent account history.
- `quota_policy_approvals` or immutable audit fields/events: actor, policy/version, approved scopes/capabilities, timestamp, expiry/revocation. Approval records are not editable by workers.

Do not store secrets in config JSON. Treat schedule cursor as rebuildable, run/audit records as durable, and observation snapshots/history according to current retention/archival rules. Define retention for run/audit and policy records before implementation; do not prune evidence needed to explain an activation. Migrations are additive and transactional; retain schema versioning. The existing controller quota store is the sole canonical target. Worker-local quota DB can be read-only for a compatibility window and then archived/retired only under an approved migration plan; do not merge two divergent stores by timestamp guessing.

## 8. Migration sequence (no dual scheduler)

1. **Inventory and baseline:** confirm deployed code/runtime versions, controller/worker stores and account bindings read-only; snapshot both quota DBs and config/flag values. Reconcile against current A93 prune and A88 worker-state gates. Record which `QUOTA_PREWARM_ENABLED` behavior is actually running; the docs/code disagree on scope and the worker path may be separate from the controller.
2. **Schema/API foundation, inactive:** add store schema and config/read APIs with activation disabled by default; add capability/status projection and revision-CAS. Preserve existing `/api/quota-windows` response compatibility. No scheduling or provider activation.
3. **Adapter contract and observation registration:** adapt Claude and Codex observation implementations to the registry/factory without behavior changes. Keep current Codex unknown semantics and no activation capability. Keep explicit unsupported OpenCode. Add coverage tests that any backend has a provider decision and every advertised operation has an implementation.
4. **Single observation ownership:** route provider reads through one runtime-owned adapter poller and controller ingest path. During rollout, compare canonical observations with worker-local old-store output read-only; do not dual-write canonical snapshots or run duplicate polls indefinitely. Select one instance per configured principal and prevent two workers binding the same account without explicit policy.
5. **Compatibility capture for Claude:** import legacy Claude prewarmer settings into one controller `quota_config` row only after a dry-run comparison. Default activation remains OFF until an explicit owner authorization. Keep a temporary compatibility reader that maps the old flag/env to the new config only when no canonical row exists; once a row is created, it wins. Detect conflicts between controller flag, worker env and new row; refuse automatic activation and show the conflict instead of choosing a winner.
6. **Central scheduler with fake adapters:** implement durable schedule/run/lease logic, no real provider activation. Validate duplicate suppression, restart recovery, DST, clock jumps, lease fencing and uncertain outcomes using deterministic fakes.
7. **Worker execution protocol:** add authenticated claim/heartbeat/result endpoints and a generic worker executor that selects registered adapters by capability. Exercise bounded failures with distinct controller/worker roots. Controller never executes remote provider requests.
8. **Claude compatibility activation:** after code review and explicit owner authorization, enable only the existing Claude policy/account with the old cadence represented exactly, compare activation decisions and outcomes, and prove no duplicate old prewarmer is running. Roll back by disabling central activation; do not revive the old scheduler while central runs are in flight.
9. **Remove legacy path/docs:** only after acceptance, remove `QuotaWindowPrewarmer`, `_quota_prewarm_supervisor_loop`, `QUOTA_PREWARM_ENABLED` and provider-specific schedule knobs, or retain thin compatibility shims for one announced deprecation period. Retire worker-local quota DB and update A93/A88 operational docs only after their gates are closed.

At no stage may old and new schedulers be enabled simultaneously. Rollback must first stop/cancel new unclaimed runs, reconcile every `running/uncertain` run, and then choose a single scheduler owner. No destructive DB deletion is part of this migration.

## 9. Execution flows

### Observe

1. Controller policy enables observation for `(provider, principal_hash)` and selects a registered worker/runtime capability.
2. Worker adapter reads provider metadata with its declared timeout and emits a typed observation. It does not start a model request unless the provider's observation contract itself requires one (in which case it must be separately reviewed and declared).
3. Worker posts the bounded observation to task-server; server authenticates/authorizes node, validates adapter/schema/principal, and persists into controller quota store.
4. API/UI/CLI/tool read the same projection. On error, adapter status updates but last good values remain, with freshness calculated from scheduled-observation due time.

### Scheduled activation

1. Controller scheduler evaluates configured due slots, capabilities, fresh observations, policy approval, identity, schedule, budgets and circuits.
2. In one short transaction, it inserts a unique run/slot and claims a lease to the matching worker. Duplicate scheduler ticks/restarts see the existing slot and cannot create another run.
3. Worker receives one bounded command; verifies lease/config revision/principal/capability, persists local receipt intent, then calls the provider adapter under deadline.
4. Worker adapter verifies the result with provider telemetry within its declared bound and posts the receipt plus correlated observations. Delivery retries use run ID/idempotency key.
5. Controller validates fencing token and transitions run terminal. If worker dies or receipt is lost, lease expiry produces `uncertain`; re-observe and reconcile, never blindly re-run.
6. Read surfaces show `next_due_at`, blockers, active lease, last run and verification outcome. Configuration changes cancel queued stale-revision work; in-flight work completes under its immutable revision and bounded lease.

## 10. Acceptance criteria

### Architecture and authority

- One provider-independent coordinator/scheduler and one controller-owned config/run/observation store; no parallel prewarmer or second authoritative worker store remains after migration.
- Controller never spawns a provider binary. Worker execution is bound to an authenticated node and exact principal hash.
- Adding a provider with observe-only support requires adapter + registration, and generic coverage passes without coordinator/scheduler/UI/provider branches.
- Provider semantics are represented explicitly; unknown semantics cannot pass an anchored-window requirement.

### Configuration/control

- GET/PUT config, capability/status and existing quota read surfaces return one canonical revision to UI, CLI and agent tools.
- Writes validate provider capability, timezone/DST policy, limits, authorization and expected revision; conflicting writes return `409` without partial mutation.
- Observation and activation can be toggled independently; activation defaults OFF and stale/unavailable config fails closed.
- Existing `QUOTA_COORDINATOR_ENABLED`/`QUOTA_PREWARM_ENABLED` migration detects mismatched live values and has a dry-run report; no silent precedence choice.

### Lifecycle/reliability

- No duplicate activation for one schedule slot under concurrent scheduler ticks, multiple controller task-server requests, retries, or process restart.
- Crash after activation intent but before receipt yields `uncertain` and forces observation/reconciliation before any retry.
- One lease/account, bounded global concurrency, finite deadlines, bounded request/body/cache/receipt sizes, fencing against stale workers, idempotent result submission.
- Tests cover reset-aware and wall-clock schedules, timezone DST gaps/overlaps, missed slots, provider-specific bucket semantics, unknown identity/session state, cancellation, caps/circuits, adapter/version mismatch, controller outage, worker outage, malformed inputs and persistence migration.
- Status preserves last-good snapshots and renders unavailable/unknown/unsupported distinctly; no fabricated zeros.

### Compatibility and rollout

- Existing Claude observation payload, status/read model, UI and observation cadence remain compatible through staged rollout.
- Codex observation remains metadata-only and unchanged unless separately validated; no activation is enabled by this specification.
- Existing OpenCode unsupported status remains explicit; adding a router backend without an owner mapping fails coverage.
- Read-only production evidence proves current observation store/account bindings before migration; no paid proof request or worker restart is used as a substitute for offline tests.
- Docs (`QUOTA_WINDOW_COORDINATOR_PHASE1.md`, `CODEX_QUOTA_OBSERVATION_DESIGN.md`, `SESSION_WINDOW_WARMING_SPEC.md`, `ENV_FEATURE_FLAGS.md`, `DATABASE_AUTHORITY.md`, A93 packet/context as appropriate) agree on the new authority and remaining gates.

## 11. Owner decisions and verified unknowns

These are blocking decisions, not implementation details to guess:

1. **Policy:** whether unattended automated provider requests are permitted for each provider/account/auth mode. `docs/SESSION_WINDOW_WARMING_SPEC.md` §6 records policy concern around subscription-window activation. No general authorization can be inferred from prior Claude flag configuration.
2. **Semantics:** Claude's existing code assumes a five-hour anchored window and detects drift, but current evidence/policy certification must be reviewed before transferring that assumption into the new system. Codex adapter explicitly uses `WindowSemantics.UNKNOWN`; its 300-minute duration is not proof of anchored semantics. Antigravity semantics are unknown.
3. **Morning schedule:** choose whether the intended schedule is a local daily eligibility window (e.g. 07:00–09:00), one specific local time, or provider-reset-relative. Specify timezone, weekdays, missed-run behavior and whether weekends run. No schedule is selected here.
4. **Account ownership:** decide how an operator binds a provider's opaque account identity to a worker/runtime and handles two workers reporting the same principal. Current `CODEX_QUOTA_PRINCIPAL_KEY` may be blank; unknown principal blocks activation.
5. **Active user detection:** current Codex adapter returns unknown. Decide whether unknown must always block (recommended default) or whether an explicit per-provider/account policy can allow activation while a user session might be active.
6. **Operator surface permissions:** decide whether agent tools may write quota configuration and which roles may do so. The recommended default is read-only status for agents and explicit operator approval for policy/config writes.
7. **Legacy authority conflict:** A88 documents controller registry vs worker-local snapshot history and A93 has worker/controller quota stores. Read-only evidence and a conflict report are required before migrating or retiring data.
8. **Implementation ownership/sequence:** A58 is blocked pending A63 independent review; A93's real daily pruning gate is outstanding in `.ai/CONTEXT.md`. The implementation packet should reconcile those gates before activating any quota subsystem path.

Verified from the tree: Codex observation uses `account/rateLimits/read`; current adapter has no activation; Codex `window_semantics` is `UNKNOWN`; worker observation and controller persistence are separate processes; the prewarmer keeps transient state in memory; current activation flag is described as Claude-only; worker quota DB is classified as a private cache in A88. Not verified by this investigation: provider terms/approval, all provider version compatibility, reset anchoring for every account, current live flag/account state, or whether the intended morning zone is `Europe/Vilnius`.

## 12. Implementation task breakdown

The engineering agent should execute in separately reviewable, inactive-by-default stages:

1. **T0 — evidence and decisions:** recheck live topology/flag/store state read-only; resolve §11 owner decisions; reconcile A63/A93 gates. Deliver conflict/dry-run report and an accepted policy matrix.
2. **T1 — adapter contract and coverage:** define capability/observation/activation types, registry factories and compatibility tests; adapt existing Claude/Codex observers and unsupported OpenCode declaration. No activation behavior change.
3. **T2 — canonical config/status persistence:** additive schema in `QuotaWindowStore`, revision-CAS API, capability/readiness projection, UI/CLI thin-client contract. Activation disabled; no worker direct DB access.
4. **T3 — unified observation runtime:** one provider-owned observer path, worker adapter execution, bounded authenticated ingest, account uniqueness checks, and removal of duplicate Claude observation paths. Preserve existing UI read compatibility.
5. **T4 — durable scheduler and run ledger:** generic schedule evaluation, timezone tests, slot uniqueness, leases/fencing/idempotency, restart reconciliation, uncertain state and status projection. Fake adapters only.
6. **T5 — worker execution protocol:** bounded claim/heartbeat/result endpoints, node/account binding, generic capability-dispatched executor, local bounded receipt spool and disconnected behavior. Keep provider actions disabled.
7. **T6 — legacy migration:** dry-run/import tool for old Claude settings and both DB stores; compare values, refuse conflicts, preserve archive/history; compatibility mode with precedence explicitly approved. No old/new scheduler overlap.
8. **T7 — provider activation qualification:** provider-by-provider policy and semantics evidence, active-use behavior, cost/side-effect bounds, version certification. Claude can be first only after an explicit owner activation decision. Codex/Antigravity remain observe-only until individually qualified.
9. **T8 — rollout and retirement:** staged deploy, natural observations, one scheduler owner, verification/rollback, then remove legacy prewarmer/flag/env paths and retire worker-local quota cache under approved archival plan. Update docs and dispatch closure.

Do not collapse T0, T6 or T7 into code defaults. A green fake-adapter test proves scheduler correctness, not provider policy approval or live quota semantics.

## Implementation and rollout

The controller accepts revisioned changes through authenticated
`GET /api/quota-config` and `PUT /api/quota-config/{provider}`. A PUT body
contains `expected_revision` and `policy`. The two independent switches are
`observation_enabled` and `prewarm_enabled`. Use the selected carrier's
`node_id` and its configured account hash from `available_runtimes`.
A carrier computes that hash from the provider-specific principal key in its
existing runtime configuration. An empty hash permits observation and blocks
prewarming. The API reports the active revision, next due times, budget,
circuit, and any unsettled attempt. Legacy status remains on
`GET /api/quota-windows`.

Existing workers retain the old Claude switch until carrier handoff. The
controller imports the legacy settings once it sees a unique configured
Claude account on the upgraded carrier fleet. If the binding is ambiguous,
the quota API reports the migration conflict. For a live legacy warm switch,
the import waits through the previous UTC budget day and the minimum
activation interval before its first turn. Existing observations and history
stay in the quota store. Codex prewarming requires an explicit enabled policy.

The Codex adapter uses the installed app-server's ephemeral thread and
explicit empty environment. It disables effective MCP entries, plugins,
hooks, skills and native utility tools. The real-runtime loopback fixture
checks the inference request, MCP side effects, and native quiescence. It
runs without external network access in CI. Provider utilization is reported
only from observed counters. Codex has a hard local waiting deadline with
native ownership retained while settlement is uncertain.

The controller keeps acceptance state in the quota store. It watches the
first five settled cycles for each enabled provider, reports PASS only for
five verified opens per provider, and produces a FAIL verdict at the
seven-day deadline when evidence is incomplete. It uses the existing admin
Telegram channel. Telegram has no send idempotency key. A definite receipt
is persisted and an ambiguous send remains fenced for operator visibility.
The watcher has no path to initiate a provider turn.
