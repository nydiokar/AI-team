# Track 01 — Generic formalization skill and blind evaluation

## Hypothesis
A reusable Lean-oriented specification skill applied before implementation or during review can expose missing logical obligations in stateful functionality, including defects not explicitly named in the skill.

## Authoring scope (blind)
The author receives only this design and the shared protocol. Do not provide the author with the held-out target, screenshot, known defect, evaluation rubric specifics or historical incident discussion. Build the skill outside the target repository or using synthetic examples; do not inspect target-specific implementation until the skill is frozen.

## Skill contract
Trigger on creation, extension or review of features, workflows and API pathways that alter domain behavior. Classify each change: stateful decision/transition, admission, resource arithmetic, data transformation, algorithm, or no material formalizable logic. Require a short reason for exemptions (e.g. cosmetic change, simple read-only plumbing). Do not require Lean for every endpoint regardless of value.

For applicable work, require:
1. Extract independent intent and actor-visible outcomes from requirements and domain contracts; list unknowns and contradictory requirements. Do not derive all obligations solely from existing code.
2. Model actors, inputs, states, events, guards, effects, outcomes and explicit exceptional cases. Separate persistent state, external effects and UI actions.
3. Select generic obligations: eligibility, transition totality over required events (not every conceivable event), determinism where intended, invariant preservation, reachability of required outcomes, resolution of nonterminal states, explicit rejection/error semantics where required, and idempotency where specified. Distinguish existence of a resolution path from guaranteed eventual resolution; the latter needs progress/fairness assumptions.
4. Encode executable Lean definitions and independently stated propositions. Use finite enumeration for counterexamples and induction for unbounded transition traces where warranted. Demonstrate reachable witnesses; no impossible preconditions.
5. Produce a traceability matrix linking requirement -> obligation -> Lean definition/theorem -> API/UI implementation -> conformance evidence. For UI, test visible actions and effects against the model; Lean alone does not inspect a browser.
6. Run the deterministic verification command; record verdict and counterexamples before implementation. Re-run after implementation. Escalate unresolved contracts, never invent a missing policy.

## Reusable assets
Create a repository-native agent skill (follow existing skill conventions), a small Lean library for transition relations, reachable states, invariant preservation and required-action coverage, a contract template, and a runner with synthetic passing/failing examples. Keep the library domain-neutral; no application-specific state names or special-case incident rules. Include a short example showing a proof by cases and an inductive trace proof. The skill is an instruction layer, not a guarantee of agent compliance; the runner and required artifacts provide enforceable checks for registered models only.

## Freeze and evaluation
Hash/commit skill, library, examples and obligation catalogue before evaluator access. The owner supplies a neutral review target separately. Two fresh agents receive the same repository snapshot, target scope, ordinary repository instructions and time budget; one uses normal review, one additionally uses the frozen skill. Neither receives known findings. Avoid prior conversation context and incident-specific prompts. Do not let either see the other's report. Preserve outputs before unblinding.

## Acceptance
PASS: skill-assisted run identifies the held-out defect independently, provides an executable failed obligation or concrete model counterexample, and demonstrates the corresponding implementation/UI mismatch. PARTIAL: identifies it only through ordinary review or proves a useful property without exposing the defect. FAIL: misses it despite adequate contracts, or requires target-specific tuning after freeze. INCONCLUSIVE: insufficient independent requirements, inaccessible UI/API or contaminated evaluation. Report baseline result separately: if both catch it, incremental discovery benefit is not demonstrated. Additional findings require reproduction. No automatic production fixes.
