set_option warningAsError true

universe u v w

/-- Explicit outcome of one executable transition: success with a new state,
    or rejection with a reason. -/
inductive Outcome (σ : Type u) (ρ : Type v) where
  | ok : σ → Outcome σ ρ
  | err : ρ → Outcome σ ρ
  deriving Repr, DecidableEq

/-- A labelled transition relation; may be nondeterministic. -/
abbrev Transition (σ : Type u) (ε : Type v) := σ → ε → σ → Prop

/-- Relational reading of a deterministic executable transition. -/
def execRel (f : σ → ε → Outcome σ ρ) : Transition σ ε :=
  fun s e s' => f s e = .ok s'

/-- Finite trace of zero or more labelled transitions. -/
inductive Reaches {σ : Type u} {ε : Type v} (step : Transition σ ε) :
    σ → List ε → σ → Prop where
  | nil (s : σ) : Reaches step s [] s
  | cons {s s' t : σ} {e : ε} {es : List ε}
      (h : step s e s') (ht : Reaches step s' es t) :
      Reaches step s (e :: es) t

namespace Reaches

variable {σ : Type u} {ε : Type v} {step : Transition σ ε}

/-- Invariant preservation by induction over a trace. -/
theorem preserves {Inv : σ → Prop} {s t : σ} {es : List ε}
    (h : Reaches step s es t)
    (hStep : ∀ s e s', step s e s' → Inv s → Inv s') (hs : Inv s) : Inv t := by
  induction h with
  | nil => exact hs
  | cons hstep htail ih => exact ih (hStep _ _ _ hstep hs)

/-- Concatenation of traces. -/
theorem append {s t u : σ} {es₁ es₂ : List ε}
    (h₁ : Reaches step s es₁ t) (h₂ : Reaches step t es₂ u) :
    Reaches step s (es₁ ++ es₂) u := by
  induction h₁ with
  | nil => simpa using h₂
  | cons hstep htail ih =>
      simp only [List.cons_append]
      exact .cons hstep (ih h₂)

/-- A one-step transition is a one-event trace. -/
theorem single {s t : σ} {e : ε} (h : step s e t) : Reaches step s [e] t :=
  .cons h (.nil t)

end Reaches
