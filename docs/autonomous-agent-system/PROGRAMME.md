# Minimum software autonomy programme

- **Programme ID** `MINIMUM_SOFTWARE_AUTONOMY`
- **Execution entry** [GitHub issue #352](https://github.com/nydiokar/AI-team/issues/352)
- **Implementation owners** [A111 / #292](../../.ai/dispatch/AGENT_111_INTENT_ALIGNED_VERIFIED_CLOSURE.md) and the existing owners of native recovery and field evidence
- **Specifications** [Master](../AUTONOMOUS_AGENT_SYSTEM_SPEC.md) · [Full backlog](BACKLOG.md) · [Component contracts](COMPONENTS.md) · [Verification](VERIFICATION.md) · [Model routing and budgets](EXECUTION_GUIDE.md)

## Entry and exit

Enter when the operator asks the Manager to execute #352. Start A122 from a pinned, clean Git base. Announce the selected stage, Case, scope and grant when taking ownership. The initial gate can recheck source and existing evidence while carrier, budget or pilot decisions are pending. To dispatch implementation work, record the approved lane, worker model/account, work/time envelope and permissions in the packet. Use existing authorization for routine in-scope dispatch, commits, pushes and PR completion.

The programme delivers one qualified engineering Case path for a well-specified product increment. The path preserves intent, executes in a bounded worktree, repairs a material failure in isolation, recovers across interruption, and returns a usable independently verified artifact. The live proof is one useful engineering objective on the qualified lane with one invocation, zero rescue prompts and a 24-hour follow-up. Every applicable gate below needs an accepted published receipt. An honest hold or safe operational failure preserves progress and leaves completion open.

The lane uses the protected API, one registered engineering profile and one qualified Codex role combination on an owner-controlled Linux carrier. Use a linear plan and bounded foreground subprocesses. Limit product execution to the approved checkout and local artifact handoff. Keep detached jobs, generic project writes, publication and deployment effects, protected inputs and further backends outside the product runner's authority. The delivery Manager publishes approved implementation and evidence using the repo workflow below. [Engineering scope and defaults](EXECUTION_GUIDE.md#what-the-minimum-lane-can-deliver)

## Dispatch graph

The programme selects among these five registered gates only. The YAML blocks in their packets own status, direct dependencies and evidence paths. The dispatch ledger is the human index. The test IDs in this table point to the existing verification contracts. The packets define the applicable positive and negative checks and the evidence expected before advancing.

| Gate | Direct dependency | Work consumed | Exit proof |
|---|---|---|---|
| [A122 · Baseline and oracles](../../.ai/dispatch/AGENT_122_AUTONOMY_BASELINE.md) | Operator starts #352 | T01–T02 engineering, A111 P0 | V01–V02 baseline and frozen oracle with scoped budgets. |
| [A123 · Protected Case](../../.ai/dispatch/AGENT_123_AUTONOMY_PROTECTED_CASE.md) | A122 accepted | T03 → T05 → T04, A111 P1–P3 | V03–V06 and I01 through real isolated intake, claims, review and closure. |
| [A124 · Bounded progression](../../.ai/dispatch/AGENT_124_AUTONOMY_PROGRESSION.md) | A123 accepted | T07 → T06 → T08 → T09, A111 P4 | V07–V10 and I02–I05 on the engineering lane, including faults and owner-decision resumption. |
| [A125 · Engineering qualification](../../.ai/dispatch/AGENT_125_AUTONOMY_QUALIFICATION.md) | A124 accepted | E01 engineering slice of T12; T13 and T14 engineering, A111 P5/P4 | Engineering fixture proof, exact reviewer scorecard, compatible field evidence and authorized pilot plan. |
| [A126 · Useful work and exit](../../.ai/dispatch/AGENT_126_AUTONOMY_ENGINEERING_PILOT.md) | A125 accepted and pilot explicitly authorized | T15 engineering, scoped Q04 observation, A111 P6 evidence | Useful engineering objective accepted and retrievable, zero rescue and 24 hours of verified settlement. |

These are coordination and acceptance gates. Record implementation increments under A111 or the existing owning packet, using stable T IDs to join the evidence. Create a child dispatch only for independently assigned work, with that owner's issue and evidence links. An entire parent packet such as A111 need not be marked done to consume a reviewed stage receipt.

## Manager runbook

1. **Get current state.** Read #352, this manifest, the current packet, and the linked component/test sections. Run the native dispatch audit. A122 is the initial ready gate. If one gate is active, resume its last published checkpoint. If a gate is blocked, read its recorded condition and keep the first unmet dependency visible. Read the existing parent's receipt before creating a work packet.

   ```bash
   uv run --locked --no-sync python scripts/dispatch/dispatch_state.py --audit | rg 'AGENT_(122|123|124|125|126)_'
   ```

   For settled gate rows, read the current packets or the [generated view](../../.ai/dispatch/_DISPATCH_STATE.md). The audit only lists individual open jobs. If all five are done, verify the final receipt and close or read back #352.

2. **Select the next gate.** The registry emits `READY_TO_UNBLOCK` for A123–A125 once their preceding packet is done and has existing evidence paths. Validate the specific accepted receipt and lane/revision match, then set **only that gate** to `ready`. A126 also requires the named pilot grant. If a gate has started and then hits a real external blocker, record the exact condition and use `--set <id> auto_unblock false` before setting `blocked`. This preserves the reason even though its predecessor has finished. Use `--set <id> owner <owner>` and `--set <id> status active` when picking it up. Update the matching ledger row. [Dispatch protocol](../../.ai/dispatch/CLAUDE.md)
3. **Choose and dispatch work.** Run mechanical inventory, test, checksum and scoring tasks with scripts where possible. Use the [task model matrix](EXECUTION_GUIDE.md#task-by-task-assignment) to choose deterministic lower-tier packets and Sol-led authority or recovery work. On the existing managed surface use `whoami`, `list_nodes` and `check_inbox` to resolve caller, carrier and prior delivery. Use `dispatch_worker` with `case_id`, `operation_id`, `files`, the qualified `cwd`/`node_id` and explicit `model` for a new worker, or a verified matching `session_id`. Put the base, exact checks and bounds in the objective and verify that the booted role, model and backend match. Use `arm_wait_group` where available, then yield. Before retrying a lost response, reconcile existing dispatch and settlement IDs. Resume the intended operation once. [Manager role](../harness/roles/manager.md) · [Managed dispatch tool](../../scripts/mcp_manager.py#L1820)
4. **Verify and publish.** An executor delivers a committed diff or a pinned read-only result. A separate reviewer exercises the gate's positive and negative checks at the named boundary, confirms scope and reads the joined receipts. For code, follow the branch, targeted CI, push/PR and self-merge workflow. Docs/evidence go to `main`. Check the committed evidence at the exact candidate revision. Put the stage verdict in the same dispatch packet, write the one gate receipt under `.ai/dispatch/evidence/`, register its path, set `results_ref` to the appropriate dispatch-index anchor, then mark the packet done and push the synchronized ledger and evidence. Use the already-published PR/commit and native Case or CI record to resume after a handoff. [Dispatch pipeline](../harness/dispatch_pipeline.md)
5. **Continue or pause.** Refresh the audit after each publication, including after process/session replacement. Continue from the first incomplete gate whose prerequisites and authority are satisfied. If proof fails, record the exact failed check, owner, next admissible repair or external decision, paid/elapsed limits and the latest committed reference. Keep an unresolved claim or effect fenced. Refund no uncertain attempt. Yield for the recorded event. Pause only the dependent work. On completing A126, add the final evidence link and lane verdict to #352 and close it. Keep the epoch, artifact and commits discoverable via the dispatch index.

Every accepted gate receipt records the gate and T/V/I/E/Q IDs, base and candidate commit/build/schema, selected role/model/carrier/profile, scoped grant and input digests, exact commands and verdicts, real consumer read-back, evidence joins and negative controls, independent reviewer and date, usage/timing, interventions, exclusions and next condition. Bound private evidence to approved links and hashes. Use `--set <id> evidence '[".ai/dispatch/evidence/<receipt>.md"]'` only for actual evidence. The audit checks dependency state and the presence of files. The reviewer establishes whether those files prove the gate. Apply [targeted-tests rules](../../agents/skills/running-targeted-tests/SKILL.md) before any app test. The tool's `--selftest` is a no-provider registry check.

## Full programme continuation

A122–A126 earn only the engineering claim. The [full M0–M5 gates](../AUTONOMOUS_AGENT_SYSTEM_SPEC.md#milestones) and [backlog dependencies](BACKLOG.md) define wider completion. Preserve the A111 stage owner and carry forward only exact compatible receipts. With a wider operator grant, complete the remaining T01–T09 slices, T10 project adapters, T11 Flow Markets, the remaining T12 portability, T13–T14 reviewer/backend qualification, the second T15 useful-work objective, and T16 repeated qualification and final audit. Each work packet binds to its existing issue or an independently assigned child under the backlog's registration rules. A126 evidence can count once at the matching A111/M5 seam. [Full completion contract](COMPLETION.md)
