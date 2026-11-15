# Codex quota observation — design

Date: 2026-11-15. Status: design proposal; not implemented.
Scope: Home's backend plan-usage meters (5-hour and 7-day quotas) for Codex.
Out of scope: activation/window warming, quota enforcement, dollar spend, per-session
context fill, and provider-side quota semantics that the provider does not expose.

## Problem

Claude Code quota is visible on Home continuously. Codex quota is visible only while
Codex is being used, then disappears. Both are the same kind of value: a percentage of
a provider plan window that exists even when no turn is running.

The provider and the quota store report **used** percent. "Quota left" is a presentation
derivation (`100 - used`) for the Home meter; it is not stored as a second authoritative
value, so the two cannot drift.

The reason is not the UI. Codex quota is currently a **side effect of turn telemetry**:
the app-server reports `account/rateLimits/read` / `account/rateLimits/updated`, the
Codex backend copies those limits onto its client, but they reach durable storage only
when a turn emits `model.session_usage` from a `thread/tokenUsage/updated` event.
`codex_usage()` then reads only events from the last **15 minutes**. When Codex is idle
longer than that, there is no fresh event and Home renders a dash.

Live evidence from this host on 2026-11-15:

- The controller quota store shows the Claude adapter `ready` with
  `last_checked_at = 2026-11-15T12:11:04Z`; Codex is still the phase-1 placeholder:
  `unavailable / codex_quota_telemetry_not_validated_phase1`, last checked 2026-09-25.
- The latest `model.session_usage` event for Codex is `2026-11-15T11:28:47Z` on node
  `kanebra`, carrying primary 36 % / 300 min and secondary 21 % / 10080 min. At
  `12:11Z` that is 43 minutes old, so `codex_usage(now)` returns `[]` and Home shows
  a dash even though the plan windows still exist.

This is both an abstraction gap and an execution gap:

- **Abstraction gap:** the quota subsystem has one first-class provider (Claude). Codex
  is an event-derived fallback shaped like Claude's raw `get_usage` payload, not a
  provider with its own adapter.
- **Execution gap:** the worker-side quota loop is hardcoded to Claude and is enabled
  only when `claude` is in the worker's backend list. Nothing observes Codex on a
  schedule.

A UI-only fix (remove the 15-minute TTL, poll longer, or keep the last value forever)
would be wrong: it would show a stale percentage after a reset and would still have no
source that can observe Codex when idle.

## Current architecture (as built)

Claude already has the right shape:

```text
worker (harness credentials)
  _quota_observe_loop()                         src/worker/agent.py:2300
    -> _observe_quota_once() every >=30 s       src/worker/agent.py:2325
    -> claude get_usage (free control request)
    -> POST /telemetry/quota-observation
         -> ingest_worker_quota_observation()   src/services/quota_window_coordinator.py:2181
         -> ClaudeGetUsageQuotaAdapter          src/services/quota_window_coordinator.py:1434
         -> QuotaWindowStore (state/quota_windows.db)
  GET /api/quota-windows                        src/control/routes/cost.py:363
    -> window_states
    -> summarizeProviderUsage()                 web/src/lib/homeUsage.ts:68
    -> Home meters
```

Codex is turn-shaped:

```text
worker (Codex app-server)
  CodexAppServerClient.start()
    -> account/rateLimits/read                  src/backends/codex_app_server.py:175
    -> _set_rate_limits() -> client.rate_limits src/backends/codex_app_server.py:340
    -> account/rateLimits/updated notification  src/backends/codex_app_server.py:379
         (only refreshes the in-memory cache)
  active turn only:
    thread/tokenUsage/updated
      -> adapter.consume_token_count({rate_limits: client.rate_limits, ...})
                                                src/backends/codex_native.py:987
      -> model.session_usage event
      -> llm_events
  GET /api/quota-windows
    -> codex_usage()                            src/control/home_status.py:93
       (event_name='model.session_usage', backend='codex',
        event_time >= now-15 min, LIMIT 2000)
    -> observed_usage
    -> summarizeProviderUsage()
    -> Home meters
```

The controller-side coordinator explicitly leaves Codex unsupported
(`build_default_quota_adapters()`, `src/services/quota_window_coordinator.py:2099`),
and ingest rejects any provider other than `claude`
(`ingest_worker_quota_observation`, `src/services/quota_window_coordinator.py:2181`).
The worker config enables quota observation only for Claude
(`src/worker/config.py:58-70`). The Codex limits themselves are already read and
allowlisted on the app-server client; only the *observation path* is missing.

## Goals

1. Codex 5-hour and 7-day used percentages stay visible on Home when Codex is idle,
   and disappear only when the provider genuinely does not report them.
2. Observation is independent of turns: no model request, no paid token spend, and no
   synthetic turn/session identity.
3. Codex becomes a first-class quota provider in the same store and read model as
   Claude, so Home has one contract, not two.
4. Unknown, stale, unsupported and zero stay distinguishable. Never fabricate 0 %.
5. Multiple nodes never sum quota. Two nodes observing the same account produce one
   honest meter; two different accounts do not silently merge.
6. Roll out safely: no DB migration, feature-gated, worker restart remains
   operator-gated, existing event fallback remains available during rollout.

## Recommended design

### Principle

> Observe provider quota where the provider harness lives; persist it in one
> provider-neutral store; render from one read model.

The controller container has no Codex binary or credentials by design, just as it has
no Claude binary. Codex observation must therefore run on the worker, next to the Codex
app-server. That is the same boundary Claude already uses.

### Target data flow

```text
worker (Codex credentials + app-server)
  CodexQuotaObserver (new; same 300 s cadence)
    -> CodexBackend.read_account_rate_limits()
    -> account/rateLimits/read (metadata only, 5 s budget)
    -> POST /telemetry/quota-observation
         provider="codex", normalized allowlisted limits
         -> ingest_worker_quota_observation() (new codex branch)
         -> CodexRateLimitsQuotaAdapter (new)
         -> QuotaWindowStore (same DB, no migration)
  GET /api/quota-windows
    -> window_states (Claude and Codex)
    -> summarizeProviderUsage()
    -> Home 5 h / 7 d meters
```

### Worker-side observation

**Read path.** Add a bounded read to the existing owned app-server runtime:

- `CodexAppServerClient.read_rate_limits(timeout=5.0)` calls the already allow-listed
  `account/rateLimits/read` RPC and stores the result through `_set_rate_limits()`, so
  the returned dict is exactly the existing allowlisted shape (no credits, account
  payloads, or raw response retained).
- `CodexBackend.read_account_rate_limits()` obtains the runtime through the existing
  `_runtime()` path and calls the read. If the runtime is already alive, no new process
  is started. If it is not, the existing runtime is started lazily; that process is the
  same one later used for sessions, so this does not create a parallel carrier.
- The read is only attempted when all of these hold: Codex is in the worker's configured
  backend list, the Codex executable/runtime check passes, and the Codex observation
  flag is enabled. Otherwise record `unavailable`/`unsupported` once, not in a tight
  loop.

**Why this is safe.** `account/rateLimits/read` is an account-metadata read. It is not a
turn, does not submit a prompt, and does not spend tokens. The client already issues it
at app-server startup and already consumes `account/rateLimits/updated`. The request is
bounded at 5 s and the client's request-scoped timeout does not kill a shared
app-server. One observation is in flight per node. The observation interval is the same
300 s used for Claude, not per request or per UI poll.

**Do not** create a second, independent app-server just to poll while another one is
alive. Reusing the owned runtime keeps `codex_ownership` and shutdown semantics
unchanged. The existing app-server's `account/rateLimits/updated` notification is a
useful cache refresh, but it is not the source of truth; the scheduled read is.

**Loop shape.** Refactor the existing quota loop into provider observations with
isolated failure domains:

```text
_quota_observe_loop()
  for each enabled observer (claude, codex):
      try observe_once(observer)
      except: record that provider's unavailable status; continue
```

A Codex failure must never prevent Claude observation, and vice versa.

### Observation payload

Keep the existing endpoint and add an explicit Codex shape. Do not pretend the Codex
limits are Claude's raw `get_usage` payload.

```json
{
  "node_id": "kanebra",
  "provider": "codex",
  "observed_at": "2026-11-15T12:20:00Z",
  "principal_key": "",
  "limits": {
    "plan_type": "plus",
    "primary": {
      "used_percent": 36.0,
      "window_minutes": 300,
      "resets_at": 1794756717
    },
    "secondary": {
      "used_percent": 21.0,
      "window_minutes": 10080,
      "resets_at": 1795039628
    }
  }
}
```

Validation stays server-side and strict: percent finite and 0–100, only the supported
window durations (300 and 10080) become meters, reset is a positive epoch and not in the
past, unknown fields ignored. The payload is small and already covered by the existing
request-size and auth boundaries.

### Controller-side adapter

Add `CodexRateLimitsQuotaAdapter` next to `ClaudeGetUsageQuotaAdapter`. It is a
`QuotaAdapter` with an injected `read_limits` closure that returns the one validated
payload for the whole observe cycle (mirroring Claude's injected `read_usage`, so the
adapter does not make extra provider calls).

- `provider = "codex"`.
- `identify_principal()`: use `CODEX_QUOTA_PRINCIPAL_KEY` when configured and store only
  its hash. With no key, use the explicit `codex:unknown` principal. Do not derive an
  account identity from a node ID or from observed usage.
- `discover_buckets()`: map `primary` to `codex_five_hour` (18 000 s) and `secondary` to
  `codex_seven_day` (604 800 s). Keep the provider's own `plan_type` as a bounded label.
- `observe(bucket_id)`: `AUTHORITATIVE` only when both `used_percent` and a non-stale
  `reset_at` are present; otherwise `PARTIAL`/`UNAVAILABLE` with an explicit reason.
  `limit_reached = used_percent >= 100`. Do not map a missing rate-limit payload to 0 %.
- `capabilities()`: `can_observe=True`, `telemetry_quality=AUTHORITATIVE`, with a
  schema/version string tied to the app-server shape, e.g.
  `codex-app-server-rate-limits-v1`.
- No `activate()` method. The prewarmer selects only adapters with `activate()`, so
  Codex cannot be warmed accidentally.
- Start with `WindowSemantics.UNKNOWN`, not `ANCHORED`. The provider reports
  `windowDurationMins` and `resetsAt`, but anchored-vs-sliding semantics are not proven
  for Codex. Display does not require `window_known`; automation stays blocked honestly.
  Promote the semantics later only with observed reset evidence.

### Ingest

Extend `ingest_worker_quota_observation` with an explicit provider branch:

- `claude`: existing path, unchanged.
- `codex`: build the Codex adapter with the injected validated limits and run the
  existing `observe_once()` persistence path; set the Codex adapter status `ready` on
  success. On a reported error or missing limits, set `unavailable` and **do not**
  overwrite the last good snapshots. On unsupported auth/limits, set `unsupported`.
- anything else: keep the existing explicit `unsupported_provider` event and
  `accepted: false`.

This preserves the existing rule: a transport/harness failure is not an empty window.

### Read model and Home

- `/api/quota-windows` returns Codex in `window_states` alongside Claude. No new route
  and no schema migration; `provider`, `bucket_id`, and `window_duration_seconds`
  already carry everything Home needs.
- Change `summarizeProviderUsage()` so coordinator `window_states` are authoritative
  for a provider. Use `observed_usage` only for a provider that has no coordinator state
  (rollout fallback). Do not merge a stale event reading with a fresh poll and pick the
  higher percentage; that would show old quota as current.
- Keep `codex_usage()` / `observed_usage` for now: per-session timeline views still use
  turn metrics, and it is the fallback while the worker has not been restarted onto this
  code. Remove it from the Home path after the coordinator path is proven live.
- The 15-minute event TTL then becomes irrelevant to Home. Freshness comes from the
  coordinator's observation cadence: 300 s polling with the existing 15-minute
  stale-after and 5-minute schedule grace keeps a successful poll current.
- If a window is `stale`, `unavailable`, or `unsupported`, render the honest dash or
  stale hint rather than an old percentage. A missing percentage is never 0 %.

### Multi-node and account semantics

Codex limits are account-level, not node-level. The existing event fallback already
takes the highest fresh observation across nodes and never sums nodes. Preserve that:

- Prefer one configured account key (`CODEX_QUOTA_PRINCIPAL_KEY`) for all workers that
  share a Codex account, so they produce one principal and one meter.
- If no key is configured, mark the principal explicitly unknown and keep observations
  distinct rather than inventing an account identity. Home still shows the highest /
  current reading per window; it never adds observations together.
- Never store a raw account ID, email, token, or credit balance. The app-server
  allowlist already drops those fields; keep it that way.

### Freshness and resets

- Poll cadence: the existing `QUOTA_OBSERVE_INTERVAL_SEC` (300 s, minimum 30 s).
- A successful observation writes a new snapshot; the coordinator read model computes
  `telemetry_state` from `observed_at` and the schedule. While polls succeed, the meter
  stays current past the old 15-minute event TTL.
- At reset, the provider reports a new window; the next observation replaces the old
  percentage. No frontend timer, no stale carry-forward.
- If a node goes offline, its snapshot ages into `stale`; Home must not present it as
  current. Another node observing the same principal gives the current reading.

### Failure handling

- App-server unavailable / Codex executable missing: Codex observation reports
  `unavailable`, Claude is unaffected, and Home shows a dash or the last state as
  explicitly stale, never 0 %.
- RPC timeout: count as a failed observation; the request-scoped timeout leaves the
  shared client alive.
- Invalid or partial limits: persist partial/unavailable telemetry with a reason; do not
  overwrite the last good authoritative snapshot.
- Backoff / circuit: keep the loop simple (fixed interval, isolated try/except). Do not
  add a permanent latch; a later successful observation clears the failure state.

### Rollout and rollback

- Add a Codex observation flag (for example `CODEX_QUOTA_OBSERVE`, default OFF until
  verified on the worker). Extend the existing `WORKER_QUOTA_OBSERVE` override so an
  operator can enable both providers together if desired.
- Controller ingest may accept Codex immediately; with no observations it simply stays
  unsupported/unavailable.
- Deploy order: merge code, deploy the controller (gateway + task-server rebuild), then
  restart the worker only when the operator approves (worker restart is operator-gated).
  Until the worker restarts, the existing event fallback keeps Home working during use.
- Rollback: turn the flag off. No database migration and no stored-format change; the
  event fallback remains intact.
- The read model must tolerate both paths simultaneously during rollout.

### Observability

- `adapter_status` is the operator surface: Codex `ready` / `unavailable` / `unsupported`,
  `last_checked_at`, reason, adapter version.
- `coordinator_events` records `quota.worker_observation_ingested` and
  `quota.worker_observation_error` with provider, node and reason.
- Worker logs one structured event per observation outcome (node, duration, reason) and
  never logs raw limits or account data.
- Existing `/api/quota-windows` bounds and the four read slots stay unchanged.

## Alternatives considered

| Alternative | Why not |
|---|---|
| Raise or remove the 15-minute TTL in `codex_usage()` | Stale percentages survive resets; still no source when Codex is idle. |
| Have the app-server emit a synthetic `model.session_usage` event on startup/update | Pollutes turn analytics, needs fake invocation/session identity, and keeps the event-scrape abstraction as the source of truth. |
| Controller polls workers for Codex limits | Adds reverse authentication/liveness and a new failure surface; the established pattern is harness-side observation with a push to the controller. |
| Derive quota from context-window token counters | Context fill is not plan quota. Already explicitly separated in the UI. |
| Rely only on `account/rateLimits/updated` | The notification is not guaranteed while idle; a scheduled metadata read is the reliable source. |

## Implementation plan

1. **Contract and fixtures.** Add a sanitized Codex rate-limit fixture and unit tests
   for the normalized shape. No provider calls.
2. **Worker read.** Add `read_rate_limits()` to the app-server client and
   `read_account_rate_limits()` to `CodexBackend`. Prove it starts no turn and is
   request-scoped.
3. **Worker observation.** Split the quota loop into provider observers; add the Codex
   observer, flag, interval, and error isolation. Extend worker config enablement.
4. **Controller ingest.** Add the Codex payload field, the
   `CodexRateLimitsQuotaAdapter`, and the codex branch in ingest. Persist to the existing
   store; no migration.
5. **Read model and UI.** Let coordinator `window_states` win over `observed_usage`;
   keep the fallback for providers without state. Verify 5 h / 7 d labels from the
   window durations.
6. **Rollout.** Deploy controller, enable flag on one worker, restart the worker with
   operator approval, verify with no Codex turns, then enable the rest.

Files expected to change:

| Area | File |
|---|---|
| App-server RPC | `src/backends/codex_app_server.py` |
| Codex backend | `src/backends/codex_native.py` |
| Worker config / loop | `src/worker/config.py`, `src/worker/agent.py` |
| Observation schema | `src/control/task_server.py` |
| Quota adapter / ingest | `src/services/quota_window_coordinator.py` |
| Config knobs | `config/settings.py` |
| Home read model | `web/src/lib/homeUsage.ts`, `web/src/screens/HomeScreen.tsx` (only if stale rendering changes) |
| Fallback / docs | `src/control/home_status.py`, `docs/frontend/SCREENS_AND_COMPONENTS.md`, `docs/backend/QUOTA_WINDOW_COORDINATOR_PHASE1.md`, `docs/backend/CODEX_APP_SERVER_ADAPTER_CONVERGENCE.md` |

## Test plan (targeted only)

Do not run the full or e2e suite. Do not run a paid provider turn.

- `tests/test_codex_app_server.py`: read returns the allowlisted shape; timeout is
  request-scoped; `account/rateLimits/updated` still refreshes the cache; model-scoped
  / invalid limits are rejected.
- `tests/test_codex_native.py`: `read_account_rate_limits()` starts no turn, emits no
  session telemetry, and fails explicitly when the runtime is unavailable.
- `tests/test_quota_window_coordinator.py`: Codex adapter maps 300/10080 to 5 h/7 d;
  authoritative/partial/unavailable classification; stale reset; ingest accepts Codex
  and a Codex error does not overwrite the last good snapshots.
- `tests/test_control_api.py`: `/api/quota-windows` exposes Codex `window_states`;
  existing auth and read bounds unchanged.
- `tests/test_home_status.py`: the event fallback keeps its documented TTL for timeline
  use.
- `web/src/lib/homeUsage.test.ts`: coordinator state wins over event observations; a
  provider with no state still uses the fallback; unknown renders as a dash, not 0.
- `web/src/screens/HomeScreen.test.tsx`: Codex 5 h / 7 d meters render after no turns.

Representative commands:

```bash
pytest tests/test_codex_app_server.py tests/test_codex_native.py \
  tests/test_quota_window_coordinator.py tests/test_control_api.py \
  tests/test_home_status.py
pnpm --dir web test -- homeUsage HomeScreen
```

## Acceptance criteria

1. With no Codex turn for more than 15 minutes and at least one observation cycle, Home
   still shows Codex 5 h / 7 d percentages from the coordinator.
2. `adapter_status` for Codex is `ready` with a recent `last_checked_at`.
3. No new `model.session_usage` rows and no model invocation are required to keep the
   meter current.
4. A provider-reported reset is reflected within one observation interval.
5. Two nodes observing the same account produce one honest meter; two accounts do not
   merge; observations are never summed.
6. Provider unavailable or auth mode without rate limits renders a dash/explicit
   unavailable state, never 0 %.
7. Claude observation and display are unchanged.
8. The feature can be disabled without a migration or data repair, and the event
   fallback still works.

## Open questions

- Does `account/rateLimits/read` return usable limits for every auth mode (ChatGPT
  subscription vs. API-key/billing)? If not, that must map to `unsupported`, not zero.
- Is `WindowSemantics.ANCHORED` provable for Codex from observed reset history, or should
  it remain `UNKNOWN`? Start unknown; promote only with evidence.
- Do we want to warm/spend Codex windows later? Not in this design. The adapter
  deliberately has no `activate()`.
- If one worker serves multiple Codex accounts via different `CODEX_HOME` roots, the
  current worker model already assumes one account per carrier. Document that limit;
  use a principal key when the deployment changes.
