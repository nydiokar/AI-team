# Lean evaluation programme

## Objective
Evaluate Lean 4 as a practical, reusable engineering capability in AI-Team and Flow Markets, not as a proof-count exercise. Three independent tracks test specification discipline, defect discovery and verified foundations.

## Shared protocol
- Inspect repository instructions, current branch, architecture, existing tests and CI before changing anything. Record commit, toolchain, relevant paths and baseline commands/results. Work in isolated branches/worktrees. No production deployment or live data mutation.
- Pin Lean 4 and dependencies; prefer core Lean and Std, justify Mathlib only when necessary. Do not introduce Lasm or MiniLean in this pilot. Keep verification isolated and reproducible via one command per track.
- Separate requirements, executable model, theorem statements, proof scripts, implementation mapping and runtime evidence. Explicitly document assumptions, numeric semantics, excluded states and trusted boundaries. A proof about a model is not a proof about production.
- Reject `sorry`, `admit`, `sorryAx`, and unapproved axioms in the transitive proof dependency closure. Audit theorem dependencies with `#print axioms`; document standard foundational axioms and any trusted computation. Do not silently weaken statements, add assumptions to exclude counterexamples, or use circular specifications. Treat toolchain warnings as errors where feasible; verify the gate actually rejects unfinished proofs.
- Require nonvacuity witnesses, boundary examples and at least one deliberately broken model or implementation per verified property family. Restore mutations afterward. For finite models, use executable enumeration to produce counterexamples; for general properties, use proofs or explicit counterexamples. A failed proof alone is not evidence of a defect.
- Map each claim to source paths, contracts and actual behavior. Use generated fixtures, differential tests or exhaustive finite conformance checks as appropriate; report their coverage limits. Never claim universal production conformance from sampled tests.
- Record time spent, human decisions, agent effort, baseline findings, Lean-specific findings, false positives and maintenance burden. Do not claim causal superiority from a single uncontrolled experiment.

## Execution order and isolation
1. Run track 01 authoring and freeze the generic skill before any target-specific evaluation. Keep evaluator-only material away from the author and evaluation agents. Run baseline and skill-assisted evaluations in separate fresh contexts on the same commit.
2. Run track 02 independently; exclude known defects and track 01 findings from novelty claims. Preserve the baseline review before formalization.
3. Run track 03 independently or in parallel; use actual repository contracts, distinguish existing from proposed functionality.

## Deliverables and decisions
Each track produces a design/assumptions record, Lean source and build instructions, evidence bundle, findings register and verdict (PASS, PARTIAL, FAIL or INCONCLUSIVE). Include exact commands, outputs, commit IDs, counterexamples, source references and a concise learner walkthrough explaining syntax and tactics. CI additions should be proposed or isolated until acceptance; no broad rollout. The human reviews domain contracts and authorizes any production fixes or permanent mandatory gates.

## Stop conditions
Default experimental cap: 6 agent-hours per track (track 01 may use 8 including evaluation); adjustable by the owner. Stop sooner when acceptance is reached, evidence is exhausted, or missing contracts prevent a defensible model. Record blockers rather than invent requirements. No expansion into concurrency, distributed deadlocks, compiler verification or whole-codebase proofs. No proof-count targets.

## Status
- 2026-12-26 — Track 01 complete: verdict **INCONCLUSIVE** (counterfactual PARTIAL pending owner contract ruling). See [`01-track01-final-report.md`](01-track01-final-report.md) and the evidence bundle [`track01/`](track01/). Before Track 02: exclude all Track 01 findings from novelty, and keep evaluator-only material out of any reviewer-reachable tree (the Track 01 key is committed here; reviewers must work from history-free snapshots that exclude this directory).
