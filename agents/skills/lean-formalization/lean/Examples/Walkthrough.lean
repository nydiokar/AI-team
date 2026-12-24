import TransitionLib

set_option warningAsError true

/- Minimal synthetic model used by the learner walkthrough. -/
namespace Walkthrough

inductive Slot where
  | ready (n : Nat)
  | done (n : Nat)
  deriving DecidableEq, Repr

inductive Cmd where
  | inc
  | finish
  deriving DecidableEq, Repr

/-- Contract invariant: the counter never exceeds 2. -/
def Inv : Slot → Prop
  | .ready n => n ≤ 2
  | .done n => n ≤ 2

inductive Reason where
  | limit
  | badState
  deriving DecidableEq, Repr

def step : Slot → Cmd → Outcome Slot Reason
  | .ready n, .inc => if n < 2 then .ok (.ready (n + 1)) else .err .limit
  | .ready n, .finish => .ok (.done n)
  | _, _ => .err .badState

/-- Proof by cases: split on the two constructors of `Slot` and on `Cmd`. -/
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

/-- Inductive trace proof: `Reaches.preserves` performs induction on the trace. -/
theorem trace_preserves_inv {s t : Slot} {cmds : List Cmd}
    (h : Reaches (execRel step) s cmds t) (hs : Inv s) : Inv t :=
  h.preserves step_preserves_inv hs

/-- A deliberately nondeterministic *relational* model to demonstrate O3. -/
def badRelBool (s : Slot) (cmd : Cmd) (s' : Slot) : Bool :=
  (match step s cmd with | .ok t => decide (t == s') | .err _ => false) ||
    decide (s == .ready 0 && cmd == .inc && s' == .ready 2)

def badRel : Transition Slot Cmd :=
  fun s cmd s' => badRelBool s cmd s' = true

def finiteSlots : List Slot := [.ready 0, .ready 1, .ready 2, .done 0, .done 1, .done 2]
def finiteCmds : List Cmd := [.inc, .finish]

def badRelSucc (s : Slot) (cmd : Cmd) : List Slot :=
  finiteSlots.filter (fun s' => badRelBool s cmd s')

/-- Two distinct successors for `(.ready 0, .inc)`: `.ready 1` and `.ready 2`. -/
def nondetViolation (s : Slot) (cmd : Cmd) (s' : Slot) : Bool :=
  (badRelSucc s cmd).any (fun other => decide (other ≠ s'))

#eval ("badRelNondeterminism", FiniteEnum.relCounterexample finiteSlots finiteCmds badRelSucc nondetViolation)

end Walkthrough
