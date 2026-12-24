# Track 02 — Unknown logical defect discovery

## Hypothesis
Formalizing real AI-Team domain logic and attempting to establish independently motivated properties can reveal a previously unknown implementation defect, beyond the held-out incident.

## Scope and selection
Inspect task lifecycle, dispatch/admission, retry/recovery, cancellation and ownership handover contracts. Prefer bounded sequential state logic and pure decision functions; avoid distributed concurrency and deadlock proofs. Quota arithmetic is eligible only if evidence shows meaningful composition complexity. Exclude known reconciliation defect from novelty claims.

Rank at least three candidate surfaces by operational impact, contract clarity, formalizability, likelihood of a meaningful counterexample, and conformance feasibility. Choose one primary and at most one fallback. Do not select solely because a proof is easy.

## Method
1. Perform a bounded conventional review first; freeze findings and existing test coverage. Register intended properties before constructing the model, citing independent requirements and source contracts. Distinguish inferred expectations from established requirements.
2. Extract actual transitions/guards and data domains into executable Lean definitions. Include error paths, retry exhaustion, cancellation, stale events and duplicate operations when supported by the chosen scope. Do not idealize away actual behavior. Document mapping and assumptions.
3. Check meaningful obligations: reachable-state invariant preservation, forbidden transition sequences, required outcome reachability, idempotency or bounded recovery as appropriate. Use executable finite exploration with explicit bounds and witness traces, then general proofs where feasible. A timeout or unsolved goal is not a counterexample.
4. For a counterexample, replay the exact inputs/event sequence against the real implementation in an isolated test. Establish expected vs actual from a defensible contract. Classify model error, contract ambiguity, existing known issue or novel confirmed defect.
5. For a successful proof, mutate a meaningful guard/transition and demonstrate that the obligation detects the regression. Report production conformance separately. Do not fix production without authorization; propose minimal correction and regression test.

## Acceptance and evidence
PASS: at least one novel, contract-backed defect with Lean-generated or Lean-validated counterexample and reproducible production-code test, not present in the frozen baseline. PARTIAL: meaningful verified property or novel issue found by conventional review only. FAIL: no meaningful additional assurance within budget. INCONCLUSIVE: insufficient contracts or inaccessible implementation. Record novelty limitations: prior history may be incomplete, and one experiment cannot establish causal superiority.

Deliver candidate ranking, baseline, preregistered obligations, Lean project, commands/results, counterexample traces, implementation replay, finding attribution, minimal fix proposal, learner walkthrough and verdict. No requirement to manufacture a bug.
