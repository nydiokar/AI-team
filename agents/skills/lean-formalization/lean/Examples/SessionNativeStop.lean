import TransitionLib

namespace SessionNativeStop

/-- Only one target may hold the driver's submission lock. An activity identity
    is scoped to one runtime process and is never reused across turns. -/
inductive Target where
  | none
  | managed
  | autonomous (activity : Nat)
  deriving DecidableEq, Repr

inductive Refusal where
  | staleOrManaged
  deriving DecidableEq

def stop (target : Target) (requested : Nat) : Outcome Target Refusal :=
  if target = .autonomous requested then .ok .none else .err .staleOrManaged

theorem stopsExactActivity (a : Nat) : stop (.autonomous a) a = .ok .none := by
  simp [stop]

theorem staleStopRefused (a b : Nat) (different : a ≠ b) :
    stop (.autonomous a) b = .err .staleOrManaged := by
  simp [stop, different]

theorem managedStopRefused (request : Nat) :
    stop .managed request = .err .staleOrManaged := by
  simp [stop]

theorem consumedStopRefused (request : Nat) :
    stop .none request = .err .staleOrManaged := by
  simp [stop]

def stopWithoutFencing (target : Target) : Bool :=
  match target with
  | .autonomous _ => true
  | _ => false

def staleStopCounterexample : Option (Nat × Nat) :=
  [(1, 1), (1, 2), (2, 1), (2, 2)].find? fun (actual, requested) =>
    actual != requested && stopWithoutFencing (.autonomous actual)

#eval ("staleStopCounterexample", staleStopCounterexample)

end SessionNativeStop
