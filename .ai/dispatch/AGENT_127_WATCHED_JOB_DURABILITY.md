```yaml
job_id: AGENT_127_WATCHED_JOB_DURABILITY
created_at: "2026-12-27T12:34:08.195071+00:00"        # CANONICAL — set once at dispatch, never derive again
status: active              # ready | active | blocked | done | dead
owner: claude-e56c893b9e21
depends_on: []
results_ref: null             # -> DISPATCH_LOG.md section with the verdict prose
evidence: []                  # artifact paths that PROVE it ran (checked to exist)
updated_at: "2026-12-28T03:09:41.250402+00:00"
```

# DISPATCH — 127 · Make `watch_job` what it was advertised as: durable, exactly-once, fast, controllable

**Level:** 3 (worker daemon, service boundary, DB migration, agent behaviour) · **Type:** code
**Authored:** 2026-12-27 · **Issue:** [#389](https://github.com/nydiokar/AI-team/issues/389) (first slice of [#362](https://github.com/nydiokar/AI-team/issues/362))
**Depends on:** none. Builds on A105 (turn signal) and A109 (consume a result once), both merged.
**Branch:** one `feat/` branch and PR per slice, in a separate worktree.
**Authorization:** on 2026-12-27 the operator asked for this job to be finished autonomously. That covers implementation, PRs, merges and gateway deploys. **It does not cover restarting a worker** (see R1).

> **Read this first.** An agent shipping PR #387 waited for CI and a Docker build with Claude Code's
> `run_in_background` instead of `watch_job`. The operator asked why. The controller half of
> `watch_job` is durable; the worker half is not, and its wake-up is slow. When this job is done, an
> agent can hand any long command to `watch_job`, end its turn, and trust the answer it is woken with.

## Why (intent)

A registered command runs **once**, outlives the worker that started it, ends with its **true** result,
and wakes its session within seconds. It can be stopped, time-limited and read while it runs, on every
backend and on both Linux and Windows workers.

The literal request is "fix the gaps". The goal is trust: a wrong `lost` or a second run of a deploy
costs more than a slow wake-up. If speed and truth conflict, choose truth.

## CONTEXT (verified by reading `main` @ `56e8e81`, 2026-12-27)

Line numbers drift; resolve the symbols first.

**Path today.** `scripts/mcp_jobs.py::_watch_job` → `POST /jobs` (`task_server.py::register_job`) →
worker `agent.py::_job_watcher_loop` polls every 10 s → `_spawn_job_process` → `/jobs/{id}/start` →
`/probe` each pass → `/done` (`report_job_done`) → gateway `orchestrator.py::_job_completion_poller`
every 30 s → `_deliver_job_completion` → one managed turn with identity `watched:{job_id}`.

| # | Defect | Where |
|---|---|---|
| F1 | Jobs are direct children of the worker. `creationflags` is 0 on Linux and there is no reparenting. PM2 has `treekill: true`: on Linux it signals every descendant found by parent pid, on Windows it runs `taskkill /pid <pid> /T /F`. | `_spawn_job_process_sync`; PM2 `lib/TreeKill.js` |
| F2 | After a worker restart there is no process handle. A finished process gives `pid not found`, which is reported as `lost` whatever it returned. `_collect_exit_code` sits behind that branch and is unreachable. | `_job_identity_mismatch`, `_job_watcher_loop` |
| F3 | The handle is popped from `_job_procs` **before** `/done` is posted. If that post fails, the next pass takes the F2 path and reports `lost` for a job that may have succeeded. The branch for a process that exits before `/start` pops early too; there the next pass **starts it again**. | `_job_watcher_loop` |
| F4 | If the worker dies after `Popen` and before `/start` commits, the row still has `pid IS NULL`, so the restarted worker starts the command again. | `_job_watcher_loop` |
| F5 | `report_job_done` already calls `_hint_turn_scheduler()`, which A105 forwards to the gateway. `_job_completion_poller` does not subscribe, so it waits for its 30 s timer. | `orchestrator.py`; compare `_wake_dispatcher_loop` |
| F6 | No cancel, no time limit. `job_result` on a running job has no output, because `tail` is only written at the end. | `mcp_jobs.py`, `task_server.py`, `db.py` |
| F7 | `AGENTS.md`, `deploying-the-gateway` and `shipping-prs` never name `watch_job`; the deploy skill says "run in background". In a Claude session the tool was also deferred: it had to be loaded before use. | those files |

F1 to F4 come from reading the code. All four were reproduced on 2026-12-28 with real processes against
the old watcher (`main` @ `fcaaa04f`): the job died with the worker tree; an exit code of 0 became `lost`
after a restart and after one refused `/done`; a refused `/start` plus a worker crash ran the command twice.

**Measured from the production DB, 126 jobs:** finish reported → wake admitted: median 16 s, p90 27 s,
max 30 s (n=37). Admitted → claimed: median 25 s (n=20; includes sessions that were busy).
Registered → started: median 4 s, max 9 s (n=5).

**Why agents still need this next to Claude Code's own option:** a native background task makes the
session non-quiescent (`claude_driver.py::is_quiescent`), so queued operator messages wait for it. It
also dies with the worker, and other backends do not have it.

**Patterns to reuse**
- `subscribe_turn_changes()` as used in `_wake_dispatcher_loop`: hint first, interval as safety net.
- `/nudge` (`node_inspector.nudge_node_direct` → `agent.py::_mark_nudge_received`) for controller → worker.
- PR #387: a worker advertises a feature in `_live_state()`, and the gateway refuses it for older workers
  (`db.node_accepts_staged_files`, `CarrierUpgradeRequiredError`). Use the same for new job features.
- `_bounded_job_write` and the `_JOB_*_SLOTS` semaphores for any new job endpoint.
- `process_utils.terminate_process_tree` for cancel and timeout.
- `.github/workflows/ci.yml` job `worker-update` already runs on `windows-latest`.

## Target design (invariants)

- **I1 One run.** A job id is claimed on the worker's disk, atomically, before its command starts. A job
  with a claim is never started again. If the claim exists but the outcome cannot be known, report `lost`.
- **I2 Outside the tree.** The command runs under a small runner that is not a descendant of the worker.
- **I3 The runner owns the truth.** It writes the exit code to a receipt with an atomic rename. The worker
  reads receipts; it never infers success or failure from a missing pid.
- **I4 Report until acknowledged.** A terminal receipt is kept until the controller accepts `/done`.
  Repeating `/done` is harmless.
- **I5 First terminal state wins.** Exit, cancel, timeout and lost race through one compare-and-set.
- **I6 Hints carry no authority.** Signals only shorten the wait. Every poll stays as a safety net.
- **I7 A109 is unchanged.** One wake per job, `job_result` consumes it once, and assignment jobs keep
  their continuation.
- **I8 Honest `lost`.** After a host reboot, a recreated worker container or a killed runner, the job is
  `lost` with a reason. It is never `done`, and never rerun automatically.

## TASK

Each slice is its own PR: failing test first, targeted tests only, green CI, merged before the next.

**Slice 1 — Fast wake (gateway only, live after a gateway deploy).**
1. Subscribe `_job_completion_poller` to turn changes and keep the 30 s interval as the fallback.
2. Turn changes are frequent. Prove that a hint with no pending completion costs a bounded local read.
   In `federated` mode a hint must not trigger the remote page scan; leave that on the interval.
3. Test: a completion is admitted because of the signal, with the interval set too long to matter.

**Slice 2 — Durable, single execution (worker).** This is the core of the job.
1. Reproduce F1 to F4 as failing tests with real short-lived processes, no agent CLI.
2. Add the runner and receipts (I1 to I4). Keep them in a worker-owned state directory with owner-only
   permissions, not in the job's `cwd`. Never write the environment or a token into a receipt.
3. On startup, adopt existing receipts: still running → keep watching; finished → report the real code.
4. Prune receipts only after the controller has acknowledged them. Bound their number and age.
5. Report an exit within about 1 s. Start a new job on a nudge instead of the 10 s poll. The watcher needs
   its **own** event: the poll loop clears `_poll_now`.
6. Delete `_collect_exit_code` and every path that infers a result from a missing pid.
7. Add a process-level smoke test (a sibling of `tests/fixtures/worker_update_smoke.py`) that kills the
   worker's tree the way PM2 does on each OS, and run it on both `worker-update` CI runners.

**Slice 3 — Control (controller, worker, tool, UI).**
1. `cancel_job(job_id)`: same ownership rule as `job_result`. Also a Cancel action in `JobsPanel.tsx` that
   asks for confirmation. It stops the whole process tree: politely first, then hard after a short grace.
2. `timeout_sec` on `watch_job`, enforced by the runner so it holds while the worker is down.
3. New terminal states `cancelled` and `timed_out`. Update every reader: the `JobCompletion` literal,
   notification text, `job_result`, `rawApi.ts`, `STATUS_VISUAL`, Telegram `/jobs`, Case views, API docs.
4. Live output: send a bounded tail with `/probe`, only when it changed, and return it from `job_result`.
5. One additive migration. Advertise the new features in `_live_state()`. For an older worker, refuse
   cancel and timeout with a readable error; never accept them and do nothing.

**Slice 4 — Make agents use it.**
1. One rule, stated once in `AGENTS.md` and linked elsewhere: use the native background option for short
   waits inside the current turn; use `watch_job` for anything expected to exceed about 5 minutes, or that
   must finish or be reported even if the worker restarts.
2. Apply it in `deploying-the-gateway` (image build) and `shipping-prs` (CI watch), and align the CI
   paragraph in `AGENTS.md`. Include a copyable example with `label` and `expected_runtime_sec`.
3. Make the `watch_job` description match what now ships, and keep it short.
4. Find out whether the jobs tools can be loaded without a lookup in Claude sessions. If yes, do it. If
   no, record why here and name the exact tool in the rule.
5. Grant new tools through `base_v1` in `claude_role_adapter.py`, keep the pin tests green, and check that
   Codex and OpenCode sessions get them too.

**Every new endpoint or handler:** run the service boundary checklist (concurrency, memory at 100 calls,
request size, timeout, malformed input, unavailable dependency) and record the result in the PR.

```arch-contract
enforce: true  # holds since the work merged; policy_gate.py checks it on every pull request
scope: [src, scripts, tests]
retired: [_collect_exit_code]
```

## ACCEPTANCE (proof, not vibes)

1. **Restart.** On Linux and Windows CI, killing the worker tree mid-job leaves the same process running.
   The new worker reports its real exit code, for both a zero and a non-zero exit, with one wake.
2. **Outage.** With the controller unavailable when the job ends, the true result arrives once it returns.
3. **One run.** With the worker killed at each step around the start, a command that appends to a file
   has appended at most once.
4. **Speed.** Process exit → wake admitted: p95 under 5 s over at least 20 `sleep`-style jobs with an idle
   session, measured in the offline harness. Report the before and after numbers.
5. **Control.** Cancel and timeout leave no surviving descendants on either OS. A cancel racing a natural
   exit gives one terminal state and one wake. Another session cannot cancel the job.
6. **Live output.** `job_result` on a running job returns recent output within its size limit and does not
   consume the completion.
7. **Regressions.** The existing job suites pass: `ls tests | grep -iE 'job|watched'`, plus
   `tests/test_claude_driver_manager_tools.py`.
8. **Production.** On the new worker build, one `notify_agent=false` job (no model turn, no cost) finishes
   with the right exit code. Wake latency comes from the executor's own `watch_job` use while shipping.
   A live restart is tested only during a restart the operator approved.

Never invoke a paid CLI to prove any of this, and never run the full suite locally.

## RESERVED DECISIONS

- **R1 — Worker restarts: the operator decides.** Slices 2 and 3 need both workers on the new build.
  Finish, merge and deploy everything else first. Then ask **once**, with the output of
  `scripts/worker_context.py kanebra` and `Horse`. `kanebra` may host the executor itself; follow the
  deploy skill's hand-off for that case. PR #387 (several attachments per message) is waiting for the
  same restart, so check whether it has already happened. Until the restart, keep this job `active` and
  say exactly what is not live.
- **R2 — How to leave the process tree: the executor decides, on evidence.** Default: a portable runner
  reparented through an intermediate process that exits. Verify on Windows whether a job object also
  needs breakaway. `systemd-run --user` is an optional extra on Linux, never a requirement: container
  workers do not have it. Restarting the PM2 *service* kills its whole control group
  (`KillMode=control-group`); surviving that is a bonus, reporting it honestly is required.
- **R3 — Jobs already running at upgrade: default.** They have no receipt. Let the old path finish them
  if the handle exists; otherwise report `lost` with that reason.
- **R4 — Default time limit: none.** An omitted `timeout_sec` means no limit, as today.

Anything else that is reversible: decide, note it in the PR, continue.

## SCOPE OUT

- CI, webhook or deploy watchers, and a general wait primitive (#362).
- Replacing Claude Code's native background tasks.
- A new queue, broker or second notification path.
- Automatic rerun of failed or lost jobs.
- Changing which environment variables a job inherits. Jobs keep the worker's environment as today.
- Per-node credentials (A71).

## Working notes for the executor

- Start with `.ai/CONTEXT.md`, then this packet. Set the job `active` and put your name in `owner`.
- Use the skills `engineering-code-review`, `running-targeted-tests`, `shipping-prs`,
  `deploying-the-gateway` and `managing-dispatch-jobs`. Slice 3 changes state transitions, so classify it
  with `lean-formalization`; `lean` and `lake` are not on the PATH on kanebra.
- The host is a Raspberry Pi. A browser check failed while pytest ran in parallel; run heavy checks alone.
- The migration means a DB backup before deploying slice 3. The preflight prints the command.
- Commit after every step and tick the milestones here, so another agent can resume from this file.
- `main` rejects direct pushes until the `test` and `isolated-docker` checks pass, docs included
  (seen 2026-12-27; `AGENTS.md` still says otherwise). Update this packet inside your slice PRs.

## DECISIONS MADE WHILE BUILDING

- **Signals never retry (slice 1).** Turn signals come in bursts. A signalled pass skips effects that were
  already attempted, or a burst would spend the five-attempt retry budget within seconds of an outage.
- **R2.** The worker starts a launcher that starts the runner and exits. The runner uses the base
  interpreter and the standard library only, so it holds no venv file that a restart may replace.
- **Liveness is a file lock** held by the runner, not a pid: it survives no reboot and no pid reuse.
- **`runner.json` is created once**, by the runner before it starts the command or by the worker when it
  gives the job up. Whoever loses does nothing, so a late runner cannot start an abandoned job.
- **One environment change.** Jobs no longer inherit `WORKER_INCARNATION_ID`. The boot reaper kills agent
  processes carrying an older stamp, so a job running `claude` would have died at the restart it survives.

- **Cancel is a request.** The controller stores it and the worker's receipt settles the job, so a command
  that ended first keeps its real result. It waits while the worker is down; a time limit does not.
- **A job that ends on its own, or fails to stop, keeps its exit code.** `cancelled` and `timed_out` mean the
  runner stopped it.
- **Processes attached by pid cannot be cancelled.** The worker did not start them and has no runner there.
- **`watch_job` loads without a lookup in Claude sessions (slice 4).** Claude Code honours
  `_meta["anthropic/alwaysLoad"]: true` per tool and does not delay startup for it
  ([docs](https://code.claude.com/docs/en/mcp), CLI 2.1.358 installed). Only `watch_job` is marked, because
  each upfront tool costs context in every session. `job_result` and `cancel_job` are named in its description.
- **Codex and OpenCode get the same tools.** On kanebra all three backends run the same
  `scripts/mcp_jobs.py`, and neither config restricts its tools. Only Claude roles use an allowlist, which now has `cancel_job`.
- **Lean classification (slice 3): `transition` + `admission`.** Lean is not installed on kanebra, so there is
  no model or proof. Instead `tests/test_watched_job_control.py` runs every ordered pair of the five endings
  against the real database, plus the wrong-session, attached-process and old-worker refusals with no change
  to the row. The smoke test covers cancel, time limit and cancel-before-start with real processes on both OSes.

## TRAIL / EVIDENCE (fill at close)

- Offline exit → wake admitted, 20 jobs, real worker, routes and poller (`tests/test_watched_job_latency.py`,
  2026-12-28): median 0.42 s, p95 0.70 s. Before: median 16 s, p90 27 s in production, plus up to 10 s to
  notice the exit.

- Windows and Linux CI for PR #403 (`worker-update`, 2026-12-28): same process and real exit code after a tree
  kill; true result after an outage; one run with the worker killed at 10 points around the start; cancel and
  time limit leave no descendant.
- Cancel clicked through in Chromium against the real control API with a scratch database (2026-12-28).
- Gateway deploy 2026-12-28 04:06 UTC: `f1446856`, tags `prod-f1446856` and `deploy/20261228T0403Z-f1446856`,
  schema 58 → 59 (rehearsed on a copy first), backup `~/ai-team-data/backups/mesh-pre-f1446856-20261228T0403Z.db`,
  rollback image `ai-team:pre-f1446856`.
- Live, old worker: `timeout_sec` and `cancel_job` are refused with 409 and stored nothing; `job_0221634c6eec`
  returned its real exit code 3.
- Live wake, `job_b25b57dfe021`, idle session: finish reported → wake admitted 0.014 s, claimed 0.13 s later. The
  old worker needed 5.3 s to notice the exit; the new one replaces that poll.
- Comparison that led here: operator conversation of 2026-12-27, after PR #387.
- Prior contracts: `AGENT_105_CROSS_PROCESS_TURN_SIGNAL.md`, `AGENT_109_WATCHED_JOB_CONSUMPTION.md`.

---
## Milestone (burndown)

- [x] Slice 1 merged (PR #400) and deployed; before/after wake latency recorded
- [x] F1 to F4 reproduced (2026-12-28), now covered by `tests/fixtures/watched_job_smoke.py`
- [x] Slice 2 merged (PR #401); restart, outage and one-run proofs green on Linux and Windows CI
- [x] Slice 3 merged (PR #403) and deployed; old workers refuse the new features readably
- [x] Slice 4 merged (PR #404); rule in `AGENTS.md`, both skills aligned
- [ ] Workers restarted with operator approval; new build and incarnation verified
- [ ] Production check done, #389 closed, #362 updated with what remains

## What is not live, and what is left (2026-12-28)

Both workers still run builds from before slice 2 (`kanebra` `fcaaa04`, `Horse` `3784fa6`). Until they restart, a
watched job still dies with its worker, and cancel, time limit and live output are refused or empty.
PR #387 is already on both workers.

1. Get the operator's approval for each worker (R1). Rerun `scripts/worker_context.py` right before.
2. `kanebra` executes `/home/cifran/dev/AI-team-worker-4f5741d`: move that checkout to `f1446856` or later, then use
   the deploy skill's supervised hand-off if the executor runs on this worker.
3. After the restart: check the new incarnation, build and `job_control`. Run one `notify_agent=false` job on each
   node with a non-zero exit code, and one with `timeout_sec`.
4. Close this job and #389, and update #362.

## Closure (fill on completion)
