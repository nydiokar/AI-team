# Learner walkthrough: a small Lean 4 transition proof

Companion file: [`../lean/Examples/Walkthrough.lean`](../lean/Examples/Walkthrough.lean).
Everything below is a synthetic slot/counter model with no application-specific
names. Run `python3 agents/skills/lean-formalization/scripts/verify.py` to compile
it with warnings as errors and check the axioms of every theorem.

## 1. Types, constructors, and functions

Lean builds domain models from `inductive` declarations (sum types with named
constructors) and total functions by pattern matching:

```lean
inductive Slot where
  | ready (n : Nat)
  | done (n : Nat)
  deriving DecidableEq, Repr
```

`Slot` has exactly two values, each carrying a `Nat`. `deriving DecidableEq, Repr`
gives computable equality and printing, which finite enumeration needs.

The transition function returns an explicit outcome rather than an exception or a
silent no-op:

```lean
def step : Slot → Cmd → Outcome Slot Reason
  | .ready n, .inc => if n < 2 then .ok (.ready (n + 1)) else .err .limit
  | .ready n, .finish => .ok (.done n)
  | _, _ => .err .badState
```

`Outcome.ok` carries the new state; `Outcome.err` carries only a reason. There is
no third "unchanged but rejected" case: rejection cannot mutate persistent state
by construction.

## 2. Stating one obligation

Obligations are ordinary propositions with free parameters, independent of the
implementation. For invariant preservation:

```lean
def StepPreserves (step : Transition σ ε) (Inv : σ → Prop) : Prop :=
  ∀ s e s', step s e s' → Inv s → Inv s'
```

`Transition σ ε` is `σ → ε → σ → Prop`, so `step s e s'` is the proposition
"executing `e` in `s` yields `s'`". For an executable model, use `execRel step`.

## 3. Proof by cases and tactics

A `theorem` is a term built by tactics. `intro` introduces universally quantified
variables and hypotheses; `cases` splits on every constructor of an inductive
value; `simp [definitions] at h ⊢` unfolds definitions and simplifies hypotheses
and the goal; `omega` solves linear natural-number arithmetic; `subst s'` replaces
a variable using an equality.

```lean
theorem step_preserves_inv : TransitionObligations.StepPreserves (execRel step) Inv := by
  intro s cmd s' h hs
  cases s with
  | ready n =>
      cases cmd with
      | inc =>
          simp [execRel, step] at h
          split at h
          · next hlt =>
              simp at h
              subst s'
              simp [Inv]
              omega
          · simp at h
      | finish =>
          simp [execRel, step, Inv] at h hs ⊢
          subst s'
          exact hs
  | done n =>
      cases cmd with
      | inc => simp [execRel, step] at h
      | finish => simp [execRel, step] at h
```

Why this is a real proof: `cases s` and `cases cmd` enumerate all six `(state,
command)` shapes. In the `ready n, inc` branch, `split at h` splits the `if n < 2`:
the true branch has `s' = .ready (n + 1)` and `n < 2`, hence `n + 1 ≤ 2`; the
false branch makes `h : .err .limit = .ok s'` impossible, closed by `simp at h`.
`warningAsError true` plus the runner's `#print axioms` audit rejects `sorry`,
which would otherwise let an unfinished branch pass.

## 4. Inductive trace proof

`Reaches step s es t` is an inductive relation with constructors `nil` (zero
events) and `cons` (one step followed by a trace). A proof over traces is an
induction on that derivation; `Reaches.preserves` packages it:

```lean
theorem trace_preserves_inv {s t : Slot} {cmds : List Cmd}
    (h : Reaches (execRel step) s cmds t) (hs : Inv s) : Inv t :=
  h.preserves step_preserves_inv hs
```

`nil` returns `hs`; `cons` applies `step_preserves_inv` to the first step and the
induction hypothesis to the tail. No recursion bound or fairness assumption is
needed, because the property holds for every finite trace length.

## 5. A broken relational model and executable counterexample

A proof of `DeterministicExec` does not cover a nondeterministic *relational*
interpretation. `Walkthrough.lean` defines `badRel`, which adds a spurious jump
`(.ready 0, .inc) ↦ .ready 2` alongside the real successor `.ready 1`. Then
`FiniteEnum.relCounterexample` enumerates a finite successor list and returns:

```
("badRelNondeterminism", some (Walkthrough.Slot.ready 0, Walkthrough.Cmd.inc, Walkthrough.Slot.ready 2))
```

The enumerator's soundness theorem `relCounterexample_eq_none_iff` proves that
`none` really means the violation predicate is false on every enumerated pair;
`closedUnder` is the separate check that the finite state list contains every
successor, so enumeration is exhaustive for that bounded domain.

## 6. Habits to carry into real contracts

1. Write requirements and `guard`/`Inv` *before* the model or implementation.
2. Keep the model executable where feasible, so enumeration can produce concrete
   counterexamples when a proof fails.
3. Prove the boundary cases (zero, at limit, over limit, wrong actor) explicitly;
   do not rely on `simp` to hide an unhandled branch.
4. Pair every theorem with at least one deliberately broken model or implementation
   and restore it afterward; a failing proof alone is not a defect report.
5. Record the traceability matrix and runtime conformance evidence: Lean proves
   the model, not the deployed application.
