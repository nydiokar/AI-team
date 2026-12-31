```yaml
job_id: AGENT_111_INTENT_ALIGNED_VERIFIED_CLOSURE
created_at: "2026-11-09T22:22:08.839169+00:00"        # CANONICAL — set once at dispatch, never derive again
status: active              # ready | active | blocked | done | dead
owner: ""
depends_on: []
results_ref: DISPATCH_LOG.md#A111             # -> DISPATCH_LOG.md section with the verdict prose
evidence: []                  # artifact paths that PROVE it ran (checked to exist)
updated_at: "2026-12-05T14:01:12.158703+00:00"
```

# DISPATCH — A111 · One bounded objective, intent preserved, independently verified closure

**Level:** 3 (agent authority, DB invariants, distributed recovery, service boundaries).
**Type:** staged engineering + empirical review calibration + production acceptance.
**Authored:** 2026-11-10, Europe/Vilnius. **Revised:** 2026-11-17.
**Packet:** P0 plan review accepted 2026-12-04; P1/P2 implementation merged in PR #339 at
`41defce8` on 2026-12-05. Both required CI jobs pass. Gateway/task-server are deployed on
`218b6b4`, schema 53; both workers remain on a different build and were not restarted. The
protected-Case feature flag remains default-off, and P3/P5/P6 remain open.
**Issue:** [#292](https://github.com/nydiokar/AI-team/issues/292) — execution entry point; this packet owns scope/state/evidence.
The [minimum software autonomy programme](../../docs/autonomous-agent-system/PROGRAMME.md)
uses A111 stage receipts for its engineering lane. See [#352](https://github.com/nydiokar/AI-team/issues/352)
for that Manager entry. Record compatible evidence here once, including the engineering half of P6.
**Authorization:** operator-requested autonomous implementation, verification and shipping
within this packet and the repository workflow. Make routine engineering decisions and
finish each stage without renewed permission; reserved empirical/operational decisions
below still apply. This preparation turn revises the job; it does not run its pilots.
**Depends on:** no prerequisite for P0/P1. Later gates below name their actual dependencies.
**Branch:** packet revisions are docs-only on `main`. Each implementation stage uses one
`feat/a111-<stage>` branch, PR, self-merge and gateway deployment where required. Finish each
stage before starting the next branch. Do not carry another loop's changes.

> The operator needs useful delegation: a Manager carries a bounded objective to an honest
> conclusion without rescue prompts, without quietly substituting a narrower question, proxy
> measurement, or easier deliverable. A technically correct substep is not objective closure.
> The executor's deliverable is a working, measured delegation loop and honest acceptance,
> with deployed evidence where authorized. An updated packet or issue alone does not close it.

## Why (intent)

Deliver both outcomes together:

1. **Dependable execution:** one invocation dispatches, waits without inference, receives results,
   reviews, repairs and closes the same Case, or escalates a genuine blocker within agreed limits.
2. **Trustworthy acceptance:** successful closure requires evidence for the owner's actual
   objective, its milestone contribution and its project direction. Neither the executor nor a
   Manager's unsupported declaration can manufacture acceptance.

Root cause established in this tree: semantic review is largely role prose; the existing central
closure path verifies caller-supplied reconciliation and lifecycle conditions, not demonstrated
fitness to owner intent. The optional `MANAGER_ADVANCEMENT_GATE` uses activity proxies but defaults
OFF, so it is not a current production cause. The existing Scientific Governor is a review
convention, not a mandatory authority check. Distribution/deployment and whole-loop production
acceptance remain incomplete. This is not evidence of intentional sabotage.

Success is fewer invalid acceptances AND less operator rescue at acceptable cost. A gate that
creates endless reviews, blocks sound negative research, or demands ritual rework also fails.

**Adapt the interface to the agent.** For each reproduced failure, identify what the harness
can resolve, preserve, validate or explain automatically at an existing tool boundary.
More role instructions alone do not satisfy this job. The closure gaps below explain how
unsupported acceptance is possible; they do not prove where a historical scientific
misunderstanding began. Trace the first divergence before choosing its repair.

## CONTEXT — verified baseline and limits

Inspected `main` at `118a8b7` on 2026-11-10; gateway `/health` reports `49e9bd0`, coverage true,
SDK turn and USD ceilings null. No live data was mutated and no worker restarted.

| Existing seam | Observed behavior | Consequence |
|---|---|---|
| `MeshDB.open_case` | Stores `objective_lock` and optional criteria; no separate source-owner identity/hash or authorized revision history. `update_flow_run` can write the column internally, though no production mutator was found in the current callsite audit. | Preserve owner input separately from derived interpretation; bind reviews to an authorized revision. |
| `src/control/db.py:7075` `close_case` | Central terminal operation; checks child Cases, approvals, criterion labels and latest Case-level review. | Strengthen this operation; do not introduce another closer. Latest verdict alone cannot cover every submitted task. |
| `TaskOrchestrator.close_case` | Requires Manager continuation plan; optional `MANAGER_ADVANCEMENT_GATE` allows two dispatches, rework, or a 40-character attestation. The flag defaults OFF. | When enabled, activity and text length do not prove value. Retire the heuristic at evidence-policy cutover; do not describe it as a current production cause. |
| `src/orchestrator.py:6359`, `src/control/routes/cases.py:340` | Review accepts verdict/reason/optional task id. Tagged review acknowledges the task's inbox message. | Evolve the same review path; preserve acknowledgement semantics without treating acknowledgement as acceptance. |
| `src/control/routes/cases.py:317`, `control_api.py:1456` | Shared bearer auth; route supplies actor=`manager`, not an authenticated session principal. | Tool allowlists and an actor string do not enforce reviewer independence. Scoped authority is required. |
| `src/core/task_state_truth.py:76` | `completed` is a terminal execution result. | Keep execution truth distinct from delivery acceptance and Case satisfaction. |
| `docs/harness/roles/manager.md` | Already requires immediate/milestone/project alignment and relevance before rigor. | Encode and enforce that contract; another long admonition is not the solution. |
| `docs/harness/scientific_governor_contract.md`, `src/core/roles.py:226` | Existing six-question reviewer, dispatched through `dispatch_worker` as a worker; no general runtime role promotion. | Reuse the reviewer contract and worker substrate; do not assume its role loader is an active integration. |
| `tests/test_scientific_governor.py:318,389` | Fixtures render prose/example refs; live check always skips even when enabled. Rendered file contains rubric as well as input. | These prove fixture wiring, not model discrimination or evidence inspection. Keep answer keys out of reviewer input. |
| `scripts/oracle/governor_metrics.py` | Standalone JSONL metrics helper, not runtime acceptance authority. | Reuse useful fields; derive production metrics from canonical review records, not a competing ledger. |
| A102/A105/A109/A110 | One carrier, signal, inbox and result-consumption path already shipped; remaining promotion/natural acceptance documented. | Reuse and close existing packets on their evidence; do not rebuild them. |

Setup: repo `.venv`, Python >=3.11, `pyproject.toml`; React/Vite UI under `web/` with pnpm.
Read `.ai/CONTEXT.md`, the human dispatch ledger and fresh git before each implementation stage.
The old PM2 architecture paragraphs and several A94–A96 line numbers/continuation assumptions
are stale; actual Docker split, source and A104 inbox own those mechanics.

## Architecture decisions — fixed for this milestone

### A. One acceptance policy in the existing coordinator

Keep the current flow: owner invocation → Case → `dispatch_worker` → durable turn queue →
worker result → agent inbox → `record_review` → `close_case`. Extend these seams. A submission
operation is a phase of this flow, not a second task coordinator, scheduler or completion API.

Three distinct facts must be visible in API/UI and reports:

- **Execution:** queued/running/terminal/recovering, owned by the existing turn/task machinery.
- **Submission acceptance:** pending review / accepted / rework / insufficient, scoped to one
  contract revision and evidence version, owned by canonical review records.
- **Case outcome:** objective satisfied, explicitly cancelled/abandoned, or still open/blocked.
  Existing terminal status can remain compatible; disposition must distinguish success from cleanup.

A worker may finish an execution and submit evidence. It cannot accept its own delivery. The
Manager can accept a bounded worker subtask after checking it, but that does not accept the
parent objective. Every enrolled Case's successful closure needs a fresh independent review of
the assembled outcome, including work done directly by the Manager. Independent review is
mandatory per Case closure, not another model call on every message, tool use or small subtask.

Cancellation, orphan cleanup and an owner's decision to stop must remain possible without PASS;
they must never project as successful objective completion. Incomplete work and quota interruption
remain recoverable/blocked. Preserve actual terminal execution facts while recording this distinction.

### B. Preserve intent; allow authorized learning

At ingress, capture the owner's original request losslessly with source/message identity and hash.
Store the Manager's interpretation separately. Link the immediate task to its Case, milestone and
versioned project-goal reference; include accepted prior evidence and constraints. Do not infer
missing ORACLE goals or silently treat a summary as the owner's words.

The controller attaches this binding context, current criteria/revision, constraints, prior
evidence references and remaining parent obligations to dispatch, review and recovery. The
Manager supplies the subtask's contribution and choices, without manually rewriting owner
context. Resolve caller identity and coherent assignment/role/tools/membership from canonical
records; reject conflicting scope. Keep payloads bounded through stable references and
on-demand reads, with visible omissions; never silently truncate binding requirements.

Use stable criterion IDs, not only matching strings. For each criterion record what observable
result or knowledge would satisfy it, its required evidence, material assumptions, and scope.
For research, record the scientific question/object, population/denominator, intervention or
operation, training objective when relevant, evaluation and intended downstream decision.
For engineering, record the user-visible behavior and deployment seams. Require only applicable
fields; unknown material fields are explicit, not invented.

The Manager may refine implementation plans and hypotheses within this contract. Changes to
target, population, acceptance, authority or claimed knowledge require a proposed revision with
impact/difference and owner authorization. Preserve all revisions and invalidate stale reviews.
An owner may delegate a defined class of revisions explicitly; it is never implied by a model's
claim that a proxy is equivalent. Emergency stop never requires such a revision.

Check alignment before dispatch and again at material replanning/measurement changes using
this same contract: state the subtask's contribution, the remaining parent obligations and
the decision its result will support. No second "intent gate" service. An adapter must not
accept a new population/metric/target under an old contract identity. Semantic drift hidden
inside otherwise well-formed work still needs evidence review; deterministic field validation
cannot discover every misleading interpretation. Put a review checkpoint before an expensive
or irreversible experiment when its formulation is load-bearing, rather than discovering a
wrong measurement framework only at final closure. Reuse the same reviewer/receipt machinery.
Expose the resolved question/population/information timing/operation/evaluation/decision and
material differences before that experiment. Routine plan refinements use existing authority;
material changes use the revision path. This is a checkpoint in the same flow, not a new
classifier or an approval prompt for every tool call. Refusals return the unmet obligation,
supporting evidence/current revision and permitted next actions; retries preserve identity.

### C. Evidence submissions and independent challenge

Integrate the proposed four closure questions into the existing six-question Scientific Governor
protocol, not a second reviewer or a second checklist:

| Submission must establish | Existing review lens |
|---|---|
| Owner need, new behavior/knowledge and contribution across horizons | Alignment + Continuity |
| Actual operation, inputs, outputs, inspected artifacts and reproducible result | Validity + Evidence |
| Strongest way correct work could still miss the objective; executed discriminating challenge | Validity + Future simulation |
| Unresolved original scope; why this task is terminal without claiming its parent is satisfied | Evidence + Decision |

Submit criterion→claim→evidence→check mappings with immutable commit/run/data/artifact identities.
Evidence receipts include operation, environment/data version, exit/result, time and output digest;
existence, a commit, a QA label or green unit tests alone are not acceptance proof. Reuse durable
job/run/artifact records. Do not add a shell-execution endpoint or execute commands copied from
an untrusted report. Reruns use existing bounded jobs and permitted read-only inspection.

Before seeing the persuasive summary, an independently booted reviewer gets controller-built
owner/contract/prior-evidence context and actual artifact references. It states the expected
outcome and strongest mismatch, then inspects evidence and the claim. It must execute, or
independently inspect a trustworthy executed receipt for, a discriminating check tied to that
mismatch. A mandatory unexecuted challenge yields INSUFFICIENT, never PASS. Protected data,
paid runs and destructive experiments require existing authority; lack of it blocks that claim
instead of provoking an unauthorized experiment.

Preserve steelman-first, cheapest useful repair, BLOCKER/MATERIAL/RESIDUAL/OPPORTUNITY, and
one review + one material-repair verification. No reviewer recursion or forced second dispatch.
Sound negative findings, justified uncertainty and genuinely equivalent prior evidence can pass
when they meet the agreed question. New knowledge does not require new code or a favorable result.

### D. Authority and consistency are engineering requirements

Enforce submit/review/revise/waive/close permissions server-side. Reuse existing identity mechanisms
where they truly bind a caller. Because shared bearer auth currently does not, add the minimum
controller-issued, expiring assignment capability needed for these operations: bind caller session,
Case, role/action and assignment; bind a verdict additionally to submission, contract revision and
evidence digest. Never trust body actor/role/session strings or possession of a common worker token
as an acceptance principal. Author and reviewer session/assignment must differ. The Manager may
not mint a reviewer identity or convert an unresolved blocker to success by `waived`.

The operator's authenticated override/revision must be separately attributable, reasoned and
audited; a waiver is visibly a waiver, not verified evidence. No routine operator approval per
Case is intended. A71 per-node credentials complement this work but do not establish per-reviewer
authority. Coordinate its credential lifecycle; do not build a second general authentication stack.
If a fresh audit finds no way to isolate the scoped capability from an author with the available
worker environment, block protected activation and surface that specific gap before claiming safety.

Threat model: authorized API workflow, trusted controller/storage and worker OS. Arbitrary host
shell/DB access or a stolen controller credential can bypass software policy; role isolation is
not a sandbox. Claim enforceability within this boundary, never impossibility of malicious bypass.

Use the canonical DB and existing Case events/artifact links; P1 owns the additive migration and
bounded indexed acceptance records. One short transaction checks revision, evidence version,
per-criterion/per-submission verdicts, unresolved material findings and lifecycle gates, then
records acceptance/closure atomically. No DB transaction is held during model/tool execution.
Freeze reviewed artifacts by immutable reference; external live dependencies require recorded
freshness checks. A new submission/revision/material change makes prior approval inapplicable.
One task's later accept cannot erase another task's unresolved rework. Replay is idempotent;
lost response, concurrent close and crash between review and close cannot create success.

### E. Reuse map and exclusions that prevent competing implementations

| Existing work | Ownership under A111 |
|---|---|
| A102, A105 | Keep their deployment/natural acceptance gates in their packets. P4/P6 consume their evidence. |
| A114 | **RETIRED 2026-11-26 — operator abstains from `CLAUDE_SDK_MAX_BUDGET_USD`.** Do not consume its budget/boot receipts; USD budget-cap enforcement is out of scope. A111 still owns bounded Case-level round/turn/time accounting from canonical usage. No second policy or boot gate. |
| A116 | Owns authoritative review/membership reader repairs and audit-tool validity. Recheck its merged evidence; A111 owns current per-obligation acceptance and tests the integration, without redoing those repairs. |
| A94 | Sole S1 client, battery runtime, decision log and replay work; scores are advisory and are not ground truth. Rebase stale two-wake/continuation assumptions onto A104. |
| A95 | Sole semantic dispatch preflight, after A94 qualifies. Deterministic contract/authority checks in P1/P2 do not depend on a classifier. |
| A96 | Optional cheap rework routing only after its existing precision/live gates; never acceptance authority and never a second repair loop. Not on A111's mandatory critical path. |
| Existing Scientific Governor | Sole independent closure reviewer contract for this milestone. P3 evolves it, rather than adding an "Intent Governor" or recursive reviewer. |
| Governor programme G1/G3/G4 | This packet owns the bounded-Case contract/closure subset, benchmark subset and independent reviewer integration. Future G jobs consume this implementation, adding only remaining programme scope. |
| Governor G2/G5/G6+, external adapters | Programme direction, campaigns and external canonicalization remain separate, unimplemented scope. No outer Governor is needed to enforce Case acceptance. |
| ORACLE | Supplies domain contracts, evaluators and authorized historical evidence. No market research, model training or domain-truth rewrite in this harness task. |
| `.ai/dispatch` state | Planning/job registry only. Its `done` does not become runtime scientific truth. Record A111 engineering and empirical gates separately. |

## TASK — ordered stages and verifiable exits

### P0 — Failure traces, bypass map and evaluation contract (first implementation PR)

Read the named seams and trace every successful/unsuccessful terminal writer and projection:
Case close/state/cleanup, review and waiver, direct DB update helpers, Manager invocation,
worker result, inbox acknowledgement, jobs, MCP roles, UI, Telegram and federation. Record a
compact caller→authority→store→projection map here. Inspect backend-specific role/credential
propagation for Claude, Codex and OpenCode; shared process environment is not a principal.

Add offline reproductions before fixes: unsupported criterion labels can satisfy the existing
gate; unrelated latest accept can hide earlier rework; count gate accepts pointless activity;
closure without a required independent receipt; and normal valid/cancel/recovery controls.
Use real temp DB/API/MCP seams, with fake agents and no live dispatch. Each claimed gap must be
confirmed or corrected against the tree, not preserved merely because this packet predicts it.

Build a small failure/friction map alongside the bypass map: intended outcome → context
actually received → first divergence → tool behavior → minimal adaptation → regression.
Use accessible real delegation traces where authorized; mark missing incidents unavailable
and illustrative cases synthetic. Missing ORACLE artifacts do not block generic engineering.
Include wrong identity/scope, lost parent intent, late scientific mismatch, and successful
first-pass/negative controls where evidence permits. Record manual context/ID reconstruction,
protocol retries, late mismatches and rescue touches on fixed comparable tasks.

Prepare artifact-backed development/held-out cases and owner-label questions now. Run a
small reviewer feasibility evaluation before freezing the interface when model/data/budget
authority exists; otherwise build the offline runner and name the exact pending decision.
P5 remains the held-out activation gate. Keep held-out answer keys out of reviewer input.
Capture initial P1 schema/API shapes in `scientific_governor_contract.md`; keep them minimal
and revise on evidence. Never reconstruct historical owner intent as immutable fact.
Exit: source-backed reproductions, compact writer/friction maps, evaluation protocol and
bounded implementation scope. Continue authorized stages; no new routine approval gate.

### P1 — Durable intent, evidence and authority (depends on P0)

Implement B/D in the existing invocation/Case/dispatch/review surfaces, using typed Pydantic
structures and one additive migration with upgrade/rollback posture. Bind submissions and
reviews to immutable contract/evidence versions; implement scoped review authority and operator
revision/override attribution. Implement B's automatic context inheritance in existing
dispatch/brief/boot and review paths, including fresh/reused sessions and context replacement.
Preserve current execution states and result transport.

Test inherited context/role/scope, early material-change detection and actionable refusal;
author self-accept, forged role/caller, wrong Case, expired capability, stale revision,
artifact replacement, lost response, duplicate requests, DB unavailable and migration/restart.
Bound storage growth and retention of raw request/evidence references without deleting canonical
session fallbacks. Do not put credentials or bulk transcripts in event payloads.
Exit: those guarantees hold at DB and HTTP boundaries in isolated tests; no production enforcement.

### P2 — One enforceable acceptance/closure transition (depends on P1)

Extend `record_review`/`MeshDB.close_case` to enforce current receipts, all required obligations
and independent Case-level verdict. Review `waived`, operator-close, terminal-state helpers,
orphan cleanup, generic flow mutation and federation imports for bypasses. Legacy calls in a
protected Case must reach the same policy or fail structurally; body reconciliation is evidence
submission, never authorization. Unprotected historical Cases keep an explicitly labelled legacy
status; no silent fabricated approvals or mass history rewrite.

Replace the activity-count advancement gate, its flag and agent hints with the evidence policy;
do not stack both. A one-dispatch valid result must pass; pointless extra dispatches cannot help.
Use one per-Case enrollment/version, captured at creation. Rollout off stops enrolling new Cases;
it cannot silently exempt protected ones. Explicit audited owner cancellation remains available.

Keep result acknowledgement independent of successful acceptance: a pending reviewer/rework
obligation survives consumption and is reconstructible. Rework uses the same Case and queue,
with one logical dispatch identity per repair; do not resurrect continuation tokens/wait ledgers.
Exit: direct/API/MCP bypass, multi-task, concurrency, recovery and historical-compatibility tests
pass; architecture contract below is met on the merged revision.

### P3 — Independent reviewer and executable benchmark (depends on P2)

Dispatch a fresh review-only worker through existing `dispatch_worker` with controller-assembled
context, no author-context reuse and no grant to accept itself, close the Case or rewrite intent.
Use the existing Scientific Governor role; add a typed verdict/evidence wrapper to its current
protocol. Do not invent a generic role factory. Route its result via the same inbox; validate
the scoped reviewer receipt before the Manager can close. Critical missing evidence fails closed;
S1 outage merely omits advisory scores. Preserve review budget and stop controls.

Evolve `tests/test_scientific_governor.py` fixtures into an executable artifact-backed benchmark
with hidden labels. Existing fake SHAs and explicit "this is a proxy" prose are wiring fixtures,
not historical proof. Test polished misleading summaries and sound results in matched pairs.
Reuse P0's runner/cases; assemble the reviewer assignment and six-question role through
the controller, without requiring the Manager to reproduce the reviewer protocol.
Use real checked-in artifacts for offline challenge execution; separately evaluate actual model
judgments under an authorized bounded run. Replace the always-skip placeholder with an actual
opt-in runner, while keeping ordinary pytest entirely offline.

Required matrix: wrong narrower target; correct arithmetic/wrong scientific question; aggregate
metric substituted for operational usefulness; old work falsely equated despite changed
population/objective/operation/evaluation; differing training objectives despite same scoring
columns; development vs protected data; omitted parent criteria; undeployed correct code;
quota/restart; valid full result; valid negative research; authorized contract revision;
genuinely equivalent prior work; and residual uncertainty that must not block. The ORACLE-like
examples supplied in the request are hypothetical until backed by owner-authorized artifacts.

Exit: deterministic checks reject missing/stale/forged evidence; model benchmark separately
reports critical-mismatch recall, unsupported-accept rate, false blockers, localization, cost,
latency and abstention. No pretend live test or synthetic fixture count can close the empirical gate.

### P4 — Integrate loop and cross-layer truth (after P3; protected activation requires P5)

Reconcile actual controller/worker builds, active capabilities and runtime flags. Consume A102
promotion evidence and A105 natural latency/observation evidence without changing their criteria
or manufacturing paid proof turns. Worker promotion requires the operator's decision plus drain
and ancestry checks. Gateway deploy follows the existing Docker workflow, never a global lock.

A114 is retired (2026-11-26 operator abstention from SDK USD budget caps) — do not wait on its
budget/boot receipts; the USD-ceiling claim is withdrawn, not blocked. Consume A116's
authoritative-reader evidence where applicable; unresolved dependencies block the affected
activation claim, not unrelated stages.
Prove round, per-turn, time and resource budgets at the owning layer; distinguish SDK API-dollar
ceilings from subscription cost and whole-Case spend. Existing round caps/null SDK ceilings are
not a verified all-backend Case budget. Reuse canonical usage and admission/cancellation for
aggregate reservation/accounting; bound simultaneous outstanding work and explicitly reserve
possible in-flight overrun. Unknown usage cannot count as zero or permit unlimited new dispatch.
If no hard monetary guarantee is possible for a provider, state it and enforce an agreed hard
work/time/concurrency bound; never advertise a dollar ceiling that cannot be enforced.

Project the three facts in A on existing Case/session UI/API surfaces; show pending review,
specific rework/blocker, accepted revision, cancellation and unknown outcome honestly. Preserve
stop/retry and no premature release after uncertain cancellation. Extend canonical Case brief
and role boot to reconstruct contracts, submissions, findings and repair/review obligations.
Exit: fault-injected isolated workflow survives dropped hints, duplicate result, busy operator
session, reviewer interruption, quota pause, controller restart and Manager context replacement.
Same Case/lineage, no lost obligation, duplicate spend or false success; all promised backends
covered or explicitly unavailable, not silently dropped from the claim.

### P5 — Confirm useful judgment (prepare in P0; final evaluation after P3, before activation)

Engineering correctness does not settle scientific relevance. Use an owner-labelled development
set and a held-out matched set; reviewers never see answer keys. Labels identify the actual
decision, why the proxy fails or is equivalent, decisive evidence, and material vs residual risk.
Record disagreement; past Manager acceptances are noisy examples, not authoritative labels.

Proposed pilot floor: at least 30 held-out submissions, including at least 10 critical mismatch
and 10 valid controls across the matrix; zero accepts on the named critical sentinel failures,
critical-mismatch recall >=90%, and false blockers <=10% on valid controls. Report raw counts,
denominators, intervals and per-class failures; this small pilot cannot certify general safety.
Owner confirms meaningful cases and thresholds before activation. Freeze prompts/model/contract
version before evaluation; do not tune on held-out failures and keep calling them held-out.

Knobs: reviewer context, discriminating-check selection, materiality, model, pass/time budget,
and later S1 thresholds. Change one justified factor at a time, maximum two tuning rounds per
evaluation cycle, then escalate a specific unresolved issue. Optimize escaped defects + rescue
turns + false blockers + cost per verified objective, not acceptance rate or number of reviews.
If S1 qualifies through A94/A95, reuse its one runtime and replay output; if it fails, leave it
off and continue the mandatory evidence gate. A96 remains optional with its original gates.
Compare P0's fixed tasks against the revised agent-facing flow: report per-task/manual context
and ID reconstruction, protocol retries, mismatches caught before spend versus at closure,
rescue/reserved touches, false blockers and cost/latency per verified objective. Exercise a
fresh session and context replacement. Distinguish deterministic replay from actual model
behavior; do not claim a causal improvement from unmatched work or changing models.
Acceptance requires automatic authoritative-context inheritance, actionable recovery and no
ritual extra dispatch on controls; report measured gains/regressions and sample limits.
Exit: explicit owner calibration decision, measured verdict and bounded pilot budget. A failed
classifier experiment may close A94 but cannot close A111's unmet objective.

### P6 — Production acceptance on useful work (depends on P4 + P5)

Owner selects one useful bounded engineering objective and one reasoning/research objective
with accessible evidence and agreed resource limits. ORACLE is optional; its specific acceptance
stays blocked until its owner supplies actual contracts/artifacts. Do not conduct market research
or touch protected datasets to demonstrate the harness.

Each pilot has one initial invocation and no rescue prompt. A legitimate reserved decision is
recorded separately from a rescue; report both rather than advertising zero intervention by
excluding inconvenient turns. Include a material rework path plus a sound first-pass acceptance;
the rework case may be a labelled isolated challenge, not deliberately corrupted production work.
Exercise crash/context replacement in isolation first; only inject live faults with explicit
authorization. Record which real production and isolated seams were observed separately.

Evidence follows original request → contract → dispatch → worker result → inbox wake → artifact
inspection/challenge → review → repair if needed → current independent verdict → atomic closure
→ UI/API outcome. Capture deployment versions, actual timings, usage/budget/overrun, operator
touches, and remaining limitations. Observe for 24 hours for duplicate wake/closure or stranded
review obligations; existing A105 acceptance still owns its natural three-completion criterion.

Exit: both useful objectives satisfy their authorized contracts, including negative findings
where appropriate; no fabricated success, rescue dependency or unenforced promised bound. A
genuine blocker produces a safe, useful outcome but does not count as successful-closure proof.

## Service boundaries — mandatory implementation checks

Code-configured limits below are per FastAPI/gateway process; they are not fleet-wide guarantees.
They describe bounds in the working tree, not production load measurements. Preserve permits until
the underlying DB/tool work ends, even if the HTTP waiter is cancelled.

- **Ingress/body memory:** capped mutating Case requests have a five-second streamed-body deadline.
  Bare `/api/cases` allows two 262,144-character text fields at up to 12 JSON bytes per character
  plus the 256 KiB envelope, for a 6,553,600-byte request cap and one concurrent read. Case spec
  authoring allows one 262,144-character text field under the same JSON expansion/envelope bounds,
  for a 3,407,872-byte cap and one concurrent read. Submissions are 64 KiB × 4; submission review
  and closure review are each 64 KiB × 2; contract revision is 64 KiB × 4. Other Case mutations
  are 256 KiB × 4. These seven separate pre-auth Case pools cap simultaneous raw Case-body buffering
  at 11.25 MiB per process. `/api/manager` and `/api/instructions`
  each admit two bodies of at most 3,983,872 bytes each; together, Case/Manager/Instruction pools
  cap raw bodies at 27,731,968 bytes (about 26.45 MiB). The turn-request create/edit routes are
  each 256 KiB × 4; its three 16 KiB control routes are each × 4, for another 2,293,760 bytes.
  All listed pools together cap raw bodies at 30,025,728 bytes (about 28.63 MiB), before decoded
  objects and Python/ASGI overhead. The body middleware transiently holds chunk buffers and a joined
  copy; full process RSS is not measured. Tests cover stalled reads, oversize bodies and gate
  rejection. Native proxy/ASGI transport buffers and hostile-input RSS at N=100 remain unmeasured;
  measure before a broader rollout.
- **Request/data size:** contract interpretation is bounded to 64 KiB and protected intake
  objectives to 8 KiB; each obligation
  and criterion has bounded strings, <=32 obligations/criteria; submissions accept <=32 claims
  with <=64 evidence refs per claim. Each canonical evidence ref is <=256 KiB and one evidence
  bundle <=1 MiB. Total Case
  submissions, revisions, closure reviews and evidence readers also have durable DB caps. Malformed,
  missing, cross-Case and nonterminal evidence returns a structured refusal. A prepared protected
  Worker context is one validated snapshot capped at 256 KiB; missing or oversized context blocks
  activation instead of dispatching a narrowed task.
- **Concurrency:** Case write handlers admit four requests, evidence reads admit four, and review
  receipt handlers admit two per process; all reject excess instead of queueing in memory. The DB
  managed-write lock serializes mutations. A one-reviewer-per-Case reservation and fleet-wide
  review cap are not implemented; P3 must integrate/provision the existing reviewer before any
  protected admission, and this per-process cap must not be described as global.
- **Timeout:** `_managed_write` gives its process lock plus SQLite busy wait one five-second
  deadline. Existing read snapshots have a ten-second cooperative SQLite VM budget where used; this
  is not a hard native-I/O, Python, response-serialization or socket deadline. The actual model
  reviewer path and persisted <=120-second review deadline are not implemented yet; they remain P3.
  Provider subprocess termination and ASGI/proxy slow-reader behavior need measurement and an
  explicit operational policy before pilots. A timeout/backing-store failure never records PASS.
- **Backing resources/data efficiency:** an unavailable canonical DB refuses mutation; evidence is
  resolved in indexed/batched DB reads, not an N+1 artifact loop. Reviewer/model absence remains an
  explicit P3 integration gate. No fallback store or unverified success is introduced.

Any limit not implemented or measured is a written P3/P4 deferral above, not an implicit guarantee.

## P0 findings — 2026-12-04

Re-grounded on `main` at `f011629` after PRs #301/#302; the earlier line references above are
historical. The repo venv is `.venv` (Python 3.12 here), with Python dependencies in
`pyproject.toml`; frontend dependencies use pnpm under `web/`. No live state or worker was touched.

### Current caller → authority → store → projection map

- Owner input can enter at Web `/api/manager` → `TaskOrchestrator.invoke_manager`, which opens a
  Case and stores the same objective as `objective_lock`, then sends a first assignment rendered
  from that objective. Existing Manager sessions receive Web/Telegram user turns through the
  managed session queue (`TelegramInterface` calls `submit_instruction`); Telegram has no separate
  Case-close/review route. A later MCP
  `open_case` (`scripts/mcp_manager.py` → `/api/cases` → `MeshDB.open_case`) stores the Manager-
  supplied objective and free-form criteria. Neither route stores a source-message/task identity
  and hash alongside the owner wording, creates interpretation revisions, or establishes
  controller-issued decision authority. `objective_lock` is the canonical stored string; no
  production writer changing it was found, but it does not prove which owner input it represents.
- `dispatch_worker` (`scripts/mcp_manager.py` → `/api/instructions` or `/api/sessions` →
  existing queue/worker) submits the Manager's `objective` as task description. A Case link and
  durable delegated assignment add membership, explicit worker disposition, recovery, and inbox
  delivery (PR #301); they do not automatically bind the original owner objective, full parent
  obligations, criteria revision, or accepted evidence to the worker task.
- Worker completion is execution state in the queue/task stores. Assignment outcomes are durable
  and visible through `get_case_brief`, but completion is not acceptance. Inbox consumption is
  independently recorded and assignment-specific review is checked before normal Case closure.
- `record_review` (`scripts/mcp_manager.py` → `/api/cases/{id}/review` → orchestrator →
  `flow_events`) records `review.accepted`, `review.rework_requested`, or `review.waived` with
  caller-supplied reason/task id. The route hardcodes `actor="manager"`; its shared bearer does
  not identify a session, so that actor field does not prove reviewer independence. Tagged task
  reviews acknowledge inbox delivery; that acknowledgment is not itself acceptance evidence.
  `append_flow_event` permits a tagged task ID when there is no matching delegated assignment,
  so legacy/generic task review events are also part of the future obligation-scope audit.
- `close_case` (MCP → API → orchestrator → `MeshDB.close_case`) is the normal terminal writer.
  It checks open children, approvals, text-matched criterion reconciliation, latest Case-level
  rework, and unresolved delegated assignments. It does not require immutable evidence receipts
  or an independent Case-level verdict. The optional advancement gate is **OFF by default**; when
  enabled it accepts two dispatches, any rework event, or a 40-character attestation, none of which
  proves useful contribution. The Web operator-close route defaults to waiving criteria, calls
  this closer with its default `outcome="closed"`, then appends `case.operator_closed`; the Work
  projection still buckets it as ordinary closed. That is cleanup, not evidence that the objective
  was satisfied.
- `MeshDB.update_flow_run` permits internal callers to write `status`; current call sites include
  resumable `blocked`/`open` transitions. It is not a public close endpoint. The legacy
  `scripts/backfill_stale_cases.py` writes `cancelled` directly in a one-shot cleanup transaction
  (with a `flow.status_changed` audit event); it does not mark successful completion. Internal
  forced-close call sites use `outcome="cancelled"` for withdrawn/abandoned work. All status writers
  and cleanup paths still need P2 bypass coverage. Case brief/read models expose lifecycle,
  assignment and latest-review projections, not objective/evidence-version acceptance.
- The Work API (`/api/work`, `/api/work/{case_id}`, Case timeline) reads the canonical flow row,
  links and events; `web/src/screens/WorkDetailScreen.tsx` offers operator close and the
  `work_read_model`/`workPresentation` layer treats `closed` as terminal without a success vs.
  cleanup disposition. The main Web work detail is read-only for evidence acceptance; the Manager
  performs review/closure through MCP. Telegram sends turns to a session and receives its result,
  not a second Case-review protocol. Server `case_bucket` treats `cancelled` as terminal, but the
  client `isClosedCaseStatus` helper does not include `cancelled`; affiliation labels can disagree
  if cancellation is used to distinguish cleanup. P4 must reconcile both projections.
- Claude session MCP children receive `AI_TEAM_SESSION_ID` from the per-session environment, and
  Codex MCP servers receive it in per-thread configuration. The Manager helper reads that value,
  but the control API authenticates with a shared dashboard/worker bearer; the session id is not a
  controller-verified reviewer principal. OpenCode MCP is server-process scoped and explicitly
  refuses per-session sender capability, so it has no equivalent scoped agent-sender identity.
  The inspected federation surface exposes read projections; no Case closure/review federation
  writer was found in this source audit (verify again when defining the P2 scope).
- The Scientific Governor is a documented six-question review convention and an available worker
  role loader; the manager-composed dispatch envelope is not controller-assembled authority or an
  enforced acceptance receipt. Existing fixture rendering does not establish model quality.

### Confirmed failure mechanics and minimal target

1. `_unreconciled_criteria` accepts a matching criterion string with `status="met"` (or
   `met: true`) without evidence identity or inspection receipt. Unknown labels alone do not
   resolve a different criterion; the exploit is an unsupported claim against the correct label.
2. `MeshDB.close_case` reads only the newest Case-level review event for rework. A later accept
   can therefore supersede an earlier Case-level rework even when the acceptance refers to a
   different task. The delegated-assignment SQL adds a per-assignment check, but ordinary tasks
   and future obligations are not uniformly bound to it.
3. Owner input is stored as the Case `objective_lock` string, but without a source-message/task
   identity/hash or authorized revision history; no production mutator of `objective_lock` was
   found in the current callsite audit. The controller does not build a versioned intent packet
   into dispatch. A worker can receive a narrower Manager-authored task without parent criteria or
   remaining obligations.
4. The actor label and review verdict are caller supplied under shared bearer authentication;
   there is no scoped expiring capability proving the reviewer is distinct from the author.
5. Attestation length and dispatch/rework counts are activity proxies. If the currently-OFF gate is
   enabled, they admit both pointless extra work and unsupported closure, while making a valid
   one-pass result pay an unnecessary gate.
6. Manual Web cleanup writes the same `closed` status as objective success after criteria are
   waived. Although `case.operator_closed` is in the event stream, the canonical Work bucket and
   compact session-affiliation status only project `closed`; UI/report consumers cannot reliably
   distinguish accepted success from deliberate cleanup without reading event history.

These are source-confirmed structural gaps, not claims about a particular historical scientific
incident. No authorized real delegation traces or owner-labelled ORACLE artifacts were present in
this turn; semantic-mismatch examples remain synthetic. Baseline focused tests were run with
`.venv/bin/pytest tests/test_case_closure.py tests/test_review_emitter.py --tb=short -q` and passed
(47 tests; no paid or live calls). The system `pytest` command is not on PATH; use the repo venv.
On `feat/a111-p0-regressions`, a strict-xfail regression exercises cross-scope review supersession
with a real temporary MeshDB, and an API-route regression invokes the real closer to verify
operator cleanup cannot be reported as successful closure. Both reproduce expected failures.
The focused three-module command
`.venv/bin/pytest tests/test_case_closure.py tests/test_review_emitter.py tests/test_control_api_work.py --tb=short -o addopts='' -q`
completed with **69 passed, 2 xfailed** in 20.10s. The reproductions are test-only; current behavior
remains uncorrected pending the review gate. The unassigned tagged task ID in the first test is
intentional: it models the generic review writer that current code permits when no delegated
assignment row exists.

Synthetic friction examples for P0 coverage (not historical incidents):

| Intended outcome | Context currently received / first divergence | Current tool behavior | Harness adaptation to test |
|---|---|---|---|
| Owner needs the complete Case objective achieved | Worker gets Manager's narrower `dispatch_worker(objective=...)`; parent criteria and remaining obligations are not automatically attached | Worker can complete and report a locally correct result | Controller assembles bounded current contract + parent obligations; regression rejects conflicting Case/revision |
| Owner needs an operationally useful result, not a proxy metric | Case criteria are free-form text; no typed population/operation/decision/evidence relation is enforced | Manager may label a matching criterion `met` without a checkable receipt | Require criterion-to-claim-to-evidence binding; leave semantic judgments to artifact review and calibrated evaluation |
| A valid one-pass negative result should close when evidence satisfies the contract | Execution is complete and evidence is valid, but the optional gate sees only one dispatch | Gate asks for more activity or a long exhaustion attestation | First-pass/valid-negative controls pass without ritual re-dispatch; unsupported claims still refuse |
| A rejected obligation must survive later unrelated task success | Rework and accept events share one Case event stream; closure reads the newest verdict | A later accept can hide older unresolved Case-level rework | Bind rework/acceptance to immutable obligation and submission identity; close checks every current obligation |

These rows are specification-level synthetic cases only. The development/held-out artifact set,
owner labels and actual friction counters are not prepared because no authorized real examples or
labels were available; P0 records that remaining preparation explicitly instead of inventing data.

### Bounded P0/P1 implementation plan

1. Keep test-only P0 reproductions for cross-scope review supersession and cleanup outcome, then
   before production edits add protected-Case RED tests for evidence-less `met`, missing independent
   Case-level receipt, valid fresh receipt, first-pass/negative closure, revision races,
   cancellation/recovery, author/reviewer identity, unauthorized Telegram users when the allowlist
   is empty, missing Telegram session ownership, and cross-Case/nonterminal evidence references.
   Legacy unprotected Cases retain explicitly labelled legacy behavior; migration never invents
   historical evidence or enrolls existing rows.
   A feature flag at Case birth enrolls new Cases as protected. Turning admission off blocks new
   protected Cases but never silently disables enforcement for an enrolled Case.
2. Capture original input at its trusted ingress. `/api/manager` stores the exact bounded objective
   and digest before starting the first Manager turn, keyed by its idempotent invocation identity;
   the resulting task ID is attached afterward with a CAS. For an existing Web/Telegram Manager,
   protected `open_case` requires a valid session-scoped capability. The controller resolves the
   active canonical turn for that capability's session, verifies its source is an external
   operator turn (not a worker wake/Manager continuation), and reads/hashes its stored prompt.
   It never trusts a Manager-supplied task ID or copied text as provenance. A Manager acting on a
   worker wake must continue its existing Case, not birth a new owner contract from the wake text.
   If there is no eligible active operator turn, protected Case creation is refused; legacy mode
   stays explicit.
3. Use additive tables in the current DB: immutable `case_intakes` keyed by Case (source kind/ref,
   exact bounded owner input or canonical task ref, digest, actor/identity and invocation ID); one
   source record is never replaced by a later interpretation. Immutable `case_contract_revisions`
   keyed by `(case_id, revision)` reference that intake and hold derived interpretation/criteria,
   creator, authorization and base revision. `case_obligations` hold stable obligation IDs,
   current revision, requirement and required/optional state; `case_submissions` are keyed by
   submission ID (Case, obligation, assignment/task, revision, claims, bounded artifact
   refs/digests, submitter); `case_review_receipts` are keyed by receipt ID (submission, revision,
   reviewer principal, verdict, controller-recorded inspected digests and challenge result). Keep
   bulk evidence outside event payloads. Revision activation uses one transaction with
   `UPDATE ... WHERE active_revision = expected_revision` CAS; submissions and receipts reject stale
   revisions and duplicate IDs. Rework creates a new submission for the same obligation; acceptance
   of an unrelated task cannot satisfy it.
4. Keep one capability table storing only a token hash plus capability ID, actual session
   principal, role, allowed actions, Case, assignment/submission, revision and expiry. A Manager
   session receives only a `create_case` credential at role boot; after Case admission the
   controller issues a Case-scoped Manager revise/close credential, a target worker submit
   credential for its exact assignment, and a fresh reviewer-only credential for one submission.
   An operator revision/waiver uses a distinct operator principal. On Web/API, only an explicitly
   configured `DASHBOARD_TOKEN` that differs from `WORKER_TOKEN` establishes that principal;
   `_dashboard_token()`'s worker-token fallback is never sufficient. On Telegram, protected
   authority requires a nonempty configured allowlist, exact membership in it, and an exact
   `session.owner_user_id == user_id` match. The current permissive cases (empty allowlist and
   unowned session) remain usable for legacy turns but cannot mint a protected authority. After
   those checks, ingress records the `user_id` on the canonical task and the controller binds any
   operator revision capability to that exact owner and source task. If neither trust path is
   available, protected enrollment/revision/waiver fails closed; shared worker bearer and
   caller-supplied actor text never establish operator authority. The controller mints agent
   capabilities only after resolving canonical session role and membership, then injects each into
   that session's own MCP environment (Claude) or thread's MCP environment (Codex).
   Agent tools send `Authorization: AITeamCase <token>`; validation binds the
   exact session/action/Case/assignment/submission/revision and expiry before body parsing. Shared
   bearer alone cannot create a review receipt; author and reviewer principal IDs must differ.
   OpenCode currently lacks per-session MCP; explicitly refuse protected Manager/reviewer operation
   there until its tool identity is safely isolated. Do not infer identity from
   `AI_TEAM_SESSION_ID` alone.
5. Worker submissions carry bounded references and claims, not self-certified acceptance. Initial
   supported evidence refs are task/result artifacts proven to belong to the Case via a Case task
   link or delegated-assignment membership, and registered jobs whose `launch_case_id` equals the
   Case or whose assignment joins to it. A job ref is accepted only after it is terminal and its
   canonical result is present. The evidence reader rejects cross-Case refs, unassigned task IDs,
   nonterminal jobs, arbitrary paths/URLs and protected data without explicit authority. Repository
   commit SHAs may be retained as provenance metadata, but are **not evidence** in the initial
   policy. Until a trusted controller reader records the actual bounded source snapshot and its
   digest, commit-only claims remain INSUFFICIENT. A dedicated
   `GET /api/cases/{case_id}/submissions/{submission_id}/evidence/{ref_id}` reader reuses
   `mesh_tasks`/the confined `results/<task_id>.json` fallback, checks encoded size before loading,
   caps each artifact at 256 KiB and each review bundle at 1 MiB, and records the server-computed
   digest on each read.
   The DB seam is `MeshDB.resolve_case_evidence_ref(case_id, ref_id)`: typed task/job references
   resolve only through canonical rows, and invalid, cross-Case, or not-yet-terminal refs raise
   `ValueError` for the HTTP layer to reject. A `job:<id>` is admissible only when its job row is
   linked by `launch_case_id` to this Case or its delegated assignment joins to this Case, its
   status is `done`, `failed`, or `lost`, and its durable terminal row has `finished_at`; that row's
   status/exit/tail fields are the canonical bounded job result. Tests cover a valid same-Case
   terminal job plus rejection of cross-Case terminal and same-Case running jobs. The protected
   Telegram seam is `TelegramInterface._is_protected_case_operator(user_id, session)`, which is
   true only for nonempty allowlist membership and exact non-null session ownership; tests cover
   empty allowlist and ownerless-session rejection while legacy access helpers retain their
   current permissive behavior.
   Reviewer read admission shares four slots; two independent reviews may run at once. The existing
   Scientific Governor worker receives controller-assembled contract, obligation and reference
   context plus the bounded content from that reader. Its final receipt can cite only digest reads
   recorded by the controller for that reviewer/session, submission and revision; missing or
   changed refs yield INSUFFICIENT. A reviewer worker may use its repository tools to investigate
   a commit, but that observation cannot satisfy evidence acceptance unless a future trusted reader
   records it. There is no new arbitrary command runner. Ordinary tests use fake reviewer behavior;
   actual model judgment stays behind explicit data/provider/budget and held-out quality gates.
6. P2 makes the only successful protected close a single DB transaction: recheck the active
   revision, every required obligation/submission/current receipt and reviewer independence in a
   bounded batched query; conditionally update the nonterminal Case (`status` and typed outcome /
   disposition) and append the event with a CAS. Protected `update_flow_run(status=closed)` is
   rejected; cancellation/abandonment remains explicit and cannot satisfy success. Manual Web
   cleanup uses the non-success disposition, and `/api/work`/UI project success vs cleanup.
   Retire the count gate and its public hint when this policy cuts over.
7. With the corrected P0 plan independently accepted on 2026-12-04, stage the additive P1 schema/API
   work on `feat/a111-p1`, with focused tests and measured boundary behavior. Keep the existing
   four DB-mutation and two concurrent-review ceilings, 64 KiB contract/submission payload,
   <=32 criteria, <=64 evidence refs, bounded reads, and explicit timeout/resource failures from
   the service-boundary section. Reuse the delegated assignment, queue, inbox, and existing closer;
   add no coordinator or review runtime.

Rejected: adding more Manager prose (does not prevent missing context); selecting only the latest
review or requiring longer attestations (does not bind evidence or obligations); treating task
completion/inbox consumption as acceptance (collapses execution and objective truth); and enabling
the Scientific Governor directly from its existing prose fixture (no scoped identity or evidence
receipt).

**Independent review 1 — 2026-12-04: not accepted for production implementation.** The reviewer
confirmed the criterion/review/identity gaps and found the operator-close cleanup projection gap.
Required corrections were: mark the activity gate default-OFF; do not claim a production
`objective_lock` mutator without a callsite; complete the `/api/manager`, Telegram, operator-close,
and status/projection trace; add the cleanup regression; and make enrollment, legacy compatibility,
CAS/obligation storage, capability issuance/transport, artifact inspection, and OpenCode support
scope concrete. The caller/projection trace, test and data-model plan above address those findings;
they require a second independent review before production code. No paid/model or live runtime
evidence was claimed. Timeout/quota policy is unchanged because no causal evidence supports
changing it. The model reviewer cost/latency remains behind existing authorization and calibration
gates.

**Independent review 2 — 2026-12-04: not accepted for production implementation.** The reviewer
found two remaining holes: a commit SHA was described as evidence without a controller-recorded
snapshot/digest, and the operator principal's credential boundary was unspecified. The plan above
now treats commit SHAs as provenance only (commit-only acceptance is INSUFFICIENT until a trusted
reader exists) and defines Web operator authority as an explicit dashboard credential distinct from
the worker token, with Telegram authority rooted in its authorized/owning user ID recorded at task
ingress. Missing either authority path fails closed. The reviewer also requested evidence-less
`met` and missing-review-receipt tests before source edits; these are now explicit in the TDD order.
A third independent plan review was still required at this point in the history; the later
source-grounding follow-up below records its acceptance before implementation began.

## Implementation map and verification targets

Use symbol lookup before reading/editing these modules; line numbers above are the inspected
baseline, not a permanent API. New acceptance helpers belong under existing `src/control/`,
not a parallel application. Exact new filenames are chosen in P0's bounded schema/API design.

| Stage | Primary files to read/change | Focused verification |
|---|---|---|
| P0/P1 | `src/control/db.py`, `src/control/routes/cases.py`, `src/control/control_api.py`, `src/orchestrator.py`, `scripts/mcp_manager.py`, `src/core/roles.py`, actual backend/MCP identity propagation | New regression module for contracts/authority plus real temp-DB migration tests; extend `tests/test_case_closure.py`, `tests/test_review_emitter.py` only for affected behavior. |
| P2 | Same closure/review DB/API/MCP seams; generic status/cleanup writers discovered in P0; affected role hints/flag definitions | Targeted acceptance/bypass/race tests; `tests/test_case_lifecycle_unwedge.py`, `tests/test_agent_inbox_delivery.py` where touched; architecture contract on merged HEAD. |
| P3/P5 | `docs/harness/scientific_governor_contract.md`, `docs/harness/roles/scientific_governor.md`, `src/core/roles.py`, existing dispatch/result seams, `tests/test_scientific_governor.py`; reuse `scripts/oracle/governor_metrics.py` fields and A94 replay if present | Offline artifact/challenge and strict verdict-schema tests; separately authorized real reviewer benchmark with hidden labels. No skipped test is a model evaluation. |
| P4 | Existing Case brief/boot, quota/admission/cancel/queue/inbox seams; `web/src/` actual Case/session consumers; relevant backend capability propagation | Select only touched module tests; offline cross-layer fake-carrier faults; pnpm related Vitest/typecheck/build for touched UI. Read-only health and deployment version evidence. |
| P6 | Existing deployment/observer tools and the selected objective's own artifacts | Explicit owner-authorized pilot; timestamped DB/API/UI trace and 24h read-only follow-up. No blanket pytest/e2e run or paid proof turn. |

Run `.venv/bin/pytest <explicit-targets> --tb=short` using the targeted-test selector and
inspect its collection before execution if a module's isolation is uncertain. Never run the
full suite, paid CLI or real e2e to validate these stages. Existing test guards remain intact.

## ACCEPTANCE — whole dispatch, not merely its substeps

1. P0–P6 evidence is attached, deployed revisions identified, A102/A105 original gates accounted for.
2. Contract revision and evidence identity bind every acceptance; raw owner intent survives
   interpretation, authorized revision, restart and context replacement. Missing provenance is visible.
3. Author self-approval, shared-token role spoof, stale review, unrelated verdict, waived-away
   blocker, cleanup and legacy/generic writes cannot produce protected successful closure.
4. Execution completion/inbox consumption remain functional before review; quota/cancel/unknown
   outcomes cannot silently satisfy acceptance. Fresh DB reconstructions preserve obligations.
5. Real discriminating checks distinguish objective satisfaction from correct-looking substitution;
   valid first-pass, negative and equivalent-prior-work controls pass without ritual extra work.
6. P0 failure traces have corresponding tool-boundary fixes and regressions; authoritative
   context/identity is inherited, material changes surface before consequential runs, and
   recovery explains next actions. P5 reports friction/rescue and quality against baseline.
7. Deterministic fault/race/migration checks pass; separately measured reviewer behavior meets the
   owner-agreed P5 thresholds. Offline wiring tests are never presented as model-quality evidence.
8. P6 useful-work observations demonstrate the original hands-off objective and honest bounds.
9. Single closer/queue/inbox/reviewer/S1 runtime; old count heuristic retired; projections and
   existing specs agree. Failed optional S1 work creates no duplicate mechanism or closure blocker.

## RESERVED DECISIONS — engineering vs creative/empirical

| Decision | Owner/default | Work that can continue |
|---|---|---|
| ORACLE's actual question, legitimate equivalence and scientific validity | Operator/domain owner; supplied prose examples are illustrative, not inspected incidents. | Generic contract, artifact-backed illustrative tests, authority and recovery engineering. |
| Material objective ambiguity or change of scientific target/acceptance | Operator, or explicitly delegated revision authority. Preserve original until resolved. | In-scope reversible work; no quiet narrowing. |
| Reviewer label disagreements and acceptable false-block/escape tradeoff | Operator calibrates P5 examples/thresholds; proposed floor above is not an empirical result. | P0–P4 isolated work and bounded benchmark preparation. |
| Worker restart/promotion | Existing operator decision, drain and ancestry evidence required. | Gateway-only changes and isolated tests. |
| Paid model evaluation, provider egress, production protected-Case enrollment and pilot limits | Operator approves concrete model/data/budget proposal; no authorization inferred from a planning request. | Offline tests; preserve A94 key/DB-copy and existing egress reservations. |
| Deterministic schema, transaction/idempotency design, single-path integration and truthful UI | Implementer owns within these invariants. | Execute without repeatedly asking routine design questions. |

Creative iteration is allowed on hypotheses, experiments and repair strategies within the
agreed question; it does not authorize relabelling a substep as the objective. A reviewer finding
is a contestable evidence claim, not domain truth. Resolve genuine disputes once with inspected
evidence, then escalate a material disagreement instead of looping reviewers.

## TYPE / SCOPE OUT

Execute the staged runtime work above with normal code PRs, review and checks. The
2026-11-17 preparation revision updates the packet and issue only; it is not runtime proof.
No speculative outer Governor/campaign runtime,
new message bus, scheduler, job-status store, generic role factory, model-selection classifier,
ORACLE research, hidden historical relabelling, or claim of infallible semantic verification.
Domain artifacts/access must be explicitly supplied or authorized. No worker restart, paid run or production
activation is authorized merely by creating this packet.

## End-state contract

This checks retirement of the known competing activity heuristic and table ownership. It is
necessary but not sufficient: P0's writer map and P2/P4 bypass/integration tests establish the
behavior the static checker cannot. Extend the contract to actual added acceptance tables in
P1 without weakening these assertions. Fixture seeding in `tests/` is not a production writer.
The existing offline `backfill_stale_cases.py` is permitted only for its inspected legacy
cancellation path, never evidence of successful closure; P0 must preserve that distinction.
No empty store rule is evidence that a gate exists.

```arch-contract
enforce: true  # holds since the work merged; policy_gate.py checks it on every pull request
scope: [src, config, scripts, tests, docs/harness/roles]
retired: [manager_advancement_gate_enabled, MANAGER_ADVANCEMENT_GATE, exhaustion_attestation]
stores:
  flow_runs: {writers: [src/control/db.py, 'tests/*', scripts/backfill_stale_cases.py]}
  flow_events: {writers: [src/control/db.py, 'tests/*', scripts/backfill_stale_cases.py]}
waivers:
  - match: 'retired:MANAGER_ADVANCEMENT_GATE'
    path: tests/test_case_closure.py
    reason: Regression injects a stale environment value to prove the legacy closer ignores it.
  - match: 'retired:MANAGER_ADVANCEMENT_GATE'
    path: tests/test_protected_case_api.py
    reason: Regression injects a stale environment value to prove protected close ignores it.
```

## TRAIL / EVIDENCE

Keep lifecycle, decisions and burndown in this packet. Put necessary separate evidence under
`evidence/A111_<stage>_*`, linked both ways. Evolve the existing Scientific Governor contract
for durable design; do not create a competing intent-gate spec or another roadmap.
Record stage PRs, targeted commands/results, baseline/current revisions, fault traces, benchmark
inputs/hidden labels/output identities, owner decisions, pilot timelines and cross-layer limits.
Never list a report's existence as proof of the underlying scientific claim.

Planning verification below does not satisfy runtime acceptance. Status became `active` on
2026-12-04 when P0 source mapping began; P0/P1 implementation and whole-objective acceptance remain
open. A commit or test count alone cannot close the dispatch.

### Planning verification — 2026-11-10

- Existing offline baseline: `.venv/bin/pytest tests/test_case_closure.py tests/test_review_emitter.py tests/test_scientific_governor.py --tb=short`
  → **51 passed, 7 skipped** in 9.71s. Skips are the seven unwired live reviewer cases; there
  were two dependency deprecation warnings. This is baseline mechanics, not intent-gate proof.
- Dispatch registry: 111 packets, 111 state blocks, no missing-state/proof/stale-active gaps;
  A111 remains ready. Generated views are produced by the existing tool/hook.
- Architecture contract is intentionally unmet on baseline HEAD because the count heuristic
  and exhaustion attestation still exist (30 retirement occurrences across the declared scope);
  implementation must retire them before A111 is done. The static contract does not certify
  semantic review or authorize direct DB edits.
- No ORACLE incident artifacts were supplied during authoring. Existing illustrative fixtures
  and the user's examples do not become verified historical cases through inclusion here.

### Preparation verification — 2026-11-17

- Revised scope and issue #292 retain P0–P6, canonical YAML identity/state and the architecture
  contract; stage dependencies, authority reservations and acceptance numbering checked.
- Documentation diff/whitespace checks pass. Dispatch audit reads A111 as ready; no A111
  state/proof gap. Audit used an existing working Python/PyYAML environment because this
  checkout's Windows venv exposes an incomplete `yaml` module. No dependencies were changed.
- This verifies job preparation only; implementation, model measurements and pilots remain open.

### P0 source-grounding follow-up — 2026-12-04

- The third independent review found two remaining admission gaps: protected Telegram authority
  must not inherit the legacy empty-allowlist or ownerless-session allowances, and job evidence
  must be proven Case-linked and terminal. The plan now preserves legacy access while requiring a
  nonempty allowlist plus exact session ownership for protected authority. It specifies a
  Case-scoped evidence resolver which rejects cross-Case and nonterminal job references and
  accepts only terminal rows with a durable result.
- Added strict-xfail RED tests for those two Telegram cases, cross-Case terminal jobs, same-Case
  running jobs, and a valid same-Case terminal job. The earlier unrelated-task review supersession
  and cleanup-outcome projection reproductions remain strict xfails. Focused offline verification:
  `.venv/bin/pytest tests/test_case_evidence.py tests/test_telegram_session_flow.py tests/test_case_closure.py tests/test_review_emitter.py tests/test_control_api_work.py --tb=short -o addopts='' -q`
  → **92 passed, 7 xfailed** in 22.44s. Xfails are the expected current-behavior gaps, not
  acceptance evidence. The independent P0 plan review accepted starting production work and found
  no remaining P0/P1 plan blocker. The reviewer did not rerun the focused suite. Before P1 closes,
  implementation verification must exercise the protections through the actual Telegram ingress
  and evidence API, including persistence of the trusted Telegram actor identity.

### P1/P2 implementation update — 2026-12-04

- Began the authorized runtime implementation on `feat/a111-p1`; the flag remains false by default.
  The first independent code audit rejected the patch with six actionable findings: stale closure
  reads, capability rotation not reaching live Claude/Codex sessions, missing protected Case birth
  for existing Managers, cached `/api/manager` results before credential checks, a generic DB close
  bypass, and pre-auth body reads without a deadline. A later trace also found missing full owner
  context in prepared Worker turns and a contract-revision race with active assignments. Added
  regressions and fixes for these paths. The fresh no-edit adversarial review is pending; P1/P2 are
  not marked closed yet.
- Claim-time Manager/Worker authority now follows the canonical task and exact current Case,
  assignment and revision into the backend session. Trusted existing Web/Telegram owner turns can
  birth a Case using a one-turn hashed authority. A later owner-turn contract revision requires the
  same original actor identity, one active human/operator turn and current Manager membership in
  the DB transaction; Manager MCP exposes a deterministic-idempotency revision tool. Shared worker
  bearer does not establish that authority. Worker submission still records bounded claims/evidence;
  closure receipts bind current reads for every required evidence ref. Contract revision returns a
  conflict while any delegated assignment is active, waiting, continuing or unresolved, or its
  active turn is queued, pending, claimed, running or `recovery_required`. This includes the short interval
  after a final disposition but before the task settles; the owner can retry after it resolves, so
  a prepared old-revision task cannot gain new-revision submission authority.
- At managed-turn preparation, the controller now loads the immutable owner input and latest
  interpretation, criteria and obligations with one assignment/contract query, validates the
  structure, and injects a JSON snapshot into each protected Worker turn. The serialized context
  is capped at 256 KiB and fails closed if malformed or oversized; task objective and expected
  deliverable remain visible as the bounded assignment slice.
- Rework/revision rotates the Case capability and rebinds the next safe Claude/Codex managed turn.
  Protected terminal state is writable only through the typed close path. `/api/manager` checks
  explicit dashboard credentials before cache lookup and binds replay to request content.
- The targeted touched-module suite reports 310 passed; this is offline mechanism
  verification, not reviewer quality, held-out accuracy or useful-work evidence. A task-server
  claim payload serialization error found in that run was fixed and regression-tested. No paid
  model call, protected production enrollment, pilot, worker restart or feature activation occurred.
- This implementation stage still needs fresh adversarial acceptance, the final targeted rerun,
  required CI, PR merge and authorized gateway deployment. P3 reviewer provisioning, P5 held-out
  judgment, and P6 pilots/24-hour observation remain open gates; whole-dispatch closure is not
  claimed.

### P1/P2 adversarial follow-up — 2026-12-05

- The cross-layer review found that `TaskOrchestrator.close_case` still applied the legacy
  dispatch-count gate before reaching the protected DB closer. That could reject an evidence-complete
  one-dispatch result. Removed the gate, runtime flag, attestation input/event and MCP guidance; the
  canonical protected DB acceptance checks remain authoritative, and a stale env value is inert.
  The Manager continuation plan remains a handoff record and does not substitute for evidence.
- The API contract coverage test found five protected Case routes without documented success
  envelopes. Added response models matching their existing JSON bodies and regenerated
  `docs/api/openapi.json` and `docs/api/ERRORS.md` from the application.
- The alternate `/api/sessions/{id}/turn-requests` path had two cross-layer defects: its auth
  adapter passed credentials where the auth dependency expected the request, and it omitted the
  trusted explicit-dashboard owner identity used by `/api/instructions`. Fixed the dependency call,
  shared the credential-gated actor derivation, and propagated it only for operator-authenticated
-  Manager turns. Added four pre-body read slots to turn-request create/edit and small mutation
  routes. The original 64 KiB bare-case cap also conflicted with the existing two 262,144-character
  intake fields. It is now 6,553,600 bytes with one admitted read; this preserves declared field
  limits even for JSON-escaped Unicode while keeping concurrent raw intake buffering bounded.
- The four failures in the first selector-direct run were resolved: valid oversized-field test input
  now reaches schema validation and returns 422; wait-group tests seed a canonical legacy Case
  because the runtime route correctly returns 404 for a Case absent from the DB.
- Final A111 cross-layer command: `.venv/bin/pytest -n 4 tests/test_body_cap.py
  tests/test_turn_queue_api.py tests/test_control_api_wait_group.py tests/test_control_api_write.py
  tests/test_protected_case_claim.py tests/test_protected_case_contract.py
  tests/test_protected_case_api.py tests/test_case_evidence.py tests/test_case_closure.py
  tests/test_review_emitter.py tests/test_control_api_work.py tests/test_control_api_auth_coverage.py
  tests/test_telegram_session_flow.py tests/test_turn_queue_producer1.py tests/test_turn_queue_4b.py
  tests/test_mcp_manager.py tests/test_claude_driver_manager_tools.py tests/test_delegated_assignment.py
  tests/test_build_info.py tests/test_manager_role.py tests/test_response_model_coverage.py
  tests/test_runtime_flag_names_registered.py --tb=short` → **463 passed, 126 existing
  `datetime.utcnow()` deprecation warnings** in 48.58s.
- Selector-direct set: `.venv/bin/pytest -n 4` on the 32 files listed by
  `python3 .claude/skills/running-targeted-tests/scripts/select_tests.py` → **719 passed, 268
  existing deprecation warnings** in 75.27s. The selector has no file-name match for
  `src/control/routes/cases.py` or `turn_requests.py`; mounted-router coverage is in
  `test_protected_case_api.py` and `test_turn_queue_api.py`. No full/e2e suite was run.
- `py_compile`, `git diff --check` pass. Dispatch audit: 121 packets, 0 missing/orphan state blocks;
  strict mode still flags unrelated stale A105/A117/A118 packets. A fresh independent no-edit
  code-review verdict is still pending. Manual adversarial review found no remaining P0/P1 in the
  merged implementation. Offline checks do not prove model judgment, held-out accuracy, protected
  production behavior or useful pilots.
- Required PR CI for merged PR #339 passed on `41defce8`: the standard test job completed in 3m48s
  and the isolated Docker job in 6m46s. The first CI run had exposed three regressions, all fixed
  before merge: the default Worker profile advertised `submit_case_evidence` without a claim
  capability (and Manager-server absence fell back to that profile); the generic 256 KiB Case
  pre-parse rule rejected schema-valid maximum-sized specs before Pydantic; and a Case-level-only
  legacy rework query stopped task-level rework from blocking close. The final implementation keeps
  the Worker profile empty and grants submission only to a Worker session holding a claim
  capability, adds a one-slot 3,407,872-byte spec-body cap, and checks Case-level and task-scoped
  rework independently. Final targeted revalidation passed 245 tests; `py_compile` and
  `git diff --check` passed. Gateway deployment is recorded below. No worker restarted and no protected
  Case feature flag was enabled.
- **Deployment — 2026-12-05:** deployed main `218b6b4` to gateway and task-server. Preflight was GO;
  online SQLite backup `/home/cifran/ai-team-data/backups/mesh-pre-218b6b4-20261205T1351Z.db`
  passed `PRAGMA integrity_check` at schema 51 (SHA-256
  `56a49bf509ef1fd1cfd4c717787ba525410b1b1a3b2573404834fdc38eb1099f`, 360,886,272 bytes).
  Migrations 52–53 applied; both Compose services are healthy and report build `218b6b4`, and the
  task-server reports schema 53, two online nodes, zero pending/claimed tasks and no degraded mesh.
  The two online workers report a build mismatch; no worker was restarted. `config.mesh.protected_cases_enabled`
  is `False` in both containers. Docker rollback image: `ai-team:pre-218b6b4`; deployed image:
  `ai-team:prod-218b6b4`; annotated remote tag:
  `deploy/20261205T1351Z-218b6b4`. The live-state probe reports zero main commits not deployed.
  The feature was not activated and no protected production behavior was exercised. The dispatch
  remains open for worker promotion, reviewer integration, held-out quality evaluation and pilots.

### Lead review of #292 — 2026-12-21

- **P1/P2 foundation retained. Whole-objective acceptance needs further work.** GitHub records
  six commits in [PR #339](https://github.com/nydiokar/AI-team/pull/339), merged at `41defce8`.
  Both required jobs passed on the [PR head](https://github.com/nydiokar/AI-team/actions/runs/47526310594)
  and independently on the [main merge SHA](https://github.com/nydiokar/AI-team/actions/runs/47526959750).
  The PR expressly kept #292 open. GitHub has no submitted PR review. The hand-back records
  earlier adversarial findings and a pending final independent verdict. Read the reported test counts
  as different selections at different revisions, not additive proof.
- The failure was at the existing tool and DB boundaries: a delegated slice could omit binding owner
  context, and lifecycle/reconciliation fields could stand in for proof. The retired activity gate was
  an optional proxy. Source and offline tests confirm that protected intake and claim preparation
  carry revisioned owner intent, and that evidence/receipts govern the existing atomic closer. The
  compatibility path for older Cases still uses legacy acceptance. There is no second production
  protected closer or active count gate. The retirement contract waives only the two tests that
  inject the old environment value to verify it is inert.
- **P3 is the next critical engineering gate.** The claim path in `MeshDB.issue_case_capability_for_claim`
  issues Manager and Worker grants. The reviewer grant API tests issue a credential directly through
  the DB helper. The Governor role loader has no production caller, and the opt-in benchmark skips
  inside the test body. A Case can enforce an independent receipt before close, but normal execution
  cannot yet provision the reviewer that produces it. Extend the existing delegated claim and inbox
  path with the fresh, bounded Governor assignment and verify the full receipt loop with fake model
  output before running any separately authorized calibration. Preserve an actionable fail-closed
  state when review is unavailable.
- **P4 projection repair.** The Work detail endpoint already returned the canonical flow record,
  including its disposition, but the Web adapter discarded it. The detail screen now displays
  verified closure, cancellation or missing verification from the existing payload. This is a
  projection increment. Review/rework read-back, recovery and budget acceptance remain open.
- **P2 orphan sweep repair.** The bulk cleanup route awaited the synchronous closer's result,
  raising after the first terminal candidate had already been cancelled. The mounted-router regression
  reproduced that failure against SQLite. The sweep now reports the closer's actual response and
  limits protected selection to the explicit dashboard operator, using the same actor attribution as
  manual cancellation. Legacy cleanup retains its existing credential and the same terminal writer.
  One sweep per gateway process is admitted, with at most 500 Cases and one batch of up to 1,000
  task links per Case. Existing Case middleware caps body reads and Pydantic rejects invalid limits.
  Unavailable DB resources return a structured refusal. A whole-sweep deadline and peak RSS under
  concurrent ingress are unmeasured. Keep these in P4 boundary verification before protected rollout.
- Live read-only inspection found both controllers healthy on `8b21c0f`, schema 56, two online workers
  with build mismatch, and `protected_cases_enabled=False` in both containers. This is deployment
  and admission evidence. It does not exercise a protected Case or satisfy A102/A105.
- [#352](https://github.com/nydiokar/AI-team/issues/352) explicitly consumes A111 and ends at the scoped
  engineering lane. It cannot replace this packet's reviewer evaluation or reasoning/research pilot.
  Keep #292 active for P3/P4 and the reserved P5/P6 decisions and evidence. No model evaluation,
  production enrollment, worker promotion or pilot was performed in this review.

## Milestone (burndown)

- [ ] P0: writer/bypass and failure/friction maps; baseline/valid controls; early evaluation preparation.
- [ ] P1: provenance/revisions, inherited assignment context, typed evidence/authority, migration and recovery guidance.
- [ ] P2: atomic current-evidence acceptance/closure; per-obligation rework; bypass tests; old heuristic retired.
- [ ] P3: independent existing reviewer integrated; artifact-backed challenges; actual opt-in model runner.
- [ ] P4: deployed build/capability reconciliation; A102/A105 evidence; truthful UI and verified limits/recovery.
- [ ] P5: held-out judgment and baseline friction/rescue comparison, bounded tuning and activation decision.
- [ ] P6: two useful objectives, no rescue dependency; separate isolated fault evidence; 24h observation.
- [ ] Final: architecture check, targeted tests, deployments, known limits and operator touches reconciled.

## Closure (fill only after the objective is achieved)

Open. A blocked promotion, missing domain evidence, failed quality benchmark or unobserved natural
completion stays visibly open. A stage may finish; the dispatch closes only on whole-objective
acceptance above, not on a commit, test count or an approved-looking report.
