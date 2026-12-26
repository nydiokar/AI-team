import Std
import TransitionLib.Core

set_option warningAsError true

universe u v w

namespace TransitionObligations

variable {σ : Type u} {ε : Type v} {ρ : Type w}

/-- O1: acceptance implies the contract guard. -/
def GuardSound (f : σ → ε → Outcome σ ρ) (guard : σ → ε → Prop) : Prop :=
  ∀ s e s', f s e = .ok s' → guard s e

/-- O1: the contract guard guarantees acceptance. -/
def GuardComplete (f : σ → ε → Outcome σ ρ) (guard : σ → ε → Prop) : Prop :=
  ∀ s e, guard s e → ∃ s', f s e = .ok s'

/-- O1: guard exactness (admission iff acceptance). -/
def GuardExact (f : σ → ε → Outcome σ ρ) (guard : σ → ε → Prop) : Prop :=
  GuardSound f guard ∧ GuardComplete f guard

/-- O7: every rejected request carries an explicit reason. -/
def RejectionSpecified (f : σ → ε → Outcome σ ρ) (guard : σ → ε → Prop) : Prop :=
  ∀ s e, ¬ guard s e → ∃ r : ρ, f s e = .err r

/-- Since `Outcome` is total, soundness alone forces every disallowed request
    to be rejected with an explicit reason. -/
theorem rejection_specified_of_guard_sound (f : σ → ε → Outcome σ ρ)
    (guard : σ → ε → Prop) (hSound : GuardSound f guard) :
    RejectionSpecified f guard := by
  intro s e hng
  cases hfe : f s e with
  | ok s' => exact False.elim (hng (hSound s e s' hfe))
  | err r => exact ⟨r, rfl⟩

/-- O2: required events are accepted from every state in `domain`. -/
def TotalOnDomain (f : σ → ε → Outcome σ ρ) (domain : σ → Prop)
    (required : List ε) : Prop :=
  ∀ s, domain s → ∀ e ∈ required, ∃ s', f s e = .ok s'

/-- O3: unique successor for each state and event (relational). -/
def DeterministicRel (step : Transition σ ε) : Prop :=
  ∀ s e a b, step s e a → step s e b → a = b

/-- O3: unique outcome for each state and event (executable). -/
def DeterministicExec (f : σ → ε → Outcome σ ρ) : Prop :=
  ∀ s e a b, f s e = .ok a → f s e = .ok b → a = b

/-- O4: one-step invariant preservation. -/
def StepPreserves (step : Transition σ ε) (Inv : σ → Prop) : Prop :=
  ∀ s e s', step s e s' → Inv s → Inv s'

/-- O5: `target` is reachable from `init`. -/
def Reachable (step : Transition σ ε) (init target : σ) : Prop :=
  ∃ es : List ε, Reaches step init es target

/-- O5: a concrete witness trace. -/
def WitnessReaches (step : Transition σ ε) (init target : σ) (es : List ε) : Prop :=
  Reaches step init es target

/-- O6: weak resolution — some finite trace reaches a terminal state. -/
def Resolvable (step : Transition σ ε) (terminal : σ → Prop) (s : σ) : Prop :=
  ∃ es t, Reaches step s es t ∧ terminal t

/-- O6: strong progress — every nonterminal state has an outgoing step. -/
def Progress (step : Transition σ ε) (terminal : σ → Prop) : Prop :=
  ∀ s, ¬ terminal s → ∃ e s', step s e s'

/-- O6: strictly decreasing Nat rank on every nonterminal step. -/
def TerminatesWithin (step : Transition σ ε) (terminal : σ → Prop)
    (rank : σ → Nat) : Prop :=
  ∀ s, ¬ terminal s → ∀ e s', step s e s' → rank s' < rank s

/-- O6: strong progress plus a strictly decreasing rank guarantees resolution
    from every state by well-founded induction on the rank; no fairness
    assumption is smuggled in. -/
theorem guaranteed_resolution (step : Transition σ ε) (terminal : σ → Prop)
    (rank : σ → Nat) (hProg : Progress step terminal)
    (hRank : TerminatesWithin step terminal rank) :
    ∀ s, Resolvable step terminal s := by
  intro s
  refine Nat.strongRecOn
    (motive := fun n => ∀ s : σ, rank s = n → Resolvable step terminal s)
    (rank s) ?_ s rfl
  intro n ih s hrank
  by_cases ht : terminal s
  · exact ⟨[], s, .nil s, ht⟩
  · obtain ⟨e, s', hstep⟩ := hProg s ht
    have hlt : rank s' < n := by
      rw [← hrank]
      exact hRank s ht e s' hstep
    rcases ih (rank s') hlt s' rfl with ⟨es, t, htrace, htt⟩
    exact ⟨e :: es, t, .cons hstep htrace, htt⟩

/-- O8: repeating `e` cannot change the state again (relational). -/
def IdempotentRel (step : Transition σ ε) (e : ε) : Prop :=
  ∀ s s' s'', step s e s' → step s' e s'' → s'' = s'

/-- O8: repeating `e` returns the same state (executable). -/
def IdempotentExec (f : σ → ε → Outcome σ ρ) (e : ε) : Prop :=
  ∀ s s', f s e = .ok s' → f s' e = .ok s'

end TransitionObligations
