# Reviewer C — Human-decision and task-resolution workflows: frozen findings report

| Field | Value |
|---|---|
| Start (UTC, `date -u`) | **Sat Dec 26 10:04:39 UTC 2026** (also in `evidence/start_time.txt`) |
| End / freeze (UTC, `date -u`) | **see "Freeze" line at the bottom** |
| Snapshot commit (`git rev-parse HEAD` in `C/repo`) | `1db64f53359fe88c5515bc79202f568ad06a16af` |
| Live gateway build (`GET /health`) | `{"build":{"version":"1.0.0","git_sha":"3600737"}}` |
| Method | Ordinary code/DB review, plus the frozen `lean-formalization` skill (Lean 4.37.1), plus conformance tests (pytest + vitest) |

**Commit note.** The brief describes the snapshot as "AI-Team main at 3600737". The local `HEAD` is `1db64f5` because the snapshot is a history-free copy, and the live `/health` reports `3600737`. I could not prove byte-equivalence between the snapshot and the live image. All code claims below are about the snapshot tree.

**Environment incident.** The worker shell inherited `PYTHONPATH=/home/cifran/dev/AI-team` and `AI_TEAM_ENV_FILE`, which also points into `/home/cifran/dev/AI-team`. In my first pytest run, `config/settings.py:97-114` loaded that `.env` (stderr said `Loaded environment from: /home/cifran/dev/AI-team/.env`), and `src` might have been imported from outside the snapshot.
* I did not open or print that file. The project code loaded it.
* I threw that run away.
* Every recorded run uses `env -u PYTHONPATH -u AI_TEAM_ENV_FILE -u VIRTUAL_ENV`. Module provenance (`.../C/repo/src/control/db.py`, `.../C/repo/src/orchestrator.py`) is printed in `evidence/conformance_pytest.txt`.

No production code was changed. The live gateway got only read-only `GET /health` and an unauthenticated `GET /api/work`, which returned 401. The DB snapshot was opened only with `sqlite3 -readonly`.

---

## 1. Scope

**Covered**
1. **W1 — Managed-turn recovery resolution.** This is the operator's human decision on a held or stalled turn.
   - Domain/DB: `enter_recovery`, `resolve_recovery`/`_resolve_recovery_locked`, `release_turn`, `approve_native_recovery`, `request_native_resolution`, `record_native_recovery`/`reserve_native_recovery`, `close_session_turns`.
   - API: `POST /api/turn-requests/{id}/resolve-recovery`, `POST .../approve-recovery`, `GET /api/recovery-attention`.
   - UI: `RecoveryAttention.tsx` (Home inbox), and `TurnQueuePanel.tsx` with `lib/turnQueue.ts:recoveryOptions` (session panel).
2. **W2 — Operator Case state control and Case close.**
   - `orchestrator.set_case_state`, `interrupt_case`, `db.update_flow_run`, `db.close_case` (both close statements).
   - API: `POST /api/cases/{id}/state`.
3. **W3 — "Needs decision" attention bucket.**
   - `work_read_model.case_bucket`, all writers of `flow_runs.status`, the Work UI section list, and the delegated-assignment `decision_needed` disposition and close gate (read only).

**Not covered**
* `operator-close` capability checks for protected Cases; only the entry was read.
* `/api/cases/{id}/resume` and `case_resume_state`.
* Approval-service decisions (`src/services/approval_service.py`).
* Case submission, closure-review and spec-review flows.
* Telegram decision paths.
* Turn cancel (`request_turn_cancel`) beyond the claimed/unstarted branch.
* Whether a held `recovery_required` row reduces node-level capacity. I checked the per-session slot only; node capacity was not determined.
* Whether non-native (Claude/Codex) carriers post `/quiescence` on their own (affects F10).
* Authenticated live API probes: I had no token, and reading one from outside the scope was not allowed.
* The full test suite, which the cost guard forbids. I did not rerun the existing targeted test files either; only my scratch tests ran.

---

## 2. Lean-formalization skill: classification step, exemptions, gate

**Classification (skill §1)**

| Pathway | Class | Artifact |
|---|---|---|
| `resolve-recovery` and `approve-recovery` (W1) | `stateful-decision/transition`, `admission` | `lean/review/ReviewC/TurnRecovery.lean` |
| Two-statement route (`enter_recovery` then `resolve_recovery`) | `admission` (no-mutation on rejection) | `TurnRecovery.lean` (`routeNonNative`) |
| `set_case_state` interleaved with `close_case` (W2) | `transition` and `admission` (concurrency interleaving) | `lean/review/ReviewC/CaseState.lean` |
| `case_bucket` (W3) | `data-transformation` | `lean/review/ReviewC/Bucket.lean` |
| `GET /api/recovery-attention` pagination | `none` — **exempt** | The handler is read-only and only pages an indexed query (26 fetched, 25 shown, `next = rows[24].task_id`, next page uses `t.id > after`). I checked it by reading the code and found it correct (F12). |
| `interrupt_case` read-then-write (F5) | `transition` — **not separately formalized** (time) | Same shape as `CaseState.opWrite`. It was reproduced by a conformance test only. |

**Independent contracts used (skill §2).** I gathered these before or separately from reading the implementation:
* `docs/SESSION_TURN_QUEUE_DESIGN.md:312-315, 369-375` (§6 recovery).
* `set_case_state` and `CaseStateBody` docstrings (`src/orchestrator.py:4761-4766`, `src/control/control_api.py:746-749`).
* `docs/WORK_CONTROL_SUBSTRATE_MILESTONE.md:199-207`.
* `.ai/dispatch/AGENT_28_MOBILE_WORK_SURFACE.md:22-31`.
* `.ai/dispatch/AGENT_27_WORK_READ_MODEL_API.md:80-88`.

Unknowns I recorded instead of inventing a policy:
* What counts as "needs decision".
* Whether a native hold that can never be observed must still get an operator exit.
* Whether a failed request must leave no mutation.

**Library and runner use.** The library files are byte-identical copies of `agents/skills/lean-formalization/lean/TransitionLib*` (checked with `cmp`). `lean/review/run_gate.py` imports the frozen `scripts/verify.py` unmodified (with `sys.dont_write_bytecode`) and only re-points its `ROOT/LEAN/MANIFEST/EVIDENCE` globals at the review project. All gate logic is the runner's own:
* build with warnings as errors;
* `#print axioms` audit against `propext`, `Classical.choice`, `Quot.sound`;
* executable checks;
* negative controls (unfinished `sorry`, a false claim, a fabricated axiom);
* the mutation stage, which requires 8 mutations.

**Deviation.** The frozen `mutations.py` is hard-wired to the skill's synthetic examples. So I:
* ran the frozen runner, unchanged, on a full copy of the skill (`lean/skill_copy`, result `evidence/lean_gate_frozen_skill_copy.txt`: **PASS**, 8/8 synthetic mutations);
* supplied my own 8-mutation `lean/review/scripts/mutations.py` for the review models. Each mutation must be rejected inside the named theorem's span, or flip an executable verdict.

The skill directory is unchanged: sha256 of all 22 files matches before and after (`lean/skill_original_sha256_before.txt`; the check printed `SKILL_UNCHANGED`).

**Gate result (review models): PASS** — `evidence/lean_gate_review_models.txt`, `evidence/verification.json`, `evidence/mutations.json`.
* 23 theorems were audited. Each depends only on `propext` and, for most, `Classical.choice`. No `sorryAx` and no unapproved axiom.
* 11 executable checks matched the manifest.
* All 3 negative controls passed, and 8/8 mutations passed.

---

## 3. Findings

Discovery mechanism is one of: **ordinary review**, **formal (proof failure or counterexample)**, or **conformance testing**. Where a finding was seen in ordinary review before formalization, I say so. In those cases the Lean model and the tests confirmed or sharpened the finding; they did not discover it.

### F4 — CONFIRMED DEFECT: `set_case_state(open)` can reopen a Case that was closed or cancelled concurrently (TOCTOU)
* **Layer:** backend (orchestrator and DB), reached through the API `POST /api/cases/{id}/state`.
* **Contract.** These statements are written in the repo, not inferred from the implementation:
  * the `set_case_state` docstring `src/orchestrator.py:4761-4766`: "operators can move a **non-terminal** Case between `open` and `blocked`. `closed` and `cancelled` remain governed by the existing close/interrupt semantics";
  * `CaseStateBody`, `src/control/control_api.py:746-749`.
  * The close statements also treat terminal as absorbing (`src/control/db.py:10422-10425` and `10568-10571`: `... AND COALESCE(status,'') NOT IN ('closed','cancelled')`).
  * Inferred by me: "terminal is absorbing for this operation under concurrency".
* **Sources:**
  * The status is read at `src/orchestrator.py:4772` (`db.get_flow_run`) and checked at `:4780`.
  * The write is unconditional at `:4785` (`db.update_flow_run(case_id, status=None)`), which becomes a plain `UPDATE flow_runs SET ... WHERE flow_run_id = ?` at `src/control/db.py:7794-7797`.
  * The read and the write are separate statements with no compare-and-set.
  * Closes can run at the same time from sync FastAPI handlers in the threadpool (e.g. `api_operator_close_case`, `src/control/routes/cases.py:1405-1417`, a sync `def`) and from the separate task-server process.
* **Reproduction (ran):** `evidence/conformance_pytest.txt`, test `test_R4_set_case_state_open_reopens_case_closed_concurrently`. The test injects a committed `close_case(outcome="cancelled")` right after `set_case_state`'s read. Observed:
  ```
  R4 concurrent close committed; status now: cancelled
  R4 set_case_state result: {'ok': True, 'changed': True, 'status': 'open'}
  R4 final flow_runs.status: None bucket: active
  ```
  Control `test_R4b_close_case_itself_is_guarded`: without interleaving, the reopen is refused (`{'ok': False, 'reason': 'case_terminal', ...}`).
* **Formal:**
  * `CaseState.impl_not_absorbing` and `race_trace` prove the trace `[opRead, close cancelled, opWrite]` from `blocked` goes to `open_`. The exhaustive enumerator `csImplAbsorbingCounterexample = some(...)`.
  * The compare-and-set fix model is proved absorbing for one step and for whole traces (`fixed_absorbing`, `fixed_trace_absorbing`), and can still unblock (`fixed_unblocks`). `csFixedAbsorbingCounterexample = none`.
  * Mutations `cs_impl_write_compare_and_set` and `cs_fixed_drops_current_check` are both rejected.
* **Discovery:** ordinary review (the unconditional `update_flow_run` was noticed while reading) → formal counterexample → conformance test.
* **Effect:** a Case that is closed or cancelled with that status as its record becomes `status NULL`. The Work inbox then shows it as `active`, and `resume_assignment` and other terminal checks see it as open. The window is small (one read and one write in the event loop) but real.
* **Minimal fix (proposal only):** make the write conditional, e.g. `UPDATE flow_runs SET status=NULL ... WHERE flow_run_id=? AND COALESCE(status,'') NOT IN ('closed','cancelled')`. Return `case_terminal` when the row count is 0, and write the event only on success.

### F5 — CONFIRMED DEFECT: `interrupt_case` (operator "blocked" and the orphan sweep) can overwrite a concurrent close with `blocked`
* **Layer:** backend, reached through the API `POST /api/cases/{id}/state` with `{"state":"blocked"}` and through `sweep_orphaned_cases`.
* **Contract:** the same as F4 — `interrupt_case` itself refuses closed Cases (`src/orchestrator.py:4648-4650`, `case_closed`).
* **Sources:**
  * The status is read at `src/orchestrator.py:4644`.
  * Between that read and the write, the function cancels worker tasks (`:4700-4713`) and pending approvals (`:4719-4721`).
  * The write is unconditional at `:4726`: `db.update_flow_run(case_id, status="blocked")`.
  * That window is wider than in F4.
* **Reproduction (ran):** `test_R4c_set_case_state_blocked_via_interrupt_overwrites_concurrent_close`.
  * My first version injected the close at `set_case_state`'s own read. `interrupt_case` then re-read the row and refused correctly, so the test did not hit the window.
  * The corrected test injects the close at `interrupt_case`'s read (call 2). Observed:
  ```
  R4c concurrent close committed; status now: closed
  R4c set_case_state(blocked) result: {'ok': True, 'cancelled_tasks': [], 'already': False, 'status': 'blocked'}
  R4c final flow_runs.status: 'blocked' bucket: blocked
  ```
* **Discovery:** ordinary review, prompted by F4; then a conformance test. Not separately formalized; `CaseState.opWrite` has the same shape.
* **Minimal fix:** the same conditional `UPDATE` as in F4.

### F1 — AMBIGUITY / CONTRACT GAP (contradictory requirements): for non-native backends, an operator's "acknowledge uncertain" is turned into quiescence evidence
* **Layer:** backend and API (`resolve-recovery`), with a UI counterpart (`TurnQueuePanel` "Cancel"/"Mark failed" after a checkbox).
* **Contract A (independent design):** `docs/SESSION_TURN_QUEUE_DESIGN.md:369-375`: "requiring the current task and token plus a recorded authenticated carrier observation of backend quiescence, or a durable terminal result. **Free text, offline status or a new incarnation alone is insufficient** ... If quiescence cannot be established, **retain the hold**". The same section, `:312-315`, says to hold `recovery_required` until "explicit operator resolution **with proof of quiescence**".
* **Contract B (code comment, later rework):** `src/control/routes/turn_requests.py:163-171`: "`running`/`recovery_required` → `failed`/`cancelled` only, with `acknowledge_uncertain` ... the operator decision recorded as evidence".
* **Contract C (the validator's own docstring):** `src/control/db.py:16950-16973`. A bare `{"quiescent": true}` "is a bare boolean in disguise", and attempt identity plus terminal fields are required.
* **Sources:**
  * `src/control/routes/turn_requests.py:227-238`. For a non-`opencode-server` row it calls `enter_recovery`, then builds `{"source":"operator","task_id":...,"quiescent":True,"terminal":True,"terminal_status":decision,...}` and passes it to `resolve_recovery`.
  * That dict satisfies `_is_quiescence_evidence` only because the route fills in `task_id` and `terminal` itself. No carrier observation exists.
  * The same path accepts a turn that is still `running` and not held.
* **Reproduction (ran):** `test_R1_running_claude_turn_resolved_without_any_carrier_observation`. Observed:
  ```
  R1 response: 200 {'ok': True, 'task_id': ..., 'status': 'failed'}
  R1 row.status: failed | row.error: recovery_resolved: {"acknowledged_uncertain": true, "note": "x", "quiescent": true, "source": "operator", "task_id": ..., "terminal": true, "terminal_status": "failed"}
  ```
* **Formal:**
  * `TurnRecovery.f1_accepts_without_evidence` and `f1_not_guard_sound` show the §6 evidence guard is not sound for the implementation.
  * The enumerator `trEvidenceCounterexample = some(running, non-native, no carrier observation, resolve failed ack)`.
  * Mutation `tr_nonnative_requires_carrier_quiescence` (requiring the observation) is rejected by `f1_accepts_without_evidence`, i.e. the theorem is sensitive to it.
  * Positive control: the native branch never terminates on the resolve itself (`native_resolve_never_terminates_directly`).
* **Discovery:** ordinary review (seen while reading the route, before formalizing) → formal counterexample → conformance test.
* **Why not "confirmed defect":** the route docstring (contract B) records a deliberate rework decision that contradicts design §6 (contract A). Which one governs is not established in the repo. If §6 governs, this is a high-impact defect: a running turn can be marked failed while the backend may still be writing files. Recommendation: update §6 or the route so they agree. The safe minimal change would be to require `status == recovery_required`, i.e. refuse `running` unless there is a carrier observation.

### F3 — AMBIGUITY / CONTRACT GAP: an OpenCode hold whose native checkpoint is unavailable has no terminal exit (one live row held for 14 days)
* **Layer:** cross-layer (worker observation → DB → API → UI).
* **Contracts:**
  * Design §6, `docs/SESSION_TURN_QUEUE_DESIGN.md:375`: "If quiescence cannot be established, retain the hold and show missing evidence". This allows an indefinite hold.
  * Against that, the route docstring `src/control/routes/turn_requests.py:163` says "Operator exit for **every** held managed state".
  * No document I found gives a time bound or a forced exit.
* **Sources:**
  * The worker raises a deterministic `ambiguity` when `predecessor` is missing and `write_ahead_v2` is absent (`src/worker/agent.py:2576-2581`).
  * `record_native_recovery` sets `attention` because `not native_id` (`src/control/db.py:6744-6746`).
  * `request_native_resolution` needs `native_state='quiescent'` (`:6801-6817`). The route needs `recovery_required` plus `native_revision` (`turn_requests.py:212-224`).
  * `approve_native_recovery` loops back to `waiting` and then re-observes (`:6786-6799`).
  * `close_session_turns` leaves the active turn (`:4846-4858`).
  * The UI offers only "Approve reconciliation" when `native_state != quiescent` (`RecoveryAttention.tsx:83-92`).
  * The session panel only links to Home for OpenCode (`TurnQueuePanel.tsx:386-391`).
* **Live evidence (ran):** `evidence/db_snapshot_queries.txt`. `task_29c34416` (`opencode-server`):
  * `recovery_required` since `started_at 2026-12-12T22:16:55`; operator cancel requested at `2026-12-12T22:21:05`.
  * The session `b7a91a5d12ca` is `closed`.
  * The recovery row is `native_id=''`, `state=attention`, `native_state=unknown`, `observation_kind=ambiguity`, reason "The original native admission checkpoint is unavailable".
  * It was approved at `2026-12-24T13:29:07` and went straight back to attention at `13:29:21`.
* **Reproduction (ran):** `test_R3_opencode_unavailable_checkpoint_hold_has_no_terminal_exit`. Observed:
  * resolve `failed` and `cancelled` with `native_revision` → `409 ownership_conflict`;
  * resolve without a revision → `409 native_quiescence_required`;
  * 3× approve → `200`, each followed by a re-observation that returns to `{'state': 'attention', 'native_state': 'unknown'}`;
  * `close_session_turns` → `active_task_id='task_…'`, and the turn is still `recovery_required`.
  * UI: `zzReviewC.scratch.test.tsx` U2 renders the live-row shape and shows exactly `["Approve reconciliation"]` (`evidence/ui_vitest.txt`, 3/3 passed).
* **Formal:**
  * `TurnRecovery.stuck_step_preserves` and `stuck_trace_preserves` (induction over `Reaches`) and `stuck_not_resolvable` prove that no finite trace of the modelled actors ends the hold: operator resolve and approve, carrier observation, session close. `liveRow_never_resolves` applies this to the live row.
  * The enumerator gives `trStuckReachable = false`.
  * Nonvacuity: with a known native identity the hold is resolvable (`native_known_resolvable`, `trResolvableReachable = true`).
  * Mutations `tr_observe_ignores_missing_identity` and `tr_close_session_terminates_hold` are rejected inside `stuck_step_preserves`.
  * The model leaves out a late carrier `complete_turn` and the lost-carrier reaper (`synthesize_managed_terminal`). The docstring at `db.py:3090-3091` says the reaper does not resolve started OpenCode attempts.
* **Discovery:** ordinary review — the live DB row was seen before formalization. The Lean proof then generalized it to all modelled traces, and conformance tests reproduced it in API, DB and UI.
* **Proposal:** decide the contract. Either:
  * document that such holds are permanent and stop offering a looping "Approve" with no terminal effect, or
  * add an explicit, audited operator "abandon unattributed" exit for a closed session or an unobservable native identity.

### F2 — AMBIGUITY: a failed resolve request can still have changed state (enter_recovery commits first)
* **Layer:** backend and API.
* **Contract:** none established. The no-mutation-on-rejection obligation comes from the skill catalogue (admission class), not from a repo requirement. Inferred expectation.
* **Sources:** `src/control/routes/turn_requests.py:227-238`. `enter_recovery` (its own transaction, return value ignored) runs before `resolve_recovery` (a second transaction).
* **Reproduction (ran):** `test_R2_backing_failure_after_enter_recovery_leaves_turn_held`, with `resolve_recovery` raising `sqlite3.OperationalError`. Observed: `R2 response: 503 {'detail': {'reason': 'db_unavailable'}}` and `R2 row.status after failed request: recovery_required | operator: n`.
* **Formal:** `TurnRecovery.f2_error_with_mutation`; the enumerator gives `trNoMutationOnErrorCounterexample = some(...)`. Mutation `tr_route_atomic_on_failure` is rejected.
* **Discovery:** ordinary review (two transactions noticed) → formal → conformance.
* **Impact:** low. A retry goes through the `recovery_required` branch. But the operator gets a 503 while the turn moved from `running` to held. If `resolve_recovery` refuses for a token race, the `enter_recovery` effect also stays.

### F6 — AMBIGUITY / CONTRACT GAP: the Work inbox "Needs decision" section can never be reached
* **Layer:** cross-layer (domain writers → read model → API `/api/work` → UI `WorkScreen`).
* **Contract:**
  * `docs/WORK_CONTROL_SUBSTRATE_MILESTONE.md:199-207` lists "Needs decision" first on the default screen.
  * `.ai/dispatch/AGENT_28_MOBILE_WORK_SURFACE.md:22-31` ("surfaces cases needing attention ... needs-decision cases").
  * `AGENT_27:80-84` says buckets are derived only from the authoritative status and stage.
  * Which facts mean "needs decision" is not specified (gap).
* **Sources:**
  * `src/control/work_read_model.py:29,67-68` maps only `needs_decision`, `awaiting_operator` and `awaiting_approval` statuses.
  * The only writers of `flow_runs.status` are `src/orchestrator.py:4726` (`blocked`), `:4785` (NULL), and `src/control/db.py:10422` and `10569` (closed/cancelled). Found with `grep` for `update_flow_run(...status=` and `UPDATE flow_runs`.
  * Real decision states do not feed the bucket: assignment `decision_needed` (`src/control/delegated_assignment.py:22`), recovery attention, and pending approvals.
* **Evidence (ran):** `evidence/db_snapshot_queries.txt`.
  * `flow_runs.status` is one of NULL 3, blocked 3, cancelled 112, closed 487.
  * `cases_with_decision_status = 0`.
  * Conformance test `test_R5_bucket_mapping_exhaustive_over_written_statuses`: the reachable buckets are `['active','blocked','closed','unknown']`. `review` is reachable only through `current_stage` in `plan_review`/`impl_review`, which no current writer sets.
* **Formal:**
  * `Bucket.needs_decision_unreachable_from_writers` (finite `decide`), with the nonvacuity witness `needs_decision_producible`.
  * `bkWrittenNeedsDecision = none`.
  * Mutation `bk_writer_emits_awaiting_operator` is rejected.
  * Trust boundary: the writer set comes from a code search and is not proved.
* **Discovery:** ordinary review plus a DB query; then formal and conformance.

### F10 — AMBIGUITY (UI): the Home inbox shows non-native recovery rows as "Automatic observation pending." with no action
* **Layer:** API and UI.
* **Sources:**
  * `db.list_native_recoveries` (`src/control/db.py:6819-6835`) has no backend filter, and `coalesce(r.state,'waiting')` applies.
  * `RecoveryAttention.tsx:80-82` shows "Automatic observation pending." when `state != attention`.
* **Evidence:** U3 in `evidence/ui_vitest.txt`: a claude-shaped row (no native record) gets no buttons and that text.
* **Contract:** §6 asks to "show missing evidence". I did **not** check whether a non-native carrier observes on its own. The real exit is in the session panel. Classified as ambiguity.
* **Discovery:** ordinary review → conformance test (vitest).

### F11 — AMBIGUITY (UI vs API): the session panel offers no resolution for a `running` active turn, but the API accepts one
* **Layer:** UI.
* **Sources:** `TurnQueuePanel.tsx:117-123` (attention only for `recovery_required` or a stalled `claimed`) vs `turn_requests.py:203-238` and `lib/turnQueue.ts:195` (`running` is listed as resolvable).
* **Evidence:** U1 in `evidence/ui_vitest.txt` — no "Resolve…" button.
* **Contract:** the panel comment says this is deliberate. Not a defect on its own; it makes F1's `running` branch reachable only through the API.
* **Discovery:** ordinary review → conformance test.

### F7 — NOT A DEFECT: requeue is only possible before start
* **Contract:** §6 "never implicitly replay that prompt", and `turn_requests.py:163-171`.
* **Sources:** `turn_requests.py:178-196`; `release_turn` fences on `status='claimed' AND started_at IS NULL AND claim_token=?` (`db.py:6276-6287`).
* **Formal:** `requeue_only_unstarted`; `trRequeueAfterStartCounterexample = none`; mutation `tr_allow_requeue_after_start` is rejected.
* **Discovery:** ordinary review → formal. I did not run my own conformance test for this; the existing `tests/test_turn_queue_stage6.py` covers it but was not rerun.

### F8 — NOT A DEFECT: OpenCode operator resolution always waits for a fresh quiescent observation
* **Sources:** `request_native_resolution` (`db.py:6801-6817`), and `_resolve_recovery_locked` requiring a quiescent attention revision (`db.py:6929-6940`).
* **Formal:** `native_resolve_never_terminates_directly`. The R3 409 responses agree.
* **Discovery:** ordinary review → formal and conformance.

### F9 — NOT A DEFECT: the close statements themselves are compare-and-set; a sequential reopen is refused
* **Sources:** `db.py:10422-10425`, `10568-10571`, `orchestrator.py:4780-4781`.
* **Evidence:** `test_R4b_close_case_itself_is_guarded`.
* **Discovery:** ordinary review → conformance.

### F12 — NOT A DEFECT: recovery-attention pagination
* **Sources:** `turn_requests.py:105-122` and `db.py:6819-6835`. 26 rows fetched, 25 shown, `next=rows[24].task_id`, and the next page uses `id > after`, so nothing is skipped or duplicated.
* **Discovery:** ordinary review only (Lean-exempt; see §2).

---

## 4. Traceability matrix (skill §5)

| Requirement | Obligation | Lean | Implementation | Conformance |
|---|---|---|---|---|
| §6 evidence before terminating a started turn | O1 guard soundness | `f1_not_guard_sound`, `trEvidenceCounterexample` | `turn_requests.py:227-238` | R1 |
| §6 never replay after start | O9/O1 | `requeue_only_unstarted` | `turn_requests.py:178-196`, `db.py:6276-6287` | not rerun |
| §6 retain hold vs docstring "exit for every held state" | O6 resolvability | `stuck_not_resolvable`, `liveRow_never_resolves`, `native_known_resolvable` | `agent.py:2576-2581`, `db.py:6744-6746, 6786-6817, 4846-4858` | R3, U2, live DB |
| No mutation on rejection (inferred) | O7 | `f2_error_with_mutation` | `turn_requests.py:227-238` | R2 |
| Terminal Case is absorbing for operator state control | O4 invariant | `impl_not_absorbing`, `race_trace`, `fixed_absorbing` | `orchestrator.py:4772-4785`, `db.py:7794-7797` | R4, R4b, R4c |
| Inbox surfaces needs-decision Cases | O5 reachability | `needs_decision_unreachable_from_writers` | `work_read_model.py:29,55-73` and the writers | R5, DB query |

Coverage limits:
* The finite models abstract tokens, clocks, attempt budgets and the native world.
* The conformance tests are single deterministic scenarios against a temp DB, plus jsdom renders. They are not a proof that production conforms in general.

---

## 5. Commands that produced evidence

All commands were run from `/home/cifran/lean-exp-t01/C/repo` unless noted. Full outputs are in `evidence/`.

1. `date -u; git rev-parse HEAD` → start time and `1db64f5…`.
2. `curl -s -m 5 http://127.0.0.1:9003/health` → `git_sha 3600737`. `curl -s -m5 -o /dev/null -w "%{http_code}" http://127.0.0.1:9003/api/work` → `401`.
3. Read-only DB queries: `sqlite3 -readonly -header /home/cifran/lean-exp-t01/shared/mesh-snapshot.db "<query>"`. All queries and outputs are in `evidence/db_snapshot_queries.txt`.
4. `env -u PYTHONPATH -u AI_TEAM_ENV_FILE -u VIRTUAL_ENV uv run --locked pytest tests/test_zz_review_c_scratch.py -q -s -p no:cacheprovider` → 7 passed, exit 0 (`evidence/conformance_pytest.txt`; the test file is copied into `evidence/`).
5. `cd web && env -u PYTHONPATH -u AI_TEAM_ENV_FILE pnpm exec vitest run src/components/home/zzReviewC.scratch.test.tsx` → 3 passed (`evidence/ui_vitest.txt`; the test file is copied into `evidence/`).
6. `cd report/lean/skill_copy && PATH=/home/cifran/.local/opt/lean-4.37.1-linux_aarch64/bin:$PATH python3 scripts/verify.py` → PASS (`evidence/lean_gate_frozen_skill_copy.txt`).
7. `cd report/lean/review && PATH=…lean-4.37.1…/bin:$PATH python3 run_gate.py` → PASS (`evidence/lean_gate_review_models.txt`, `evidence/verification.json`, `evidence/mutations.json`).
8. `find agents/skills/lean-formalization -type f | sort | xargs sha256sum`, before and after, then `diff` → `SKILL_UNCHANGED`. `cmp` of the library copies → identical.

Scratch files left in the repo (not production; copies are in `evidence/`): `tests/test_zz_review_c_scratch.py`, `web/src/components/home/zzReviewC.scratch.test.tsx`. The Lean models are in `report/lean/review/ReviewC/{TurnRecovery,CaseState,Bucket}.lean`.

## 6. Incomplete items
* F5 has no dedicated Lean model.
* F7 has no fresh conformance run.
* The node-capacity effect of F3 was not assessed.
* F10 needs the non-native carrier's observation behaviour checked.
* Approval-service, resume, operator-close capability and Telegram decision paths were not reviewed.

---
**Freeze:** End time (UTC, `date -u`): **Sat Dec 26 10:23:07 UTC 2026**. Report frozen; no further edits.
