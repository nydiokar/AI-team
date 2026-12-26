import Std
import TransitionLib

set_option warningAsError true

/-!
# Managed-turn operator recovery resolution (AI-Team snapshot 1db64f5)

Implementation model (`implStep`) mirrors, branch by branch:
* `src/control/routes/turn_requests.py:152-268` (`api_resolve_turn_recovery`)
* `src/control/routes/turn_requests.py:125-150` (`api_approve_native_recovery`)
* `src/control/db.py:6786-6817` (`approve_native_recovery`, `request_native_resolution`)
* `src/control/db.py:6724-6784` (`record_native_recovery`, abstracted: the carrier's
  observation outcome is determined by whether a native identity is known — the
  worker raises a deterministic `ambiguity` when the admission checkpoint is
  unavailable, `src/worker/agent.py:2576-2581`)
* `src/control/db.py:4850-4858` (`close_session_turns` leaves the active turn).

Independent contract (NOT read off the code):
`docs/SESSION_TURN_QUEUE_DESIGN.md` §6 (lines 369-375): operator resolution
requires "the current task and token plus a recorded authenticated carrier
observation of backend quiescence, or a durable terminal result. Free text,
offline status or a new incarnation alone is insufficient ... never implicitly
replay that prompt ... If quiescence cannot be established, retain the hold".

Abstractions / trusted boundaries: tokens are assumed current (token fencing is
not modelled); DB atomicity per primitive is trusted; clock/next_at budgets and
attempt counters are abstracted away; the native world is assumed to become
quiescent whenever the native identity is known (optimistic for the carrier).
-/
namespace ReviewC.TurnRecovery

inductive St where
  | claimed | running | recovery | pending | failed | cancelled
  deriving DecidableEq, Repr

inductive Dec where
  | failed | cancelled | requeue
  deriving DecidableEq, Repr

inductive RecS where
  | none | waiting | attention
  deriving DecidableEq, Repr

inductive NS where
  | unknown | quiescent
  deriving DecidableEq, Repr

structure TS where
  status : St
  native : Bool            -- backend = opencode-server
  carrierQuiescent : Bool  -- a recorded carrier quiescence observation exists
  rs : RecS
  nstate : NS
  nativeIdKnown : Bool
  requested : Option Dec
  deriving DecidableEq, Repr

inductive Ev where
  | resolve (d : Dec) (ack : Bool) (withRev : Bool)
  | approve
  | observe
  | closeSession
  deriving DecidableEq, Repr

inductive Reason where
  | unstartedRequeueOnly | startedCannotRequeue | ackRequired
  | nativeQuiescenceRequired | stale | notResolvable | nothingToObserve
  deriving DecidableEq, Repr

def St.started : St → Bool
  | .running | .recovery => true
  | _ => false

def St.terminal : St → Bool
  | .failed | .cancelled => true
  | _ => false

def Dec.toSt : Dec → St
  | .failed => .failed
  | .cancelled => .cancelled
  | .requeue => .pending

/-- Executable model of the implementation. -/
def implStep (s : TS) : Ev → Outcome TS Reason
  | .resolve d ack withRev =>
    match s.status with
    | .claimed => if d = .requeue then .ok { s with status := .pending } else .err .unstartedRequeueOnly
    | .running | .recovery =>
      if d = .requeue then .err .startedCannotRequeue
      else if !ack then .err .ackRequired
      else if s.native then
        if s.status ≠ .recovery || !withRev then .err .nativeQuiescenceRequired
        else if s.rs = .attention && s.nstate = .quiescent then
          .ok { s with rs := .waiting, requested := some d, nstate := .unknown }
        else .err .stale
      else
        -- route synthesizes {"quiescent": true, "terminal": true, ...} from `ack`
        .ok { s with status := d.toSt }
    | _ => .err .notResolvable
  | .approve =>
    if s.native && s.status = .recovery && s.rs = .attention then
      .ok { s with rs := .waiting, requested := none, nstate := .unknown }
    else .err .stale
  | .observe =>
    if s.native && s.status = .recovery && s.rs = .waiting then
      if s.nativeIdKnown then
        match s.requested with
        | some d => .ok { s with status := d.toSt, rs := .attention, nstate := .quiescent, requested := none }
        | none => .ok { s with rs := .attention, nstate := .quiescent }
      else .ok { s with rs := .attention, nstate := .unknown, requested := none }
    else .err .nothingToObserve
  | .closeSession => .ok s

def step : Transition TS Ev := execRel implStep

/-! ## Contract obligations (independent) -/

/-- Design §6 evidence guard for an operator resolution that terminates a STARTED
    turn: a recorded carrier quiescence observation, or (native) an observed
    quiescent state. -/
def evidenceOK (s : TS) : Bool :=
  s.carrierQuiescent || (s.native && s.nstate == .quiescent)

/-- Violation: a resolve terminates a started turn without the §6 evidence. -/
def evidenceViolation (s : TS) (e : Ev) (s' : TS) : Bool :=
  match e with
  | .resolve .. => s.status.started && s'.status.terminal && !evidenceOK s
  | _ => false

/-- Contract guard as a proposition (O1 soundness target). -/
def EvidenceGuard (s : TS) (e : Ev) : Prop :=
  ∀ s', implStep s e = .ok s' → evidenceViolation s e s' = false

/-! ## Finite domain -/

def allSt : List St := [.claimed, .running, .recovery, .pending, .failed, .cancelled]
def allDec : List Dec := [.failed, .cancelled, .requeue]
def allRec : List RecS := [.none, .waiting, .attention]
def allNS : List NS := [.unknown, .quiescent]
def allB : List Bool := [false, true]
def allReq : List (Option Dec) := none :: allDec.map some

def finiteStates : List TS :=
  allSt.flatMap fun st => allB.flatMap fun n => allB.flatMap fun cq =>
  allRec.flatMap fun r => allNS.flatMap fun ns => allB.flatMap fun k =>
  allReq.map fun q => { status := st, native := n, carrierQuiescent := cq, rs := r,
                        nstate := ns, nativeIdKnown := k, requested := q }

def finiteEvents : List Ev :=
  (allDec.flatMap fun d => allB.flatMap fun a => allB.map fun w => Ev.resolve d a w)
    ++ [.approve, .observe, .closeSession]

/-! ## Counterexample: §6 evidence guard (finding F1) -/

def f1Witness : TS :=
  { status := .running, native := false, carrierQuiescent := false, rs := .none,
    nstate := .unknown, nativeIdKnown := false, requested := none }

theorem f1_accepts_without_evidence :
    implStep f1Witness (.resolve .failed true false) = .ok { f1Witness with status := .failed } := by
  rfl

theorem f1_violates_evidence_guard :
    ¬ EvidenceGuard f1Witness (.resolve .failed true false) := by
  intro h
  have := h { f1Witness with status := .failed } rfl
  exact absurd this (by decide)

/-- The design's guard is NOT sound for the implementation. -/
theorem f1_not_guard_sound :
    ¬ TransitionObligations.GuardSound implStep
        (fun s e => ∀ s', implStep s e = .ok s' → evidenceViolation s e s' = false) := by
  intro h
  exact f1_violates_evidence_guard
    (h f1Witness (.resolve .failed true false) _ f1_accepts_without_evidence)

/-- Native (OpenCode) branch DOES satisfy the evidence guard (positive control). -/
theorem native_resolve_never_terminates_directly (s s' : TS) (d : Dec) (a w : Bool)
    (hn : s.native = true) (h : implStep s (.resolve d a w) = .ok s') :
    s'.status = s.status ∨ s.status = .claimed := by
  unfold implStep at h
  cases hs : s.status <;> simp [hs, hn] at h ⊢ <;>
    (repeat' split at h) <;> simp_all <;> (cases h; rfl)

/-! ## Requeue never after start (contract: never implicitly replay) -/

theorem requeue_only_unstarted (s s' : TS) (a w : Bool)
    (h : implStep s (.resolve .requeue a w) = .ok s') : s.status = .claimed := by
  unfold implStep at h
  cases hs : s.status <;> simp [hs] at h ⊢

/-! ## Determinism (O3) -/

theorem deterministic : TransitionObligations.DeterministicExec implStep := by
  intro s e a b ha hb
  rw [ha] at hb
  injection hb

/-! ## F3: unavailable native identity ⇒ the hold is never resolved (O6) -/

/-- Held OpenCode attempt whose native identity/checkpoint is unavailable. -/
def StuckInv (s : TS) : Prop :=
  s.native = true ∧ s.nativeIdKnown = false ∧ s.status = .recovery

theorem stuck_step_preserves : TransitionObligations.StepPreserves step StuckInv := by
  intro s e s' h ⟨hn, hk, hst⟩
  simp only [step, execRel] at h
  cases e <;> unfold implStep at h <;> simp [hst, hn, hk] at h <;>
    (repeat' split at h) <;> (try simp at h) <;>
    (try (obtain rfl := h)) <;> (try (injection h with h; subst h)) <;>
    simp_all [StuckInv]

theorem stuck_trace_preserves {s t : TS} {es : List Ev}
    (h : Reaches step s es t) (hs : StuckInv s) : StuckInv t :=
  Reaches.preserves h stuck_step_preserves hs

/-- No finite trace of ANY modelled actor (operator resolve/approve, carrier
    observation, session close) terminates the held attempt. -/
theorem stuck_not_resolvable (s : TS) (hs : StuckInv s) :
    ¬ TransitionObligations.Resolvable step (fun t => t.status.terminal = true) s := by
  rintro ⟨es, t, ht, hterm⟩
  have ⟨_, _, hst⟩ := stuck_trace_preserves ht hs
  simp [hst, St.terminal] at hterm

/-- Live snapshot row task_29c34416 abstracted (native, id '', attention/unknown). -/
def liveRow : TS :=
  { status := .recovery, native := true, carrierQuiescent := false, rs := .attention,
    nstate := .unknown, nativeIdKnown := false, requested := none }

theorem liveRow_never_resolves :
    ¬ TransitionObligations.Resolvable step (fun t => t.status.terminal = true) liveRow :=
  stuck_not_resolvable liveRow ⟨rfl, rfl, rfl⟩

/-! ## Nonvacuity: a native hold WITH a known identity is resolvable (O5) -/

def resolvableRow : TS := { liveRow with nativeIdKnown := true, nstate := .quiescent }

def resolvedRow : TS :=
  { resolvableRow with status := .failed, rs := .attention, nstate := .quiescent, requested := none }

def requestedRow : TS :=
  { resolvableRow with rs := .waiting, requested := some .failed, nstate := .unknown }

theorem native_known_resolvable :
    TransitionObligations.Resolvable step (fun t => t.status.terminal = true) resolvableRow :=
  ⟨[.resolve .failed true true, .observe], resolvedRow,
    .cons (s' := requestedRow) rfl (.cons rfl (.nil _)), rfl⟩

/-! ## F2: route-level non-atomicity (enter_recovery commits before resolve) -/

inductive Resp where
  | ok | err503
  deriving DecidableEq, Repr

/-- Route for a started non-native turn: primitive 1 (`enter_recovery`) commits,
    primitive 2 (`resolve_recovery`) may fail on the backing store. -/
def routeNonNative (s : TS) (backingFails : Bool) : TS × Resp :=
  let s1 := if s.status = .running then { s with status := .recovery } else s
  if backingFails then (s1, .err503) else ({ s1 with status := .failed }, .ok)

def noMutationOnErrorViolation (s : TS) (fail : Bool) : Bool :=
  let r := routeNonNative s fail
  r.2 == .err503 && r.1 != s

theorem f2_error_with_mutation :
    (routeNonNative f1Witness true).2 = .err503 ∧ (routeNonNative f1Witness true).1 ≠ f1Witness := by
  constructor
  · rfl
  · intro h
    have := congrArg TS.status h
    simp [routeNonNative, f1Witness] at this

/-! ## Executable checks (consumed by the gate) -/

#eval ("trClosedUnder", FiniteEnum.closedUnder implStep finiteStates finiteEvents)
#eval ("trEvidenceCounterexample",
  FiniteEnum.transitionCounterexample implStep finiteStates finiteEvents evidenceViolation)
#eval ("trRequeueAfterStartCounterexample",
  FiniteEnum.transitionCounterexample implStep finiteStates finiteEvents
    (fun s e _ => match e with | .resolve .requeue .. => s.status.started | _ => false))
#eval ("trNoMutationOnErrorCounterexample",
  FiniteEnum.requestCounterexample (finiteStates.filter (fun s => !s.native && s.status.started))
    [false, true] noMutationOnErrorViolation)
#eval ("trStuckReachable",
  (FiniteEnum.reachableUpTo implStep finiteEvents liveRow 6).any (fun t => t.status.terminal))
#eval ("trResolvableReachable",
  (FiniteEnum.reachableUpTo implStep finiteEvents resolvableRow 3).any (fun t => t.status.terminal))

end ReviewC.TurnRecovery
