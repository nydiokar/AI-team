import TransitionLib

set_option warningAsError true

/- Synthetic domain: a bounded voucher ledger. Nothing here refers to any
   real application; it exists solely to exercise the generic obligations. -/
namespace SyntheticVoucher

def maxLimit : Nat := 3

inductive State where
  | idle
  | held (actor : Nat) (used : Nat) (limit : Nat)
  | redeemed (actor : Nat) (used : Nat) (limit : Nat)
  deriving DecidableEq, Repr

inductive Event where
  | hold (actor : Nat) (limit : Nat)
  | spend (actor : Nat) (amount : Nat)
  | redeem (actor : Nat)
  | close (actor : Nat)
  deriving DecidableEq, Repr

inductive Reason where
  | wrongState
  | wrongActor
  | overLimit
  | badLimit
  deriving DecidableEq, Repr

/-- Independent contract guard (Boolean, decidable by construction). -/
def guardBool : State → Event → Bool
  | .idle, .hold _ limit => limit > 0 && limit ≤ maxLimit
  | .held a used limit, .spend b amount => a == b && amount > 0 && used + amount ≤ limit
  | .held a used _limit, .redeem b => a == b && used > 0
  | .redeemed a _ _, .close b => a == b
  | _, _ => false

/-- Independent contract guard as a proposition. -/
def guard (s : State) (e : Event) : Prop := guardBool s e = true

private theorem guardBool_eq_false {s : State} {e : Event}
    (h : ¬ guardBool s e = true) : guardBool s e = false := by
  cases hg : guardBool s e <;> simp_all

/-- Contract invariant predicate, Boolean for executable checks. -/
def invBool : State → Bool
  | .idle => true
  | .held _ used limit => used ≤ limit && limit > 0 && limit ≤ maxLimit
  | .redeemed _ used limit => used ≤ limit && used > 0 && limit ≤ maxLimit

def Inv (s : State) : Prop := invBool s = true

/-- Executable transition model driven by the contract guard. -/
def step : State → Event → Outcome State Reason
  | s, e =>
      if guardBool s e then
        match s, e with
        | .idle, .hold a limit => .ok (.held a 0 limit)
        | .held a used limit, .spend _ amount => .ok (.held a (used + amount) limit)
        | .held a used limit, .redeem _ => .ok (.redeemed a used limit)
        | .redeemed a used limit, .close _ => .ok (.redeemed a used limit)
        | _, _ => .err .wrongState
      else
        match s, e with
        | .held a _ _, .spend b _ => if a = b then .err .overLimit else .err .wrongActor
        | .held a _ _, .redeem b =>
            if a = b then .err .wrongState else .err .wrongActor
        | .redeemed _ _ _, .close _ => .err .wrongActor
        | .idle, .hold _ _ => .err .badLimit
        | _, _ => .err .wrongState

def terminal : State → Prop
  | .redeemed _ _ _ => True
  | _ => False

/-- Excluded states are those violating the contract invariant. -/
def terminalOrExcluded (s : State) : Prop := terminal s ∨ ¬ Inv s

/-- Rank for guaranteed resolution O6 on invariant-respecting states. -/
def rank : State → Nat
  | .redeemed _ _ _ => 0
  | .held _ used _ => 2 * (maxLimit - used) + 1
  | .idle => 2 * maxLimit + 2

/-- Nonempty domain for required-event totality O2. -/
def domain : State → Prop
  | .idle => True
  | _ => False

def required : List Event := [.hold 7 2]

/-- O1 (guard soundness): acceptance implies the contract guard. -/
theorem guard_sound : TransitionObligations.GuardSound step guard := by
  intro s e s' h
  by_cases hg : guardBool s e = true
  · exact hg
  · simp [step, guardBool_eq_false hg] at h
    cases s <;> cases e <;> simp at h
    all_goals split at h <;> simp at h

theorem guard_complete : TransitionObligations.GuardComplete step guard := by
  intro s e hg
  change guardBool s e = true at hg
  cases s with
  | idle =>
      cases e with
      | hold a lim => exact ⟨.held a 0 lim, by simp [step, hg]⟩
      | spend _ _ => simp [guardBool] at hg
      | redeem _ => simp [guardBool] at hg
      | close _ => simp [guardBool] at hg
  | held a used lim =>
      cases e with
      | hold _ _ => simp [guardBool] at hg
      | spend b amt => exact ⟨.held a (used + amt) lim, by simp [step, hg]⟩
      | redeem b => exact ⟨.redeemed a used lim, by simp [step, hg]⟩
      | close _ => simp [guardBool] at hg
  | redeemed a used lim =>
      cases e with
      | close b => exact ⟨.redeemed a used lim, by simp [step, hg]⟩
      | hold _ _ => simp [guardBool] at hg
      | spend _ _ => simp [guardBool] at hg
      | redeem _ => simp [guardBool] at hg

theorem guard_exact : TransitionObligations.GuardExact step guard :=
  ⟨guard_sound, guard_complete⟩

/-- O7 follows generically from soundness because `Outcome` is total. -/
theorem rejection_specified : TransitionObligations.RejectionSpecified step guard :=
  TransitionObligations.rejection_specified_of_guard_sound step guard guard_sound

/-- O2: from the nonempty domain, required events are accepted. -/
theorem required_totality : TransitionObligations.TotalOnDomain step domain required := by
  intro s hs e he
  cases s with
  | idle =>
      simp [required] at he
      subst e
      exact ⟨.held 7 0 2, by simp [step, guardBool, maxLimit]⟩
  | held _ _ _ => simp [domain] at hs
  | redeemed _ _ _ => simp [domain] at hs

/-- O3: deterministic executable model. -/
theorem deterministic : TransitionObligations.DeterministicExec step := by
  intro s e a b ha hb
  by_cases hg : guardBool s e = true
  · simp [step, hg] at ha hb
    cases s <;> cases e <;> simp_all
  · simp [step, guardBool_eq_false hg] at ha hb
    cases s <;> cases e <;> simp at ha hb
    all_goals split at ha <;> simp at ha hb

/-- O4: one-step invariant preservation, by cases on state and event. -/
theorem step_preserves_inv : TransitionObligations.StepPreserves (execRel step) Inv := by
  intro s e s' h hs
  by_cases hg : guardBool s e = true
  · cases s with
    | idle =>
        cases e with
        | hold a lim =>
            simp [execRel, step, hg] at h
            subst s'
            simp [Inv, invBool, guardBool] at hg ⊢
            omega
        | spend _ _ => simp [guardBool] at hg
        | redeem _ => simp [guardBool] at hg
        | close _ => simp [guardBool] at hg
    | held a used lim =>
        cases e with
        | hold _ _ => simp [guardBool] at hg
        | spend b amt =>
            simp [execRel, step, hg] at h
            subst s'
            simp [Inv, invBool, guardBool] at hs hg ⊢
            omega
        | redeem b =>
            simp [execRel, step, hg] at h
            subst s'
            simp [Inv, invBool, guardBool] at hs hg ⊢
            omega
        | close _ => simp [guardBool] at hg
    | redeemed a used lim =>
        cases e with
        | close b =>
            simp [execRel, step, hg] at h
            subst s'
            exact hs
        | hold _ _ => simp [guardBool] at hg
        | spend _ _ => simp [guardBool] at hg
        | redeem _ => simp [guardBool] at hg
  · simp [execRel, step, guardBool_eq_false hg] at h
    cases s <;> cases e <;> simp at h
    all_goals split at h <;> simp at h

/-- O4: invariant preservation over arbitrary finite traces by induction. -/
theorem trace_preserves_inv {s t : State} {es : List Event}
    (h : Reaches (execRel step) s es t) (hs : Inv s) : Inv t :=
  h.preserves step_preserves_inv hs

/-- O5: a concrete nonvacuity witness trace to a required outcome. -/
def witness : List Event := [.hold 7 2, .spend 7 1, .spend 7 1, .redeem 7, .close 7]

theorem witness_trace :
    TransitionObligations.WitnessReaches (execRel step) .idle (.redeemed 7 2 2) witness := by
  have h1 : step .idle (.hold 7 2) = .ok (.held 7 0 2) := by simp [step, guardBool, maxLimit]
  have h2 : step (.held 7 0 2) (.spend 7 1) = .ok (.held 7 1 2) := by simp [step, guardBool]
  have h3 : step (.held 7 1 2) (.spend 7 1) = .ok (.held 7 2 2) := by simp [step, guardBool]
  have h4 : step (.held 7 2 2) (.redeem 7) = .ok (.redeemed 7 2 2) := by simp [step, guardBool]
  have h5 : step (.redeemed 7 2 2) (.close 7) = .ok (.redeemed 7 2 2) := by simp [step, guardBool]
  unfold witness
  exact .cons h1 (.cons h2 (.cons h3 (.cons h4 (.cons h5 (.nil _)))))

theorem required_outcome_reachable :
    TransitionObligations.Reachable (execRel step) .idle (.redeemed 7 2 2) :=
  ⟨witness, witness_trace⟩

/-- O6: strong progress on invariant-respecting nonterminal states. -/
theorem progress : TransitionObligations.Progress (execRel step) terminalOrExcluded := by
  intro s hs
  cases s with
  | idle =>
      exact ⟨.hold 7 2, .held 7 0 2, by simp [execRel, step, guardBool, maxLimit]⟩
  | held a used lim =>
      by_cases hInv : Inv (.held a used lim)
      · simp [Inv, invBool] at hInv
        by_cases hpos : used > 0
        · exact ⟨.redeem a, .redeemed a used lim, by simp [execRel, step, guardBool, hpos]⟩
        · have hzero : used = 0 := Nat.eq_zero_of_not_pos hpos
          refine ⟨.spend a 1, .held a 1 lim, ?_⟩
          simp [execRel, step, guardBool, hzero]
          omega
      · exact False.elim (hs (Or.inr hInv))
  | redeemed _ _ _ =>
      exact False.elim (hs (Or.inl trivial))

/-- O6: strictly decreasing rank on every nonterminal step. -/
theorem terminates_within :
    TransitionObligations.TerminatesWithin (execRel step) terminalOrExcluded rank := by
  intro s hs e s' hstep
  cases s with
  | idle =>
      cases e with
      | hold a lim =>
          simp [execRel, step, guardBool] at hstep
          split at hstep
          · next hc =>
              simp at hstep
              subst s'
              simp [rank, maxLimit]
          · simp at hstep
      | spend _ _ => simp [execRel, step, guardBool] at hstep
      | redeem _ => simp [execRel, step, guardBool] at hstep
      | close _ => simp [execRel, step, guardBool] at hstep
  | held a used lim =>
      by_cases hInv : Inv (.held a used lim)
      · simp [Inv, invBool] at hInv
        cases e with
        | hold _ _ => simp [execRel, step, guardBool] at hstep
        | spend b amt =>
            simp [execRel, step, guardBool] at hstep
            split at hstep
            · next hc =>
                simp at hstep
                subst s'
                simp [rank]
                omega
            · split at hstep <;> simp at hstep
        | redeem b =>
            simp [execRel, step, guardBool] at hstep
            split at hstep
            · next hc =>
                simp at hstep
                subst s'
                simp [rank]
            · split at hstep <;> simp at hstep
        | close _ => simp [execRel, step, guardBool] at hstep
      · exact False.elim (hs (Or.inr hInv))
  | redeemed _ _ _ =>
      exact False.elim (hs (Or.inl trivial))

/-- O6: guaranteed resolution from every invariant-respecting state, no fairness. -/
theorem all_invariant_states_resolvable :
    ∀ s, Inv s → TransitionObligations.Resolvable (execRel step) terminal s := by
  intro s hs
  rcases TransitionObligations.guaranteed_resolution
      (execRel step) terminalOrExcluded rank progress terminates_within s with
    ⟨es, t, htrace, htt⟩
  have hInvT : Inv t := htrace.preserves step_preserves_inv hs
  have htTerm : terminal t := by
    rcases htt with ht | hnInv
    · exact ht
    · exact False.elim (hnInv hInvT)
  exact ⟨es, t, htrace, htTerm⟩

/-- O8: `close` is idempotent on the specified event. -/
theorem close_idempotent : TransitionObligations.IdempotentExec step (.close 7) := by
  intro s s' h
  cases s with
  | idle => simp [step, guardBool] at h
  | held _ _ _ => simp [step, guardBool] at h
  | redeemed a used lim =>
      simp [step, guardBool] at h
      split at h
      · next ha =>
          simp at h
          subst s'
          simp [step, guardBool, ha]
      · simp at h

-- MUTATION_EVAL_START
/-- Exhaustive finite domain used by the enumerator (bounded by maxLimit). -/
def finiteStates : List State :=
  [.idle] ++
    List.flatMap (fun lim =>
      List.flatMap (fun used => [.held 7 used lim, .redeemed 7 used lim])
        (List.range (lim + 1))) (List.range (maxLimit + 1))

def finiteEvents : List Event :=
  [.hold 7 2, .hold 7 4, .spend 7 1, .spend 7 2, .spend 8 1,
   .redeem 7, .redeem 8, .close 7, .close 8]

/-- Bool-valued violation predicates for executable enumeration. -/
def invViolation (s : State) (_ : Event) (s' : State) : Bool := invBool s && !invBool s'

def guardSoundViolation (s : State) (e : Event) (_ : State) : Bool := !guardBool s e

def guardCompleteViolation (s : State) (e : Event) : Bool :=
  guardBool s e && match step s e with | .ok _ => false | .err _ => true

def expectedRejection (s : State) (e : Event) : Reason :=
  match s, e with
  | .idle, .hold _ _ => .badLimit
  | .held a _ _, .spend b _ =>
      if a ≠ b then .wrongActor else .overLimit
  | .held a _ _, .redeem b =>
      if a ≠ b then .wrongActor else .wrongState
  | .redeemed _ _ _, .close _ => .wrongActor
  | _, _ => .wrongState

def rejectReasonViolation (s : State) (e : Event) : Bool :=
  if guardBool s e then false
  else
    match step s e with
    | .ok _ => true
    | .err r => decide (r ≠ expectedRejection s e)

def idempotencyViolation (_ : State) (e : Event) (s' : State) : Bool :=
  decide (e == .close 7) &&
    match step s' (.close 7) with | .ok s'' => decide (s'' ≠ s') | .err _ => true

#eval ("closedUnder", FiniteEnum.closedUnder step finiteStates finiteEvents)
#eval ("invCounterexample", FiniteEnum.transitionCounterexample step finiteStates finiteEvents invViolation)
#eval ("guardSoundCounterexample", FiniteEnum.transitionCounterexample step finiteStates finiteEvents guardSoundViolation)
#eval ("guardCompleteCounterexample", FiniteEnum.requestCounterexample finiteStates finiteEvents guardCompleteViolation)
#eval ("rejectReasonCounterexample", FiniteEnum.requestCounterexample finiteStates finiteEvents rejectReasonViolation)
#eval ("idempotencyCounterexample", FiniteEnum.transitionCounterexample step finiteStates finiteEvents idempotencyViolation)
-- MUTATION_EVAL_END

end SyntheticVoucher
