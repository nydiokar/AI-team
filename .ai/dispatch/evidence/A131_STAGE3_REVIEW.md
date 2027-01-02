# A131 Stage 3: adversarial review of `ddaae014`

Parent packet: [`AGENT_131_SCOPED_APP_RUNS.md`](../AGENT_131_SCOPED_APP_RUNS.md). Written 2027-01-02.
Compared with `origin/main`. Offline only: no live server, no production database, no model call.

**Result: do not merge yet.** One blocking defect, three important, five minor. No way was found for an
app key to reach anything but its own app's runs, for a run to gain access, or for a run to end twice.

The scripts are in `/tmp/i475rv3`. `run.sh` starts Python with an empty environment and a temporary HOME;
`pt.sh <file> -k <name>` runs one probe. Times are from the Pi, with the real FastAPI app in one event loop.

## Findings

### 1. Blocking: one request with a valid key freezes the whole gateway
`src/control/control_api.py:2059` (the `422` handler), reached through `RunCreate`, `src/control/app_runs.py:139`.

Every invalid item in a body becomes its own error, with the input echoed. The errors are encoded on the
event loop. `test_dos.py -k "amplify or small_parallel"`, `test_fix2.py -k items`:

| Body | Loop blocked | Memory (RSS) | Answer |
|---|---|---|---|
| 0.25 MiB, 29,585 unknown fields | 0.87 s | 129 to 180 MiB | 2.8 MiB |
| 1 MB, `input` = 500,000 zeros | **15.6 s** | 129 to 1000 MiB | 70.9 MiB |
| 4 MiB, 426,396 unknown fields | **13.0 s** | 174 to 930 MiB | 40.2 MiB |

Consequence: during that time no person, worker nudge or other app gets an answer. Nothing is stored, so
the daily and queue limits never apply and it can be repeated at once. Four large bodies are let in
together, so several GiB is likely (not run, to spare the host). A broken client is enough; no attacker is needed.

Smallest fix: refuse a run body by its shape before the model validates it (unknown names, more than 64
parts, parts that are not small objects), and answer `422` with at most 20 errors and no `input`.
Checked: with both, the 4 MiB case blocks for 0.39 s (`test_fix2.py -k fix_bounded`). Cutting the answer
alone still blocks for 3.0 s (`test_fix.py`), so it is not enough.

### 2. Important: Claude gets the instructions and the schema as process arguments
`src/backends/claude_app_run.py:101-102`. The SDK turns them into `--system-prompt=...` and `--json-schema=...`.

`a_argv.py` runs the real runner, helper and SDK, with a stub as the `claude` program:
```
small -> CLI started: True
  /proc cmdline holds: ['--system-prompt=PRIVATE-INSTRUCTIONS', '--json-schema={"type": "object", "description": "PRIVATE-SCH']
510 KB of instructions -> CLI started: True
540 KB of instructions -> ('recovery_required', ['recovery_required']) | CLI started: False
```
Consequences:
- Content can be read in the process list while the run works. That breaks the rule that content lives in one place.
- Admission allows 262,144 characters, but the operating system limits one argument: 131,072 bytes on
  Linux with 4 KiB pages, 524,288 on this Pi. Windows allows 32,767 characters for the whole command.
  `a2_direct.py` shows that 33,000 characters already exceed the Windows limit. That limit was computed, not run on Windows.
- Such a run can never work, but it is reported as lost (`src/worker/app_runs.py:438`), tried again and ends `node_lost`.

Smallest fix: write the instructions to a file in the run's own 0700 folder and pass
`system_prompt={"type": "file", "path": ...}`, which the installed SDK supports. The SDK has no file form
for the schema: put a size limit on Claude schemas that fits every worker, and document that the schema
is visible in the process list. Report a failed start as `engine_error`.

### 3. Important (question b): after an outage of more than 300 s, working runs are thrown away
`src/control/db.py:6272`, `src/control/app_run_settle.py:120`.

It is a defect, and worse than suspected: no retry happens. At the first pass every node looks silent, so
no node can take the retry either and the run ends. `test_probe1.py -k outage`:
```
after first pass: failed node_lost attempts 1
worker's finished result: accepted (stale)
final: failed node_lost None
```
Consequence: when gateway and task server are both away for over 5 minutes (host reboot, sleep, network),
every working run fails, although its worker finishes and delivers a good answer. If only the gateway is
down, heartbeats still arrive and this does not happen.

Smallest fix: call a node silent only after this process has itself seen it silent over continuous passes
for a grace period, for example three heartbeat intervals. Process start time alone does not cover a host that slept.

### 4. Important (question a): a revoked key's waiting runs still execute, and a retry starts
`src/control/db.py:6028`, `:6313`, `:19094`. `test_probe1.py -k "a1 or a2"`:
```
GET with revoked key: 401 cancel: 401
engine calls after revoke: 1 run: completed
attempts after revoke+loss: 2
engine calls: 1 run: completed
```
Consequence: this is a defect, because the design and the docs say that revoking works at once. Up to 50
waiting runs of a leaked key still spend quota. The key can no longer cancel them either.

Smallest fix: refuse a revoked key in `_claim_app_run` and in `retry_app_run`, so these runs end
`access_unavailable`. A run that already works may finish. Document that replacing a key without loss
means: create the new one, let the old runs end, then revoke.

### 5. Minor: turns parked for the owner take the slots of runs
`src/control/db.py:19142`. `_RunSlots` counts ordinary turns in `recovery_required`. Those wait for the
owner's decision, possibly for days, and nothing runs for them. `test_probe1.py -k recovery_holds`, two slots, two parked turns:
```
run turn with 2 parked recovery turns and an idle worker: queued
after the queue limit: failed timed_out
```
Consequence: on a small node, runs time out although the worker is idle.
Smallest fix: do not count ordinary `recovery_required` turns in `_RunSlots`.

### 6. Minor: four stalled connections block every app's large requests, without any key
`src/control/control_api.py:466`. The four places are taken before the key is checked and are shared by
all apps. `test_gate.py -k body_places`: four connections that declare 4 MB and send nothing give another
app `429 concurrency_limit_reached` for 5 s, with a key or with no credential. It can be repeated without end.
Bodies up to 256 KiB are not affected, and a retry is safe.
Smallest fix: take the place only after the key is known, with at most two places per app.

### 7. Minor: refused requests are free, and their checks share the gateway's threads
`src/control/routes/runs.py:167`. 16 requests of 2 KB at once, each with 32 costly patterns
(`test_dos2.py`): loop blocked up to 1.04 s, another app's `GET` took 2.04 s. All were refused, so no limit counted them.
Smallest fix: at most two admissions at once per app, else `429`.

### 8. Minor: the model of a run's session can be changed while it waits
`src/control/routes/sessions.py:1401` (`/model`) and `:1417` (`/effort`) answer `200` for a run's session.
`test_probe1.py -k model_change`, tested with the owner's token:
```
engine ran model: [('opus', None)] run asked sonnet -> failed policy_not_enforced
```
Consequence: the run spends quota on a model its key does not allow, then fails. The served-model check
stops the output, so nothing wrong is returned.
Smallest fix: refuse both changes for sessions in `inference_run_attempts`.

### 9. Minor: content stays in the database file after retention
`src/control/db.py:6440`. `test_fuzz.py -k leftovers`, after clearing and a WAL checkpoint:
```
row content: (None, None) | bytes still in the database file: True secure_delete 0
```
Also, `scripts/backup/backup_dbs.sh:47` keeps daily copies for 30 days, so a copy can hold content for about
60 days (read in the script, not run).
Smallest fix: `PRAGMA secure_delete = ON` for the clearing write, and name the backup period in the docs.

## Areas

1. **App key scope: held.** 15 spellings and methods around the run paths, with override headers, gave `403` or `404`.
   Six ways to hide a key from the filter, 1,044 requests over both servers, gained nothing: the only
   differences from no credential were 74 `500` answers from a test setup without a worker token, which
   any other bearer also gets. Existing tests for WebSockets, cookies, other apps' runs and the owner, agent and shared tokens pass.
2. **Access: held, except finding 8.** With the mesh on, a new turn, `/api/instructions`, an edit, recovery approval,
   a continued session with wider access and unenroll were all refused for a waiting and a working run. A stale worker is checked
   again at claim (read, and covered by existing tests). Key folders never change, so a retry has the same `read_root`.
   Telegram uses the same turn admission (read). Case membership and assignments were read, not attacked.
3. **Races: held, except findings 3 and 4.** 40 rounds of two settlers, a result, a loss and a cancel in random order:
   no run ended twice, had a third attempt, stayed open or showed output without completing. 8 settlers at once: one acted.
   A late first result changed nothing before, during or after the second attempt. Cancel after an answer arrived kept no output.
   Same key in two processes and two activations at once: existing tests pass.
4. **Leaks: findings 2 and 9.** Logs, errors, task rows, JSON copies and the worker's spool: read, and the existing tests pass.
   The `422` echo goes only to the sender, but see finding 1.
5. **Resources: findings 1, 5, 6 and 7.** Polling a run with 4 MB of content from 32 clients left another app at 0.11 s median, 0.24 s worst.
6. **Ordinary turns: held.** 155 tests pass for scheduler, queue, pressure, recovery, effects, body caps and search,
   and 188 for app runs (343 in total). The full suite was not run.

## Suspected, not proven

- `app_run_settle.py:53` catches only `TurnQueueError`. An injected `RuntimeError` in one run's retry stopped the pass
  for every app, twice in a row. No real cause for such an error was found. Catching it per run is cheap.
- The worker's runner has no limit of its own on a helper that hangs outside the engine's progress clock.
- A schema's served answer containing broken Unicode should end `engine_error` in the helper (read only).

## Not tested offline: the live check must cover

- A real Claude and a real Codex answer, with and without a schema, with an image, and the model name each reports.
- That the real CLIs leave no transcript, history, log or state file with content, on Linux and on Windows.
- Long instructions on every worker platform, after the fix for finding 2.
- Kill the helper, the worker and the engine during a run: one retry, no leftover process or folder.
- Cancel during a real answer, and that the engine process stops.
- Stop gateway and task server for over 5 minutes during a run, after the fix for finding 3.
- Migration 64 on a copy of the production database, and an older worker beside a new one.
- Memory on a worker with the allowed number of runs at once.
