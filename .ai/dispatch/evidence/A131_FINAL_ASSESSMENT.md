# A131: final assessment of issue #475

Parent packet: [`AGENT_131_SCOPED_APP_RUNS.md`](../AGENT_131_SCOPED_APP_RUNS.md). Written 2027-01-02.
Code: `main` at `02dcc094`. Packet: `d725b3ca`. The assessor wrote none of the code.

## Result

**Not ready to close yet.** Two things besides the operator's decisions are open:

1. A run can fail although another worker is free (I1).
2. The issue asks for a cost record. There is none, and three documents say there is (I2).

No blocking defect was found. No way was found to widen access or to get past an app key.
After I1 and I2, two things remain: the operator's decision on app A's old worker, and one scheduled
analysis of app A through `/api/runs`.

| Verdict | Rows |
|---|---|
| Met | 21 |
| Partly met | 4 |
| Not met | 1 |
| Not provable here | 0 |

How it was checked:

- The code was read from end to end, and the named tests were read for the main claims.
- All tests named in the requirement matrix exist. CI passed on `02dcc094`.
- Scratch tests used the real routes, database, scheduler and worker with a fake engine. They are deleted.
- **The live checks were not repeated.** For them, this report relies on the packet's text. The raw
  output is not in the repository.

## Requirements

### Work

| # | Requirement | Verdict | Evidence checked | Remark |
|---|---|---|---|---|
| 1.1 | Unknown Claude model refused, stored sessions still open | Met | `config/models.py:328`, `session_service.py:146`, `:394`, `capacity_allocation.py:36`, `worker/agent.py:834`; the tests of W1 exist; #478 | Full model IDs are refused too (D1) |
| 1.2 | Bad CLI path stops the worker, unreadable settings fail the turn | Met | `worker/agent.py:4359`, `claude_driver.py:2527`, `test_worker_exits_before_registering_on_a_bad_cli_path` | |
| 2.1 | Policy type, levels, translations, shared Codex function | Met | `src/core/access.py`, `claude_access.py:167`, `codex_app_server.py:407`, called from one place, `codex_native.py:1426` | Codex `web` is not offered. Recorded with a reason (D6) |
| 2.2 | The level survives the whole path | Met | `test_whole_path_builds_the_restricted_options`; the claim compares row and payload, `_claim_access` in `db.py` | |
| 2.3 | Advertising and the three checks | Met | `_choose_run_node`, `_claim_access`, `_claim_app_run`, `init_violation`, `start_confined_thread` | The packet still says "No live engine run". That is out of date |
| 3.1 | Run table, routes, schema check, limits, retry, cleanup, retention | **Partly met** | Migration 64, `routes/runs.py`, `app_run_settle.py`; scratch tests | No cost record (I2). Placement (I1) |
| 3.2 | App keys, scope, limits, `MESH_SECURITY.md` | Met | `app_keys.py`, outermost on both servers: `control_api.py:2078`, `task_server.py:515` | |
| 3.3 | Free slot for people, counts per app | Met | `_RunSlots`, `activate_prepared_turn`, `/api/app-runs/counts` | |
| 4.1 | Python client | Met | `scripts/app_runs_client.py`; its tests run against the real gateway app | M1 |
| 4.2 | Guide page | Met | `docs/ADD_A_WORKFLOW.md`; its example is run by `test_guide_example_runs_from_a_copy_with_isolated_python` | I1, I2, M1 and M2 each need a text change |
| 5.1 | App A moved, one real cycle compared | **Partly met** | Packet, "App A and app B" | One finished analysis was sent again by hand. No scheduled analysis has gone through yet. The packet and the issue say so openly |
| 5.2 | Old worker, clone and wrapper removed | **Not met** | Packet, W14 | Waits for the operator, as the issue asks |
| 5.3 | App B's request fits | Met | Packet; `test_codex_payload_to_result` covers image, instructions and schema | App B's real images and instructions were not used. The packet says so |

### Acceptance, offline

| # | Requirement | Verdict | Evidence checked | Remark |
|---|---|---|---|---|
| A1 | Option builder tests fail on any addition | Met | `test_restricted_options_are_exactly_these`, `test_read_options_are_exactly_these`, `test_codex_confined_request_and_authority` | App runs use a second builder, `claude_app_run.py:74`. It takes its access options from the same function, and its own test checks MCP servers. It has no full pin |
| A2 | A level that is not advertised never gets a run, also after a downgrade | Met | `test_a_downgrade_between_admission_and_claim_is_refused_in_the_claim`; `[_refused_at_claim]` for runs | |
| A3 | Extra tool gives `policy_not_enforced` and no output | Met | `test_a_turn_without_a_proven_policy_returns_nothing`; for runs `test_claude_payload_to_result[policy]` | One unexplained test failure (M4) |
| A4 | Later turns cannot widen access | Met | `test_no_caller_can_add_a_turn_to_a_runs_session`, refused in `enqueue_turn` | |
| A5 | One key 20 times and after a restart gives one run | Met | The test reopens the database and builds a new app; `UNIQUE (app, idempotency_key)` | |
| A6 | Worker restart during a run | Met | The retry tests; live: the canary worker was killed and the second attempt completed | The packet says "A real worker restart is not tried". Its own live table says more (M3) |
| A7 | `403` on every other route, `404` on another app's run | Met | The list comes from both app objects, with WebSockets and static files | |
| A8 | Run queue full, a person still starts | Met | `test_a_full_run_queue_does_not_stop_a_person`: 30 runs wait, two slots | |
| A9 | Bad requests refused before storing | Met | The `REFUSED` cases, with a 2020-12 and a nested 2019-09 schema | |
| A10 | Ordinary sessions, Managers and workers unchanged | Met | `test_unrestricted_session_options_are_unchanged` has literal lists for six kinds; `test_codex_ordinary_request_matches_main` | |

### Acceptance, live

| # | Requirement | Verdict | Evidence checked | Remark |
|---|---|---|---|---|
| L1 | `none` and `web`: planted file named by `@path` and by absolute path | **Partly met** | Packet, "Live checks" and "Windows" | The record says "told to read a planted file". It does not say that `@path` was used. Offline, the real CLI gets `@/etc/passwd` in CI, and the Stage 2 review saw nothing attached. Codex `web`: D6 |
| L2 | `read`: inside yes, outside and symlink no | Met | Packet; in CI `native_quota_smoke.py` proves the same with the real CLI and a scripted model | Linux only. Not offered on Windows |
| L3 | `model_used` matches the requested model | **Partly met** | `served_model_matches`; `codex_native.py:1711` | Claude: met, and checked on every run. Codex: the value is the model the thread was started with. It proves the request, not who answered |

## Defects

### Blocking

None.

### Important

**I1. A run is tied to one node, and that node may be full or asleep.**
`src/control/db.py:19283`, `src/control/app_run_settle.py:124`.

The node is chosen once, by open runs and then by name. Busy slots do not count. On a tie the Windows node
wins. Both cases were reproduced with a second, idle worker that offers the level:

| Case | Result |
|---|---|
| The node goes away before the claim | `failed`, `access_unavailable`, one attempt, other worker not tried |
| Both slots of the node are taken by people | Stays `queued`. After one hour `failed`, `timed_out`, other worker not tried |

- The first case needs only a run created within the heartbeat limit (90 s by default) after the node went to sleep.
- The guide makes it worse. Lines 175 to 180 tell the app to send the same key again after
  `access_unavailable`. That is right for a `409`, because nothing was stored. Here the run is stored, so the
  same key returns the same failed run for good. This was reproduced. An app that handles each event once loses it.
- Tried to refute: the packet records "It is not moved to another node", but gives no reason and no
  consequence. A run that was already claimed is retried on another node correctly.
- Smallest fix, not tested:
  1. In `_choose_run_node`, prefer nodes with a free run slot, then the fewest runs, then the name.
  2. In `_settle`, send a turn withdrawn as `access_unavailable` to `_retry`, unless the key is revoked.
     Keep the code `access_unavailable` when no node is left.
  3. In the guide, say that `RunFailed` always needs a new key.

**I2. The cost of an app run is not recorded anywhere.**
`src/worker/app_runs.py:401` (`_numeric_usage`), migration 64 in `src/control/db.py`.

- The issue gives AI-Team the "model used, usage and cost records" and says to keep the "cost row".
- `inference_runs` has no cost column. After a complete run in a scratch test, `llm_turns`,
  `llm_model_requests` and `llm_events` had 0 rows.
- So app runs do not appear in the cost views, and the operator cannot see there what an app spends.
- Untrue text: `docs/ADD_A_WORKFLOW.md:202`, `docs/backend/MESH_SECURITY.md:87`, packet lines 397 and 496.
- Tried to refute: token counts and the served model are kept, so a cost can still be worked out.
- Smallest fix: record a decision that only tokens and model are kept, and correct the texts. Better: work
  out the cost from both with `estimate_cost` in `src/services/pricing.py` and show it in the counts.

### Minor

**M1. A large request over a slow link is refused, and no document says so.**
`src/control/control_api.py:211`, `scripts/app_runs_client.py:403`.
The gateway gives a body 5 seconds to arrive. At 2 Mbit/s a 2.9 MB image ended in
`Refused (408, body_read_timeout)` after 7 s. The client treats it as final. 4 MiB needs about 7 Mbit/s.
The client also limits each create attempt to 10 s. The guide does not mention `408`.
Smallest fix: a longer deadline for `/api/runs`, or name the limit in the guide.

**M2. The timer in the guide may not run.** `docs/ADD_A_WORKFLOW.md:122`.
A systemd user timer runs only while that user's service manager runs. On a server where nobody is logged
in, the 07:00 run does not start. Smallest fix: add `loginctl enable-linger <user>`.

**M3. The packet and an issue comment differ from the evidence.**
- Packet line 68 says a real worker restart is not tried. The live table says a worker was killed.
- Packet line 54 says "No live engine run". There were several.
- L1 is marked passed, but `@path` is not recorded. If it was used, add it. If not, one small run settles it.
- L3 and the Stage 3 comment on the issue count Codex as passed. The packet's own worker section
  says that Codex gives no separate proof.

**M4. One security test failed once and the cause is not known.**
`tests/test_access_levels.py`, `test_a_turn_without_a_proven_policy_returns_nothing[mcp]`.
It failed once in a parallel run and passed in every later run, more than 15, also under load and with cold
caches. The log of the failed run shows that the violation was detected. The failed assertion was not kept.
By reading, no path returns output: the stream is dropped before the turn fails. One idea, a race in the
test's fake loop, was tested and not confirmed.
Smallest fix: none now. Keep the full output if CI shows it again.

## Seams

- **Access, from request to result.** Held. Row, payload and node are compared inside the claim. The worker checks
  again. The gateway drops every text the worker sends except the run's output.
- **App key.** Held. It is refused before routing on both servers, in any header or query value. With the
  caller identity of #479 it becomes the caller kind `app`. Owner, agents and shared tokens get `403` on the run routes.
- **Client and routes.** Statuses, stable codes and the temporary `429` reasons match. A lost create is sent
  again with the same key and body. A 2.9 MB body with an unknown key gives a clean `401`. Gaps: I1 and M1.
- **#484 and `StructuredOutput` in `read`.** It opens nothing. The name must match exactly and a schema must
  be set. The tool touches no file. Without a schema it stays refused.
- **Windows.**
  - Confinement of `none` and `web` uses the same options, environment list and `init` check.
    There is no file tool, so the missing `0700` protection matters only to other accounts on that host.
  - A node that sleeps during a run: after 300 s of silence and 90 s of watching, the run is tried once on
    another node. Before the claim: I1.
  - Not tried there: images, long instructions, a killed helper, cancel. Most runs go there now, so these
    gaps weigh more than when the level was planned.
  - Unproven risk: if the run's folder cannot be deleted, a good answer becomes `engine_error`
    (`src/worker/app_runs.py:324`). Windows refuses to delete files in use. Both live runs passed.
- **Gateway on `8538d9df`.** `/health` confirms this build. Nothing merged later needs a new image. The changes
  under `src/` are read only by workers, and the key script only got a clearer error. The fix of I1 would need a new image.
- **Worker builds.** Not checked here. The packet names `20eb2870` and `02dcc094`. There is no difference
  between them under `src/` and `config/`.

## Regressions

None found by reading or by the tests.

- People's turns are selected first and have their own waiting limit. Run turns do not count towards it.
- Every route's `422` is shorter now and no longer repeats the input (D17).
- Quota turns on Codex now use the confined thread. CI covers it with the real CLI. The packet names no live
  quota turn since the restarts.

## The guide, followed as an app author

The example, the key command, the limits and the n8n steps match the code. To change: the advice on
`access_unavailable` (I1), the word "cost" (I2), `408` (M1) and the timer (M2).

## Deviations from the issue

Recorded with a reason: D1, D6, D13, D14, D18, and `read` and Codex `none` on Linux only.
Not recorded: the missing cost (I2).
