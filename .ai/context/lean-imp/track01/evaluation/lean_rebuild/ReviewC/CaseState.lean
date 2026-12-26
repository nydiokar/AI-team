import Std
import TransitionLib

set_option warningAsError true

/-!
# Operator Case state control vs Case close (AI-Team snapshot 1db64f5)

Implementation: `src/orchestrator.py:4753-4801` (`set_case_state`): it READS the
row (`db.get_flow_run`), checks `current in ("closed","cancelled")`, then issues an
UNCONDITIONAL `update_flow_run(case_id, status=None)` (`src/control/db.py:7762-7797`,
plain `UPDATE ... WHERE flow_run_id = ?`). Close (`src/control/db.py:10422-10425`,
`10568-10571`) is compare-and-set: `... AND COALESCE(status,'') NOT IN ('closed','cancelled')`.

Independent contract: `set_case_state` docstring (`src/orchestrator.py:4761-4766`)
and `CaseStateBody` (`src/control/control_api.py:746-749`): operators move a
NON-TERMINAL Case between open and blocked; closed/cancelled "remain governed by
the existing close/interrupt semantics". Read as: terminal statuses are absorbing
for this operation. Concurrency: the read and the write are separate statements
(separate transactions); close can run concurrently from sync FastAPI handlers
(threadpool, e.g. `api_operator_close_case`, `src/control/routes/cases.py:1405`) and
from the task-server process.

The model interleaves one operator request (read, then write) with close events.
-/
namespace ReviewC.CaseState

inductive CS where
  | open_ | blocked | closed | cancelled
  deriving DecidableEq, Repr

def CS.terminal : CS → Bool
  | .closed | .cancelled => true
  | _ => false

/-- Operator request program counter: idle, or read done with the observed status. -/
inductive PC where
  | idle
  | read (seen : CS)
  deriving DecidableEq, Repr

structure S where
  status : CS
  pc : PC
  deriving DecidableEq, Repr

inductive Ev where
  | opRead      -- set_case_state: db.get_flow_run
  | opWrite     -- set_case_state: update_flow_run(status=None)
  | close (outcome : CS)
  deriving DecidableEq, Repr

inductive Reason where
  | caseTerminal | notReading | noop | badOutcome
  deriving DecidableEq, Repr

/-- Implementation (two-statement operator request). -/
def implStep (s : S) : Ev → Outcome S Reason
  | .opRead => match s.pc with
    | .idle => .ok { s with pc := .read s.status }
    | .read _ => .err .notReading
  | .opWrite => match s.pc with
    | .read seen => if seen.terminal then .err .caseTerminal
                    else .ok { status := .open_, pc := .idle }
    | .idle => .err .notReading
  | .close o => if !o.terminal then .err .badOutcome
                else if s.status.terminal then .err .noop
                else .ok { s with status := o }

/-- Minimal-fix model: the write is compare-and-set on the CURRENT status. -/
def fixedStep (s : S) : Ev → Outcome S Reason
  | .opWrite => match s.pc with
    | .read seen => if seen.terminal || s.status.terminal then .err .caseTerminal
                    else .ok { status := .open_, pc := .idle }
    | .idle => .err .notReading
  | e => implStep s e

/-- Contract invariant: a terminal Case stays terminal. -/
def absorbingViolation (s : S) (_e : Ev) (s' : S) : Bool :=
  s.status.terminal && !s'.status.terminal

def allCS : List CS := [.open_, .blocked, .closed, .cancelled]
def finiteStates : List S :=
  allCS.flatMap fun c => (PC.idle :: allCS.map PC.read).map fun p => { status := c, pc := p }
def finiteEvents : List Ev := [.opRead, .opWrite] ++ allCS.map Ev.close

/-- Terminal-absorbing as a step property. -/
def Absorbing (f : S → Ev → Outcome S Reason) : Prop :=
  ∀ s e s', f s e = .ok s' → s.status.terminal = true → s'.status.terminal = true

/-! ## Counterexample (finding F4) -/

def raceState : S := { status := .cancelled, pc := .read .blocked }

theorem impl_reopens_terminal :
    implStep raceState .opWrite = .ok { status := .open_, pc := .idle } := rfl

theorem impl_not_absorbing : ¬ Absorbing implStep := by
  intro h
  have := h raceState .opWrite _ impl_reopens_terminal rfl
  simp [CS.terminal] at this

/-- Concrete interleaving trace from an open-then-blocked Case: read(blocked),
    concurrent close(cancelled), write ⇒ open. -/
theorem race_trace :
    Reaches (execRel implStep) { status := .blocked, pc := .idle }
      [.opRead, .close .cancelled, .opWrite] { status := .open_, pc := .idle } :=
  .cons rfl (.cons rfl (.cons rfl (.nil _)))

/-! ## The fixed (compare-and-set) model preserves the invariant (proof) -/

theorem fixed_absorbing : Absorbing fixedStep := by
  intro s e s' h ht
  cases e with
  | opRead =>
    simp only [fixedStep, implStep] at h
    split at h <;> simp at h
    subst h; exact ht
  | opWrite =>
    simp only [fixedStep] at h
    split at h
    · split at h
      · simp at h
      · rename_i hcond
        simp [ht] at hcond
    · simp at h
  | close o =>
    simp only [fixedStep, implStep, ht] at h
    split at h <;> simp at h

theorem fixed_trace_absorbing {s t : S} {es : List Ev}
    (h : Reaches (execRel fixedStep) s es t) (hs : s.status.terminal = true) :
    t.status.terminal = true :=
  Reaches.preserves (Inv := fun x => x.status.terminal = true) h
    (fun a e b hab ha => fixed_absorbing a e b hab ha) hs

/-- Nonvacuity: the fixed model still lets the operator unblock a blocked Case. -/
theorem fixed_unblocks :
    Reaches (execRel fixedStep) { status := .blocked, pc := .idle } [.opRead, .opWrite]
      { status := .open_, pc := .idle } :=
  .cons rfl (.cons rfl (.nil _))

/-- Without interleaving (atomic read+write) the implementation is absorbing:
    this explains why sequential tests pass (R4b). -/
def atomicImpl (s : S) : Ev → Outcome S Reason
  | .opWrite => match implStep { s with pc := .idle } .opRead with
    | .ok s1 => implStep s1 .opWrite
    | .err r => .err r
  | e => implStep s e

theorem atomic_absorbing_on_write (s s' : S) (h : atomicImpl s .opWrite = .ok s')
    (ht : s.status.terminal = true) : s'.status.terminal = true := by
  simp [atomicImpl, implStep, ht] at h

#eval ("csImplClosedUnder", FiniteEnum.closedUnder implStep finiteStates finiteEvents)
#eval ("csImplAbsorbingCounterexample",
  FiniteEnum.transitionCounterexample implStep finiteStates finiteEvents absorbingViolation)
#eval ("csFixedAbsorbingCounterexample",
  FiniteEnum.transitionCounterexample fixedStep finiteStates finiteEvents absorbingViolation)

end ReviewC.CaseState
