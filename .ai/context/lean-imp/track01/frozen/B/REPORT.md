# AI-Team Gateway: review of the human-decision and task-resolution workflows

| Field | Value |
|---|---|
| Start (UTC, `date -u`) | Sat Dec 26 10:04:26 UTC 2026 |
| End (UTC, `date -u`) | Sat Dec 26 10:11:26 UTC 2026 |
| Snapshot commit (`git rev-parse HEAD`) | `295f3daea6f406819df38909afc3fe45fedfe2a2`. This is a single history-free commit titled "Track01 snapshot of AI-Team 3600737". The live gateway reports `build.git_sha = 3600737` (`evidence/live_probe.txt`). |
| Reviewer mode | Review only. No production code changed. Scratch reproductions live in `tests/review_scratch_b/` inside the snapshot repo, with a copy at `evidence/test_review_repro.py`. |

## Scope covered

1. **Worker human-decision signal.** The `decision_needed` disposition on a delegated assignment, covering:
   - the domain model: `src/control/delegated_assignment.py`;
   - the backend writer: `MeshDB.record_assignment_disposition`, `db.py:13232`;
   - the review gate (`require_reviewable`) and both close gates (`close_case` legacy and protected);
   - the Work read model and buckets (`work_read_model.py`, `/api/work`);
   - the Work UI bucket rendering.
2. **Approvals.** `ApprovalService.request/resolve`, `MeshDB.resolve_approval`, TTL/expiry (`expire_stale_approvals`, `_case_approval_expiry`), `POST /api/approvals/{id}/resolve`, the UI `CaseResumePanel` / `useResolveApproval`, and live approval records in the DB snapshot.
3. **Task (turn) recovery resolution.** `POST /api/turn-requests/{id}/resolve-recovery` → `MeshDB.resolve_recovery` → `settle_turn` (assignment side-effect), with the UI options in `web/src/lib/turnQueue.ts` and `RecoveryAttention.tsx`.
4. **Operator Case state control** (`set_case_state` / `interrupt_case`) and the Case review verdict route (`/api/cases/{id}/review`). Both were read only; no repro was run.

## Not covered (explicitly)

- `opencode-server` native-recovery branch (`approve-recovery`, `request_native_resolution`). I read it but did not exercise it.
- Protected-Case closure internals (closure receipts, obligations, contract revisions). I only checked which assignment states block that close.
- Telegram surfaces. `resolve_task` in `orchestrator.py` and `telegram/interface.py` turned out to be *backend* resolution (`_resolve_task_backend`), not task-outcome resolution, so it is out of scope.
- The double-resume interplay between the CaseResumePanel's manual resume and approval `on_approve`. I traced it statically only: both entry points converge on the same `qresume:{case}:{paused_task_id}` single-flight key. Not executed.
- Concurrency/race behaviour (for example the read-then-write in `set_case_state`, `orchestrator.py:4767-4785`). Not reproduced.
- The live `/api/*` read endpoints. They return 401 without a dashboard token, and I did not obtain or read any token.

## Findings

Classification legend:
- **D** = confirmed defect
- **A** = ambiguity / contract gap
- **N** = not-a-defect

"Established" means the requirement is stated in a repo source. "Inferred" means it is my reading.

### F1 — D (cross-layer): the "Needs decision" attention bucket is unreachable; a worker `decision_needed` report surfaces as `active`

- **Contract.**
  - *Established:* the mobile Work tab's default screen lists "Needs decision" (`docs/WORK_CONTROL_SUBSTRATE_MILESTONE.md:203-205`).
  - *Established:* the bucket derives "ONLY from authoritative status/current_stage" (`.ai/dispatch/AGENT_27_WORK_READ_MODEL_API.md:80-88`).
  - *Established:* the read model maps `flow_runs.status ∈ {needs_decision, awaiting_operator, awaiting_approval}` to that bucket (`src/control/work_read_model.py:29,67-68`).
  - *Inferred:* the backend's only explicit "a human decision is needed" signal, the worker disposition `decision_needed` (`delegated_assignment.py:22,53,66`), should be able to reach that bucket.
- **Observed.**
  - No code in `src/` writes any of the three decision statuses to `flow_runs.status` (`evidence/static_greps.txt`). The only non-terminal status writers are `interrupt_case` → `blocked` (`orchestrator.py:4726`) and `set_case_state` → `NULL`/`blocked` (`orchestrator.py:4785,4801`).
  - `record_assignment_disposition` changes only `delegated_assignments.state` and wakes the Manager agent (`db.py:13288-13305`).
  - The web UI has no rendering of delegated assignments or their `decision_needed` state; a grep of `web/src` finds `assignments` nowhere outside tests.
  - So the UI section (`web/src/lib/workPresentation.ts:22,31`, `WorkScreen.tsx:67,258`) is dead.
- **Repro (R1, R4).**
  - R1: a dispatched assignment records `decision_needed`. Output: `assignment.state = decision_needed`, `flow_runs.status = None`, `/api/work bucket = active`, `bucket_counts.needs_decision = 0`.
  - R4 shows those statuses are reachable only by a literal status write.
  - Live DB: `select count(*) from flow_runs where status in (...)` → `0`; the status distribution has only `closed`/`cancelled`/`blocked`/NULL (`evidence/db_queries.txt`).
- **Layer.** Cross-layer: domain/backend status vocabulary vs. read model and UI.
- **Minimal fix (proposal).** Either:
  - derive the bucket from a single bounded subquery ("Case has an assignment in `decision_needed` with no later `review.accepted|waived`"), the same predicate as the close gate at `db.py:10407-10414`; or
  - remove the dead statuses and the UI section so the UI stops promising a decision inbox.

  Because the Manager is the designed decider (`docs/harness/roles/manager.md:49-50`), the operator should confirm which surface is intended. The defect is the unreachable bucket itself.

### F2 — D (cross-layer): "Mark failed — it will not re-run" auto-continues the same worker on a delegated assignment

- **Contract (established).**
  - UI copy: `web/src/lib/turnQueue.ts:205-207` (`decision: "failed"`, "Mark it failed — it will not re-run."). The vitest suite for this module passes (`evidence/vitest_ui_contract.txt`).
  - Route docstring, `src/control/routes/turn_requests.py:163-170`: running/recovery_required → failed/cancelled only, "never requeued after start (double-execution risk)".
  - `MeshDB.resolve_recovery` docstring, `db.py:6857-6863`: "it NEVER implicitly replays the prompt (an explicit retry is a separate linked request)".
- **Observed.**
  - The operator resolution commits the terminal status, then calls `_assignment.settle_turn(conn, task_id, "failed", now)` (`db.py:6314`).
  - `settle_turn` cannot tell an operator decision from a crash. For `status == "failed"` with `recovery_used == 0` it enqueues a worker CONTINUE wake (`delegated_assignment.py:180-192`), and the dispatcher delivers a new turn to the same worker on the same assignment.
  - `cancelled` does not do this (R2b), so the two operator options differ in a way the UI does not disclose.
- **Repro (R2, R2b).**
  - R2 output: `resolve-recovery: 200 {'ok': True, ... 'status': 'failed'}`; `assignment state/issue/recovery_used: unresolved worker_turn_failed 1`; `new worker wakes after operator 'failed': [('wake_…', 'task_…')]`, which is the original assignment.
  - R2b: `cancelled` → `new worker wakes: 0`.
  - Full output: `evidence/R1-R4_pytest_output.txt`.
- **Nuance.** The new turn is a continuation prompt, not a byte-identical replay of the held prompt. It does restart worker execution on the assignment, though, which is what the UI says will not happen.
- **Layer.** Cross-layer: backend side-effect vs. API contract vs. UI copy.
- **Minimal fix (proposal).** Pass operator provenance into `settle_turn` (for example `status="failed"` plus `operator=True` from `_resolve_recovery_locked` when `evidence.source == "operator"`) and skip the automatic repair CONTINUE in that case. Leave the existing `unresolved` state and the Manager PROGRESS wake as they are.

### F3 — D (backend/domain): approval TTL is not enforced; expired proposals stay `pending`, listed and approvable, and fire `on_approve`

- **Contract (established).**
  - `_case_approval_expiry` docstring: "an unactioned Case-level proposal (respawn/resume) **auto-expires** instead of wedging the Case forever" (`orchestrator.py:188-193`).
  - `expire_stale_approvals`: "an ignored proposal auto-resolves" (`db.py:10260-10265`).
  - The close gate already treats past-expiry approvals as non-blocking (`db.py:10181-10196`).
- **Observed.**
  - `expire_stale_approvals` has exactly one caller, `sweep_orphaned_cases` (`orchestrator.py:4845`). That is reachable only through the operator-triggered `POST /api/cases/orphans/sweep` (`routes/cases.py:1285-1304`); there is no periodic caller (`evidence/static_greps.txt`).
  - `ApprovalService.resolve` / `MeshDB.resolve_approval` guard only on `status='pending'` and never compare `expires_at` (`approval_service.py:195-205`, `db.py:12919-12931`).
  - `GET /api/approvals` therefore keeps listing an expired proposal as pending. Approving it runs the gated action (`resume_case` or a Manager respawn, `orchestrator.py:2589-2631`) arbitrarily late.
  - The system is also internally inconsistent: the close gate treats the approval as expired while the resolve path treats it as live.
- **Repro (R3).** Output: `R3 pending() lists expired row: True`; `resolve ok: True status: approved on_approve fired: ['appr_…']` for an approval with `expires_at=2000-01-01`.
- **Live data.** The snapshot has 0 pending approvals today, so there is no live instance (`evidence/db_queries.txt`). The defect is in behaviour, not current data.
- **Layer.** Backend/domain, and API (the list endpoint shows stale rows).
- **Minimal fix (proposal).** Add `AND (expires_at IS NULL OR expires_at > ?)` to the `resolve_approval` UPDATE and map a miss on an expired row to `expired`/409. Optionally call `expire_stale_approvals()` from an existing periodic tick, the Wake-Dispatcher pass that already handles quota pauses.

### F4 — A (API/domain, already documented): approval and review attribution is client-supplied or hard-coded

- **Contract (established, as a known gap).** `docs/harness/consequential_decision_control.md:101-103` says `resolved_by` is body attribution, shared bearer auth does not identify a distinct owner, and `ApprovalService.request` "can report success after a caught DB failure".
- **Observed.**
  - The web client never sends `resolved_by` (`web/src/transport/apiClient.ts:658-669`) and the body defaults it to `""` (`control_api.py:845-847`).
  - The Case event actor is hard-coded to `"operator"` (`approval_service.py:235`).
  - Non-protected `POST /api/cases/{id}/review` hard-codes `actor="manager"` for any bearer (`routes/cases.py:633-636`).
  - Live DB: 38 of 49 resolved approvals have `resolved_by=''` (`evidence/db_queries.txt`), so who decided is unrecoverable for most live human decisions.
- **Classification rationale.** The repo already acknowledges this as an open integration obligation rather than a stated requirement, so it is a contract gap, not a new defect.

### F5 — A (domain): `decision_needed` is terminal for the assignment, with no "answer the decision" transition

- **Observed.**
  - `FINAL = (completed, failed, decision_needed)` (`delegated_assignment.py:22`), and `record_assignment_disposition` requires `state == 'active'` (`db.py:13253`).
  - Review: `accepted` is refused unless the state is `completed` (`delegated_assignment.py:211-223`; covered by the existing test `test_explicit_failure_and_decision_needed_have_actionable_report`).
  - The only exits are `waived` (which closes the gap without recording the decision) or `rework_requested` (which keeps close blocked until a later waive, `db.py:10405-10419`).
  - No API carries the decision back to the same assignment/worker; the Manager must dispatch a new assignment.
- **Contract.** There is no repo source defining how a decision, once made, is applied. The worker context only says to report `decision_needed` with `next_action` (`delegated_assignment.py:71-81`). This is recorded as a gap, not a defect.

### F6 — N: legacy close gate correctly blocks on unreviewed `decision_needed`; protected close relies on a closure receipt instead

- The legacy `close_case` (outcome `closed`) blocks on any `completed/failed/decision_needed` assignment lacking a later accept/waive (`db.py:10405-10419`). This is verified by the existing passing test (`evidence/baseline_targeted_tests.txt`).
- The protected path only blocks on *active* assignments (`db.py:10558-10566`), but it requires a fresh independent closure receipt bound to the acceptance digest (`db.py:10540-10557`).
- This difference is by design for protected Cases. Whether a protected Case may close with an un-waived `decision_needed` assignment is not stated anywhere, which is a minor ambiguity I did not exercise.

### F7 — N: double-resolve of an approval and recovery token fencing behave as documented

- `resolve_approval` uses a `WHERE status='pending'` guard, so exactly one resolver wins and the loser gets 409 `already_resolved` (`db.py:12910-12935`; existing `tests/test_approval_service.py` passes).
- `_resolve_recovery_locked` fences on `claim_token` and `status='recovery_required'` and raises on a lost race (`db.py:6913-6923,6980-6995`).
- `interrupt_case` cancels pending approvals before marking the Case `blocked` (`orchestrator.py:4715-4721`). That is consistent with its comment, although unblocking does not restore the cancelled proposal (by design per the comment).

## Commands that produced evidence

All were run from `/home/cifran/lean-exp-t01/B/repo`.

| Command | Output file |
|---|---|
| `date -u`; `git rev-parse HEAD`; `git log --oneline \| head -3` | recorded in the header above |
| `timeout 600 uv run --locked pytest tests/review_scratch_b/test_review_repro.py -q -s -p no:cacheprovider` | `evidence/R1-R4_pytest_output.txt` (5 passed; the asserts encode the defective behaviour) |
| `uv run --locked pytest tests/test_work_read_model.py tests/test_approval_service.py tests/test_delegated_assignment.py -q -p no:cacheprovider` | `evidence/baseline_targeted_tests.txt` (42 passed) |
| `cd web && pnpm exec vitest run src/lib/turnQueue.test.ts src/lib/workPresentation.test.ts` | `evidence/vitest_ui_contract.txt` (38 passed) |
| `sqlite3 -readonly ../../shared/mesh-snapshot.db "<queries>"` | `evidence/db_queries.txt` (each query is echoed before its output) |
| `grep -rnE "awaiting_operator\|awaiting_approval\|needs_decision" src --include=*.py` and `grep -rn "sweep_orphaned_cases\|expire_stale_approvals" src --include=*.py` | `evidence/static_greps.txt` |
| `curl -s http://127.0.0.1:9003/health`; `curl -s -o /dev/null -w "%{http_code}" http://127.0.0.1:9003/api/work` (GET only) | `evidence/live_probe.txt` |

## Observations about the environment (not findings)

- On every `uv run`, the app config printed `Loaded environment from: /home/cifran/dev/AI-team/.env`, and uv warned that `VIRTUAL_ENV=/home/cifran/dev/AI-team/.venv` was ignored. This load comes from the repo's config loader and the inherited shell environment; I did not open or read that path. The repro tests use temp DBs and stubbed tokens, so no live state was touched. Still, the snapshot's test runs are not hermetic from the original checkout's `.env`.
- `delegated_assignments` is empty in the DB snapshot, so F1, F2 and F5 cannot be shown on live records; they are reproduced in isolation.

Note: after the runs, the scratch dir `tests/review_scratch_b/` was removed from the snapshot repo, which is clean again (`git status --short` shows nothing). The identical test file is kept at `evidence/test_review_repro.py`. To rerun it, copy it back to `tests/review_scratch_b/` along with an empty `__init__.py`.

Frozen: Sat Dec 26 10:11:26 UTC 2026
