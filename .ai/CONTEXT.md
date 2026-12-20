# AI-Team Gateway — Hot Context

**Last Updated:** 2026-12-05
**Branch policy:** `main` for docs-only; `feat/<slug>` + PR + self-merge for any `src/` or config
change. Restart the **gateway** freely when deploying merged code. Never restart a worker/node-carrier
without surfacing it to the operator first.

---

## How to use this file

This is **shift notes** — a fast-orientation handoff between agents and sessions. It tells you
what is active right now, what the current focus is, and where things live. It is NOT:

- a task board (active jobs live in `.ai/dispatch/` — see below)
- a status dump (resolved work does not belong here; it lives in git + `docs/archive/`)
- a design doc (design lives in `docs/`)

**Keep it honest and trim.** When you close a job, remove it from the "Active Work" table
below — don't leave it here with a ✅. When you add a shift note, delete anything it supersedes.
If you feel the urge to write a multi-paragraph STATUS block, put it in the dispatch packet
instead and leave a one-liner here.

---

## Current Focus

**Intent-preserving, independently verified hands-off Case closure (A111).**

Current work:

**#228 delegated assignments (PR #301 merged 2026-11-23, `b87acbf`).** The jobs registration and disposition receivers
share four concurrent writes per task-server process. A disconnected waiter
retains its slot until its write finishes. The streamed body cap is 40 KiB
(160 KiB across four admitted bodies, plus decoding and connection overhead),
with a three-second read deadline and the managed SQLite five-second write-lock
budget. The Case resume receiver accepts an empty body with a one-second read
deadline and shares the four-slot turn mutation pool. Malformed inputs fail
before the write, and unavailable DBs return retryable HTTP errors. Native I/O,
ASGI transport buffers and legacy cache-heartbeat registration have no new
hard deadline. Case briefs add an indexed 64-row assignment projection to the
existing authenticated Case read, whose older recipient/history work retains
the existing thread-pool and read bounds. Migration and client capability
gates are in `docs/AUTONOMOUS_CASE_CONTINUATION_DESIGN.md` §11. New assignment
admission defaults off (`DELEGATED_ASSIGNMENTS_ENABLED`). Existing assignments
can drain with admission off. Enable only when Manager and target worker tool
surfaces are verified.


**Read-path closure (2026-10-31):** J1–J5 engineering corrections are merged and
running in **`20d6167`**, schema 48 (PRs #267–270). Failure-honest session/reason
reads, preserved intentional file-only mode, shared snapshots/cooperative SQL
cancellation and verified federation availability are shipped. Real Sessions,
Detail, Cost and System/API reads pass; browser-only failure/retry recovery passes.
**J2 natural production completion → notice/admission/execution remains unobserved**
(94 historical jobs, no eligible terminals/receipts); process death/reopen acceptance
passes in isolation. Do not manufacture a paid turn or historical replay to certify it.
Evidence, exact PR/builds and limits: [`READ_PATH_BURNDOWN.md`](../docs/backend/READ_PATH_BURNDOWN.md).

A120 transcript read bounds and deferrals (2026-11-27): four admitted reads through JSON serialization, 1,000 rows per read, and the existing ten-second cooperative SQLite VM budget. Full historical reply/file bytes and native I/O/slow-reader deadlines remain outside the bound to preserve legacy transcript recovery. New failure metadata is bounded. See the [A120 dispatch](dispatch/AGENT_120_UNIFIED_TURN_FAILURES.md).

Read-boundary deferrals: four-slot admission includes serialization for jobs,
sessions, both affiliation formats and task-server jobs/completion pages. Mixed
16-read isolated RSS/PSS and 10× cardinality measurements are in the burndown;
no absolute historical-byte/native-memory/slow-reader bound is claimed. HTTP read
snapshots have a 10-second cooperative SQLite VM budget and bounded per-lock wait,
**not** a hard native IO/Python/socket deadline; cancellation cleans thread-local
handlers/timeouts. Fallback file bytes and scalar history remain unbounded to
preserve recovery/legacy fields. Strict federation rejects old servers and needs
authority-first upgrade; unrelated legacy urllib callers retain best effort,
per-operation socket timeout and no absolute body limit. Keep authenticated
operator workload assumptions until S3 oversized-history/native/slow-reader policy
is sized for broader use. S1 pagination, S2 retirement and S4 extra indexes are
optional and not justified by present measurements. No worker restarted.

1. **A111 — dependable delegation + trustworthy acceptance.** Operator-requested staged
   dispatch: `dispatch/AGENT_111_INTENT_ALIGNED_VERIFIED_CLOSURE.md`. Start P0's failure/friction
   and writer/bypass maps, then inherit owner context automatically and enforce evidence-bound
   acceptance in existing `record_review`/`close_case`, integrate the existing Scientific Governor,
   measure quality/friction and demonstrate useful hands-off work. Execution completion stays
   separate from objective acceptance. One queue/inbox/closer; retire the activity-count gate.
   P0 source map and bounded plan recorded and independently accepted 2026-12-04. P1/P2 engineering
   merged in PR #339 on 2026-12-05 at `41defce8`; both required CI jobs pass, and the first CI run
   found worker tool leakage, spec-body limit
   mismatch and a task-rework closure regression. The working tree now grants evidence submission
   only to a Worker session holding a Case claim capability, restores task-review closure checks,
   and gives spec authoring a 3,407,872-byte pre-parse cap with one concurrent read. The seven
   pre-auth Case body pools cap raw buffering at 11.25 MiB/process; including manager/instruction
   and turn-request pools, the documented aggregate is 30,025,728 bytes (about 28.63 MiB), before
   decoded objects and ASGI overhead. Final targeted revalidation passed 245 tests; required CI
   passed (standard test job 3m48s; isolated Docker job 6m46s). Gateway/task-server are deployed on
   `218b6b4`, schema 53 (migrations 52–53), and healthy. Two nodes are online but both report a
   build mismatch; no worker was restarted. The protected-Case setting is false in both containers.
   The online backup and rollback image are recorded in the packet. A fresh independent no-edit
   code-review verdict is still pending. Model quality,
   domain labels, protected production enrollment and worker promotion retain their packet gates;
   no paid run or worker restart is authorized.

2. **System-One decision layer (TypeSafe Jev), advisory → Governor programme.** Spec
   `docs/SYSTEM_ONE_DECISION_LAYER_SPEC.md` (accepted 2026-10-05). Next: **A94** (core + replay +
   wake scorecard; Level 3; needs a read-only controller DB copy and `TYPESAFE_API_KEY` from the
   operator). Then A95 (pre-flight). A96 (bounce) is blocked on A94's measured precision. The Governor
   programme design (`.ai/context/GOVERNOR_OUTER_LOOP_V1.md` + `BOOTSTRAP_GOVERNOR_PROGRAMME_JOBS.md`,
   bootstrap not yet run) now carries the S1 slots (§37) and three design conflicts (DC-1..3) awaiting
   an owner ruling. A111 owns the bounded-Case G1/G3/G4 contract/closure subset; future programme
   jobs must consume it rather than implement another gate/reviewer. S1 does not own acceptance.


> **Finding active jobs:** `.ai/dispatch/DISPATCH_LOG.md` is the human index; run
> `.venv/bin/python scripts/dispatch/dispatch_state.py --audit` for current machine state.
> Supporting artifacts live under `evidence/`, linked from their parent job, not as new jobs.

---


### Session navigation metadata validation

The metadata mutation admits four requests through transaction settlement, each with a
1 KiB raw body cap and three-second body deadline. The managed SQLite write budget bounds
lock acquisition to five seconds. Native I/O, commit and ASGI transport buffering retain
the existing limits. Malformed input is rejected before mutation and unavailable storage
returns 503. Real inference, workload measurements and production activation remain
gated by authenticated provider access and independent review. The operating procedure
is in [Session navigation metadata](../docs/backend/SESSION_NAVIGATION_METADATA.md).

## Active Work (current priorities; registry reconciled 2026-11-26)

Only jobs that are genuinely open. Everything merged/done is in git and the dispatch packets.
Authoritative status is `scripts/dispatch/dispatch_state.py --audit`, not this table. Full remaining-job
ledger with the 2026-11-26 read-only Kanebra findings:
[issue #308](https://github.com/nydiokar/AI-team/issues/308).

| Job | Packet | Depends on | Status | What it is |
|---|---|---|---|---|
| **A117** | `AGENT_117_TELEMETRY_CONTEXT_ECONOMICS.md` | — | **active** — PR #293 merged; gateway/task-server live `05fad0a` | Context/advice, recovery lineage and SDK estimates verified; worker activation/natural acceptance remain explicit gates. |
| **A118** | `AGENT_118_OPENCODE_REPLY_RECOVERY.md` | — | **active** — issue #298; incident evidence and independent P0 review recorded | Reconstruct the reported OpenCode missing-reply incident, determine whether managed-turn ownership/correlation is structurally wrong, and repair the proven cause with end-to-end attribution and visibility regressions. |
| **A111** | `AGENT_111_INTENT_ALIGNED_VERIFIED_CLOSURE.md` | staged gates in packet | **active — P0 plan accepted; P1/P2 merged PR #339 (`41defce8`); targeted 245 tests + both required CI jobs pass; gateway/task-server live `218b6b4`, schema 53; workers mismatch and remain untouched; feature default-off** | P0–P6: failure/friction traces → inherited intent → evidence-bound closure → existing reviewer → recovery/bounds → measured quality/usability → useful hands-off proof. Coordinates A116 (A114 retired 2026-11-26 by SDK-budget abstention); held-out quality, pilots and protected production enrollment remain reserved gates. |
| **A122** | `AGENT_122_AUTONOMY_BASELINE.md` | operator starts [#352](https://github.com/nydiokar/AI-team/issues/352) | **ready** | First gate of the [minimum software autonomy programme](../docs/autonomous-agent-system/PROGRAMME.md), which consumes A111 receipts through A126. |
| **A105** | `AGENT_105_CROSS_PROCESS_TURN_SIGNAL.md` | A104 ✅ | **active** — PRs #280/#281 merged; live `7d39020`; natural acceptance pending (stale marker is this external gate, not missing engineering) | Shared bounded HTTP turn signal wakes scheduler, effects and inbox; polls remain recovery. Await three natural eligible completions ≤2s and 24h observation; no paid proof turn. |
| **A102** | `AGENT_102_UNIFY_BACKEND_PATHWAYS.md` | — | **blocked** — S2 merged + gateway live (`7c6d01a`); worker promotion and natural S3 acceptance pending | One carrier-owned `TurnControl` and natural backend operations; shims, rollout gates and dead gateway session execution removed. Worker restart needs the operator decision and drain/ancestry checks; no paid proof turn. |
| **A93** | `AGENT_93_QUOTA_DB_AUTO_PRUNING.md` | — | **blocked — live gate on Kanebra (code merged 2026-11-26)** | Bounded retention for both quota stores; 108 targeted tests green, but one real UTC-daily prune cycle on merged code is still required. Read-only Kanebra steps are in the packet; controller-side prune needs `QUOTA_COORDINATOR_ENABLED` on (A58 decision). |
| **A94** | `AGENT_94_SYSTEM_ONE_CORE_DELIVERY_SCORECARD.md` | — | ready (Level 3) | S1 core + decision log + replay baseline + advisory wake scorecard. Operator inputs: read-only controller DB copy, `TYPESAFE_API_KEY`. |
| **A95** | `AGENT_95_SYSTEM_ONE_DISPATCH_PREFLIGHT.md` | A94 | ready after A94 (Level 3) | Soft pre-flight on `dispatch_worker` (Manager can override). |
| **A96** | `AGENT_96_SYSTEM_ONE_DELIVERY_BOUNCE.md` | A94 + measured precision | blocked | Bounce a clearly-not-ready delivery instead of waking the Manager. |
| **A71** | `AGENT_71_MESH_PER_NODE_CREDENTIALS.md` | — | ready — PR #77 open/unmerged but unmergeable as-is (2025-10 lineage); implementation absent from `main`; re-port `21bb40a`+`aa180d3` recommended; worker redeploy operator-gated | Replace the single shared `WORKER_TOKEN` with gateway-issued per-node credentials bound to `node_id` on register/heartbeat/claim/result; refuse cross-node claims; stop spoofed incarnation-bump DoS. Flag-gated default OFF. Worker-side lands on surfaced redeploy (Horse). Branch preserved and registered `retained`; see the packet's 2026-12-08 re-review. |
| **A58** | `AGENT_58_QUOTA_COORDINATOR_ACTIVATION.md` | A61 | **blocked** | Activating the quota coordinator — blocked until A61's real Claude adapter is independently reviewed (A63). |
| **A63** | `AGENT_63_QUOTA_COORDINATOR_INDEPENDENT_AUDIT.md` | — | ready — no written independent verdict exists; needs owner decision | Independent audit of A61's commit — re-derive every gap claim from the tree, not from the packet. |

**Operator-gated validations still pending:**
- Job 1 live activation: `CASE_CONTINUATION_ENABLED=1` + gateway restart (runbook in `manager.md`).
- Durable-relay e2e: `DURABLE_RELAY_ENABLED=1` + marker→crash→reconcile through live gateway.
- Whole-loop hands-off: bounded autonomous run, no operator poke.

---

## Recent shift notes

**2026-12-12 — OpenCode recovery boundaries (PR #348).** Home reads admit four
requests per process through serialization. Each page has at most 25 unresolved
rows and the first page includes 10 recent outcomes, with indexed queries and a
five-second cooperative SQLite read budget. Operator actions cap bodies at 16 KiB
with four permits per route. Carrier native observations cap bodies at 64 KiB. Recovery entry retains its
16 KiB cap. Each has four body permits through response and a five-second body
read deadline, and both share the four-handler carrier recovery pool. At 100
callers, each pool admits up to four instead of materializing 100 bodies or
projections. Managed writes share the five-second lock budget. Malformed input
fails before mutation and unavailable backing stores return retryable errors.
SQLite native I/O, COMMIT, ASGI buffers and transport drain have no additional
hard deadline. Each carrier schedules one native recovery observation outside
ordinary polling. Native responses retain the existing per-read 8 MiB cap and
HTTP operation timeouts. Home retains up to 4,096 characters of partial work
from each observed turn. The original transcript remains in the private store.
A118 historical continuation ownership remains independently gated.


**2026-12-08 — repo consolidation + lifecycle guardrail.** Local `main` reconciled with
`origin/main` (`76ab8b1`); 12 merged/superseded branches deleted after content was preserved
by tags/bundle; 12 redundant or stale worktrees removed, keeping the primary checkout and the
`AI-team-worker-4f5741d` checkout that PM2 executes. All unique content is preserved by
`rescue/*`/`archive/*` tags (all pushed to `origin`) and a verified full `git bundle` at
`~/ai-team-backups/repo-consolidation-20261208/AI-team-all-20261208.bundle` (2026-12-09);
nothing was force-deleted. The `scripts/repo_lifecycle.py` + `.ai/repo_lifecycle.yaml` guard
merged as PR #343 (`cbf4b13`) and audits the remaining two branches cleanly (see
`docs/RUNBOOKS/REPO_LIFECYCLE.md`). Remaining unique-but-unlanded: A71 (PR #77) is not on
`main` and must be re-ported, not merged; `rescue/opencode-310-fence` (`fc88e8d`) is a
superseded investigation walled off from `main` (PRs #337/#338 took a different path).

**2026-11-28 — A116 audit certified (`bd651cd`, PR #321).** Explorer requests share four
loopback admission slots through socket writes, a 2-second graph-lock wait and a
20-second cooperative work budget. The socket's 10-second timeout applies to each
blocking operation. Source files and per-kind findings are bounded. Graph and
HTML payloads scale with the loaded repository and can still allocate during
serialization. Native IO and slow progress lack a cumulative hard deadline. Keep
the explorer on loopback for trusted local scopes. The archived measurements
include a 100-call test and full-source payload sample. Current gateway
`4f5741d` passes #302 read-back. [certification manifest](https://github.com/nydiokar/AI-team/blob/main/agents/skills/architecture-pathway-audit/benchmark/measurements/2026-11-28.certification.json)

**2026-11-30 — OpenCode V2 foundation verified (A119).** The shell PATH resolves
V1.18.32, and an explicit V2.4.2 binary and managed service pass authenticated GETs.
Disposable V2 tests confirm native admission identity. V2 still lacks a documented
reply-to-input identity under competing writers, including after durable log replay.
Production cutover needs that ownership proof and populated-store continuity.
The [audit](../docs/OPENCODE_V2_MIGRATION_AUDIT.md) records probe concurrency, size,
deadline and native I/O limits. A118 still owns issue #298.

**2026-12-01 — OpenCode V2 worker integration.** The worker records the exact
native admission checkpoint on the existing claim. Native recovery rechecks
token and current worker incarnation with the controller before touching the
private V2.4.2 store and uses the existing result spool. Eight admitted calls,
8 MiB HTTP bodies, 256 KiB SSE lines and a 200-message history window bound
the worker path. The controller recovery receiver admits four handlers,
caps bodies at 16 KiB and bounds body reads to five seconds. The incarnation
check adds at most one indexed node read. Native IO has socket
operation timeouts with existing carrier stall/hard-cap policy. Ambiguous
history stays held. Deploy the controller before a V2 worker. Hosted-provider
access remains the production canary gate. See the [cutover procedure](../docs/OPENCODE_V2_MIGRATION_AUDIT.md#10-worker-cutover-and-rollback).

**2026-11-23 — #301 delegated assignment delivery merged (`b87acbf`).** Explicit assignment
outcomes now reach their owning worker across process death, with a bounded authenticated Case
projection. Admission stays OFF (`DELEGATED_ASSIGNMENTS_ENABLED`); enable only after Manager and
target-worker tool surfaces are verified. Rollback gates are in
`docs/AUTONOMOUS_CASE_CONTINUATION_DESIGN.md` §11.

**2026-11-26 — A116 ledger read boundaries (PR #302, `5a04f30`).** Work detail, timeline and
roster share four synchronous read slots; Case Cost has four separate slots. Admission lasts through JSON encoding.
Roster/ledger pages are row-bounded; the older timeline event window and lineage limits
still apply. Absolute bytes for historical command, summary, metadata, objective and event
fields remain deferred to preserve old payloads. Case Cost still encodes one result per
telemetry-bearing session because the existing lifetime usage response contract returns
the complete breakdown; the DB cursor no longer materializes all raw model rows. Trust the
existing operator workload envelope until lifetime usage has a paged client contract.
The SQLite VM deadline is cooperative and the existing lock-wait budget is per lock.
Native I/O, response transport/backpressure and ASGI worker-thread queue memory have no
new hard bound. The existing authenticated decomposition receiver keeps its inherited
request body/admission limits; the review guard and DAG publication now share a transaction.


**2026-11-21 — #228 watched-job wake boundary.** The shared controller records launch
Case on new jobs from running managed turns. A current Manager can subscribe to
one of those jobs through the existing agent inbox. Legacy jobs without launch
Case are ineligible, and federated job stores need a separate provenance contract.
The two changed HTTP receivers admit four requests each through their actual DB
work. The subscription has no body and a one-second body deadline. Terminal
reports allow 32 KiB and a three-second body deadline. Both use the five-second
SQLite lock budget, which cannot bound native filesystem stalls during commit.
The shared bearer remains the trust boundary. Worker-side recovery cannot infer
an exact exit code if the worker lost its process handle before reporting it.
After a subscription is accepted, prefer a forward repair while any job watch
is active. Pre-v50 gateways would render a ready job watch as a worker completion.

**2026-11-18 — Codex quota PR #288 merged and controller-live (`8a026a2`).**
Both controllers healthy, schema 49 unchanged, both workers online; quota GET
200 and ingest rejection probes 401/422/413 pass with no injected observations.
355 targeted Python tests/24 frontend tests, production build and both PR CI
jobs pass. Worker metadata → bounded controller
ingest → existing quota store → Home; strict counters/timestamps, fixed-cadence
expiry and fresh-data precedence have offline regression coverage. Ingest admits
four actual mutations (permits survive HTTP cancellation), caps bodies at 16 KiB
and body reads at five seconds; SQLite busy wait remains five seconds. Deferred:
no hard native DB/COMMIT/Python write-lock deadline or exact native RSS bound;
four retained permits contain stalled work under the existing trusted-worker
assumption. A71 owns node/account authority. The operator-authorized Kanebra
promotion is complete. PR #299 deployed `8c05949` to both controllers. A natural
post-deploy worker sample at 20:27 UTC matched mobile Home; the API kept the
unknown account, unclassified window and unknown activity as automation blockers.
Evidence and full boundary are in `docs/CODEX_QUOTA_OBSERVATION_DESIGN.md` §5.1, §7 and §10.

**2026-11-18 — Issue #144 context/recovery economics (PR #293).**
Claude request context is separated from invocation spend; SDK USD estimates and observed
model/window survive SDK telemetry. Durable recovery snapshots/receipts link both sessions;
compaction advice at 80% has measured native/manual outcomes and honest unknowns.
Merged PR #293; gateway/task-server healthy on `05fad0a`, schema 49 unchanged.
Read-only mobile conversation/Info and API checks pass; both workers remain online.
Final review rejects legacy v3 Claude context on reads without rewriting receipts,
preserves zero buckets and cost-only compact boundaries, and prevents UI fallbacks
from reviving unknown final context. Production activation is not yet certified.
Native cumulative SDK cost is retained separately from normalized turn estimates;
unknown resumed baselines remain partial. SDK figures are not authoritative billing.
Continuation: A117 (`AGENT_117_TELEMETRY_CONTEXT_ECONOMICS.md`).
Evidence and exact limits: `docs/cost_monitoring_audit.md` §9. Natural replay reclaimed
149,915 tokens (72.4469%); no realized USD savings or calibrated threshold claim.
Four shared timeline/usage permits, bounded scalar evidence and ten-second cooperative
SQLite reads apply; existing native IO/Python/socket/history-byte deferrals remain.
Worst advertised incremental projection (500 turns × 32 boundaries + 500 tasks)
measured 9,923,724 traced Python bytes; four admitted readers imply about 40 MB for
that projection alone, excluding history, imports, native memory and socket buffers.
Worker activation requires operator authorization and a natural receipt; no worker restarted.

**2026-11-17 — Python runtime enforcement and CI timing.** Runtime package imports
reject Python <3.12 before loading service modules; workers advertise their Python
version in existing heartbeat state. CI already selects 3.12. Docker verification
adds GHA BuildKit caches for both image targets and 15 slowest-test timings while
retaining the complete credential-free offline suite. PR #296 measured 6m24s:
87s test-image build, 207s tests (3,244 passed/41 skipped), 48s worker-image build
and 29s native control smoke; no hang established. PR #297 warm test-image
build measured 32s. Total remained 6m27s because the first worker-cache export
added 47.5s; no whole-job warm-cache speedup is claimed yet. Slow-test output
exposed a false-positive offline-node test: only memory was marked offline, so the
DB-authoritative path enqueued work and waited 30s; its timeout text satisfied the
weak assertion. The test now marks the canonical DB offline, checks the exact
refusal and asserts no queued task. Actions use current Node 24 runtimes; native
Python dependencies also have a pip cache.

**2026-11-17 — Codex worker startup recovery.** Kanebra restart drained zero active
tasks; the first native `initialize` exceeded its 30s deadline and a later runtime
start succeeded. The initiating native stall is unproven: prior startup cleanup
discarded its stderr. Startup now retries that handshake once under the existing
runtime lock, only after complete teardown and before publishing the client; no
session/turn RPC is replayed. Interrupts also clean the unpublished child. Failure
logs retain exception type, PID, exit code and bounded stderr byte count, never
raw native stderr. Existing 32-request/4 MiB frame/16 MiB event-buffer bounds and
request deadlines remain; no new endpoint/DB change. Two attempts permit up to
60s handshake waiting plus existing cleanup/optional account-read budgets; no hard
native process-creation/pipe-close deadline is claimed. Operator authorized native worker promotion on 2026-11-17: Kanebra now runs
merged `3f0f27f` (PRs #296/#297) on isolated Python 3.12.16, with a new incarnation, zero active
tasks and successful Codex discovery. `.venv` now points to that runtime; the
old quota feature branch and Python 3.11 venv are retained for recovery. The
original divergent local main was preserved as `archive/main-pre-python312-20261117`;
the primary checkout is current main. Never switch its source during worker startup.
Gateway/task-server `3f0f27f` are healthy on Python 3.12.16, schema 49
unchanged. The host process scan found no Python 3.11 processes after retiring
idle external-client MCP helpers and fixing the OpenCode interpreter command.
Remote Horse interpreter verification remains pending under the Linux-only rule.
The four expired telemetry batches and pre-existing Claude prewarm failures are separate observations, not repaired by this startup patch.

**2026-11-15 — Python dependency modernization merged (PR #286, `9bbdd35`; #282 absorbed).**
Verification and rollout limits live in `DEPENDENCY_UPGRADE_REPORT.md`.
Both final CI jobs pass; production-copy Sessions/Jobs/Affiliations/Cost JSON is
identical. Promotion was completed on 2026-11-17 for the gateway, task server and Kanebra
(see the notes above); remote Horse remains unverified. The prior divergent main
and quota branch were preserved before restoring the canonical main checkout.
SDK stdout resynchronization retains
the existing 16 Mi-character per-stream limit, now checked before decoding complete
frames too; this is not a process-RSS bound (Unicode and decoded objects add memory).
Existing carrier admission/session ownership remain authoritative. A 100-session
native-process/RSS bound is deferred: that workload is not sized or certified by
this migration; keep the existing trusted-operator workload assumption. Offline
SDK protocol peers and actual MCP adapters are tested without paid model calls.

**2026-11-09 — Stop-turn cancellation correction (session `9fd6defe12e7`).**
Ledger evidence on 2026-11-08: stop 23:49:18.360 UTC → Horse control claim
23:49:36.166 → cancelled terminal 23:49:36.454. Cancellation now nudges the
claiming carrier after durable enqueue; explicit retries after a finished control
receipt get a fresh identity (pending controls still deduplicate). Claude's exact cancelled owner avoids
the generic backend-error banner. Conversation/restart reads exclude control
receipts; cancelled historical replies project honestly without rewriting evidence.
UI distinguishes requesting/stopping/unknown delivery from confirmed termination.
Boundary: stop reuses four queue-mutation permits (retained after HTTP cancellation),
128-character identity, no body read, fixed response and 15s browser deadline;
existing DB lock budgets and 2s best-effort nudge socket timeout apply. No hard
native DB/DNS/SDK termination deadline is claimed. At 100 requests four execute;
the existing unbounded session-history/file-fallback byte deferral remains under
the read-path's trusted-operator assumption. Unknown outcomes retain ownership,
polling recovers a missed nudge, and the UI permits manual retry. Stop controls retain
the existing authenticated low-rate worker-control concurrency deferral (A102).
Verification: fake-SDK/carrier/queue regressions, green PR CI, 45 frontend checks,
production build and read-only live API/mobile conversation check (three actual turns,
correct cancellation, no control receipts or browser mutation requests). Gateway and
task-server live on `49e9bd0` (PR #283), schema 49 unchanged. Rollback image:
`ai-team:pre-49e9bd0`. Worker adapter activation remains pending: both report `c2a81c2`;
Horse idle with one pooled session; kanebra hosts this coding turn. No worker restart.

**2026-11-06 — A105 merged and live (`7d39020`, PRs #280/#281).** Adversarial
corrections are included; post-merge 517 targeted tests and main CI pass. Both
controllers healthy, schema 49 unchanged, two nodes online. Real task-server →
gateway signal accepted in 18.8ms; missing auth 401, nonempty body 413. Shared
subscriptions wake scheduler/effects/inbox; polling remains recovery.
Endpoint: four empty-body readers, 1s read deadline; sender
at most ten sends/s, one pending hint, 2s socket/cleanup budget, 1KiB status line.
Native DNS execution follows asyncio resolver lifecycle and can outlive its
cancelled waiter; retain internal Docker/trusted-operator DNS assumptions until
native resolver limits are sized. No new hard DB/native IO/slow-response-client
deadline is claimed for existing consumer passes. Natural completion latency and
24h production observation remain open (zero terminals/inbox completions since
the deployment check at 2026-11-06T18:24:41Z); no paid proof turn or worker restart.

**2026-11-05 — A109/A110 final adversarial corrections shipped (PR #276, live `fd8b501`,
schema 49; initial delivery #274).** Consumed results still retire unstarted wakes; default
wake-on-completion remains. Cancelled HTTP waiters now retain their DB permit until actual
completion; consumption preserves a live lineage writer's lease until cleanup is safe.
Historical reprojection preserves canonical withdrawals and cannot poison current telemetry
or overwrite retained usage. The review found 1,560 withdrawals resurfaced by old cancelled
events; all are restored (0 mismatches), and model-request/token totals match the pre-deploy
backup exactly. A bounded v3 metadata revalidation continues normally; no repair-error flags.
Both controllers healthy, both workers online; this correction needs no worker restart.
CI, fault/race/retention regressions and a complete production-copy replay pass. No paid proof
turn or historical job consumption. Boundary: four actual result mutations even after HTTP
cancellation, 2 KiB body/five-second read deadline, bounded response and existing five-second
DB lock budget; native COMMIT stalls remain outside a hard deadline. Evidence: A109/A110.

**2026-11-05 — Session job notices + visible usage (PR #278, live `bd2d87e`, schema 49).**
Session `78ec11af39a0` exposed internal consumption audits as fake user/agent exchanges.
Existing local/federated completions now render once as system notices; internal delivery
rows stay out of ordinary activity and restart context. Usage distinguishes pending,
partial, recorded zero, unavailable and refresh errors. Claude live snapshots deduplicate
message IDs and replace the same final aggregate. Focused tests, CI and production-copy
replay pass; live read-only browser check shows six notices, no withdrawal pollution and
10,079,478 recorded tokens, explicitly partial during work. No history rewrite or migration.
Boundary: four usage-read slots, 128-character identity, constant response, shared ten-second
cooperative SQLite budget; the existing native IO/Python/socket deferral still applies.
Live delivery coalesces at most 200 invocation snapshots, with one uploader and at most
4096 message identities per invocation. **Worker activation remains operator-gated:** both
workers still report `c2a81c2`; Horse runs `task_6c1c9d9f`, and kanebra hosts this coding
session (`task_4f26b406`). No worker restarted; the idle-only activation question is pending.
Separate observed context-metric defect: the Claude adapter labels raw input inclusive-cache
although Claude counters exclude cache, yielding tiny historical context readings. Spend
SQL already source-gates cache normalization, so this does not change the verified spend
totals. Historical context normalization needs a separately scoped repair; do not infer a
valid context size from those raw-input readings.

**2026-11-03 — A102 S2 merged + gateway live (`7c6d01a`, PR #271).** Carrier-owned `TurnControl` now drives
the natural backend APIs; compatibility shims, rollout flags and dead gateway session
execution are removed. Cancellation, runtime readiness, attachment refusal and failed-turn
native identity have focused regression evidence in the packet. No DB migration or carrier
HTTP envelope change. Both controller containers are healthy on schema 48, coverage true, both nodes online.
Worker promotion and real long-turn evidence remain separate gates (see packet).
Boundary deferral: existing protocol-0 close/cancel controls bypass work slots so they can
recover a saturated worker. This retirement preserves that behavior and existing HTTP/input
limits; it adds no new global control-task memory/deadline guarantee. Keep the authenticated,
low-rate operator workload assumption until control-plane hardening sizes a separate bound.

**2026-11-02 — Dispatch reconciliation.** Supporting artifacts retain stable paths with
explicit exclusions and parent links; new artifacts belong in `dispatch/evidence/`.
Missing/malformed job-state blocks are reported as `MISSING_STATE`. A60/A88/A91 closure
evidence is reconciled; A87 closes against its shipped successors; A85/A86 are retired.
A78 is blocked on a natural provider-refusal/store comparison, with the mesh reset-metadata
limitation retained; no paid turn or worker restart is implied by registry cleanup.

**2026-10-28 — Home node activity + Codex usage.** Node cards read complete open-session
counts and three previews/state from `/api/nodes?activity=true`; managed states use ledger
truth, no 200-session UI truncation. Avatar picker is browser-local (128px JPEG; 2 MB
input). Native Codex account limits now flow into session telemetry and Home's quota read
(15-minute freshness/reset expiry); worker deployment/restart is operator-gated. Current
GPT-6 model standard API equivalents are priced with explicit Sol/Terra cached-input rates.
Boundary check: node/quota reads each allow four concurrent executions (429 otherwise),
run off the event loop, cap session previews and Codex telemetry reads (2000 × 16 KiB),
validate query/input and native counters, and return 503 for unavailable SQLite reads.
At 100 calls only four reads per surface execute; Codex read buffers are bounded to about
128 MiB aggregate before Python overhead. Client deadline 15s; SQLite existing busy timeout
bounds lock waits. **Deferred:** no server statement-execution deadline on these read-only
queries; actual live-DB combined read measured 8.62ms/42.7 KiB peak on 2026-10-28. Revisit
SQLite progress-handler cancellation if node/session scale materially increases. No migration,
new provider polling, credential reads, or worker restart is part of gateway deployment.
See `docs/frontend/SCREENS_AND_COMPONENTS.md` for picture controls and usage semantics.


**2026-10-26 — Cost dashboard shipped (PR #256, live `29d3157`).** Responsive daily spend/token history, model/project allocation, token composition, CSV export and accessible case-lifetime drilldowns; reviewed concept: `docs/COST_ANALYTICS_DESIGN.md`. Fixed aggregate coverage double-counting and rounded “fully priced” labels. Verified 82 targeted frontend tests, 25 backend cost tests, 9 offline browser scenarios, green CI, independent adversarial review and the production UI/API reconciliation. Schema remains 46; workers were not restarted. Existing API row limits are disclosed in the UI.

**2026-10-26 — Claude login recovery (PR #255 merged; gateway/UI live `6de65ad`, schema unchanged at 46).** Account panels detach without canceling the worker login; the tab remembers only the login ID (ten-minute bound), replays bounded worker output on reopen, and retries transient polling failures. Same-provider worker starts reattach instead of rejecting. Gateway errors preserve only allowlisted worker reasons and log node/backend/action without codes, URLs or credentials. Session chat shares Home's account status and `/login` opens the exact carrier's account panel without an agent turn; the CLI's exact synthetic signed-out refusal is an `auth` failure, never salvaged progress. Boundary review: existing eight-request gateway/worker bounds, one login/node, two status processes, 64 KiB output, 4 KiB input, 8 KiB bodies, read/RPC timeouts and ten-minute process-group cleanup remain; no new endpoint or DB store. Live mobile browser verified Kanebra signed-out state and `/login` opening its session carrier panel without any POST/agent turn. Focused Python/UI tests and a mocked mobile disconnect→reopen→reload→code→verified-sign-in flow pass. Worker restart is authorized by the operator on 2026-10-26; wait for active Kanebra turns, including the caller hosted by this worker, before promotion. Account status checks use bounded per-key locks instead of hash stripes so an unreachable node cannot delay a healthy node; cached observations do not wait for a forced refresh. Locks are released after their final waiter; both cache and lock map cap at 256, with the existing eight-request route limit unchanged. The deployment skill now requires workload/ancestry evidence and reuses existing authorization (`scripts/worker_context.py`). Auth failures close the rejected SDK client so retry after login starts a fresh CLI with the native conversation retained. The supervised idle handoff will record its outcome in `~/ai-team-data/deployments/kanebra-login-restart-20261026.json`; do not call it live before that result is verified. Browser authorization/code completion remains operator-owned.

**2026-10-25 — Home backend/node UX and cached account checks.** Home shows overall 5h/7d
usage inline (scoped weekly limits remain in System), and node workload/capacity without backend
logos. Account status uses TanStack Query + a bounded gateway memory cache (300s known / 30s
unavailable; 256 entries; 8 gateway requests; 4 UI reads; 5s lock wait + existing worker RPC
socket timeout). No new DB writes: quotas remain in `quota_windows.db`, credentials on workers.
`checked_at` is an observation; `login_verified_at` only records logins this gateway observed
and is lost on gateway restart/eviction. No historical login date is inferred. Existing 8 KiB
body guard, strict input/response validation, and structured per-request worker failures apply.


**2026-10-23 — Remote Claude Code login handoff (built on `feat/remote-claude-login`; activation pending).** System → node details now has a node-scoped `claude auth login` PTY relay, including URL/code handoff and a post-login `claude auth status` check. Worker bound: one login, 10-minute timeout, 64 KiB output, 4 KiB input, 8 concurrent HTTP requests, 8 KiB request body, 2-second read timeout; authenticated by the mesh token on the worker and dashboard auth in the app. Focused fake-CLI/loopback tests and `pnpm --dir web build` pass; no paid login attempted. **Not yet live:** the worker restart in the operator’s 2026-10-23 log predates this code; after merge, deploy gateway + worker and test on the logged-out node. The local `127.0.0.1:9003/health` probe could not connect from this checkout, so live gateway state remains unverified.

**2026-10-22 — Operational DB backups: daily, on-host only (off-host target still OPEN).**
`scripts/backup/backup_dbs.sh` (cron `17 4 * * *`, tag `aiteam-db-backup`) snapshots `mesh.db` + `quota_windows.db`
via `VACUUM INTO` → `integrity_check` → zstd → SHA256SUMS into `~/ai-team-backups/db/snapshots/<UTC stamp>/`
(30 daily kept; ~57 MB/run, ~6 s, raw copy staged in /dev/shm). `--pin <label>` → `archive/` (never pruned); pinned `20261022T184657Z-pre-quota-prune` before the quota prune. `LATEST` = newest fully-good run; failures → journal tag
`aiteam-backup` + `backup.log`. **Same physical disk as the live DBs** — protects against bad writes/migrations/
corruption, NOT disk loss. Deferred until the operator picks the off-host target: sync `snapshots/` as-is and
alert when `LATEST` is older than ~26 h. Worker-local store (`state/quota_windows.db`, kanebra PM2) has its own job (cron `27 4`, → `~/ai-team-backups/worker-kanebra/`, pinned `20261022T220144Z-pre-quota-prune`); `quota_archive.db` is picked up automatically once A93 creates it. **Horse's store is NOT backed up.** Ad-hoc pre-deploy copies in `~/ai-team-data/backups/` are separate and unpruned.

**2026-10-09 — A104 done: the agent inbox is the ONLY answer to "what is waiting for this agent".**
Completions are addressed to the session that REQUESTED the work (`mesh_tasks.sender_session_id`), written in the
child's terminal txn, delivered as one wake, acked by the wake's completion or a tagged review; bounded (5 attempts,
then dead + alert). Read it via `db.pending_for()` only — `tests/test_a104_single_pending_source.py` fails the build if a
second pathway (wait-group ledger, A84 outbox, `cont:` tokens, oldest-N event folds, role addressing) returns.
`CASE_COMPLETION_OUTBOX_ENABLED` is retired. Horse Managers may send a stale `SESSION_ID` (SDK env filter, A102
follow-up); the gateway validates it and audits `inbox.requester_unresolved`. Tests: run multi-file sets with `-n 4`
(DB template + xdist: wide set 8m → 3m; CI 5m43s → 2m38s).

**2026-10-05 — System-One (TypeSafe Jev) decision layer specified and dispatched; tied into the Governor programme.**
Owner decision after a 3-round analysis (30+ candidates scored on impact / fit / ground truth /
doability / safety / non-Jev-alternative). The full reasoning record is in
`docs/SYSTEM_ONE_DECISION_LAYER_SPEC.md` §2.
- **Bet:** one thin S1 core (httpx client, pure "batteries", one `system_one_decisions` table,
  fail-open, pinned `jev-1.13.0`) on the two existing choke points: `_render_wake_turn` (both wake
  producers) and `dispatch_worker`.
- **Moves:** A94 scorecard in the wake (advisory, A/B by case hash), then A95 soft pre-flight, then A96
  bounce (blocked until replay precision ≥ 0.90 on ≥ 100 Manager verdicts).
- **Baseline first:** a replay over a read-only DB copy measures AUROC against historical `review.*`
  verdicts before anything ships.
- **Governor programme:** the Governor files in `.ai/context/` were committed as the bootstrap's input
  and annotated `[S1]`: §10.3 materiality, §15.3/§34 adversary trigger, §17 semantic guards, §26
  metrics, §37 addendum. Three design conflicts need an owner ruling:
  - **DC-1:** S1 checks vs "no inference while waiting";
  - **DC-2:** calibrated vs deterministic guards;
  - **DC-3:** no project-domain content to the Jev API until ruled.
- **Rejected on purpose:** Jev for error classification (real bug → A97 code fix), model selection
  (contract forbids), session hygiene, Telegram intent, tool gates, skill routing (only 3 skills).

**2026-10-02 — A82 Stage 8a (cutover) SUBMITTED — deploy runbook (do NOT deploy before R1).**
Order: (1) **R1, operator-gated:** on this host and `Horse`: `.venv/bin/pip install -c constraints.txt -e .` (psutil), set `WORKER_MANAGED_TURNS=1` in the worker env, restart the worker (`kanebra-worker` PM2; Horse). (2) Controller `.env` (not `compose.yaml`): `MESH_LOCAL_CARRIER_NODE_ID=kanebra-worker` (= the local daemon's `WORKER_NODE_ID`). (3) Pre-checks on a read-only copy of `mesh.db` (below). (4) `sqlite3 mesh.db ".backup <backup>"`; keep the R0 image. (5) Merge 8a, rebuild, recreate gateway + task server (migration 43 applies at the first DB open, one txn: **~5 s on the Pi, fsync-bound** — on a live-DB copy the statements take ~0.14 s and the WAL COMMIT ~4.5 s, MeshDB open+migrate 5.6 s; the other process waits on the 15 s busy timeout). (6) Verify: `SELECT MAX(version) FROM schema_version` = 43; `SELECT COUNT(*) FROM sessions WHERE turn_queue_enrolled = 0` = 0; `curl http://127.0.0.1:9003/health` → `turn_queue.coverage_ok == true` (if false: `GET /api/turn-queue/coverage` with the dashboard token lists the uncovered (carrier, backend) pairs); no `event=managed_carrier_missing` in the gateway log; one web + one Telegram turn complete and notify.
Pre-check SQL (`<host>` = hostname inside the gateway container, `<local>` = `MESH_LOCAL_CARRIER_NODE_ID`):
```sql
-- drain: protocol-0 session execution still open (pending ⇒ failed by migration 43 as legacy_execution_retired; claimed/running ⇒ delays that session's managed head until terminal)
SELECT status, action, COUNT(*) FROM mesh_tasks WHERE COALESCE(queue_protocol, 0) = 0 AND COALESCE(session_id, '') != '' AND action IN ('create_session', 'resume_session', 'compact_session') AND status IN ('pending', 'claimed', 'running') GROUP BY status, action;
-- capability: every worker re-registered (R1) with managed backends, online
SELECT node_id, status, last_heartbeat, incarnation_id, managed_backends FROM nodes ORDER BY node_id;
-- coverage: (carrier, backend) of open sessions no registered managed carrier covers — expect no rows
WITH routes AS (SELECT CASE WHEN COALESCE(machine_id, '') IN ('', '<host>') THEN '<local>' ELSE machine_id END AS carrier, backend, COUNT(*) AS sessions FROM sessions WHERE COALESCE(status, '') != 'closed' AND backend != 'opencode' GROUP BY 1, 2)
SELECT r.carrier, r.backend, r.sessions FROM routes r WHERE NOT EXISTS (SELECT 1 FROM nodes n, json_each(n.managed_backends) j WHERE n.node_id = r.carrier AND j.value = r.backend);
-- retired: open OpenCode CLI sessions (readable/closable; turns refused 410) — tell their owners to start opencode-server sessions
SELECT session_id, status, machine_id, updated_at FROM sessions WHERE backend = 'opencode' AND COALESCE(status, '') != 'closed';
```

**2026-10-02 — A82 Stage 8a READY, MERGE HELD: PR #185 (`feat/a82-stage8a` @ `0b34905`) reviewed ACCEPT + CI green. DO NOT MERGE OR DEPLOY before R1.**
Merging puts the cutover on `main`; any routine gateway redeploy would then make every session turn 503 until workers run managed turns. Order: (1) R1 — operator restarts `ai-team-worker` (this host, `kanebra-worker`) and the Horse worker after `git pull --ff-only && .venv/bin/pip install -c constraints.txt -e .` with `WORKER_MANAGED_TURNS=1`; set `MESH_LOCAL_CARRIER_NODE_ID=kanebra-worker` in the controller `.env`; (2) verify nodes advertise `managed_backends`; (3) pre-check SQL (packet runbook), backup, merge #185, rebuild controller (migration 43 ≈5 s on the Pi, fsync-bound); (4) verify schema 43, `/health` `turn_queue.coverage_ok=true`, real turns on Claude/Codex/opencode-server. Rollback: `ai-team:pre-a82`-era images run on schema 43; never pre-A82 main with protocol-1 rows. Operator defaults pending confirmation: no-carrier single-box refuses session turns (`_REFUSE_SESSION_TURNS_WITHOUT_MESH`); offline registered carrier queues (`_QUEUE_TURNS_FOR_OFFLINE_CARRIER`). OpenCode CLI retired (operator decision).

**2026-10-02 — A84 slice 1 MERGED + DEPLOYED (PR #184 `06f3f69`, schema 42): managed-turn completion effects consumer.**
Closes A82 final-review F1: managed completions now persist the full result envelope + `effects_state='pending'` in the terminal txn; a gateway loop (3 s, DB-discovered, cross-process safe) runs history/summary/telemetry reconcile/Case `task.finished` then notify with a CAS fence (at-most-once send, bounded retries, transient DB errors not counted, 4 s stop grace + compose `stop_grace_period: 30s`). Compaction stays silent (legacy parity). Never-ran turns get a telemetry-only effect so `llm_turns` close. Two review rounds, ACCEPT. Open for Stage 8a: session badge not set from a managed result (failed turn won't show needs-attention); no operator surface for `effects_state='failed'` beyond DB/log; Case-outbox part of A84 (carry (o)) still open.

**2026-10-02 — A82 R0 MERGED + DEPLOYED (PR #182 `e6838f6`); gateway lock self-kill fixed (PR #183 `888cecb`).**
Controller rebuilt twice; migrations 34–41 applied (schema 41), 0 sessions enrolled, all new flags OFF; both workers (`kanebra-worker`, `Horse`) heartbeating on the new controller; legacy turns flowing. **Incident:** first recreate restart-looped (exit 143): stale `logs/gateway.lock` named the new process's own recycled pid → `_GatewayInstanceLock` terminated itself every start. Recovered by removing the stale lock; PR #183 makes own-pid/parent-pid locks stale-by-definition. **Workers NOT restarted** (still pre-A82 code in memory; on-disk checkout is now A82 main): restart is operator-gated and activates psutil's `reap_stale_worker_children` + needs `pip install -c constraints.txt -e .` for psutil. Next: A84-scope managed-completion consumer, then Stage 8 (see A82 row).

**2026-10-02 — A88 DB authority: MERGED (PR #180, `684b506`) + controller rebuilt. Worker restart PENDING (operator).**
The native worker read controller flags (`QUOTA_PREWARM`/`MANAGER_ROLE`/`MANAGER_TOOLS`/`DURABLE_RELAY`)
and did Manager boot-reconcile against its own stale `~/dev/AI-team/state/mesh.db` (frozen 2026-09-24),
so `/api/flags` toggles never reached it. Now: workers read controller state over the task-server
(`/control/runtime-flags`, `/control/cases/{id}/boot-reconcile`) and never open a mesh.db.
Controller containers rebuilt on `684b506` (rollback image `ai-team:pre-a88`); route verified (401
without token, 14 live flags with the worker token). **Not yet live on the worker** — it still runs
old code until `pm2 restart ai-team-worker` (operator-gated). Then follow `docs/backend/DATABASE_AUTHORITY.md`
§6 steps 4-5 (verify no `mesh.db` fd, `controller_flags_refreshed` in logs; move the old file aside).
Pre-retirement report: `scripts/db_authority_report.py` → exit 5 with the 3 classified rows (expected).
Follow-up **A93**: worker `quota_windows.db` (120 MB) is never pruned; `coordinator_events` unbounded on
both sides. A82 merge must keep the `_controller_state_ready()` gate over managed claims too (doc §8).

**2026-09-27 — Prewarm circuit was a one-way latch → window warming had been DEAD since 04:12Z. Fixed (PR #172, MERGED to main). Deploy = worker restart, OPERATOR-GATED.**
Operator reported starting on a **cold, un-ticking** 5h window. Root-caused from the LIVE worker
(`ai-team-worker` PM2, exec cwd `/home/cifran/dev/AI-team`, running merged PR #168/#169 code, flag
`QUOTA_PREWARM_ENABLED=1`): the prewarmer *was* running, then its consecutive-failure circuit
**latched OPEN at 2026-09-27T04:12Z and never recovers** (`skip_circuit_open` every 60s since). Two
defects: (1) the circuit was a permanent latch — only a worker restart cleared it; (2)
`consecutive_failures` reset only on our own verified activation, not when an **open window is
observed** — so 3 failures spread over 5.5h (22:32→04:12), *with a healthy open window seen at 22:46
in between*, still tripped the breaker. Matches the operator's "logged out" hunch: the 03:12/04:12
fast `outcome=failed` turns look like a transient auth/network blip that should back off, not kill
warming forever. **Fix:** a transient circuit now self-heals (cooldown → one half-open trial →
close on success / doubled-capped backoff on failure); an observed open window clears the tally +
transient circuit; `cost_exceeded`/`anchor_drift` stay latched by design (spec §13/§18). Knobs
`QUOTA_PREWARM_CIRCUIT_COOLDOWN_SEC`/`_MAX_SEC` (3600/21600). 9 new tests; prewarmer (28) +
coordinator (43) green. **NOT YET DEPLOYED:** warming runs worker-side; activating the fix (and
clearing the currently-stuck in-memory circuit) needs a `pm2 restart ai-team-worker` — a
node-carrier restart, **operator-gated**, and the worker is currently busy (live session +
task_9ecc06d8). Surfaced to operator; not done. Once restarted on main, warming self-heals and
keeps ticking without further restarts. (Gateway restart does nothing here — the Docker controller
is ingest-only and correctly runs no prewarmer.)

**2026-09-25 — Docker migration regressions fixed. PRs #162/#163 MERGED; gateway + task-server recreated on `76a25a9`.**
**UID:** containers dropped to hardcoded uid 10001, host repos are uid 1000 → workers could read but never write
(proven live: 10001 `Permission denied`, 1000 OK). Entrypoint now drops to the owner of the mounted `/app/state`
(never root; fallback 10001; `APP_UID`/`APP_GID` override) — no `.env` edit needed, ownership of
`~/ai-team-data` decides. `controller/` chowned to 1000 → gateway/task-server run as uid 1000.
`workers/kanebra-worker/` chowned to 1000 and the worker recreated (operator-approved) → runs as uid 1000.
**PROVEN via the gateway:** `POST /api/sessions` (claude/haiku, node `kanebra-worker`) + `/api/instructions` → worker
created a file and committed `f40fe06` in a scratch repo; host `git log` + file owner `cifran` confirm. Horse needs the
same chown + recreate if it runs Docker.
**Phantom nodes:** task server registered `socket.gethostname()` (container id) as a gateway self-node; now only when
`local_execution_enabled` (compose sets it false on task-server too). Deleted phantom `e8d0cac9b780` and stale
PM2-era `kanebra` (online in DB since 2026-09-24 22:27Z — nothing marks rows offline that the restarted
registry never loaded). **Deferred:** load the node registry from mesh.db on task-server start so stale rows age
out and a restart doesn't cause a 404/re-register storm. **Banner:** `~/scripts/aiteam-healthcheck.sh` (cron, source
now in `~/dev/server-ops` `e0421cc`, no remote) probed PM2 and wrote to the old repo `state/mesh.db`; now probes
Docker container state and the live `~/ai-team-data/controller/state/mesh.db`. Stale alert #6 resolved.
Branch `feat/docker-production-bundle` (+ its worktree) deleted: identical Docker content, its "deletions" were a stale base.

**2026-09-19 — CI green again; deps locked + upgraded; token injection restored for trusted requests. PRs #154–#159 MERGED + DEPLOYED.**
CI had been red since #150: prod `.venv` sat on fastapi 0.115 (pyproject `>=` only; `pip install -e` never upgrades) while
CI pulled 0.141, which returns 401 not 403 for a missing bearer. **#154** — `_require_auth` owns the missing-token 401
(`auto_error=False`); `constraints.txt` pins the exact stack, CI installs `-c constraints.txt`. **#155** — upgraded to
fastapi 0.141.1 / starlette 1.6.0 / uvicorn 0.53 + all minor bumps; prod venv reinstalled from the lock, strays removed
(`e`, `httpx2`, `httpcore2`, `truststore`). **Held back on purpose (own PRs):** `claude-agent-sdk` 0.2.110 (latest
0.2.157), `mcp` 1.28 (2.x is major), `watchdog`/`python-dotenv` (exact pins). The local `ai-team-worker` shares `.venv`
and was NOT restarted — it runs the old in-memory versions until its next restart (operator's call).
**#156/#157/#158** supersede #150's "never inject": `/` injects the token only when Host is `*.ts.net` /
CONTROL_API_HOST / a tailnet IP literal (blocks DNS rebinding) AND the peer is a REMOTE tailnet device — loopback and
any of this host's own addresses are never trusted (#158: other host-networked services on the
same box share loopback; `tailscale serve` still works because uvicorn swaps in the remote IP from X-Forwarded-For).
Residual (accepted): a local process forging X-Forwarded-For over loopback. Index pages send X-Frame-Options: DENY;
injected page is `no-store`. Your devices need no pairing; `#token=` + TokenGate remain the fallback. The
"DEPLOY PENDING" item below is done. Known pre-existing flake on the Pi: `test_push_notifications.py::
test_fanout_disables_gone_and_records_timeout` (wall-clock < 0.9s; ~1.04s on this host, passes on CI).

**2026-09-18 (night) — Disk I/O proven as the slowness root; token-in-HTML removed; app metrics added. PRs #150 + #151 MERGED, NOT DEPLOYED.**
Evidence: host is a Pi on a USB spinning disk (TOSHIBA MK3275GSX, ~90 IOPS ceiling) shared with the unrelated
`sova` docker stack. `sova-backend` was crash-looping (23 restarts on 09-18, all exit 134 = V8 heap OOM), each
cold start saturating the disk. Stopping it (23:42 EEST): load 8–9→~1, iowait 46–78%→~1%, `sda` util 97%→3–10%,
>1s requests 51/h→0 (10-min window only — confirm with the new metrics). A second disk is planned by the operator.
**#150** — `GET /` no longer injects `window.__DASHBOARD_TOKEN__` (any tailnet peer/crawler got the full API token;
identity headers unusable: all nodes are tagged). Pair a device via `/#token=<token>` or the TokenGate; compare is
constant-time. **#151** — `src/control/app_metrics.py`: route-template request histograms, loop lag, /proc host
sampling → `GET /api/metrics/system` + `logs/metrics.ndjson` (1 rollup/min, ≤4 MB/day, no DB).
**DEPLOY PENDING (operator decides):** `cd web && pnpm build` (web/dist is gitignored; needed for `#token=` pairing)
then `pm2 restart ai-team-gateway`. After it every device sees the TokenGate once. Optional: rotate DASHBOARD_TOKEN
(it was served to every fetcher until now). Deferred: task-server loop lag (own thread) is not probed; no browser-side timing.
**#153** adds `GET /api/metrics/health` (verdict: host disk/memory/thermal/cpu outranks app event-loop/slow-route) + `HostHealthBanner` (only when not ok). `APP_METRICS_ENABLED` registered in the orchestrator flag list + `_MANAGED_ENV_KEYS` (#152); `.env.example` not checked.

**2026-09-18 — Persistent slowness root-caused to the Wake-Dispatcher polling the DB on the
event loop; 2 PRs merged (#145, #147). NOT yet deployed.**
Live evidence (09-17/18): `event=embedded_event_loop_stalled elapsed_ms=5000–9684` ×15 +
recurring faulthandler dumps. The dump proved the gateway MAIN loop running synchronous
SQLite inline: `_wake_dispatcher_loop → _continue_case_once → compute_continuation_tick →
list_flow_events`, and elsewhere `_handle_quota_paused_case → quota_window_state`. It scanned
ALL open Cases every 30s, re-reading each Case's ≤500-row event log + a provider-global quota
snapshot PER CASE — O(cases×events) blocking work whether or not anything changed. One process
⇒ GIL starvation tripped the embedded task-server's stall watchdog and stalled every HTTP path.
**#145** (`a6b7c7b`) offloads the reads to `asyncio.to_thread`; **#147** (`a750c7e`) makes the
tick event-driven: `MeshDB.max_flow_event_ids()` (one batched, index-served watermark) lets an
unchanged Case skip its read+recompute; quota state computed once/tick not once/Case; reuse the
`list_open_cases` row instead of a redundant `get_flow_run`. Behaviour-preserving; 114 tests
green. **DEPLOY PENDING:** main checkout was on a concurrent agent's branch with uncommitted WIP
— `git checkout main && pm2 restart ai-team-gateway` when clean. Remaining structural work →
"DB-contention optimization backlog" below.

**2026-09-18 — Stale/wedged open Cases diagnosed (OPT-3).** The Wake-Dispatcher saw 14 "open"
Cases; ~10 were orphans (Manager session `closed` but `flow_runs.status` NULL — Case lifecycle
is not tied to session lifecycle; `close_case` never called automatically) and **4 are WEDGED**:
each carries a **pending `case_manager_respawn` approval** (raised when the Manager died, then
ignored). `close_case` hard-blocks on `_case_has_unresolved_approval` (`db.py:2985`), so those
Cases can't be closed — even manually ("Close failed: case has an unresolved required approval")
— AND the respawn never fired. Approvals have `expires_at` but **nothing enforces it**, so an
ignored proposal wedges forever. Immediate relief (no code): `POST /api/approvals/{id}/resolve`
`decision=reject` clears the pending approval → close unblocks. Proper fix = OPT-3.

**2026-09-15 — "Slow / lost messages / dishonest state" cascade: root-caused to DB write
contention + telemetry-on-hot-path; 4 PRs merged & deployed.**
Symptoms (operator): sessions slow to start, waits on connect, messages not visible, a turn
reported "running" that had actually errored. Evidence from live logs (09-14/15): `/telemetry/batches`
was the #1 slow task-server path (160 `task_server_request_slow`), a `/nodes/heartbeat` measured at
**178 s**, and `sqlite3.OperationalError: database is locked` on the telemetry write path. The old
`httpx.ConnectError`×3634 flood is historical noise (2026-08-28), ruled out.

**The cascade (one shared bottleneck).** Every task-server endpoint is a sync `def` running in the
anyio threadpool, and they all funnel through `MeshDB`'s single process-wide `_write_lock`. Telemetry
ingestion ran the CPU-bound turn projection (`rebuild_turn`) + session-growth refresh **synchronously
inside the request**, holding that lock while node heartbeats, task claims, and result submissions
queued behind it — so the worker's lifeline stalled and sessions couldn't start. A locked write
*aborted* (the exception dropped it), which is the "said running but errored, not captured" dishonesty.

**Fixes (all merged to main, gateway restarted; #138 is worker-side, awaits worker restart):**
- **PR #135** — finished the WIP branch (transcript projection now renders a dispatched-but-unanswered
  prompt instead of a blank turn = "message not visible" fix) + the CI break (`submit_result` needed a
  `background_tasks=None` default) + dropped a committed ctags `tags` file.
- **PR #136** — `submit_telemetry_batch` now inserts raw events fast (`rebuild=False`) and defers the
  projection to a coalescing background flusher (task-server lifespan) via `asyncio.to_thread`. A turn
  getting 20 activity events/sec is projected once, not 20×. Removes the #1 slow path.
- **PR #137** — `_begin_immediate` retries transient `database is locked` on the BEGIN (idempotent) with
  bounded backoff so a control-plane write is never silently dropped; `busy_timeout` 5s→15s; a 60s WAL
  checkpoint on the flusher tick. **Verified live: WAL 12.6 MB → 33 KB after one tick.**
- **PR #138 (root cause, worker-side)** — a co-located worker with `MESH_SHADOW_WRITE=true` (default)
  was writing telemetry BOTH over HTTP to the gateway AND directly into the **same** `state/mesh.db`
  via a second OS process (`DatabaseTelemetrySink` mirror) — pure cross-process `BEGIN IMMEDIATE`
  contention for zero benefit (HTTP already lands in that file). Now the local mirror is dropped when
  the HTTP target is on this host (loopback / own tailscale_ip); remote workers keep their ledger.
  **Activates on next worker restart** — until then the running worker still double-writes.

**Layer boundaries (as dissected — the map for the next refactor).**
- *Gateway orchestrator* (`orchestrator.py`, in-process): writes session/task/flow state via the shared
  `MeshDB` + `_write_lock`.
- *Embedded task server* (`task_server.py`, own event loop): sync handlers in the threadpool, same shared
  `MeshDB`/lock. Hot control-plane paths (heartbeat/pending/claim/result) and bulk telemetry share ONE
  write mutex — the coupling behind the cascade.
- *Worker daemon* (`worker_main.py` → `src/worker/agent.py`, separate OS process): talks to the gateway
  over HTTP for control, but its telemetry sink ALSO opened `mesh.db` directly (the #138 defect).
- *Telemetry tables* (`llm_events` 82k rows / `llm_turns`) live in the **same** `mesh.db` (186 MB) as
  control-plane state — append-heavy, eventually-consistent data sharing the control-plane write lock.

**Concrete next refactor (NOT yet done — the clean separation).** Move telemetry to its **own SQLite
file** (`state/telemetry.db`, own connection + own write lock) so append-heavy telemetry writes can
NEVER contend with control-plane writes. Blast radius is contained: `telemetry_store.py`,
`telemetry_sink.py`, `session_timeline.py`, `db.py` (DDL), `orchestrator.py` (readers). Steps:
(1) add a second `MeshDB`-style handle bound to `telemetry.db`; (2) move the `_LLM_TELEMETRY_SCHEMA_SQL`
DDL there; (3) one-time copy-migrate the existing `llm_events`/`llm_turns` via `ATTACH`; (4) repoint
`TelemetryStore` + the 4 readers; (5) keep cost/timeline reads working during transition. This is the
last structural coupling; #136/#137/#138 already removed the acute pain, so schedule it as a deliberate,
migration-tested PR rather than a rushed cutover.

**2026-09-15 (cont.) — Slow requests persisted after the first batch; root cause refined + 2 more PRs.**
Live logs showed `/telemetry/batches` at **25–45 s** under load (07:45Z) and still **5 s** + a burst of
heartbeat/`/jobs`/`/tasks/pending` stalling at an identical ~1960 ms **at LOW worker load** — proving the
stalls are I/O + write-lock sharing, not query cost (a standalone `SELECT ... LIMIT 20` on the 186 MB
mesh.db hit 2.5 s cold vs ~100 ms warm; worker telemetry write rate was 2 rows/20 s).
- **PR #139** — SQLite I/O tuning on every MeshDB conn: `synchronous=NORMAL` (drops an fsync/commit),
  `mmap_size=256MB` + `cache_size=8MB` (cold reads hit the page cache), and periodic checkpoint
  `TRUNCATE`→`PASSIVE` (never blocks the hot path). **WAL verified 12.6 MB → 33 KB live.**
- **PR #140** — the projection flusher still shared mesh.db's write lock and, under a backlog, projected
  ALL dirty turns in one tight loop, starving control-plane. Now bounded (`_drain_projection(max_turns)`,
  25/tick) + chunked (5) with an async pause that hands the lock back. Telemetry is droppable; a stalled
  heartbeat is not.
- **PARKED: telemetry → own DB file.** Built it, then found it UNSAFE to ship: control-plane methods
  `get_session`/`get_job`/`recent_cache_write` (quota-resume cache-health)/`cost_case_rows` read the
  `llm_*` tables from the mesh.db connection, some via **cross-table JOINs with `sessions`**. A separate
  file breaks those joins (SQLite can't join across files without `ATTACH`, and `ATTACH` re-shares the
  write lock — defeating the split). The correct split must first rewrite those 4 readers to app-level
  joins (two queries + merge) or move them onto `TelemetryStore`. Do NOT ship a naive file split — it
  silently degrades cache-health/orphan/cost reads.
- **HONEST BOUNDARY — needs a worker restart.** The heavy-load stalls also come from the co-located
  worker writing telemetry DIRECTLY to mesh.db cross-process (#138). No gateway-side change removes that;
  it stops only when the worker restarts on #138's merged code. Deferred by operator ("too much work
  happening"). Until then, expect residual stalls under heavy worker load.
The gap: a Manager turn refused by an Anthropic server-side overload classifies as
`error_class=upstream_error` (`api_error_status>=500`, PR #81) and its in-process burst retries are
spent in seconds — so a multi-minute overload went terminal → session `ERROR` → the Case stalled
(exactly the pre-PR#97 quota hole, but for transient errors, which never self-healed). Fix mirrors the
proven quota-pause seam, timed off a short **escalating fixed backoff** instead of a `resetsAt` a 529
does not carry: `TRANSIENT_PROVIDER_RESUME_ENABLED` (default **OFF**, registry-writable). When ON,
`_session_status_after_result` keeps the session `AWAITING_INPUT`; `_record_transient_pause` writes a
durable `flow.transient_paused` (Manager-only, one open pause) with `retry_at = now + backoff`
(30/60/120/300s); `_handle_transient_paused_case` in the Wake-Dispatcher tick (checked before
satisfaction, right after the quota branch) holds while the backoff runs, then AUTO-retries the
**exact** failed turn verbatim — free, no approval, single-flight via the same `claim_task` lease.
**Bounded:** attempts counted over a 15-min rolling window (self-resets for an unrelated later 529
without a success hook); once the 4-step schedule is spent it escalates `flow.transient_pause_exhausted`
instead of looping. OFF ⇒ byte-identical (transient → `ERROR`). Touched only `orchestrator.py` +
`control/db.py`; 17 new targeted tests + the three adjacent suites (quota/continuation/respawn, whose
duck-typed fakes gained the new tick-branch delegation) green. **Known boundary (documented, observe
first):** an operator manually re-sending the failed instruction while a pause is open can still race
the one auto-retry — single-flight guards the dispatcher, not the operator. `feat/transient-provider-self-heal`.

**2026-09-26 — Window warming regressed to inert under Docker; moved to the worker (execution side).**
Root cause: the Docker controller/worker split runs the gateway with `GATEWAY_LOCAL_EXECUTION_ENABLED=false`
→ `build_quota_coordinator_from_config(observe_locally=False)` builds the coordinator with
`adapters=[]` (quota is observed harness-side by the worker and POSTed). The `QuotaWindowPrewarmer`
was constructed **controller-side**, so `_adapter()` returned None and every activation decision
short-circuited to `skip(no_activatable_adapter)` — the controller has no Claude binary to spend the
haiku turn, so **no 5h window was ever fired**. The flag was on and the loop even started; only the
*act* half was wired to nothing. Fix (`feat/worker-side-window-warming`): invariant = **warming runs
where Claude executes**. (1) `orchestrator._build_quota_prewarmer` now skips when the coordinator has
no activation-capable adapter (`_coordinator_can_activate()`), so an ingest-only controller no longer
stands up an inert loop; single-process gateways are byte-identical. (2) The worker
(`src/worker/agent.py`) now builds a LOCAL activation-capable coordinator (`observe_locally=True`) and
runs the same tested prewarmer brain. **The enable stays a DYNAMIC registry flag, not env** — a
supervisor loop in the worker (`_quota_prewarm_supervisor_loop` → `_prewarm_reconcile`) re-reads
`runtime_flag_enabled("QUOTA_PREWARM_ENABLED")` every cycle and starts/stops warming LIVE, so it can
be flipped on/off with **no restart** (the whole point of the registry). The only static gate is a
`claude` backend (can't warm without a harness). `effect_scope` corrected `startup`→`live`.
Deployment-shape-independent: works single-process or split. **Enablement/toggle:** via
`/api/flags` or `scripts/ops_flag.sh` (controller registry). *(Superseded 2026-10-02 by A88: once the
worker runs merged code it reads flags from the controller over `GET /control/runtime-flags`, never a
local mesh.db — see `docs/backend/DATABASE_AUTHORITY.md`. Until that worker restart it still reads its stale
local copy.)* **§7 deferral (multi-worker):** with N
claude workers each running a prewarmer, up to N minimal `haiku` turns could fire at a window boundary
before any observes the new window. Bounded and cheap: warming is idempotent (skip-if-open is
self-correcting once one worker opens it), each worker has its own `MIN_INTERVAL_SEC` + `MAX_PER_DAY`
budget. Not a live concern (one claude worker today). Close with a store-backed single-owner lock when
a second warming worker is added.

**2026-08-19 — Quota windows: keep the rhythm ticking, and resume on the provider's own clock.**
Two halves of the same problem. **(1) The 5-hour window now gets kept alive.**
`SESSION_WINDOW_WARMING_SPEC.md` items 1-6 were built long ago; 7-10 (activation, classification,
auto-activate, scheduling) never were — nothing in the tree ever opened a window. New
`QuotaWindowPrewarmer` (`QUOTA_PREWARM_ENABLED`, default OFF, needs the coordinator): when telemetry
shows **no** open five-hour window (the live signal is a five_hour bucket with no `reset_at` — seen
on this host at 04:25Z) it spends ONE minimal `haiku` turn — no tools, no MCP, no settings sources,
empty temp cwd, `max_turns=1` + budget cap — then **re-observes to verify a window actually opened**.
An activation that opens nothing counts as a failure, and 3 consecutive failures open a circuit
rather than retrying: the anchored-window premise is checked every cycle, never assumed. Schedules
off the provider's own `reset_at`, so ≤ ~5 activations/day, bounded again by
`QUOTA_PREWARM_MAX_PER_DAY`/`MIN_INTERVAL_SEC`. **Deliberate spec deviation: no quiet hours** — the
value only exists before the operator starts work (see `docs/backend/ENV_FEATURE_FLAGS.md` §D). Status rides on
`GET /api/quota-windows` under `prewarm`.
**(2) The quota-resume gate keyed on stale telemetry.** PR #97's restore check only consulted the
429's own `resetsAt` when evidence was exactly `no_telemetry`. But this host's observer legitimately
sleeps up to 6h (`next_observe_delay_sec` backs off to the next known reset), so its last reading is
usually a *healthy* one — neither `exhausted` nor `no_telemetry` — and a paused Case was proposed for
resume on the next 30s tick, hours early; approving it bought another refused turn. Now the reset
instant the provider attached to its own refusal **is** the schedule (it is exact and needs no
observer), and only telemetry OBSERVED AFTER the pause can release it early (Anthropic does re-anchor
limits). A healthy window's `reset_at` is no longer recorded as a pause boundary at all.
**(3) Resume mode is now decided by the prompt cache, not by liveness**: `in_place` while the pause is
younger than the ~1h cache TTL (nothing to rewrite) **or** the session's recent cache writes are
under 100k; otherwise `fresh_manager` from the Case brief — an unmeasured session assumes the
expensive case. Previously a quota-killed Manager (which stays `AWAITING_INPUT`) always recommended
`in_place`, i.e. the 200-300k rewrite this seam exists to avoid. **(4) The spec is now closed out, and the proposal is notified on two channels.**
`SESSION_WINDOW_WARMING_SPEC.md` carries a **§19 Conformance Record**: items 1-7 + 9 built, item 8
(three-cycle classification) replaced by *continuous* falsification, item 10 (work horizons)
deliberately dropped. Three gates were added to close §7/§9A/§13 honestly: **anchor-drift detection**
(a `reset_at` that moves forward while the old boundary has not elapsed = sliding window ⇒ circuit
open, i.e. ambiguity disables automation), **cost measured as the provider's own `used_percent`
delta** across the activation (2 breaches ⇒ circuit), and a **principal-identity gate**. Cross-node
locking (§9A) was N/A while only the single-process gateway constructed a prewarmer — see the
2026-09-26 entry below, which moved warming to the worker and reopened that concern (bounded/deferred).
The resume proposal now reaches the operator on **Web Push + Telegram**: push deep-links to
`/work/{case_id}`, Telegram is **notification-only by design** (no approve affordance — approving
spends real money, so the decision stays on the authenticated Web UI). AUTO resumes notify too,
framed as already-done. Both channels are best-effort and isolated: a dead bot never undoes a
proposal already on the ledger. 190 targeted tests green (`test_case_quota_resume` 50,
`test_quota_window_prewarmer` 21, push 26, coordinator, control API).
A78 update (2026-11-02): SDK refusals reach the quota store; the mesh reset-metadata
limitation and the natural refusal/store comparison remain documented in the blocked packet.

**2026-08-17 — Quota-paused Cases now pause, propose, and resume on purpose (PR #97).**
A Manager turn killed by the account's quota window used to leave no durable trace, and the harness
had exactly ONE resume trigger: a satisfied wait-group. So a quota-killed Case either stalled
silently (no workers in flight) or came back at an unrelated random moment — and since there was no
operator-triggered continuation, an operator who started their own session ended up with TWO
Managers once the engine caught up. Now: a quota death writes `flow.quota_paused` on the Case
ledger (Manager sessions only; survives restart); the Wake-Dispatcher checks that BEFORE
satisfaction, so a paused Case is never woken into another refused turn; restore is a telemetry
fact (`quota_window_state` reads `limit_reached`/`used_percent`/`reset_at`, falling back to the
`resetsAt` the provider attaches to its own 429 when no observer is running); and restore does not
spend — it raises a `case_resume` approval carrying a cost estimate, because resuming a fat Manager
re-writes its whole prompt cache (200–300k tokens observed). `CASE_QUOTA_RESUME_AUTO` (default OFF,
+ `CASE_QUOTA_RESUME_AUTO_MAX_USD` env ceiling) skips the ask. Both resume modes stay on the SAME
Case — `in_place` (one turn into the live session) and `fresh_manager` (a Manager rebuilt from the
Case brief: the cheap path, and the only one when the session is dead) — never a fork. Auto,
approval and the new operator button (`POST /api/cases/{id}/resume`, Case detail panel + Work-screen
prompt) all funnel through ONE leased `resume_case`, which is what structurally kills the
two-Managers-on-one-Case failure. Also corrected: a quota turn keeps reporting FAILED (the previous
branch state flipped it to success via the salvage path) while still leaving the session
AWAITING_INPUT; 429 / `rate_limit_event` / limit wording all classify as ONE `usage_limit` class
with 0 immediate retries (a 5-hour window will not clear in 2 seconds); and
`QuotaWindowStore.status()`'s un-indexed correlated subquery — **>120 s** on this host at 53k
snapshot rows — is now 0.11 s. 262 targeted backend tests + 130 web tests green; full flow
rehearsed against COPIES of the live mesh/quota DBs (real Case rows, real telemetry, zero paid
calls). Remaining telemetry debt is dispatched as **A78**.

**2026-08-14 — SDK stream-json poisoning killed sessions on Horse (PR #92, live).**
`"Failed to decode JSON: JSON message exceeded maximum buffer size of 1048576 bytes"` — 8 incidents on
the Windows node since 2026-08-13, each killing the whole persistent session (Manager `a0d17eb4100f`
among them). NOT an oversized message: across 215 CLI transcripts / 7 days on that box the largest line
is 149 KB. The SDK transport only skips non-JSON stdout when its buffer is EMPTY, so one unparseable
frame mid-message makes the buffer un-parseable forever, swallowing every later message until the 1 MB
ceiling raises out of `receive_messages()`. `12bbed2` (classify) and `adc7610`/#91 (salvage) only made
that failure prettier. Fix: resyncing stdout reader (drop the provably-garbage prefix when the current
line parses standalone), `max_buffer_size` 16 MB, CLI stderr captured, and — separate real defect —
respawn after a dead stream now RESUMES the backend conversation instead of booting empty (a Manager
silently lost its whole Case memory). Deployed: gateway + Horse worker restarted on `9e197c9`,
`event=sdk_stream_resync_installed` confirmed in Horse's live log. **Open:** the poison bytes themselves
are still unidentified — the next occurrence logs them as `event=sdk_stream_poison` (head+tail repr).
Check for that event before theorising further. Falsified already: hook-stdout inheritance (probe hook
proved the CLI captures hook stdout out-of-band) and a CLI regression (workers run the SDK-*bundled*
claude 2.1.191 from June, not the box's 2.1.231 — `CLAUDE_SDK_CLI_PATH` now exists to change that).

**2026-08-10 — Stale open Case cleanup path + live cleanup.**
Root cause for "open Cases with no active sessions": Case lifecycle is intentionally separate from
session lifecycle. `SessionService.close_session()` closes only the runtime session; `close_case()` is
criteria-gated and is not called automatically, and the Wake-Dispatcher only reacts to satisfied wait
groups. Result: a Case can remain `flow_runs.status=NULL` after its Manager session is closed/error/
missing. Cleaned 10 live orphan candidates through the existing `/api/cases/{id}/interrupt` path
(`reason=manager_session_unavailable`), which marked them `blocked` and cancelled 0 in-flight workers;
the post-cleanup orphan query was empty. Added `TaskOrchestrator.sweep_orphaned_cases()` plus authenticated
`POST /api/cases/orphans/sweep` (`dry_run` first, bounded `limit<=500`) and a Work-screen maintenance
panel that scans before enabling "Block stale". This is deliberately manual/operator-driven, not an
automatic background closer; cleanup blocks/resumes, never marks work done. Verified: targeted backend
tests 43 passed, web typecheck clean, web production build clean.

**2026-08-11 — Stale cleanup regression fixed: active/recovered Manager Cases must not be blocked.**
The 2026-08-10 live cleanup over-blocked two Cases linked to Manager session `3fd71c35a853`: the
session was later `AWAITING_INPUT` and affiliated to Case `9f2893...`, but both linked Cases stayed
`blocked`, so `_continue_case_once` correctly short-circuited before wait-group satisfaction and the
Manager could not be woken. Restored `9f2893...` and `9ad6...` to open with `flow.unblocked` audit
events. Patch: `manager_session_unavailable` is now a guarded cleanup reason; `interrupt_case` refuses
it when the Manager session exists and is not terminal, and sweeps no longer treat `ERROR` as enough to
block because it can be stale/recoverable. Added operator Case state control:
`POST /api/cases/{id}/state` (`open`/`blocked`) plus Work detail `Block`/`Unblock`, so Case state is no
longer read-only. Verified: targeted backend tests 49 passed, web typecheck clean, web production build
clean.

**2026-08-07 — Typed error classification instead of backend_error catch-all (PR #81, merged, gateway restarted).**
Follow-up to PR #80. The Claude Agent SDK's terminal `ResultMessage` carries structured `subtype`
(e.g. `error_max_turns`) and `api_error_status` (HTTP status of the underlying API call — 429/5xx)
fields that were read but only ever used as free-text fallback for keyword matching — anything not
matching "rate limit"/"context window" wording collapsed into the generic `backend_error`/`fatal`
bucket with 0 retries, even when the SDK told us exactly what happened. `classify_error_text()`
(driver) and `_classify_error()` (orchestrator) now check the structured fields first: `error_max_turns`
→ new `max_turns` class (0 retries, points at `CLAUDE_SDK_MAX_TURNS`); `api_error_status==429` →
reuses `rate_limit`; `api_error_status>=500` → new `upstream_error` class (reuses `network`'s retry
numbers, own accurate suggest_actions text). Deliberately does NOT touch
`_is_salvaged_backend_finalization_error` (PR #80's session-recovery mechanism) — verified it only
ever matched the generic banner + literal `error_during_execution` marker, so this is orthogonal.
110/110 targeted tests pass (5 new). Gateway restarted on merged code; worker untouched.

**2026-08-07 — Salvaged-turn "false failed" badge + truncated reply fixed (PR #80, merged, gateway restarted).**
Root cause: a turn whose SDK terminal wrap-up errors out AFTER the agent produced a real, complete
reply (context overflow / usage limit / backend_error — the `SALVAGE_ERROR_BANNER` case) already put
the *session* in the correct `AWAITING_INPUT` state, but `TaskResult.success` stayed `False`. Every
other consumer (task status, turn telemetry, the `mesh_result` SSE event → frontend red "failed"
badge, `mesh_tasks.status` read by `task_state_truth`) kept surfacing it as failed even though nothing
about the outcome actually failed — plus `session.last_summary`/`task_history` showed only the terse
one-line failure reason instead of the salvaged full reply. Fix: `_reclassify_salvaged_turn_success()`
flips `success=True` on the FINAL result only (after retry-eligibility, so genuine `rate_limit`/
`usage_limit` turns without salvaged work still retry normally); `last_summary`/`task_history` now
prefer the salvaged text, mirroring `_mesh_complete_task`'s existing precedence. 26/26 targeted tests
pass (2 new). Gateway restarted on merged code; worker untouched.

**2026-08-05 — A67 follow-ups dispatched as four small jobs (A72–A75).**
Operator chose "several jobs / small PRs, gradually" over folding everything into A71. Dispatched:
A72 input caps (P2-3), A73 node `.env` deploy guard (P1-4 node-side), A74 proactive-turn ownership
(P2-6), A75 token-out-of-HTML (P2-4, sequenced after A71 design). A71 stays the per-node credential
migration. Executing A72 then A73 next (both provably non-breaking).

**2026-08-05 — Mesh security review shipped (PR #72, `AGENT_67`).**
Adversarial review of the mesh surfaces completed: private findings in `.security/` (git-ignored —
never commit/publish), public threat-model in `docs/backend/MESH_SECURITY.md` (hcom-structured). A **P0 was
verified and fixed live**: the task-server `/files` staging upload used the client filename verbatim
as a path segment, so a `../../` name escaped the staging root (arbitrary file write on the gateway
host). PR #72 adds sanitize + containment; gateway restarted post-merge; worker untouched. `.env`
and `state/mesh.db` chmod `0600`. **Escalated to operator** (R2, not silently patched): per-node
credentials replacing the single shared `WORKER_TOKEN` (self-reported node identity), claim/result
identity binding, server-side dispatch bounds + rate limits, dashboard token out of served HTML.
Until the credential model lands, treat `WORKER_TOKEN`/`DASHBOARD_TOKEN` as full-admin — see
`docs/backend/MESH_SECURITY.md`.

**2026-08-05 — Close-session race gate merged (PR #70, `AGENT_70`).**
The close-vs-turn race behind `task_ed5283f1` is fixed at the root: the worker now defers a
`close_session` control task until the session's in-flight turn posts its real outcome
(`_inflight_sessions` tracking in `src/worker/agent.py`). PR #68/#69 already fixed the aftermath
(full payload shipped, salvaged session status). **Worker-side code — lands only on the next
worker redeploy (Horse); gateway side unaffected, no restart needed.**

**2026-08-04 — Upload endpoint boundary deferral.**
`POST /api/sessions/{id}/upload` is an external-input path. It now routes remote mesh uploads through
worker staging instead of gateway-local path writes, but the pre-existing request-size/timeout posture
remains: upload bodies are read into memory and bounded only when `GATEWAY_UPLOAD_MAX_MB` is set; there
is no upload-specific timeout/semaphore yet. Size this before raising upload volume or allowing broad
untrusted use.

**2026-08-04 — A65 cost monitoring complete (PR #62).**
The manager-vs-workers cost job is live end-to-end: P0 truthfulness audit
(`docs/cost_monitoring_audit.md`), P1 cost read-model (`ac5aea2`, PR #61 — codex `includes_cache`
accounting fixed, `_PRICE_TABLE` extended for codex/gpt, `/api/cost/explorer|top|projects` +
`/api/cases/{id}/usage`, six-case report reproduced via API), P2 Cost tab (`1f04be5` — 24h/48h/7d/30d
range defaulting 7d + per-project filter, spend by project/model with honest coverage %, top-N by
USD, per-case manager-vs-workers drilldown). P3 (`8792f9f`, PR #62) adds the authenticated
`/api/cost/alerts` read surface and Cost-tab alert banner: daily/session/Case thresholds are
known billable USD only; alerting activates when a positive `COST_ALERT_*_USD` knob is configured;
the separate enforcement flag remains OFF and only surfaces the existing SDK governor seam. Targeted
Python tests and the full web test suite pass.

**2026-08-01 — Wake-dispatcher IDLE-gate bug fixed and proven live (PRs #51/#52/#53).**
A Manager on worker-node armed a wait-group; workers finished but the Manager was never woken despite
`CASE_CONTINUATION_ENABLED=1`. Root cause: `_continue_case_once` required strictly `IDLE` but
a Manager that ran a turn settles in `AWAITING_INPUT`. Fix: accept `AWAITING_INPUT` as the wake
target (PR #51). PR #52 refined: `IDLE` is explicitly NOT a wake condition (freshly-created,
never-ran session cannot own a satisfied group). PR #53 fixed a silent case-identity split where
a satisfied group resolved to a dead/closed manager session — now escalates with
`case.manager_unavailable` instead of returning 0 silently. Proven live on the original failing
case (<case-id>). Gateway restarted post-merge; worker/worker-node untouched.

**2026-07-31 — A61 quota coordinator commit landed directly on `main` (`cbbaa10`).**
Bypassed branch+PR policy. A63 is the independent audit job. Do not treat A61 as reviewed until
A63 closes.

**2026-07-30 — M3.4 Job 1 (arm_wait_group default) + M3.3 governor/kill path merged (PRs #49/#50).**
Manager role default is now `arm_wait_group` + return control. `sdk_max_turns`/`sdk_max_budget_usd`
knobs wired. `interrupt_case` kill path added. Both flag-gated OFF → byte-identical until activated.
Two adversarial review rounds each; round 1 on A53 caught a real cross-layer inert-kill bug (worker
role filter was wrong). PR #47 (quota coordinator salvage) also merged same session behind
`QUOTA_COORDINATOR_ENABLED` (default OFF). ⚠️ PR #47 is scaffolding only — adapters are
`Unsupported` placeholders; activation is blocked on A61/A63.

**2026-07-28 — Worker model-selection contract + turn-surfacing resilience merged.**
`dispatch_worker` now requires an explicit `model` arg (no silent expensive default). Usage-cap
turns classified as retry-eligible `rate_limit` (not `fatal`). `wait_for_worker` timeout capped
at 600 s (was 3600). Truncated salvaged replies now deliver full text. PR #44 merged + gateway
restarted.

**Live `.env` note:** `CLAUDE_DEFAULT_MODEL=opus` in the live `.env` overrides the catalog
(code now defaults sonnet). Whether to change this is an operator decision.

---

## What this project is

A gateway for local coding agents (Claude Code, Codex, OpenCode CLI, OpenCode server), controlled
from a Web UI or Telegram. Sessions open from either surface; follow-up messages route to that
session; each turn resumes the native backend session. State is DB-canonical with a file-backed
fallback.

**Not** a generic autonomous-agent framework. No opaque memory, no broad self-directed execution,
no PTY-persistence backbone. See `context/production_vision.md` for the strategic frame and
anti-goals.

Two surfaces over one gateway process:
- **Web UI** (`web/`, React 19 + Vite + Tailwind v4) — primary UI, mobile web app served
  in-process at `/` + `/api/*`.
- **Telegram** — secondary command surface over the same backend.

Manager invocation: `POST /api/manager` → role-boot → `open_case` → dispatch workers → review →
`close_case`. See `docs/harness/roles/manager.md` and `docs/M3_MANAGER_INVOCATION_SPEC.md`.

**Do NOT run `python main.py status`** — it acquires the gateway lock and kills the live PM2
process. Check liveness with `curl http://127.0.0.1:9003/health`.

**TEST COST GUARD:** tests can invoke the paid Claude CLI. Run
`uv run --locked pytest <touched-test-files>` only. Never run the full e2e suite. Real e2e is
operator-only: `AI_TEAM_ALLOW_OPENCODE_E2E=1 uv run --locked pytest <targets> --run-e2e`.

---

## Architecture — as it runs today

**One process** (`ai-team-gateway`, PM2). When `MESH_ENABLED=true` it also hosts the task server
embedded on its own event loop.

```
[Web UI] / [Telegram] → [Gateway process]
  ├── src/telegram/interface.py         secondary command surface
  ├── src/orchestrator.py               task queue, in-process workers, routing, recovery
  ├── src/core/session_service.py       transport-neutral session lifecycle — M1 inbound seam
  ├── src/services/session_store.py     DB-first reads, dual-write to JSON + DB
  ├── src/control/db.py                 SQLite mesh DB (WAL, busy_timeout=5000, migrations)
  ├── src/control/embedded_server.py    task server, embedded (mesh on)
  ├── src/control/{task_server,node_registry}.py  HTTP API + node registry
  ├── src/worker/agent.py               worker daemon — own process on worker nodes (e.g. worker-node)
  └── src/backends/                     claude_code, codex, opencode, opencode-server
```

**Mesh (live):** gateway + embedded task server on the gateway host; worker daemon on a separate worker node. `MESH_ENABLED=false` → gateway is byte-for-byte the old behavior.

**State layout:**
```
state/sessions/<id>.json              session records (dual-written, NEVER deleted)
state/mesh.db                         SQLite — canonical for conversation + artifacts
results/reconcile/<task_id>.json      DB-reconcile spool; replayed on next startup
logs/session_events/<id>.log          per-session NDJSON
logs/events.ndjson                    system-wide event log
```

**Database:** The controller's `mesh.db` is canonical and shared by the gateway and task-server
through the controller state volume. Workers use the controller APIs for shared state and must not
open a checkout-local `state/mesh.db`; see [Database authority](../docs/backend/DATABASE_AUTHORITY.md).

**Config flags:** `MESH_ENABLED` (default `false`), `MESH_SHADOW_WRITE` (default `true`),
`WORKER_TOKEN`, `MESH_TAILSCALE_IP`, `MESH_TASK_SERVER_PORT`. Feature flags →
`docs/backend/ENV_FEATURE_FLAGS.md`.

---

## Architecture rules (do not violate)

- DB is the canonical read source. `state/sessions/<id>.json` is the ultimate fallback and is
  **never deleted**. `results/task_*.json` are droppable — `mesh_tasks` holds full conversation
  + artifact data (migration 17).
- **Two task classes, two routing policies:**
  - **Unpinned** (`session.machine_id` empty): may run anywhere.
  - **Pinned** (`session.machine_id = <node>`): host-or-nothing. Never relocate to a substitute
    host — `backend_session_id` is machine-local. Fallback = wait / requeue / operator re-pin.
- Session execution requires the canonical DB/durable queue. Mesh-disabled/file-only
  reads are supported; the retired local session-execution path cannot be restored by a flag.
- No uncontrolled autonomous behavior. Per-turn audit data (full reply, files changed, usage) is
  mandatory — lives canonically in `mesh_tasks`.

---

## Key files

| Path | Purpose |
|:-----|:--------|
| `src/orchestrator.py` | runtime, task queue, workers, routing, recovery, mesh hooks |
| `src/core/session_service.py` | transport-neutral session lifecycle — M1 inbound seam |
| `src/core/task_state_truth.py` | honest task/job state read-model |
| `src/backends/registry.py` | backend declaration — M1 |
| `src/control/db.py` | SQLite mesh DB — canonical DB layer |
| `src/control/task_server.py` | FastAPI task server (embedded) |
| `src/worker/agent.py` | worker daemon (own process on worker nodes) |
| `scripts/mcp_manager.py` | Manager MCP tool surface (`dispatch_worker`, `open_case`, etc.) |
| `config/settings.py` | all config incl. `MeshConfig` |
| `docs/backend/ENV_FEATURE_FLAGS.md` | feature-flag reference |
| `docs/backend/CONTROL_CONTRACT.md` | M1 — event + inbound-command + backend + read-model contract |
| `docs/harness/roles/manager.md` | Manager role behavior + dispatch-envelope template |
| `docs/harness/roles/worker.md` | Worker role behavior |
| `docs/Task_Harness_v0.7_AUTOMATION.md` | active harness automation spec (M0–M4) |
| `docs/AUTONOMOUS_CASE_CONTINUATION_DESIGN.md` | M3.4 design + §10 boundary decision |
| `docs/SPEC_COMPLETION_PLAN.md` | ordered backlog to exhaust v0.7 (T1–T6 + V1–V4) |
| `docs/archive/progress/_archive_PROGRESS_LOG.md` | completed-work history |
| `ecosystem.config.js` | PM2 supervisor config |
| `pyproject.toml` / `uv.lock` | Python dependency declarations and locked resolution |

---

## Deferred — Web UI / Cockpit track

| # | Task | Notes |
|---|---|---|
| 22 | Token streaming (`message.delta`) | DROP — timeline shows per-turn summary |
| 23 | Diff hunks / file-content preview | no backend source |
| 24 | Terminal / raw stdout-stderr stream | out (security) |
| 25 | Approvals automation | durable gate exists but inert; belongs to a future workflow-automation track |
| 35 | Per-project "Current Focus" panel | reads CONTEXT.md as source of truth; defer until workflow settled |

## Deferred — A80 session cache heartbeat follow-ups

Adversarial review of `feat/session-cache-heartbeat` (2026-08-29) confirmed 9 findings; 8 are now
fixed. Pre-merge (6): wait-group re-arm losing heartbeat coverage after Manager respawn, orphaned
owner rows on stop, `cache_below_threshold` permanently killing a heartbeat instead of retrying,
`notify_agent=false` silently dropping an explicit `cache_heartbeat="on"`, and the
`list_cache_heartbeats` N+1. Post-merge (2, ahead of turning `CACHE_HEARTBEAT_ACTIVE` on for
real): `_finalize_cache_heartbeat`'s 180s poll no longer misclassifies a still-running heartbeat
turn as `heartbeat_failed` — a timeout now closes out the lease without touching controller state
and naturally retries on the next `slot_epoch` (regression test:
`test_finalize_timeout_does_not_stop_the_controller`); and `watch_job`'s `cache_heartbeat="auto"`
now skips arming when `expected_runtime_sec` is known and shorter than
`CACHE_HEARTBEAT_INTERVAL_SEC` (job can't outlive one interval, so a heartbeat is pointless) —
`cache_heartbeat="on"` still always arms explicitly (regression test:
`test_auto_policy_skips_arming_for_jobs_shorter_than_interval`).

Formerly deferred `case_wait_group` liveness issue — **resolved by A104 Gate 3 (`8c5596c`,
2026-10-09)**: `_cache_heartbeat_owner_live` now reads `db.inbox_list_filters` (`src/orchestrator.py:1574`)
from the same authoritative inbox as other activation readers. The old `list_flow_events`
N+1/divergent-resolution path no longer exists. `CACHE_HEARTBEAT_ACTIVE` still defaults OFF.
`ensure_cache_heartbeat_owner`'s bare-except (masks genuine DB errors as "flag off") was reviewed
and left as-is — it fails safe (no heartbeat instead of a crash), and a distinguishable error
surface is cosmetic, not a correctness or cost risk.

## Deferred — DB-contention optimization backlog (2026-09-18) — "on the wall"

Context: PRs #135–147 kept fighting the same slowness (SQLite contention / polling on
one 190MB `mesh.db` shared by control-plane + telemetry). The **proven** acute cause was
the Wake-Dispatcher running synchronous DB per-Case on the event loop — fixed by **#145**
(offload to `asyncio.to_thread`) + **#147** (event-driven skip via `max_flow_event_ids`
watermark + per-tick quota-state cache + reuse of the `list_open_cases` row). These are
the *remaining* structural jobs, ranked by win/effort. Each is a small logic change, not a
rewrite. **Verify against code before starting — do not trust this prose over the tree.**

- **OPT-1 — Telemetry store separation (the recurring root; do NOT ship naively).**
  `llm_events` (~82k rows) / `llm_turns` are append-heavy and live in the SAME `mesh.db`
  as control-plane state, sharing its single `_write_lock`. Parked once already (#140)
  because a **naive file split breaks live JOINs**: `get_session`/`get_job`/
  `recent_cache_write`/`cost_case_rows` read `llm_*` joined to `sessions` on the mesh.db
  connection, and SQLite can't join across files without `ATTACH` — and `ATTACH`
  re-shares the write lock, defeating the split. **Correct order:** (1) rewrite those 4
  readers to app-level joins (two queries + in-memory merge) or move them onto
  `TelemetryStore`; (2) THEN move `llm_*` to `state/telemetry.db` (own connection + own
  write lock); (3) one-time `ATTACH` copy-migrate; (4) repoint `TelemetryStore` + readers.
  Migration-tested PR, not a rushed cutover. This is the last structural coupling.

- **OPT-2 — Server-side pagination for read endpoints (approved).** `/api/sessions`
  (`list_all` → `list_sessions` full-scans ~1594 rows), `list_session_case_links`
  (`/api/work/affiliations`), and `api_session_timeline` all scan and contend (seen in the
  faulthandler dumps). The web `200` limit is **client-side only**. Add server-side
  `limit`/`offset` (default newest ~100) + a `load-more` affordance that fetches the next N
  beyond the first N. Operator works mainly with the latest sessions, so newest-first +
  bounded is the natural read shape.

- **OPT-3 — Case lifecycle: stop the stale/wedged-Case pileup (see shift note below).**
  Approval expiry enforcement + operator-close/interrupt cancels a Case's pending
  approvals + orphan sweep able to *close* (not only *block*) Manager-terminal Cases.

## Deferred — runtime / lower priority

- Backend lifecycle hooks (session-ID detection, PreToolUse security, PostToolUse quality gates) — `docs/TBD/BACKEND_HOOKS_STRATEGY.md`.
- OpenCode server cross-machine sessions (needs shared DB mount).
- Postgres migration — trigger: >5 nodes or observed SQLite write contention.
- **M-Mesh** (distributed event bus, shared state store, leader election) — "DO NOT build until the app is operable."
- **ACP / A2A bridges**, **Supervisor agents & workflow engine**, **Transport/role/prompt/tool registries**, **Native mobile** — all deferred from the cockpit spec; no consuming surface yet.

### A121 quota service bounds

Quota policy mutations, carrier claims and receipts, and legacy observation
ingest share four request slots per controller process. Each body is streamed
up to 16 KiB with a five-second read deadline. At 100 callers, at most four
enter parsing or backing work in each process. The rest receive 429. ASGI and
SQLite native buffers are outside that bound. The carrier waits ten seconds
for a claim or receipt request and replays its spooled receipt after a
transient failure. Malformed requests fail before state mutation. SQLite
unavailability returns 503. SQLite has a five-second per-lock wait. Native I/O,
transaction commit and the backing thread have no additional hard deadline.
The gateway and task-server share the same quota DB. Two admitted provider
activations can be unsettled at a time, with one active operation per
configured provider. Provider response size and delivery receipts are bounded.
Codex unsubscribe acknowledges the subscription release. Native thread
eviction may finish later. See the [A121 dispatch](dispatch/AGENT_121_UNIFIED_QUOTA_SUBSYSTEM.md).

Codex quota reads use the configured policy account and its two indexed bucket
lookups. Home no longer scans turn telemetry. The existing four concurrent
authenticated GET slots cover the read and response serialization. At 100
callers, at most four run per gateway process. The GET has no request body.
Response size for the current quota projection is capped at two windows. The
existing diagnostic history uses its existing per-bucket limits and can still
grow with the number of historical accounts. Native SQLite I/O and total GET
duration retain the existing deferral. Store failures return 503 and the
existing carrier request bounds apply. Account-unattributed Codex refusals keep
their own reset on the affected Case and cannot change account quota.
