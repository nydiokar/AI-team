```yaml
job_id: AGENT_125_AUTONOMY_QUALIFICATION
created_at: "2026-12-16T10:10:59.834697+00:00"        # CANONICAL — set once at dispatch, never derive again
status: blocked              # ready | active | blocked | done | dead
owner: ""
depends_on: ["AGENT_124_AUTONOMY_PROGRESSION"]
results_ref: null             # -> DISPATCH_LOG.md section with the verdict prose
evidence: []                  # artifact paths that PROVE it ran (checked to exist)
updated_at: "2026-12-16T10:13:40.052652+00:00"
auto_unblock: true
```

# DISPATCH — A125 · Qualify the exact engineering lane

- **Level** 3 empirical evaluation and rollout · **Type** qualification gate
- **Authored** 2026-12-16 · **Issue** [#352](https://github.com/nydiokar/AI-team/issues/352)
- **Entry** Accepted A124 receipt. **Branch** `main` for evidence and approvals. Route fixes through their owning PRs.

Follow the [programme manifest](../../docs/autonomous-agent-system/PROGRAMME.md). Consume the T12 engineering fixture and T13–T14 engineering subsets under [A111 P4/P5](AGENT_111_INTENT_ALIGNED_VERIFIED_CLOSURE.md). Use one pinned candidate with named model, tool and privilege configurations.

## Task

1. Run E01 for the pinned engineering fixture. Verify independent check failure on base, an intact green check on the result, refusal of the weakened-oracle patch and durable result retrieval. Allow the deterministic fixture verdict and receipt scorer to run on scripts or a bounded lower-tier worker.
2. Verify role grants, worker build/incarnation, actual model/session/tool surface, mount and effect scope, cancel/settle, admission-off drain and compatible rollback on the selected lane. Reuse [A102](AGENT_102_UNIFY_BACKEND_PATHWAYS.md) and [A105](AGENT_105_CROSS_PROCESS_TURN_SIGNAL.md) compatible natural receipts with their original criteria. Prove actual scoped assignment delivery. [#228](https://github.com/nydiokar/AI-team/issues/228) retains its separate four-job gate.
3. Require A111/P5 acceptance for the chosen configuration or an explicit owner-approved engineering-only calibration under the programme guide. Freeze the engineering holdout, evaluator/model and thresholds before access. Collect at least 30 blinded artifacts per configuration, zero sentinel accepts, at least 90% critical-mismatch recall and at most 10% false blockers. Publish counts, limits and independent adjudication. Reuse compatible accepted evidence first. Ask only for a missing reserved decision.

## Acceptance

- [E01, Q01, Q02](../../docs/autonomous-agent-system/VERIFICATION.md) as scoped in the [execution guide](../../docs/autonomous-agent-system/EXECUTION_GUIDE.md). Record the real proof mode, builds and evidence formats. A missing natural receipt or reviewer authorization leaves production eligibility open while independent offline work continues.
- Publish `evidence/A125_ENGINEERING_QUALIFICATION.md` with independent verdict, exact matrix, receipt links, commands, results, effective grants, drain/rollback plan and any pending pilot-specific authorization. A125 completion qualifies the pinned lane. A126 waits for its explicit pilot grant.

## Reserved decisions

Field commissioning, provider/model spend, worker restart or promotion, reviewer data egress and live faults require the existing authorizations. Natural evidence must arise from eligible genuine work. No artificial replay satisfies the gate.

## Milestone

- [ ] Engineering oracle and consumer read-back pass.
- [ ] Pinned reviewer and carrier/rollout proof independently accepted.
- [ ] A125 receipt published and pilot-readiness disposition recorded.

## Closure

Pending.
