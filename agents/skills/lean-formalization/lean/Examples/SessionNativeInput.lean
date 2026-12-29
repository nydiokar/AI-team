import TransitionLib

namespace SessionNativeInput

/-- A native result may list zero or more requests. Only a result without an
    authoritative list may use legacy echo correlation. -/
def resultMatches (request : Nat) (listed : Option (List Nat)) (echo : Option Nat) : Bool :=
  match listed with
  | some ids => ids.contains request
  | none => echo == some request

theorem listedMatchExact (request : Nat) (ids : List Nat) (echo : Option Nat) :
    resultMatches request (some ids) echo = true ↔ request ∈ ids := by
  simp [resultMatches]

theorem emptyListOverridesEcho (request : Nat) :
    resultMatches request (some []) (some request) = false := by
  simp [resultMatches]

theorem absentListUsesEcho (request : Nat) :
    resultMatches request none (some request) = true := by
  simp [resultMatches]

inductive Slot where
  | open
  | awaiting (request : Nat)
  deriving DecidableEq, Repr

def observeResult (slot : Slot) (listed : Option (List Nat)) (echo : Option Nat) : Slot :=
  match slot with
  | .open => .open
  | .awaiting request => if resultMatches request listed echo then .open else slot

theorem unrelatedResultPreservesOwnership (request : Nat)
    (ids : List Nat) (echo : Option Nat) (absent : request ∉ ids) :
    observeResult (.awaiting request) (some ids) echo = .awaiting request := by
  simp [observeResult, resultMatches, absent]

theorem matchingResultReleasesOwnership (request : Nat) (ids : List Nat) (echo : Option Nat)
    (present : request ∈ ids) :
    observeResult (.awaiting request) (some ids) echo = .open := by
  simp [observeResult, resultMatches, present]

theorem repeatedResultDoesNotSettleASecondRequest (ids : Option (List Nat)) (echo : Option Nat) :
    observeResult .open ids echo = .open := rfl

/-- An empty authoritative list defeats a buggy matcher that uses the echo even
    when Claude explicitly reports that the result absorbed no request. -/
def emptyListCounterexample : Option Nat :=
  [1, 2].find? fun request =>
    resultMatches request (some []) (some request) != resultMatches request none (some request)

#eval ("emptyListCounterexample", emptyListCounterexample)

end SessionNativeInput
