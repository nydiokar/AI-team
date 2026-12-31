```yaml
job_id: AGENT_121_UNIFIED_QUOTA_SUBSYSTEM
created_at: "2026-12-01T11:44:38.659658+00:00"        # CANONICAL — set once at dispatch, never derive again
status: done              # ready | active | blocked | done | dead
owner: Codex
depends_on: []
results_ref: "DISPATCH_LOG.md#A121"             # -> DISPATCH_LOG.md section with the verdict prose
evidence: [".ai/dispatch/evidence/A121_PRODUCTION_ACCEPTANCE.json"]                  # artifact paths that PROVE it ran (checked to exist)
updated_at: "2026-12-08T00:20:14.831344+00:00"
```

# A121 — Unified quota subsystem

**Design:** [Unified quota subsystem specification](../../docs/UNIFIED_QUOTA_SUBSYSTEM_SPEC.md), revised contract.  
**Issue:** [#328](https://github.com/nydiokar/AI-team/issues/328).  
**Owner:** Codex. **Level:** 3.

## Problem and objective

Quota control is split across controller and worker execution paths; current prewarm budgets and circuits are not durable and incomplete telemetry can lead to incorrect activation. Deliver one controller-owned, provider-agnostic observe → decide → activate → observe → verify lifecycle with operational Claude and Codex adapters.

## Scope and requirements

- Establish current telemetry and runtime baseline and acceptance tests, including regressions for existing defects.
- Centralize revisioned policy, scheduling, persistence and execution authority in existing infrastructure. Support independent observation and prewarm switches, configured principal and worker binding, durable budgets and circuits, atomic admission, deduplication, revision fencing and restart recovery.
- Reuse the Claude isolated turn and implement an isolated bounded Codex turn through its existing runtime. Verify provider outcomes honestly from fresh quota evidence; ambiguous submissions remain uncertain.
- Preserve existing telemetry and controls, migrate existing settings with conflict detection, and retire both legacy execution paths together. Avoid new autonomous queues or provider branches in shared orchestration.
- Add a durable bounded production watcher for five expected cycles per enabled provider, using persisted evidence, with deadline and exactly-once final admin Telegram verdict; it must never initiate activations.

## Acceptance and deployment

- Exercise configuration → scheduler → managed worker → adapter → observation → status with deterministic integration tests, including independent switches, incomplete/malformed/stale telemetry, concurrent ticks, revision races, outages, uncertain submissions, restarts, persisted limits and cutover.
- Verify real runtimes and telemetry without claiming an unobserved reset as success. Independently review, pass required CI, merge and deploy; verify running configuration and telemetry.
- Activate the watcher and distinguish implementation completion from the later production acceptance verdict. Never mark acceptance passed without five cycles of evidence.
- Do not enable live flags silently or restart workers without explicit authorization. Do not fabricate capabilities, cost, verification or success. Preserve unrelated work and existing quota history.

## Milestone

- 2026-12-01: Job created and claimed. Baseline, implementation and production acceptance pending.

## Trail / evidence

Baseline on 2026-12-01: live health reports build `8f47839`; unauthenticated quota API returns 401. The checkout-local quota DB is not proven to be the deployed store: read-only inspection found latest Claude five-hour snapshot 2026-11-15 and Codex unsupported snapshot 2026-11-18; do not treat these as live telemetry. The current worker supervisor retains the running prewarmer on a flag-read error; `decide` can activate on a snapshot with no reset and its half-open branch precedes telemetry and budget checks. Codex `run_oneoff` creates a regular session and `_thread_config` reads configured MCP servers, so it alone does not establish isolation. No provider turns or service restarts were performed.

2026-12-01: Reproduced half-open circuit bypass and stale Claude failure-reason loss. Initial local regressions and guards pass 113 targeted tests; this is preliminary and not the unified implementation. The eligibility guard must move to provider adapter and be integrated with durable scheduling before release. No live verification, PR, deployment or watcher yet.

Execution and verification evidence belongs here. A58/A63 and A93 remain separate existing gates; reconcile their actual state before any live cutover.

```arch-contract
enforce: true  # holds since the work merged; policy_gate.py checks it on every pull request
scope: [src, config, scripts]
retired:
  - _quota_prewarm_supervisor_loop
  - _build_quota_prewarmer
```

### Implementation takeover, 2026-12-02

- Preserved Terra's half-open budget gate and stale evidence regression. The controller now owns provider policies, durable budgets and circuits, admission fencing, verification and the acceptance ledger in the existing quota database. The worker uses its existing poller, execution slots and durable result spool.
- The installed Codex app-server initially inherited MCP despite an empty override table. The corrected configuration disables the effective servers by name. A loopback inference fixture captured one native Responses request with zero tools, saw no configured MCP child start and verified quiescence. No paid turn was used for this runtime test.
- The live controller previously had Claude prewarm enabled. Keep the existing worker behavior during rolling deployment, then migrate after quota-capable workers are visible. Codex prewarm remains opt-in. The operator reported Claude currently lacks a paid plan. Worker promotion and live acceptance are separate gates.

### Production rollout, 2026-12-02

- PR #335 merged as `e2679b4` after 306 targeted regressions, both hosted checks and both native loopback turns passed. The hosted suites reported 3,472 passed and 3,469 passed in isolated Docker. The quota schema rehearsal preserved 38,876 snapshots and upgraded v2 to v4.
- The first production rollout verified both controller services and both existing worker connections, seven latest quota buckets, two Codex turn-telemetry windows, and the persisted acceptance row. Both workers still advertised the legacy protocol. The existing Claude flag remained enabled across rollout.
- Production lacks the optional Telegram polling package. A read-only Telegram API check authenticated the existing configured admin chat. Verdict delivery now uses that same chat through a bounded outbound call when polling is absent.

- PR #336 merged and deployed as `62383c5` on 2026-12-02. Both reviewed PRs passed their hosted checks. Final CI reported 3,473 Python tests and 3,470 in isolated Docker. The deployed gateway and task server both report `62383c5` and are healthy. Mesh schema remains 51. Quota schema is 4. Both production workers returned to service with their existing incarnations.
- Authenticated production reads confirm seven quota buckets and two Codex turn-telemetry windows. The policy route requires authentication. The persisted watcher is active and waiting for enabled provider policies. The live image's outbound notifier is ready without the polling library, and the configured admin chat authenticated with Telegram. The verdict test verified five settled cycles per provider and a single receipt through concurrent checks. Telegram delivery can remain uncertain when its response is lost.
- The quota backup is `~/ai-team-data/backups/quota-pre-a121-20261202T1008Z.db`. The deployment tag is `deploy/20261202T1024Z-62383c5`. The immediate rollback image is `ai-team:pre-62383c5`.
- Carrier cutover still requires explicitly authorized promotion of Horse and Kanebra. At 10:24 UTC Horse was idle on `0568493`. Kanebra was on `fda8115` and hosted the active A121 turn. The legacy Claude setting remains in effect during handoff. The current Claude account returned unavailable subscription quota. Codex prewarming requires an explicit bound account policy, and the live Codex read already showed an open window. No production acceptance verdict has been issued. Keep #328 open until the cutover and natural acceptance evidence are available.

### Authorized carrier rollout, 2026-12-04

- The operator authorized both carrier upgrades after drain and Codex prewarming for Kanebra's authenticated account. Claude observation is enabled under policy revision 1. Its unavailable subscription keeps Claude prewarming outside this acceptance campaign.
- Kanebra still loaded `fda8115` and hosted the active A121 turn. The supervised `ai-team-a121-kanebra.service` waits for a verified drain before one restart. It checks the new PID, incarnation, heartbeat, build and advertised account binding, then verifies a scheduled observation and acceptance enrollment.
- Horse last reported at 2026-12-03 23:24:54 UTC. Its Tailscale peer was offline, and both direct SSH and Tailscale SSH timed out. Its local workload and promotion remain unverified.
- The production watcher owns the final Telegram verdict. The persistent A121 cron companion checks the authenticated verdict every three minutes. A verified Codex PASS for Kanebra publishes the acceptance evidence, updates the dispatch and closes issue #328. A failure leaves both open. The handoff and companion logs are under `~/.local/state/ai-team-a121/`.

- Codex observation and prewarming are enabled for the authenticated Kanebra account under policy revision 1. The persisted watcher reports monitoring this single provider. The live Codex read reported an open primary window with a reset at 2026-12-04 13:32:06 UTC. The controller will wait for a quota-capable Kanebra heartbeat and normal eligibility before submitting any turn. The isolated closure rehearsal kept a pending issue open, then published proof and closed exactly once on a simulated PASS.

### Codex idle-window incident, 2026-12-06

- Production recorded zero Codex attempts before the fix. During the 2026-12-04 alert, all 16 prechecks received a 43,200-minute primary window and no weekly window. The receipt format did not retain the plan or keyed response, so the cause of the earlier provider bucket change remains unverified. A metadata-only read through Kanebra's installed Codex 0.172.0 and configured account on 2026-12-06 returned Plus and identical 300-minute and 10,080-minute buckets in both native response views.
- With valid five-hour telemetry, the 01:08 and 06:11 UTC prechecks each saw 0% and a reset five hours from the read. The existing decision kept postponing activation. Codex precheck now corroborates the moving reset with recent observations for the bound account and checks weekly headroom before admitting activation. It preserves the provider's raw resets, keeps fixed resets open and rejects a moving projection as verification. The scheduler reports specific adapter failures. The history check uses one indexed query returning at most four rows inside the existing scheduler transaction. Carrier request limits, payloads and protocol remain unchanged.
- Controller and carrier tests cover the observed failure, successful and uncertain activation receipts, an initially zero meter after successful activation, weekly exhaustion and the 30-day mismatch. The durable five-cycle verdict remains the production acceptance criterion.

## Closure

- 2026-12-07 UTC. A121 production acceptance — PASS. The controller verified and settled five Codex windows on Kanebra and recorded Telegram receipt `sent:8782`. Two further verified openings followed. Claude subscription quota was unavailable and outside this campaign. Kanebra was the sole configured quota carrier for the bound Codex account. Horse did not advertise a comparable binding and was outside the acceptance scope.
- 2026-12-08 (Europe/Vilnius). At the operator’s direction, live Codex policy revision 2 keeps account observation enabled and disables automatic activation indefinitely. Kanebra continues metadata-only observations of the five-hour and weekly windows. Native logs for prior activations showed GPT-6.2 Sol at 5,999 tokens per run. Opening an idle window through the existing adapter requires model usage, so observation-only mode meets the zero inference cost requirement. [Production evidence](evidence/A121_PRODUCTION_ACCEPTANCE.json).
