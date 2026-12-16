```yaml
job_id: AGENT_122_AUTONOMY_BASELINE
created_at: "2026-12-16T10:10:59.199814+00:00"        # CANONICAL — set once at dispatch, never derive again
status: ready              # ready | active | blocked | done | dead
owner: ""
depends_on: []
results_ref: null             # -> DISPATCH_LOG.md section with the verdict prose
evidence: []                  # artifact paths that PROVE it ran (checked to exist)
updated_at: "2026-12-16T10:10:59.199829+00:00"
```

# DISPATCH — A122 · Freeze the minimum software autonomy lane

- **Level** 3 programme admission · **Type** read-only baseline and verification contract
- **Authored** 2026-12-16 · **Issue** [#352](https://github.com/nydiokar/AI-team/issues/352)
- **Entry** Operator asks the Manager to execute #352. **Branch** `main` for the receipt and documentation.

Read the [programme manifest](../../docs/autonomous-agent-system/PROGRAMME.md) first. Reuse [A111 P0](AGENT_111_INTENT_ALIGNED_VERIFIED_CLOSURE.md) for T01–T02. This gate establishes a credible starting point for the engineering lane.

## Task

1. Run the programme dispatch audit, `git status --short --branch`, and `git rev-parse HEAD origin/main`. Pin the base, known deployment versions and candidate role/carrier/profile. Use read-only health and capability checks when the applicable host and credentials are available. Trace the Manager intake, case policy, claim, evidence/check, reviewer, closure and read-back with writer and bypass references. Confirm whether the live Manager tool exposes the chosen backend and model. Keep unverified carrier evidence explicitly open for A125.
2. Freeze one engineering fixture with observable ordered dependencies. A save/reload fixture with a separately verified consumer path is suitable. Pin base, inputs, oracle commands, expected red/green, a weakened-test control, planted repair, stale-claim/lost-wake and legitimate authority-hold cases. Record which evidence is already reproducible and which check A123/A124 must implement. Keep held-out labels outside agent input.
3. Record the allowed grants, bounded fixture/test budget, planned reviewer and Manager/worker routing, candidate paths and exact later operational decisions. Use Luna/Terra for inventory and fixture preparation against fixed rules. A separate reviewer confirms writer coverage, the acceptance oracle and the scope.

## Acceptance

- [V01 and V02](../../docs/autonomous-agent-system/VERIFICATION.md#level-1--component-and-seam-correctness) for one engineering lane. Source and receipt mapping ties each reachable claim to its authority or a named absence. The oracle can distinguish a correct artifact, an incomplete result and a false pass.
- Publish `evidence/A122_ENGINEERING_BASELINE.md` with commands, pins, fixture/oracle digests, in-scope writer map, independent verdict and owned gaps. Record the chosen Case configuration and the verified or pending carrier prerequisites. Mark A123 eligible only after this receipt is accepted.

## Reserved decisions

Owner grants for model trials, repository/data access and production work are resolved at their applicable gate. This packet authorizes no runtime changes. A missing live receipt does not block a verified deterministic baseline.

## Milestone

- [ ] Baseline and writer map pinned.
- [ ] Independent oracle, bounded fixture and role routing frozen.
- [ ] A122 receipt accepted and published.

## Closure

Pending.
