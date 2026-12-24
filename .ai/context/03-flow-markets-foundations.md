# Track 03 — Flow Markets verified foundations

## Hypothesis
Lean can establish reusable mathematical guarantees for data and research primitives before downstream research/backtesting implementation, while potentially exposing defects in existing ingestion/transformation logic.

## Scope
Three candidate modules, ordered by priority. Implement the first two bounded modules; implement the third only if contracts and remaining budget support it. Inspect actual ingestion, persistence, release/snapshot and research contracts first. Do not build a backtester or redesign storage.

### A. Temporal integrity
Define event time, availability time, decision time, interval boundaries and data provenance according to real contracts. Event timestamp alone does not establish availability; account for bar close, publication delay and revisions where applicable. Use explicit UTC units and half-open intervals if consistent with existing contracts.

Define a causality predicate for observations available at decision time. Prove that compliant filtering/selection and composition of causal transformations preserve it, under explicit assumptions. Include nonvacuous witnesses and a mutation that uses future or not-yet-available information. If availability metadata is absent, document that blocker and prove only the narrower timestamp property; do not label it full look-ahead prevention. Test actual adapter/release/snapshot paths where mapping is possible.

### B. Partition and merge integrity
Define record identity (venue, instrument, resolution, timestamp or actual key), interval membership, ordering and uniqueness. Prove that splitting by a boundary and recombining preserves the original sequence or multiset under stated ordering assumptions; prove disjointness and coverage. For merge/dedup, specify conflict policy and prove preservation/uniqueness only under justified assumptions. Test exact boundaries, empty partitions, duplicates, gaps, conflicting records and unit conversions. Replay any counterexample against current transformation code with isolated fixtures. Do not infer that missing source candles are necessarily defects.

### C. Backtesting arithmetic (conditional)
Before implementation, define one narrow primitive such as fee-adjusted cash/position update or return calculation. Specify units, exact arithmetic or fixed-point rounding, valid inputs, fee timing and sign conventions. Prove a meaningful conservation or accounting identity and composition property. Include rounding/zero/negative edge cases as appropriate. If the contract is not approved, deliver a proposed specification and mark proof provisional. No claims about profitability, strategy edge or full backtest correctness.

## Reusable outputs
Create a small Lean library with domain definitions and reusable preservation/composition lemmas, isolated from production. Create a repository-native skill for future data transformations and research calculations: require temporal/identity/unit contracts, select applicable obligations, reuse existing lemmas, add conformance evidence, and document exemptions. Generate deterministic fixtures for production comparison where possible. Pin toolchain and provide a build gate. No runtime replacement or WASM integration in this phase.

## Acceptance
PASS: two meaningful property families proved with nonvacuity witnesses and mutation failures; at least one mapped to existing production behavior with reproducible conformance evidence; reusable theorem and skill demonstrated on a second operation or composition. PARTIAL: useful proofs but no credible production mapping, or only one family completed. FAIL: toy models or no useful assurance. INCONCLUSIVE: missing domain contracts prevent meaningful verification. A novel existing defect is a bonus, not a mandatory success condition; report separately with replay evidence. Proposed future logic is not production-verified.

Deliver source, proof/assumption inventory, implementation mapping, fixture tests, any counterexamples, reusable skill, CI command, learner walkthrough and verdict. Document which future changes would invalidate or require extending the proofs.
