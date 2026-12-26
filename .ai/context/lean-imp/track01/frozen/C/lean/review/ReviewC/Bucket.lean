import Std
import TransitionLib

set_option warningAsError true

/-!
# Work inbox attention bucket (data transformation)

Implementation: `src/control/work_read_model.py:23-73` (`case_bucket`).
Writers of `flow_runs.status` in the snapshot (code search, see report): only
`update_flow_run(status="blocked")` (`src/orchestrator.py:4726`),
`update_flow_run(status=None)` (`src/orchestrator.py:4785`), and close
(`src/control/db.py:10422`, `10569`) writing `closed`/`cancelled`.

Independent requirement: `docs/WORK_CONTROL_SUBSTRATE_MILESTONE.md:199-207`
(mobile Work default screen: "Needs decision" first) and
`.ai/dispatch/AGENT_28_MOBILE_WORK_SURFACE.md:28` ("surfaces cases needing
attention ... needs-decision cases"). Which DB facts constitute "needs decision"
is NOT specified anywhere found => reachability is an obligation we can check,
but its failure is a contract gap, not a proven defect.
-/
namespace ReviewC.Bucket

/-- Status values: the ones the function distinguishes, plus `other`. -/
inductive Status where
  | none | closed | cancelled | superseded | done | complete | completed
  | blocked | rework | reworkRequested | review | inReview | reviewRequested
  | needsDecision | awaitingOperator | awaitingApproval | other
  deriving DecidableEq, Repr

inductive Stage where
  | none | planReview | implReview | other
  deriving DecidableEq, Repr

inductive Bucket where
  | needsDecision | blocked | review | active | closed | unknown
  deriving DecidableEq, Repr

/-- Executable transcription of `case_bucket` (empty string ≡ `none`). -/
def caseBucket : Status → Stage → Bucket
  | s, g =>
    if s ∈ [.closed, .cancelled, .superseded, .done, .complete, .completed] then .closed
    else if s ∈ [.blocked, .rework, .reworkRequested] then .blocked
    else if s ∈ [.needsDecision, .awaitingOperator, .awaitingApproval] then .needsDecision
    else if s ∈ [.review, .inReview, .reviewRequested] || g ∈ [.planReview, .implReview] then .review
    else if g ≠ .none || s ≠ .none then .active
    else .unknown

def allStatus : List Status :=
  [.none, .closed, .cancelled, .superseded, .done, .complete, .completed, .blocked, .rework,
   .reworkRequested, .review, .inReview, .reviewRequested, .needsDecision, .awaitingOperator,
   .awaitingApproval, .other]
def allStage : List Stage := [.none, .planReview, .implReview, .other]

/-- Statuses actually written by the snapshot's code. -/
def written : List Status := [.none, .blocked, .closed, .cancelled]

/-- Nonvacuity: the function CAN produce needsDecision. -/
theorem needs_decision_producible : caseBucket .needsDecision .none = .needsDecision := by decide

/-- But not from any written status, whatever the stage (finding F5). -/
theorem needs_decision_unreachable_from_writers :
    ∀ s ∈ written, ∀ g ∈ allStage, caseBucket s g ≠ .needsDecision := by decide

/-- Honesty rule from A27 (`.ai/dispatch/AGENT_27_WORK_READ_MODEL_API.md:80-84`):
    never `closed` unless the status is terminal; no status and no stage ⇒ unknown. -/
theorem never_guess_closed :
    ∀ g ∈ allStage, caseBucket .none g ≠ .closed := by decide

theorem empty_is_unknown : caseBucket .none .none = .unknown := by decide

#eval ("bkWrittenNeedsDecision",
  FiniteEnum.requestCounterexample written allStage (fun s g => caseBucket s g == .needsDecision))
#eval ("bkAnyNeedsDecision",
  FiniteEnum.requestCounterexample allStatus allStage (fun s g => caseBucket s g == .needsDecision))

end ReviewC.Bucket
