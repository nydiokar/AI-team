# Dispatch-ready implementation backlog

[Master and milestone gates](../AUTONOMOUS_AGENT_SYSTEM_SPEC.md) · [Component contracts](COMPONENTS.md) · [Exact test scenarios](VERIFICATION.md) · [Minimum engineering lane and model assignment](EXECUTION_GUIDE.md)

These are work packets with stable specification IDs and no live dispatch status. Dependencies below govern acceptance and end-to-end proofs. Interface design, fixtures and read-only evidence collection may start earlier. When authorized, bind each to its existing issue or an allocated AGENT packet. For an A111-owned task, add the stable ID to its named stage and record evidence in A111. Split a stage into a child only when independent execution needs a separate owner. Link any new child issue to #292 for A111 work, #228 for assignment field evidence, or its named existing issue. Use one issue and one packet per independently assigned increment, avoiding duplicate parent issues. For new programme-wide tasks with no owner, link the master and relevant existing issues and allocate the next free AGENT number with the existing script. Carry over dependency and milestone exit criteria, use the standard packet template and ledger, and record proof in the assigned packet. Reserve a new branch per code packet using repository policy. The Flow Markets packet observes that repository's own work-record and branch policy.

For a compute-constrained software rollout, use the [programme manifest and registered dispatch gates](PROGRAMME.md) to resume the current stage and the [execution guide](EXECUTION_GUIDE.md) to assign models and record scoped evidence. The dependencies below apply to full tasks and full programme completion.

All implementation packets are Level 3 under the AI-Team rubric because they change or qualify autonomy, migrations, scope, or service boundaries. The two M0 audit/document packets can be commissioned independently as read-only work. Read the component and exact test contracts before editing. Begin with a failing discriminating case where feasible. Common stop conditions: identified duplicate owner, incompatible authority or schema, unavailable proof input, unacceptable scope expansion, or missing permission for a reserved decision. Preserve partial evidence and the exact missing decision. Production activation, paid provider/model work, reviewer data egress, live fault injection, worker restart/promotion, project branch integration exposing other owners' work, protected data and irreversible external actions require the existing applicable authorizations. An offline packet can finish while its separate empirical gate remains pending.

## M0 · Establish baseline and freeze checks

### T01 · Version, authority and ownership baseline

**Dependencies:** None. **Owner/scope:** Read-only audit of AI-Team and Flow Markets using existing A111 P0, A102, A105, #228, #347, #311 and A71 evidence.

**Objective and work:** Pin main/deployed build/schema, actual startup settings and eligible controllers/carriers. Trace intake, spec approval, plan, claim injection, job/evidence, reviewer, closure, direct writers, federation/read paths and every external action to authority, store and observed consumer. Mark earlier P0 items reused, regressed or missing. Enumerate producer and claim types that must use budget/authority, including wakes, roles and effect dispatch.

**Deliver/result:** Dated per-lane baseline and writer/bypass map, with source and receipt references, old-versus-current flags and owned gaps. **Tests/acceptance:** V01, no inferred activation and no unowned writer in release scope. **Stop:** If build or identity cannot be checked, mark that lane ineligible. Continue the rest of the map.

### T02 · Fixture and measurement contract

**Dependencies:** T01 inventory for freeze. Fixture preparation can start independently. **Owner/scope:** A111 P0/P5 preparation, AI-Team fixtures and Flow Markets read-only evidence.

**Objective and work:** Register fixed non-paid behavior fixtures, named critical sentinels, matched valid controls, and proof rubric for engineering/research/evidence-report Cases. Review baseline examples, separate authoring and labels, snapshot known data and take a no-model baseline for rescue/latency/usage fields where recoverable. Hold evaluator answer keys outside prompts and operator-controlled across future trials.

**Deliver/result:** Fixture IDs and manifests, hidden-label handling, adverse-case and timing oracles, and baseline receipt format. **Tests/acceptance:** V02. Each target outcome has an independent evidence oracle, the maximum-afforded trial schedule fits its caps, provenance and synthetic scope are explicit. **Stop:** Missing owner labels blocks protected model evaluation. Label-independent deterministic fixtures can ship.

## M1 · Finish evidence-bound protected closure

### T03 · Close residual intake and authority gaps

**Dependencies:** T01, T02. **Owner/scope:** A111 P1/P2 only. AI-Team Case routes, DB, claim preparation, role tools and brief.

**Objective and work:** Independently re-review merged P1/P2. Add the minimum server-owned versioned profile/grant resolver used by intake, with a deterministic fixture profile for M1/M2. Expose project/profile selection and bounded grants on the existing Web Manager form and API. Snapshot the profile before the initial turn. Bind full actor-scoped request identity across Web retry, API and durable writes, recover concurrent birth and resume the pending first turn without resubmission. Verify contract inheritance, revision fences and privileged acceptance bypasses. T10 extends this same profile contract for project adapters. Keep existing protected limits and migration semantics.

**Deliver/result:** Current bypass map, focused changes or carry-forward receipts, and mixed-version isolation proof. **Tests/acceptance:** V03–V04. Attempt forged revision/roles across supported routes, replay lost intake response and close, legacy and protected controls settle honestly. **Stop:** Unsupported backend identity stays gated. Route out-of-scope native recovery to its owner.

### T04 · Derive the intent contract and bind the plan to assignments

**Dependencies:** T03 and T05's scoped plan review path for acceptance. **Owner/scope:** AI-Team Case spec/decompose, scoped MCP, turn admission and assignment store. A111 consumes the shared seam.

**Objective and work:** Implement C1 contract derivation and C2 executable planning from the raw objective and pinned profile, through the existing planning turn and spec writer. Require mapping to all owner obligations, admissible evidence and witnesses, explicit handling of material ambiguity and review of the exact proposal and graph. Bind versioned approved nodes to managed admissions atomically and release dependents only on accepted input evidence. Expose progress in canonical reads. Use one-node and dependency paths without a second plan store.

**Deliver/result:** Schema/contract changes, migration/read-compatibility notes, canonical Case tool wiring. **Tests/acceptance:** V05. Invalid/stale/cyclic plan refused, concurrent dispatch returns one work identity, incomplete/invalid predecessor blocks, terminal execution alone cannot release dependents. **Stop:** Stop expanding beyond the existing Case DAG if the selected plan store cannot meet atomicity. Return the transaction conflict and minimal migration proposal to programme review.

### T05 · Provision the Scientific Governor through the real review path

**Dependencies:** T03. **Owner/scope:** A111 P3. AI-Team current Governor role, managed review turn provisioning, DB/router/MCP receipts, offline and opt-in benchmark runner.

**Objective and work:** Add fresh reviewer seat selection, typed packets, claim-bound limited capabilities, persisted deadlines and durable pending receipt identity for plan, submission and whole-outcome review. Plan review reuses the scoped reviewer provisioning and existing scored-spec writer. Implement and test that path with an explicit proposal fixture before T04 connects the live proposer. Route submission and closure verdicts to canonical receipts and accepted snapshot. Wire trusted check execution and read-back, and replace the skip-only benchmark with deterministic artifact fixtures and a separate credentialed runner.

**Deliver/result:** Reviewer/receipt wiring and independent benchmark entry point. No provider execution in this packet. **Tests/acceptance:** V06 and I01 with T04 at the M1 gate. Refuse author impersonation, missing evidence reads and stale digests. Close a matched legitimate result exactly once through normal entry. **Stop:** No independent/scoped backend session means that lane stays unavailable. Provider/labels pending means P5 stays open.

## M2 · Autonomous advancement, bounded recovery and visibility

### T06 · Persist the next action and converge after rework

**Dependencies:** M1 and T07 enforcement before integrated progression. **Owner/scope:** A111 P4. AI-Team Wake-Dispatcher, worker/Manager inbox, Case plan, review and close seams.

**Objective and work:** Implement C4 event-plus-bounded-scan reconciliation and durable repair/phase obligations. Advance automatically after each receipt, including choosing a later phase from accepted evidence inside the original grant. Recover acknowledged wake with missing next action, fence stale plan revisions, localize invalidation, and settle missing/late receipts and permanent terminal failures. Connect an accepted owner decision to automatic progression. Use existing inbox and queue. Leave backend-specific recovery to T08.

**Deliver/result:** One Case state-machine trace from intake through failed review, repair and acceptance, with canonical identities. **Tests/acceptance:** V07 and I02 on isolated carriers. Drop hints and responses and repeat a material failure. Require exactly one admitted logical action per attempt and no stranded obligation. I03 is a joint milestone gate with T08. **Stop:** Stop a run when no authorized useful next probe exists. Preserve evidence and typed reason.

### T07 · Enforce Case limits and scoped actions at the authorities

**Dependencies:** M1 and T01 writer inventory. **Owner/scope:** A111 P4. AI-Team managed admission/claim, job launch/registration, effect/approval seam and worker containment.

**Objective and work:** Implement C5 reservation, expiry and reconciliation for each producer from T01, including warm turns, reviewer, retry, wake and job. Establish an actual prelaunch managed job authority and sandbox lifetime fencing for the declared Linux lanes. Keep legacy registration behavior outside protected admission. Deliver a typed grant extension/denial/expiry path and authoritative effect fencing. Capture spend provenance as advisory. Prove allowed project effects only where the provider can reconcile by operation identity.

**Deliver/result:** Additive limits and durable accounting, shared gate changes, scope/containment evidence and risk/action table for supported profiles. **Tests/acceptance:** V08 at task close, then I04 at the milestone gate with T08. Race the last slot, expire the grant, lose settlement acknowledgement and interrupt. Require zero admissions past limits and zero duplicate effects. **Stop:** Exclude unbounded or unprovable lanes/actions. An unrestricted credential or runner is inadmissible for qualification.

### T08 · Close Case recovery and assignment integration gaps

**Dependencies:** T06, T07. **Owner/scope:** A111 P4 integration. A102/#311 and #347/A118 native ownership, #228 watched assignments. AI-Team recovery and spool, canonical inbox, boot/rebind and provider quota seam.

**Objective and work:** Prove Case/plan/reservation rehydration from current claims, job IDs, receipts and Manager lineage. Fault the controller, selected carrier, reviewer and native result acknowledgment in isolation. Fix only confirmed shared progression faults. File or consume native recovery work through existing owner, including current waiter vs host migration rules.

**Deliver/result:** Joined recovery traces, supported lane matrix, known hold conditions and owner links. **Tests/acceptance:** V09, I03–I04. Same authorized Case, no stranded obligation or duplicate billable/effect attempt, ambiguous effects held with reason. **Stop:** An unreconciled native result blocks that lane. No fresh-thread or model substitution as a recovery shortcut.

### T09 · Surface durable progress and owner decisions

**Dependencies:** T06, T07 and T08 for final integration. **Owner/scope:** A111 P4. AI-Team canonical Case brief, Case API and Web Work/Home/Approvals, transport adapter.

**Objective and work:** Project C7 status, reason, active version, provenance, resource/reservation and next action from canonical reads. Deliver stable retrieval of the actual outcome and approved artifacts via existing Web/API paths. Wire scoped owner decisions and cancellation through real UI/transport entry points, with expected revision and current hold. Keep migrations/new reasons backward-compatible and bound history and errors.

**Deliver/result:** API/schema coverage, browser read-back and handoff packet for a replacement Manager. **Tests/acceptance:** V10 and I05. UI/API agree during acceptance, rework, blocked/unknown and cancellation, and recover after disconnect. **Stop:** If authority unavailable, show structured unavailability. Never fabricate “clear”, success or zero use.

## M3 · Reuse the runtime across task classes

### T10 · Qualify the project profile and adapter seam

**Dependencies:** T08, T09 and M2 exit. **Owner/scope:** AI-Team C1/C5/C6 project configuration, trusted adapter call and evidence resolver. Coordinate with #117 at the adapter interface only.

**Objective and work:** Extend T03's pinned profile resolver with an allowlisted typed request/receipt interface and bounded evidence resolution. Fence actions by expected project state, Case authority and stable operation identity. Reuse existing managed work and evidence roots. Provide a fixture adapter and verify persistence/guards through normal intake and recovery.

**Deliver/result:** Typed contract, default-deny adapter registration and fixture, recovery and rollout documentation. **Tests/acceptance:** V11. Incompatible profile/version rejected, access limited to scoped artifacts, receipt replay/conflict checked at the authority, no project import or second scheduler. **Stop:** No adapter opens general shell, network or credentials to a protected agent. Unsupported projects are explicitly unavailable.

### T11 · Integrate Flow Markets checkpoint recovery

**Dependencies:** T10. **Owner/scope:** Flow Markets Programme, Dispatch and Research OS. AI-Team registered C6 adapter and normal protected Case. Pin integration source and confirm ownership before changing either research or operations branch.

**Objective and work:** Resolve the documented integration and inheritance gaps with the project owner. Add one resumable project operation around the canonical register/link/checkpoint writers using expected checkpoint identity and the project lock. Ensure ordinary project paths cannot act on incomplete handoffs. In a fresh equivalent fixture, use one managed continuation to read the prior evidence, choose and preregister a justified follow-up, and call the operation. Interrupt this same invocation after registration. Recover link/checkpoint without another prompt, study, or human state repair. In a separate admitted synthetic Case show a valid negative/mixed result, independent reproduction and the correct next action or stop.

**Deliver/result:** Project-side operation, focused regression tests, synthetic traces and separate scientific/domain decision receipts. **Tests/acceptance:** V12, E02. Fault between each file mutation, replay without a duplicate job/study or unauthorized look, prove unchanged scientific scope and O2 when appropriate. **Stop:** Do not merge over outstanding local edits or choose project branch authority by default. Missing approved real data holds live science only. No protected exposure or financial operation.

### T12 · Demonstrate engineering and evidence-report portability

**Dependencies:** T10. **Owner/scope:** AI-Team fixture projects/approved worktrees and evidence packs, C6 profile and C3 evaluation. Independent of T11 changes.

**Objective and work:** Implement/configure an engineering proof (pinned revision, baseline failing behavior, repaired check, acceptable diff) and a non-code source reconciliation proof (finding-to-source, coverage, contradictions and explicit unknowns). Drive both via the same protected API and existing reviewer. Prove one single-node and one dependency plan.

**Deliver/result:** Two pinned fixture profiles, rubrics, adverse and valid artifacts, traces and evaluator versions. **Tests/acceptance:** V13, E01 and E03. Incorrect polished results are rejected, useful work closes, identical controller binary and contract semantics. **Stop:** Missing source permission or unverifiable objective becomes explicit blocker, with no arbitrary “good” label.

## M4 · Qualify model judgment and deployment lanes

### T13 · Held-out evaluator qualification

**Dependencies:** T05, T11, T12 and M3 exit. **Owner/scope:** A111 P5 (one evaluator and calibration run). AI-Team benchmark, blinded labels and approved provider scope.

**Objective and work:** Freeze reviewer/model/profile/check versions, run calibrated development pairs then the held-out set, tabulate sentinel escapes, recall, false blockers, localization, intervals, usage and rescue friction. Verify label isolation. Return failures to their existing P3/P4 owner and freeze a fresh held-out cohort after changes.

**Deliver/result:** Q01 scorecard and independent acceptance, or failed qualification with reasons and no enrollment. **Tests/acceptance:** V06 benchmark/control regressions and Q01 thresholds. **Stop:** No owner-approved labels/data/model budget, any critical sentinel escape, or two exhausted tuning rounds triggers a bounded stop. Preserve failures and use new held-out labels if resuming.

### T14 · Verify eligible carriers, read-back and rollout

**Dependencies:** T08, T09, T11, T12 and M3 exit. **Owner/scope:** A111 P4 operational seam, consume A102 S3, A105 natural observations and #228 field receipt. AI-Team controller/worker/runtime config and deployment runbook.

**Objective and work:** Pin candidate images and per-role/backend capabilities. Check scoped credentials, compatibility, quotas, recovery and project permissions. Consume compatible natural receipts and rehearse recovery and schema-compatible drain/rollback offline. If field evidence requires enrollment, authorize only a named commissioning window after T13/P5 and passed prechecks, with a lane/Case allowlist, explicit caps and rollback trigger. Observe authorized genuine work and record the disposition. Full T14 acceptance still precedes T15. Missing genuine natural work leaves the corresponding gate open.

**Deliver/result:** Cohort-to-lane build/config matrix, A102/A105/#228 evidence links, rollback and stop conditions. **Tests/acceptance:** I03–I05 on pinned candidates and Q02. Keep A105 three natural receipts ≤2 seconds and 24 hours separate. **Stop:** No worker restart without authorization. Mismatch alone never justifies restart. Missing natural proof blocks qualification of the affected production claim.

## M5 · Prove useful autonomy and close the programme

### T15 · A111 useful-work pilot

**Dependencies:** T13, T14 and M4 exit. **Owner/scope:** A111 P6, AI-Team and two authorized real work contexts. Use P6 evidence once.

**Objective and work:** With explicit approved data/model/spend scope, activate bounded enrollment for eligible lanes, one invocation each. Verify one useful engineering and one useful reasoning/research outcome, with a sound first pass and material rework demonstrated across the live or labelled isolated cohort as P6 allows. Capture every owner touch and 24-hour follow-up. Stop new enrollment on critical failure.

**Deliver/result:** Live Case receipts, versions, honest terminal states, independent work acceptance and observation record. **Tests/acceptance:** E04 and A111 P6 exit. Both real objectives verified, no rescue. **Stop:** Any critical invariant, unsafe grant, or admitted work beyond the approved envelope pauses new intake. Exercise live faults only with explicit fault authorization.

### T16 · Repeat qualification and final independent audit

**Dependencies:** T15. **Owner/scope:** Programme completion, AI-Team and authorized project profiles, evidence aggregation only.

**Objective and work:** Execute the frozen Q03 cohort across task classes and qualified backends, attach earlier matching receipts without double-counting, review all traceability rows, classify failures and perform Q04 read-back. Collect independent reviewer verdict and owner release scope. Publish one programme proof index in closure evidence.

**Deliver/result:** Completed or failed qualification, lane and profile coverage, measurable limitations and exact reopen conditions. **Tests/acceptance:** Q03–Q04 and the completion contract. No exemptions based on merged task count. **Stop:** Rescue, false acceptance, unproven effect or missing cohort invalidates completion. Return to the smallest owning milestone and rerun affected proof on a frozen candidate.
