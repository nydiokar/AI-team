```yaml
job_id: AGENT_124_AUTONOMY_PROGRESSION
created_at: "2026-12-16T10:10:59.622845+00:00"        # CANONICAL — set once at dispatch, never derive again
status: blocked              # ready | active | blocked | done | dead
owner: ""
depends_on: ["AGENT_123_AUTONOMY_PROTECTED_CASE"]
results_ref: null             # -> DISPATCH_LOG.md section with the verdict prose
evidence: []                  # artifact paths that PROVE it ran (checked to exist)
updated_at: "2026-12-16T10:13:39.827887+00:00"
auto_unblock: true
```

# DISPATCH — A124 · Prove bounded progression and recovery

- **Level** 3 scheduling, containment and recovery · **Type** engineering integration gate
- **Authored** 2026-12-16 · **Issue** [#352](https://github.com/nydiokar/AI-team/issues/352)
- **Entry** Accepted A123 receipt. **Branch** Use existing owning branches/PRs for code and `main` for evidence.

Follow the [programme manifest](../../docs/autonomous-agent-system/PROGRAMME.md) and [A111 P4](AGENT_111_INTENT_ALIGNED_VERIFIED_CLOSURE.md). This gate proves one root Case keeps moving on authorized work and stops safely.

## Task

1. Finish T07 turn-only reservation, isolation, expiry and cancellation before enabling T06 advancement. Then check T08 native and assignment handoff on the selected carrier and T09 truthful read-back and scoped operator actions. Choose Sol for ordering, ownership and containment. Use lower-tier workers for frozen fault fixtures, typed projections and UI bindings.
2. Start a deterministic one-invocation Case with two ordered nodes. Prove successful predecessor acceptance releases the successor. Plant a material check failure, repair the affected node once, and observe independent acceptance of the final result. Exercise restart after admission/result, dropped or duplicate hints, wrong/stale claim, missing evidence, last-slot pressure and real subprocess cancellation. Include one unknown outcome that remains held, and a valid owner decision that returns a known resumable Case to execution.
3. Run targeted tests for affected files, such as `tests/test_agent_inbox_delivery.py`, `tests/test_turn_signal.py`, `tests/test_delegated_assignment.py` and `tests/test_turn_queue_a84_effects.py`, plus the joined engineering-lane fault fixture. Use controlled timing for state transitions and real isolated observation for process lifetime. Keep app tests provider-free. Run only the affected UI's related Vitest/typecheck if UI code changes.

## Acceptance

- [V07–V10 and I02–I05](../../docs/autonomous-agent-system/VERIFICATION.md) for the engineered scope. Count actual launch/claim/settlement events. Zero duplicate starts, unauthorized work, orphan obligations, premature slot release or fake closure. A recoverable fault must recover inside its grant. An ambiguous sidestep or detached job request stays held or refused. Measure the existing service-boundary checklist at every changed receiver.
- Publish `evidence/A124_PROGRESSION.md` with positive ordered progress, rework, dropped/replayed hints, controlled restart, denial, owner-decision resumption and cancellation/hold traces. Show result and reason at API/read-back after the Manager is unavailable.

## Reserved decisions

Use isolated faults. Active ingress limits and approved process bounds must hold in the selected runner before any qualification enrollment. Route native or field fixes to their existing owners.

## Milestone

- [ ] Enforced time/work/scope bounds precede automatic progression.
- [ ] Joined progression, repair, recovery, cancellation and read-back pass.
- [ ] A124 receipt accepted and published.

## Closure

Pending.
