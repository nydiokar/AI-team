# Generic obligation catalogue

Domain-neutral catalogue for stateful behavior. Each entry gives the intent, the
independent Lean statement (in `TransitionLib`), the finite counterexample pattern,
and the contract assumptions that must be stated before use. An obligation is
*selected*, not automatically imposed: record why it applies or why it was exempted.

Notation: `σ` = persistent state, `ε` = event/input, `ρ` = rejection reason,
`step : σ → ε → Outcome σ ρ` (executable model), `rel : Transition σ ε` (relational
model), `Inv : σ → Prop` (invariant), `guard : σ → ε → Prop`.

## O1 — Eligibility / guard exactness (`admission`)

- **Intent:** an event is accepted exactly when the actor's guard holds; otherwise
  the model returns an explicit rejection reason and does not mutate state.
- **Statements:** `GuardSound`, `GuardComplete`, `GuardExact`,
  `RejectionSpecified` (`TransitionLib/Obligations.lean`).
- **Finite counterexample:** enumerate `(s, e)` pairs; find `guard s e` with `err`,
  or `¬ guard s e` with `ok`, or `err` with an unspecified reason.
- **Assumptions:** guard is a contract predicate independent of the implementation;
  reasons are enumerated and actor-visible.

## O2 — Transition totality over required events (`stateful-decision`)

- **Intent:** every *required* event is handled from every *reachable* state in the
  stated domain. Non-required events may be rejected by O1.
- **Statements:** `TotalOnDomain` (with `domain` instantiated to the contract's
  reachable states).
- **Finite counterexample:** find `(s, e)` with `e ∈ required` and `step s e = err _`
  (or no relational successor) where `s` is reachable.
- **Assumptions:** `required : List ε` comes from the contract, not from the code;
  reachable state set must be closed under enumeration.

## O3 — Determinism (`stateful-decision`, `data-transformation`)

- **Intent:** for the same state and event the outcome is unique where the contract
  requires it.
- **Statements:** `DeterministicRel`, `DeterministicExec`.
- **Finite counterexample:** two distinct successors/outcomes for one `(s, e)`.
- **Assumptions:** where concurrency or external clocks make outcomes nondeterministic,
  record that explicitly and prove a confluent or commutative property instead.

**Proof scope:** executable determinism follows from pure function semantics; it does not establish runtime determinism under concurrency.

## O4 — Invariant preservation, per step and over traces (`stateful-decision`)

- **Intent:** no reachable state violates the stated invariant.
- **Statements:** `StepPreserves`, `Reaches.preserves` (induction over traces).
- **Finite counterexample:** a one-step transition from an `Inv` state to
  `¬ Inv`, or an executable enumeration witness violating `Inv`.
- **Assumptions:** `Inv` is independent of the implementation; initial states satisfy
  `Inv` (nonvacuity).

## O5 — Reachability of required outcomes / nonvacuity (`stateful-decision`)

- **Intent:** the required outcome is actually reachable from a concrete initial
  state; the precondition is satisfiable and the specification is not vacuous.
- **Statements:** `Reachable`, `WitnessReaches` (a concrete event list is the
  nonvacuity evidence that the initial and target states are inhabited).
- **Finite counterexample:** exhaustive bounded BFS finds no trace to the target
  (bounded: absence at depth `k` is not global impossibility unless closed).
- **Assumptions:** concrete witness state and trace event list; for unbounded states,
  a constructive witness rather than enumeration alone.

## O6 — Resolution of nonterminal states (`stateful-decision`, `algorithm`)

- **Intent:** a nonterminal state can be resolved; distinguish two strengths:
  - *Existence* (`Resolvable`): there is some finite trace to a terminal state.
  - *Guaranteed eventual resolution* (`TerminatesWithin` + totality + well-founded
    rank): every maximal trace reaches a terminal state, with no fairness assumption.
  - With a scheduler/fairness assumption, state that assumption separately and do
    not claim it from the model alone.
- **Statements:** `Resolvable`, `Progress`, `TerminatesWithin`,
  `guaranteed_resolution`.
- **Finite counterexample:** a reachable nonterminal state with no outgoing step, or
  a cycle with nondecreasing rank.
- **Assumptions:** explicit `terminal : σ → Prop` and rank/fuel function when
  claiming guaranteed resolution.

**Proof scope:** `guaranteed_resolution` establishes existence of a finite resolving trace under its assumptions. Universal maximal-trace termination is not separately proved.

## O7 — Explicit rejection / error semantics (`admission`, `resource-arithmetic`)

- **Intent:** failure is distinguishable from success and from "no-op"; rejected
  requests carry a bounded, actor-visible reason and leave persistent state intact.
- **Statements:** `RejectionSpecified`, `GuardExact` (O1). Rejection does not
  mutate persistent state by construction: `Outcome.err` carries only `ρ`, never `σ`.
- **Finite counterexample:** `err` with an unknown reason, or `ok` for a forbidden
  request; for an implementation that mutates persistent state before rejecting,
  pair the Lean mismatch with a runtime state diff.
- **Assumptions:** reasons are enumerated and part of the API or UI contract.

**Proof scope:** `RejectionSpecified` establishes existence of a rejection reason, not its semantic correctness. Reason correctness requires an independent expected-reason contract and a separate proof or scoped finite check.

## O8 — Idempotency (`stateful-decision`, `data-transformation`)

- **Intent:** repeating a specified event leaves the state as after the first
  application; safe retries at the writer.
- **Statements:** `IdempotentRel`, `IdempotentExec`.
- **Finite counterexample:** `ok s → ok s'` with `s' ≠ s` on a second application.
- **Assumptions:** idempotency is scoped to the named event(s), not all events.

**Proof scope:** `IdempotentRel` is conditional on both applications succeeding. `IdempotentExec` additionally requires successful repetition.

## O9 — Resource arithmetic (`resource-arithmetic`)

- **Intent:** numeric quantities obey declared bounds, units and monotone/rank
  behavior; zero, boundary, and overflow/unbounded cases are explicit.
- **Statements:** expressed as invariants `Inv` plus `TerminatesWithin` where a
  decreasing counter is used.
- **Finite counterexample:** boundary state (zero, at limit, at limit + 1) violating
  the bound or allowing unbounded increase.
- **Assumptions:** natural vs integer semantics, overflow behavior, and whether the
  budget is shared or per-actor must be stated before modeling.

## Exemption record

For any class marked `none`, record: `change`, `reason`, `reviewer`, `date`.
"Cosmetic" and "simple read-only plumbing" are valid reasons only when no decision,
mutation, or arithmetic is present.
