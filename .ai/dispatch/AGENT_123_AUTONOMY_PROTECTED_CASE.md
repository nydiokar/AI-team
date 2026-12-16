```yaml
job_id: AGENT_123_AUTONOMY_PROTECTED_CASE
created_at: "2026-12-16T10:10:59.409871+00:00"        # CANONICAL — set once at dispatch, never derive again
status: blocked              # ready | active | blocked | done | dead
owner: ""
depends_on: ["AGENT_122_AUTONOMY_BASELINE"]
results_ref: null             # -> DISPATCH_LOG.md section with the verdict prose
evidence: []                  # artifact paths that PROVE it ran (checked to exist)
updated_at: "2026-12-16T10:13:39.591551+00:00"
auto_unblock: true
```

# DISPATCH — A123 · Verify one protected engineering Case

- **Level** 3 protected authority · **Type** engineering integration gate
- **Authored** 2026-12-16 · **Issue** [#352](https://github.com/nydiokar/AI-team/issues/352)
- **Entry** Accepted A122 receipt. **Branch** Use the owning A111 branch/PR for code and `main` for evidence.

Follow the [programme manifest](../../docs/autonomous-agent-system/PROGRAMME.md) and [A111 P1–P3](AGENT_111_INTENT_ALIGNED_VERIFIED_CLOSURE.md). Establish deterministic end-to-end acceptance through the real protection boundaries.

## Task

1. Re-audit the A111 implementation at the pinned base. Use the existing owner for the confirmed T03 intake/profile and claim gaps, then T05 managed plan/submission/closure review, then T04 derivation and approved one-node dispatch. Freeze the two-node dependency contract for A124. Sol owns authority and transaction changes. Assign fixed DTOs, check adapters or negative fixtures to Luna/Terra after the invariants are reviewed.
2. Build the I01 integration fixture with temporary SQLite, real API/MCP authorization and claim paths, registered checks and deterministic model responses. Enter with the raw objective. Run it through contract, reviewed plan, authorized worker, evidence, fresh reviewer and authoritative closure. Capture original Case/turn, claims, artifacts, check/review digests and durable final read-back.
3. Run targeted protected API, claim, contract and evidence tests for affected seams, plus the joined I01 test. Target examples are `tests/test_protected_case_api.py`, `tests/test_protected_case_claim.py`, `tests/test_protected_case_contract.py` and `tests/test_case_evidence.py`. Add a focused joined test where existing fixtures lack it. Record the exact `.venv/bin/pytest --tb=short <targets>` command after the fixtures are inspected. Keep ordinary tests provider-free.

## Acceptance

- [V03–V06 and I01](../../docs/autonomous-agent-system/VERIFICATION.md) through the same fixture. Concurrent/lost-response intake converges on one Case and turn. Changed body, wrong identity, stale revision, wrong graph, forged reviewer and incomplete evidence leave the wrong result unaccepted. A current scope-bound review closes exactly once. Replays produce the same result. Positive tests enter through the real routes and claims.
- Publish `evidence/A123_PROTECTED_CASE.md` with independent review of the committed diff, targeted commands/result lines and the joined accepted and refused traces. Review the existing A111 stale-flag negative controls in the retirement check without counting test-only setters as production readers.

## Reserved decisions

Any wider scope or unenforced authority needs an approved design change. Deterministic proof only here. Empirical activation is gated at A125.

## Milestone

- [ ] A111 P1–P3 changes or compatible receipts joined.
- [ ] I01 genuine close and all scoped negative controls proven.
- [ ] A123 receipt accepted and published.

## Closure

Pending.
