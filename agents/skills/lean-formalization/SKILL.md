---
name: lean-formalization
description: Apply Lean 4 specification discipline to features, workflows and API pathways that alter domain behavior. Trigger on creation, extension or review of stateful decisions, transitions, admission rules, resource arithmetic, data transformations or algorithms. Classifies the change, elicits independent obligations from domain contracts, produces a reusable transition model with executable counterexamples and axiom-audited proofs, and maps each claim to implementation and conformance evidence.
---

# Lean formalization skill (generic)

This skill is an **instruction layer**, not a guarantee of agent compliance. The runner
(`scripts/verify.py`) and required artifacts provide enforceable checks **for registered
models only**. A proof about a model is not a proof about production: the traceability
matrix and runtime conformance evidence are what connect them.

## 1. Trigger and classification

Apply this skill to creation, extension, or review of any feature, workflow, or API
pathway that alters **domain behavior**. First classify the change into one or more of:

| Class | Typical signal | Minimum formal artifact |
|---|---|---|
| `stateful-decision` / `transition` | state changes, event handling, workflow routing | transition relation, invariants, required-event coverage, trace proof |
| `admission` | authorization, eligibility, validation, guard | guard/eligibility iff, explicit rejection semantics, wrong-actor/no-mutation check |
| `resource-arithmetic` | counters, budgets, limits, quotas | numeric semantics (bounded/unbounded, overflow, zero, negatives), rank/termination where relevant |
| `data-transformation` | mapping, parsing, projection, normalization | total function, determinism, round-trip or invariant preservation |
| `algorithm` | search, scheduling, ordering, reconciliation | termination ranking or explicit boundedness, determinism where intended |
| `none` | no material formalizable logic | one-line exemption reason |

**Exemptions are allowed, but must be justified.** A short written reason (e.g.
"cosmetic CSS color change", "read-only plumbing passing an existing validated value
unchanged") is required; do not require Lean for every endpoint regardless of value.
If a supposedly `none` change turns out to make a decision or mutate state, reclassify.

## 2. Elicit intent independently

Before reading implementation:
1. Extract independent intent and **actor-visible outcomes** from requirements and
   domain contracts. Do not derive all obligations solely from existing code.
2. List **unknowns and contradictory requirements** explicitly. Escalate unresolved
   contracts; never invent a missing policy to make a proof go through.
3. Record assumptions, numeric semantics (integer vs natural, overflow, zero,
   negative values), excluded states, and trusted boundaries (clock, DB, external
   services, UI rendering).

## 3. Model actors, events and state

Use `lean/TransitionLib/` (core Lean + Std only; no Mathlib, Lasm or MiniLean in
this pilot):
- actors and inputs as explicit types/parameters,
- persistent state vs external effects vs UI actions as separate descriptions,
- events, guards, effects, outcomes, and explicit exceptional/rejection cases,
- an executable transition function (`σ → ε → Outcome σ ρ`) paired with independently
  stated propositions, not propositions read off the implementation.

Keep the library domain-neutral: no application-specific state names and no
special-case rules for particular incidents.

## 4. Select generic obligations

Pick only obligations justified by the contract (see
[`references/obligation-catalogue.md`](references/obligation-catalogue.md)):

- **Eligibility / guard exactness** — admission iff acceptance, explicit rejection reason.
- **Transition totality over required events** — required events only, not every
  conceivable event.
- **Determinism** — where intended; justify non-determinism otherwise.
- **Invariant preservation** — per step and by induction over traces
  (`Reaches` in `TransitionLib/Core.lean`), including a proof by cases example.
- **Reachability of required outcomes** — nonvacuity witness, no impossible preconditions.
- **Resolution of nonterminal states** — distinguish *existence of a resolution path*
  from *guaranteed eventual resolution*; the latter needs an explicit progress,
  ranking or fairness assumption.
- **Explicit rejection / error semantics** — no silent no-op where a reason is required.
- **Idempotency** — only where specified.
- **Resource arithmetic** — numeric bounds and monotone/rank properties where specified.

For finite models, generate counterexamples by **executable enumeration**
(`TransitionLib/FiniteEnum.lean`) and prove the enumerator sound. For unbounded
traces, use induction. Require nonvacuity witnesses, boundary examples, and at least
one deliberately broken model or implementation per verified property family; restore
mutations afterward. A failed proof alone is not evidence of a defect — pair it with
a concrete counterexample or a demonstrated implementation mismatch.

## 5. Traceability matrix

Fill [`references/contract-template.md`](references/contract-template.md) with a row
per claim:

`requirement -> obligation -> Lean definition/theorem -> API/UI implementation (path:line) -> conformance evidence`

For UI, test visible actions and effects against the model; Lean alone does not
inspect a browser. Report coverage limits of generated fixtures, differential tests,
or exhaustive finite conformance checks; never claim universal production conformance
from sampled tests.

## 6. Verification gate

Pin Lean 4 and dependencies (see `lean/lean-toolchain`, `lean/lakefile.toml`). One
deterministic command:

```bash
python3 agents/skills/lean-formalization/scripts/verify.py
```

It builds all registered models with warnings as errors, rejects unfinished proofs through warnings-as-errors and audits
`sorryAx` and unapproved axiom dependencies via `#print axioms`
on every registered theorem,
verifies the gate rejects unfinished proofs (negative control), runs the synthetic
passing examples and all deliberate mutation demonstrations, and writes the evidence
bundle to `agents/skills/lean-formalization/evidence/`.

Run **before** implementation (record verdict and counterexamples), and **again after**
implementation (record traceability and conformance evidence). A nonzero exit means
the registered model failed; fix the contract or the implementation, never weaken
the statement silently.

See [`references/learner-walkthrough.md`](references/learner-walkthrough.md) for a
short guided introduction to Lean 4 syntax, tactics, proof by cases, and inductive
trace proofs.
