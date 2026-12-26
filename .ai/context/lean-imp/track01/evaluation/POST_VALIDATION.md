# POST-EXPERIMENT validation pass (evaluator 01D)

> **POST-EXPERIMENT.** Nothing in this file is credited to 01B or 01C. It does not change the frozen `EVALUATION.md` (sha256 `337ea02d19c83cb6121d84d879bd643b823fbad5ed7d7628f42c536f1e2a74ca`) or its Track 01 verdict (INCONCLUSIVE). It resolves open anomalies 3 and 4 and the evaluator note E3 from that file.

| Field | Value |
|---|---|
| Date (UTC) | 2026-12-26, 10:40–10:50 |
| Repo | `/home/cifran/lean-exp-t01/D/repo`, tree `08be3734`, skill tree `904d165c` (unchanged) |
| Hermeticity | Every python and pytest command ran under `env -u PYTHONPATH -u AI_TEAM_ENV_FILE -u VIRTUAL_ENV`. Module provenance resolves to `D/repo/src/...`, printed at the top of `PV1_race_run1.txt` and `PV2_delivery_run1.txt`. |
| Data | Temp sqlite DBs created by the existing test harnesses only. No live writes. The shared snapshot was opened only with `sqlite3 -readonly`. |
| Evidence | `D/report/evidence/post/` |
| Repo hygiene | Scratch tests were copied to `evidence/post/` (sha256 equal) and then removed. `git status --short` is empty (`PV_cleanup.txt`). |

## Verdicts

| Item | Verdict |
|---|---|
| **PV-1** (C-F4 and C-F5 TOCTOU) | **Confirmed reachable.** Real threads, no injection, reproduced in every run. |
| **PV-2** (B-F2 CONTINUE after operator `failed`) | **Confirmed.** The wake is delivered by the real path as a running worker turn on the same assignment, and the assignment can then complete. |
| **PV-3** (E3: quiescence check for `native_id=''`) | **Undetermined, leaning by-design.** Fail-closed is the documented intent. There is one specific unresolved question for the owner. |

---

## PV-1: can real writers interleave with `set_case_state` / `interrupt_case`?

### Actor map

Static evidence is in `evidence/post/PV1_actor_map.txt`.

- **Operator state change.** `POST /api/cases/{id}/state` is handled by `async def api_set_case_state` (`src/control/routes/cases.py:1328`). It awaits `orchestrator.set_case_state`, so it runs on the gateway's **event-loop thread**.
  - The read is `db.get_flow_run` (`src/orchestrator.py:4772`).
  - The write is an unconditional `db.update_flow_run(status=None)` (`:4785`).
  - The `blocked` branch delegates to `interrupt_case`, which reads at `:4644` and writes at `:4726`. There are **0 `await`s** between that read and write.
- **Closers.** Both are sync functions in the **same gateway process**:
  - `def api_close_case` (`cases.py:578`, `POST /api/cases/{id}/close`). The Manager's MCP `close_case` reaches it over HTTP (`scripts/mcp_manager.py:1653`).
  - `def api_operator_close_case` (`cases.py:1414`).
  - FastAPI runs sync handlers in the AnyIO **threadpool**, so they run on a different OS thread from the event loop.
- **Other closers.** There are in-loop system callers (`orchestrator.py:4935, 7552, 11742`). They share the loop with the operator route, and there is no `await` inside the read→write window, so they cannot interleave with it.
- **The task-server process** has no Case close or flow-status writer (0 matches in `task_server.py`). It is not an actor here.
- **Shared resources.**
  - Both threads use the same `MeshDB` singleton with **per-thread sqlite connections** (`db.py:1709-1712`).
  - `_write()` holds the in-process `_write_lock` plus `BEGIN IMMEDIATE` **per statement** (`db.py:1822-1826`).
  - `get_flow_run` takes no lock (`db.py:7799-7806`).
  - No lock spans the read and the write, and no compare-and-set guards the write.

### Method

The test is `evidence/post/test_zz_pv1_race.py`. It patches nothing in `get_flow_run`, `update_flow_run` or `close_case`. It uses C's existing `env` fixture from `tests/test_turn_queue_stage6.py`, which provides a real `TaskOrchestrator` and a temp `MeshDB`.

Each of 400 iterations:
1. Open a fresh Case (preset to `blocked` for the `open` target).
2. Start two threads and release them together with a `threading.Barrier(2)`:
   - thread A runs `asyncio.run(env.orch.set_case_state(fid, state=…))`, mirroring the event-loop route;
   - thread B runs `env.orch.close_case(fid, outcome="cancelled", force=True)`, mirroring the threadpool handler.
3. Count an **anomaly** when `close_case` reported `ok/closed=True` but the final `flow_runs.status` is not terminal.

Each target runs in two variants: no jitter, and test-side jitter of 0–2 ms in the closer.

### Commands

```
env -u PYTHONPATH -u AI_TEAM_ENV_FILE -u VIRTUAL_ENV uv run --locked python -c "import src.control.db as m, src.orchestrator as o; print(m.__file__); print(o.__file__)"
env -u PYTHONPATH -u AI_TEAM_ENV_FILE -u VIRTUAL_ENV timeout 900 uv run --locked pytest tests/test_zz_pv1_race.py -q -s -p no:cacheprovider   # run twice
```

### Results

From `PV1_race_run1.txt` and `PV1_race_run2.txt` (run 2 took 19 s wall). 400 iterations each.

| Scenario | Run 1 anomalies | Run 2 anomalies |
|---|---|---|
| `set_case_state(open)` from `blocked` vs close, no jitter | **26** | **26** |
| `set_case_state(open)` vs close, jitter | **26** | **26** |
| `set_case_state(blocked)` (via `interrupt_case`) vs close, no jitter | **294** | **275** |
| `set_case_state(blocked)` vs close, jitter | **160** | **251** |

Example anomaly (C-F4 shape): `close: {'ok': True, 'closed': True}`, then `op: {'ok': True, 'changed': True, 'status': 'open'}`, then `final: None`. The Case was reported closed and reopened.

Example anomaly (C-F5 shape): `close: {'ok': True, 'closed': True}`, then `op: {'ok': True, …, 'status': 'blocked'}`, then `final: 'blocked'`.

**Mechanism.** The operator thread's unlocked read can land while the closer's transaction is open. In WAL mode the reader sees the pre-commit `blocked`/open row. The operator's unconditional `UPDATE` then waits on `_write_lock` and the sqlite lock, and overwrites the terminal status after the close commits. The window is the closer's whole transaction, not a single instruction. That explains the high rate for `interrupt_case`, whose read→write span also includes the task and approval cancellation work.

### Verdict

**Confirmed reachable.** Two real actors in the production topology can interleave: the event-loop operator route and a threadpool close handler (the operator UI or the Manager's MCP `close_case`). They share no lock across the read and the write. With real OS threads and no injection, the anomaly appears in 6.5% of `open` races and 40–74% of `blocked` races.

### Residual uncertainty

- The test uses threads inside one test process, not two live HTTP requests through uvicorn. The concurrency structure (event-loop thread vs threadpool thread, shared `MeshDB`, per-thread connections) is the same, but HTTP-level timing was not exercised.
- Production frequency depends on the operator and the Manager acting on the same Case within milliseconds. That is rare but possible: a Manager closes while an operator unblocks or blocks.
- Downstream effects (events written for both transitions, inbox bucket) were not re-measured. C's single-shot R4/R4c already shows the `active`/`blocked` bucket outcome.

---

## PV-2: is the CONTINUE wake after operator `failed` actually delivered?

### Method

The test is `evidence/post/test_zz_pv2_delivery.py`. It uses B's harness (`tests/test_delegated_assignment.py::harness`), which provides a real gateway and task-server TestClients over a temp DB. Backend execution is stubbed by the harness, so no CLI is spawned.

Steps:
1. Dispatch a delegated assignment and start the worker turn (`running`).
2. Call `POST /api/turn-requests/{id}/resolve-recovery {"decision":"failed","acknowledge_uncertain":true}`.
3. Run three real Wake-Dispatcher ticks (`_wake_dispatcher_tick_once`).
4. Take the new worker-session continuation row and push it through the **real delivery path** with `h.start(wid)`. That is the turn scheduler pass followed by the task-server `POST /tasks/{id}/claim-managed` and `POST /tasks/{id}/start-managed`.
5. Inspect the row, the payload and the assignment.
6. Have the continued worker report `completed` through the real MCP `assignment_disposition` path.

The control is the same flow with `cancelled`.

### Commands

```
env -u PYTHONPATH -u AI_TEAM_ENV_FILE -u VIRTUAL_ENV uv run --locked python -c "import src.control.db as m, src.control.delegated_assignment as d, src.control.agent_inbox as i; print(m.__file__); print(d.__file__); print(i.__file__)"
env -u PYTHONPATH -u AI_TEAM_ENV_FILE -u VIRTUAL_ENV timeout 600 uv run --locked pytest tests/test_zz_pv2_delivery.py -q -s -p no:cacheprovider
```

Run 1 (`PV2_delivery_run1.txt`) failed only at my final optional step: I sent a `completed` disposition without `evidence`, which returned `422 invalid_job_write`. Run 2 (`PV2_delivery_run2.txt`) uses `evidence=["artifact"]`, as the existing test does at `tests/test_delegated_assignment.py:216`. Both runs show identical delivery results. The saved test file is the run 2 version.

### Results (run 2)

| Decision | Resolve response | Original turn | New worker continuation | Delivery | Assignment after delivery | After continued worker reports |
|---|---|---|---|---|---|---|
| `failed` | `200 {'ok': True, …, 'status': 'failed'}` | `failed` | `wake_131478…` (session `worker`, `assignment_id` = the same assignment), plus a Manager PROGRESS wake | claimed by `worker-a`, `status=running`, `started_at=2026-12-26T10:41:54Z`, `turn_kind=continuation`, turn proof present. Prompt: *"Continue delegated assignment task_539be0bf. Durable delegated assignment. Controller turn_id: wake_131478…"* | `state=active`, `active_turn_id=wake_131478…`, `recovery_used=1` | `state=completed` |
| `cancelled` (control) | `200 … 'cancelled'` | `cancelled` | none (Manager wake only) | — | — | — |

### Verdict

**Confirmed.** After the operator marks a delegated worker turn **failed** (the UI says "it will not re-run"), the real dispatcher, scheduler and task-server path delivers a **new running worker turn on the same assignment**. The turn carries the assignment-continuation prompt. The assignment returns to `active` and can be completed by that continued turn. Nothing filters or deduplicates the wake. `cancelled` does not do this.

### Residual uncertainty

- The worker-side backend is stubbed. Whether a real worker CLI then *executes* the continuation is outside the harness, but claim and start are the same routes a real carrier uses.
- The delivered prompt is a continuation, not a byte-identical replay, which agrees with B's nuance. I printed only the first 600 characters, so whether the full payload re-includes the original objective verbatim was not checked.

---

## PV-3: is a bounded quiescence check for an `opencode-server` row with `native_id=''` feasible or attempted?

### Method

Static code-path tracing; excerpts and commands are in `evidence/post/PV3_code_paths.txt`. The live row's claim record lives on worker `Horse` and is outside my authority, so I could not read it.

### Findings

1. **Controller intent** (`src/control/db.py:6741-6746`). The comment reads: "A deterministic attribution failure can still require a bounded quiescence check." An `ambiguity` switches the record to `mode='observe'`. However, `needs_attention` is true *immediately* when `not native_id`, whatever the `native_state`.
   - If a worker ever reported `native_state='quiescent'` for such a row, the controller would accept it (`attention` plus `quiescent`). The UI would then show "Resolve as failed/cancelled" (`RecoveryAttention.tsx:89`).
   - So the controller does not block the exit. The missing piece is entirely on the worker side.
2. **Routing.** OpenCode rows are routed away from the generic stop-evidence paths. In `_reconcile_managed_claims`, `opencode-server` rows go only to `_reconcile_opencode_recovery` and then `continue` (`src/worker/agent.py:2717-2737`). They never reach the generic B2 evidence branch (`:2766-2790`), which offers:
   - `carrier_restarted`, from `_backend_process_gone` (process-identity proof, `:2470-2480`);
   - `backend_quiescent`, from `backend.is_quiescent`.
3. **Inside `_reconcile_opencode_recovery`** (`agent.py:2566-2595`):
   - **`predecessor` is a `str`:** it calls `recover_turn`. That raises `ambiguity` ("requires its original native store and session") when `session.backend_session_id` is empty (`src/backends/opencode.py:985-994`), with the default `native_state='unknown'` (`src/backends/opencode_v2.py:34`). No quiescence probe is made.
   - **`predecessor` missing and `write_ahead_v2` present:** it calls `recover_unsubmitted_turn` (`opencode.py:1010-1045`). This is a **real bounded check**. With no native session it returns a definite non-success result, and with one it requires `quiescent`. This is the implemented "bounded quiescence check" for pre-admission crashes.
   - **`predecessor` missing and no `write_ahead_v2`:** the worker raises "The original native admission checkpoint is unavailable" with **no check at all** (`agent.py:2576-2581`). This is the live row's reason text.
4. **Which records reach the no-check branch.** Current carriers always write `predecessor` as a `str`: it defaults to `""` (`opencode.py:257`) and is copied into `native_recovery` (`:808`). They also write a `write_ahead_v2: True` preflight at invoke (`agent.py:3977-3986`). The no-check branch is therefore reachable only for a claim record that has *neither* field, which in practice means an older or legacy record format. I infer the live row (from 2026-12-12) is such a record, but I could not verify it on `Horse`.
5. **Feasibility of a check when no native id is known.**
   - `OpenCodeServerBackend.is_quiescent` returns **True when no native id is known** (`opencode.py:1612-1613`). As a stop proof for an unidentified attempt that is unsound, so skipping it for OpenCode is consistent with fail-closed design.
   - Process-gone proof of the recorded native-server identity (`backend_identity`, written by `_record_backend_process`, `agent.py:2098-2113`) is a potentially sound check. It exists in code but is not applied to OpenCode holds. Whether a dead OpenCode server process implies the native turn cannot resume is not established in the repo docs.
6. **Documented intent is fail-closed:**
   - `docs/SESSION_TURN_QUEUE_DESIGN.md:375`: "If quiescence cannot be established, retain the hold";
   - `docs/OPENCODE_V2_MIGRATION_AUDIT.md:412-415`: "A delivered input without a committed idle outcome remains held";
   - `docs/OPENCODE_V2_ISSUE_345_FIX_PROMPT.md:27`: the predecessor/admission checkpoint "must remain fatal".

### Verdict

**Undetermined, leaning by-design.** The "bounded quiescence check" in the controller comment *is* implemented for the cases where it is meaningful: an ambiguity with a known native id (observe mode), and a pre-admission crash (`recover_unsubmitted_turn`). Fail-closed behaviour for a record with no native id and no checkpoint matches the documented design. This is therefore **not** a clear intent-vs-implementation defect.

The question for the owner's contract decision: should a legacy-format OpenCode hold with no native identity accept the existing **process-gone proof** (`carrier_restarted`), which the generic B2 path already uses for other backends and which OpenCode routing bypasses? Or should such holds stay permanent and be shown as permanent? I make no contract decision here.

### Residual uncertainty

- The live row's actual claim-record fields (on `Horse`) were not inspected.
- Whether a legacy-format record is still producible by current carriers was inferred from code, not tested.
- Whether an OpenCode server restart can resume an in-flight native turn is unknown.
