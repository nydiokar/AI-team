# Design and verification boundaries

## Model semantics

The reusable library models typed states, events, successful
transitions and explicit rejection outcomes.

Successful traces are finite sequences of modeled transitions.
Rejected requests do not produce a successor state in the model.

External effects, persistence, concurrency, scheduling, network
behavior and UI rendering are not automatically represented.

## Numeric semantics

The synthetic voucher model uses Lean natural numbers.
Arithmetic is unbounded, with subtraction truncated at zero.
Machine integer overflow is not modeled.

The voucher limit is three. The model represents one voucher
rather than a shared or concurrent resource ledger.

## Finite coverage

The synthetic enumeration uses actor 7 in stored states and
selected events involving actors 7 and 8.

It includes limits zero through three, usage zero through each
limit, and selected valid and invalid requests.

This is exhaustive over the supplied state/event lists only.
It is not exhaustive over the underlying natural-number types.

The lists include invariant-violating states for negative checks.
Resolution proofs exclude such states explicitly.

The mutation reachability check is bounded to five transitions.
The mutation progress check examines a concrete nonterminal state.

## Proof scope

Universal proofs concern the declared Lean model, not production.

Executable determinism follows from pure function semantics.
Relational determinism requires independent analysis.

Resolution establishes existence of a finite resolving trace
under the stated progress and ranking assumptions.

Rejection existence is universally proved. Semantic correctness
of rejection reasons is checked over the supplied finite domain.

Idempotency is scoped to the named event.

## Trusted boundaries

- Lean kernel and pinned toolchain.
- Permitted foundational axioms.
- Python verification runner and manifest.
- Executable evaluation and counterexample enumeration.
- Accuracy and independence of domain contracts.

Allowed axioms:
- propext
- Quot.sound
- Classical.choice

## Mutation evidence

Mutations execute in isolated temporary Lean sources.
Original source hashes are checked before and after execution.

Behavioral mutations establish detector sensitivity for selected
defects. They do not establish universal proof sensitivity or
comprehensive defect detection.

The fabricated-axiom control exercises dependency inspection
and allowlist logic separately from the full registered-model gate.

## Production conformance

A model proof does not establish implementation correctness.
Each production claim requires traceability and independent
conformance evidence.

## Experimental limitations

The authoring process included manual and AI-assisted corrections
to the synthetic examples and verification tooling.

The assistant guiding those corrections had prior knowledge of
the held-out evaluation scenario. Consequently, strict author
blindness cannot be claimed.

No production implementation was inspected during these corrections.
No production defect-discovery result is claimed.
