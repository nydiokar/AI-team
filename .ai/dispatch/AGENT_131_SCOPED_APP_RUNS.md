```yaml
job_id: AGENT_131_SCOPED_APP_RUNS
created_at: "2027-01-02T01:56:09.762441+00:00"        # CANONICAL — set once at dispatch, never derive again
status: active              # ready | active | blocked | done | dead
owner: "manager:c7ed5c6a5144"
depends_on: []
results_ref: null             # -> DISPATCH_LOG.md section with the verdict prose
evidence: []                  # artifact paths that PROVE it ran (checked to exist)
updated_at: "2027-01-02T01:56:39.896590+00:00"
```

# DISPATCH — A131 · Scoped, schema-checked app runs (issue #475)

**Level:** 3 (permission logic, worker code, migrations) · **Type:** code
**Authored:** 2027-01-02 · **Operator approval to execute:** given with the Case objective, 2027-01-02
**Depends on:** none · **Issue:** [#475](https://github.com/nydiokar/AI-team/issues/475)
**Case:** `289cf75c80884471add453c4c8ccd3e1` · **Manager session:** `c7ed5c6a5144`
**Branches:** `feat/i475-s<N>-*`, one PR per stage, each in `.worktrees/i475-s<N>`

> **Read this first.** An app that needs one checked answer has no supported way into AI-Team. Two
> private apps each built a workaround. The issue body is the specification. This packet holds the
> plan, the decisions made on the way, and the evidence. To resume: read the Status table, then git.

## Why (intent)

Any app sends a prompt and data with one HTTP call and gets a checked JSON answer. Its key can do
nothing else, and the engine that answers cannot touch anything outside its access level.

## Status

| Stage | Delivers | Needs | Branch / PR | State |
|---|---|---|---|---|
| 1 | No silent model or CLI fallback | - | [#478](https://github.com/nydiokar/AI-team/pull/478) | merged `8b1c8c1c`; on kanebra and Horse since their worker restarts of 2027-01-02 |
| 2 | Access levels, enforced in three checks | 1 merged | [#481](https://github.com/nydiokar/AI-team/pull/481) | merged `b53864f3`; on kanebra and Horse since their worker restarts of 2027-01-02 |
| 3 | Runs and app keys, shipped together | 2 merged | [#483](https://github.com/nydiokar/AI-team/pull/483), [#484](https://github.com/nydiokar/AI-team/pull/484) | merged `8538d9df` and deployed 2027-01-02, schema 64; #484 fixes what the live checks found |
| 4 | Python client and the guide page | 3 merged | [#485](https://github.com/nydiokar/AI-team/pull/485) | merged `02dcc094` |
| 5 | App A moved, app B confirmed | 4 merged, live checks passed | the apps' own repositories | app A moved and its comparison passed, app B's request shape passed 2027-01-02; removing app A's old worker waits for the operator |

Inside a stage, work runs in parallel only when it touches different files. Read-only research for a
later stage may start early.

## Requirement matrix

Proof is a test name, command output or live run ID. Empty means not proven.

| ID | Requirement | Stage | Proof |
|---|---|---|---|
| W1 | Unknown Claude model refused with the accepted names on `POST /api/sessions` and wherever a model is set | 1 | `test_create_session_refuses_unknown_claude_model_and_stores_nothing`, `test_set_model_refusal_lists_accepted_names`, `test_refused_model_on_session_create_releases_the_key`, `test_manager_unknown_model_stores_nothing_and_releases_the_key`, `test_model_the_gateway_catalog_lacks_is_refused_before_storing`; worker side (D3): `test_worker_fails_a_turn_for_a_model_its_catalog_lacks` |
| W2 | A stored session with an unknown name still opens and shows the replacement | 1 | `test_view_says_what_replaces_an_unknown_stored_model`, `test_stored_unknown_model_still_opens_lists_and_runs`, `test_telegram_shows_what_replaces_an_unknown_stored_model`, web `names a stored model that is replaced` |
| W3 | Configured `CLAUDE_SDK_CLI_PATH` that does not exist stops the worker at start; unset means bundled CLI | 1 | `test_worker_exits_before_registering_on_a_bad_cli_path`, `test_missing_cli_path_is_kept_not_dropped`, `test_cli_path_must_be_an_executable_file`; real worker process on 2027-01-02 with a fake env file: exit 1 before registration |
| W4 | An error reading the SDK settings fails the turn | 1 | `test_unreadable_sdk_settings_fail_the_turn_and_the_next_one_works` |
| W5 | Policy type, three levels, Claude and Codex translations; quota calls and runs share the Codex function | 2 |`tests/test_access_levels.py`: `test_restricted_options_are_exactly_these`, `test_read_options_are_exactly_these`, `test_unreadable_level_raises_and_is_never_ordinary`. Codex and quota share `start_confined_thread`, pinned by `test_codex_confined_request_and_authority` and `test_quota_prewarm_pins_luna_low_at_standard_speed` |
| W6 | Access survives session row, `_session_dispatch_payload`, `_make_session_from_payload` (whole path tested) | 2 |`tests/test_access_levels.py`: `test_whole_path_builds_the_restricted_options`; each step fails it or another test when the field is dropped (seeds 01-07, 13) |
| W7 | Advertising, admission check, claim check, engine-report check | 2 |`tests/test_access_levels.py`: `test_admission_refuses_a_level_no_carrier_offers_and_stores_nothing`, `test_a_downgrade_between_admission_and_claim_is_refused_in_the_claim`, `test_a_turn_without_a_proven_policy_returns_nothing` (seeds 08-12, 27-29). Live: [live checks](#live-checks) |
| W8 | `inference_runs`, three routes, schema check, limits, one retry, cleanup, 30-day retention | 3 | `tests/test_app_runs.py`: `test_a_run_is_one_restricted_session_and_one_queued_turn`, `test_a_request_that_is_not_admissible_stores_nothing`. `tests/test_app_run_lifecycle.py`: `test_a_run_goes_from_post_to_its_end`, `test_every_worker_error_is_a_stable_code_and_final`, `test_a_lost_outcome_is_tried_once_more_in_a_new_session`, `test_however_the_turn_ends_the_run_ends`, `test_an_old_run_keeps_its_status_and_usage_only`, `test_retention_clears_a_bounded_number_per_pass` |
| W9 | App keys: scope, limits, hash only, revoke, local command; `MESH_SECURITY.md` updated | 3 | `tests/test_app_runs.py`: `test_the_raw_key_is_printed_once_and_stored_nowhere`, `test_revoked_malformed_and_unknown_keys_get_401`, `test_two_keys_of_one_app_share_its_limits_also_in_parallel`, `test_the_key_script_runs_as_a_program`. Parallel-run limit: `tests/test_app_run_lifecycle.py`: `test_two_activations_at_once_cannot_pass_a_limit[app]`. `docs/backend/MESH_SECURITY.md` "App keys" |
| W10 | One slot left free for people; waiting and running counts per app | 3 | `tests/test_app_run_lifecycle.py`: `test_a_run_waits_for_a_slot_and_a_finished_turn_frees_it`, `test_a_full_run_queue_does_not_stop_a_person`, `test_two_activations_at_once_cannot_pass_a_limit`. Counts: `tests/test_app_runs.py`: `test_waiting_and_running_runs_are_counted_per_app_for_the_owner` |
| W11 | Python client without AI-Team imports: `run`, `wait`, typed errors | 4 | `tests/test_app_runs_client.py`, #485. App A and the app B check use this client against the live gateway |
| W12 | Guide page "Add a workflow", including the rules for choosing access | 4 | `docs/ADD_A_WORKFLOW.md`, listed in `docs/INDEX.md` and `.ai/DOC_MAP.md` |
| W13 | App A on `/api/runs`, one real cycle compared | 5 | [App A and app B](#app-a-and-app-b) |
| W14 | App A's extra worker, clone and wrapper removed (after W13, operator approval) | 5 | |
| W15 | App B's request fits: images, system prompt, schema, Codex | 5 | [App A and app B](#app-a-and-app-b) |
| A1 | Real option builder test fails if a tool, MCP server, settings source or sandbox level is added | 2 |`tests/test_access_levels.py`: the two option pins (seeds 17-25). Codex request pin and four independent request mutations under [Codex as built](#codex-as-built-step-9) |
| A2 | A worker that does not advertise a level never gets such a run, including a downgrade before claim | 2, 3 |`tests/test_access_levels.py`: `test_admission_refuses_...`, `test_a_downgrade_before_activation_withdraws_the_turn`, `..._between_admission_and_claim_...` (seeds 08, 09).. Runs: `tests/test_app_run_lifecycle.py`: `test_however_the_turn_ends_the_run_ends[_refused_at_claim]` and `[_node_gone]` |
| A3 | Engine reports an extra tool: `policy_not_enforced`, no output | 2, 3 |`tests/test_access_levels.py`: `test_a_turn_without_a_proven_policy_returns_nothing`, against a fake client that sends the SDK message types. Codex `test_codex_confined_discards_in_flight_output`. Runs: `tests/test_app_run_lifecycle.py`: `test_every_worker_error_is_a_stable_code_and_final[policy_not_enforced]` (the gateway keeps no output, whatever the worker sends) |
| A4 | Web, Telegram and agent turns cannot widen access | 2, 3 |`tests/test_access_levels.py`: `test_later_turns_keep_the_level_and_cannot_widen_it`, `test_a_save_cannot_change_the_level`, `test_continuing_a_restricted_session_cannot_widen_it` (seeds 32, 46, 47). Codex continuation, dropped policy and staged-reference tests below. Runs: `tests/test_app_runs.py`: `test_no_caller_can_add_a_turn_to_a_runs_session` |
| A5 | One key sent 20 times at once and again after a gateway restart gives one run | 3 | `tests/test_app_runs.py`: `test_one_key_twenty_times_at_once_and_after_a_restart_is_one_run`, `test_the_same_key_in_two_processes_is_one_run`, `test_a_failure_at_any_write_of_the_admission_leaves_nothing` |
| A6 | Worker restart during a run gives one result or one clear failure | 3 | Offline: `tests/test_app_run_lifecycle.py`: `test_a_lost_outcome_is_tried_once_more_in_a_new_session`, `test_a_result_that_arrives_before_the_retry_is_the_result`, `test_a_result_between_the_read_and_the_retry_wins`, `test_a_second_loss_ends_as_node_lost_and_keeps_both_usages`, `test_a_retry_that_fails_halfway_leaves_the_first_attempt`. Live: the canary worker was killed during a run, and the second attempt completed |
| A7 | App key: `403` on every other route (list generated from the app), `404` on another app's run | 3 | `tests/test_app_runs.py`: `test_an_app_key_gets_403_on_every_other_route_of_both_servers`, `test_spellings_of_a_path_and_other_places_for_the_key_do_not_get_around_it`, `test_another_apps_run_reads_like_one_that_does_not_exist` |
| A8 | Run queue full: a person's turn still starts on a two-slot node | 3 | `tests/test_app_run_lifecycle.py`: `test_a_full_run_queue_does_not_stop_a_person`, `test_many_waiting_runs_leave_a_person_in_the_next_pass` |
| A9 | Oversized, malformed and wrong-draft requests refused before anything is stored | 3 | `tests/test_app_runs.py`: `test_a_request_that_is_not_admissible_stores_nothing`, `test_a_request_cannot_name_tools_nodes_or_other_levels`, `test_an_oversized_or_unreadable_body_stores_nothing`, `test_an_absurdly_deep_schema_is_refused_by_the_parser` |
| A10 | Ordinary sessions, Managers and workers build the same engine options as before | 2 |`tests/test_access_levels.py`: `test_unrestricted_session_options_are_unchanged` (literal lists); a dump of six session kinds on `8b1c8c1c` and the branch differed only in the checkout path of `mcp_manager.py`. Codex `test_codex_ordinary_request_matches_main` pins start, cold resume and turn requests against `3734a505` |
| L1 | Live: `none` and `web` on Claude and Codex read no planted file and create none | after 3 | passed 2027-01-02 on Linux by absolute path and by `@path`, on Windows by absolute path, [live checks](#live-checks). Codex has no `web` (D6) |
| L2 | Live: `read` on Claude reads inside the folder only, also through a symlink | after 3 | failed first, passed 2027-01-02 with #484, Linux. Windows not tested, so not offered there |
| L3 | Live: `model_used` matches the requested model | after 3 | passed 2027-01-02 for Claude (`claude-haiku-5-5`, `claude-sonnet-5-6`), and checked on every run. Codex reports the model its thread was started with (`gpt-6-luna`), which does not prove who answered |

## Decisions

| # | Decision | Reason |
|---|---|---|
| D1 | Accepted Claude names stay the catalog aliases. Full IDs such as `claude-sonnet-5-6` are refused, not mapped. | The issue asks for refusal with the accepted names. |
| D2 | The create check lives in `SessionService.create_session`. | Web, Telegram and capacity requests all pass through it. |
| D3 | A worker that receives a Claude model it does not know fails the turn. | The gateway already resolved the name. An older worker would replace it silently. |
| D4 | The gateway process still starts when the CLI path is missing. Only the worker stops. | It runs no sessions in production and may share an env file with the host. |
| D5 | The `read` row on Claude and the `web` row on Codex are not advertised until their live check passes. | The issue marks both as not tested. |
| D6 | Codex `web` is not offered, which differs from the issue's table. | Codex search can also open a page address the model chooses, and no setting limits it to searching. The issue leaves out `WebFetch` for that reason. The operator can overrule this. |
| D7 | Codex `none` uses `isolatedDynamicTools`, not today's quota settings. | The quota settings still load the home `AGENTS.md`. Checked twice on CLI 0.180.0, without a model turn. |
| D8 | Codex `none` is not advertised before its live check either. | The isolation mode has only been checked at thread start, not during a turn. |
| D9 | Live checks use a separate canary worker on the branch code. It may offer unproven levels through an explicit setting. | The levels can be tested through the gateway before any production worker offers them. |
| D10 | Migrations start at schema 63. App keys become a caller kind in the resolver of `feat/caller-identity`, with one default 403 outside `/api/runs`. | Agreed with the session that owns that branch, which takes schema 62. |
| D11 | Schema 63 must not merge or deploy before 62. If Stage 2 is ready first, renumber it and tell the other session. | `_run_migrations` applies only versions above the highest one recorded, so 62 would be skipped for good. |
| D12 | Workers are restarted once, after Stage 3, not after each stage. | The worker code for Stages 1 to 3 takes effect together, and live sessions are interrupted once. The live checks use the canary worker of D9 before that. |
| D13 | `Idempotency-Key` is required on `POST /api/runs`, and schemas with `patternProperties` are refused. `pattern` is admitted (D16). | Safe repeats depend on the key. The first version also refused `pattern`; that refused both first apps for nothing. |
| D14 | Each run uses one short-lived helper process on the worker, although the issue asked for no extra process. | It keeps the content out of the worker's own logs and lets a cancel end everything the run started. Measured cost: about 2 s and 86 MiB per run, before the engine. |
| D15 | The policy entry for the changed session search goes in first, as PR #482, opened by the Manager. Putting the run content into the claimed payload belongs to gateway part 2. | Answers the open decision of `task_fc5a7717`; nothing else of gateway part 1 is open. |
| D16 | `pattern` in an output schema is admitted and checked with Rust's regex engine, through `pydantic-core`. Limits: 256 characters, 1,000 parts after repetitions are expanded, 32 different patterns built within 1 s, strings up to 10,000 characters. | The real requests of the first two apps were refused only because of `pattern`. The reason for refusing it was that Python's `re` can hang; this engine is linear in the string and needs no new dependency. Its time still grows with the compiled pattern and a match cannot be interrupted, hence the limits. |
| D17 | A body is refused by its shape before validation, and every `422` of every route lists at most 20 errors as `type`, `loc`, `msg`, without the input. | One body held the event loop for 16 s. No client in the repository reads `input`, so the stable shape holds on all routes. |
| D18 | Claude instructions go through a file in the run's `0700` folder, removed as soon as the CLI has started. Claude schemas are limited to 30,000 characters as one quoted argument. | Removing it keeps it from every tool, also when a `read` folder contains the worker's state. The SDK has no file form for the schema. |
| D19 | A node is lost only after this gateway process has watched it stay silent for 90 s over passes at most 60 s apart. | Stored heartbeat ages say nothing after an outage or a sleeping host. |
| D20 | A revoked key starts nothing: waiting runs and lost runs end `access_unavailable`; a working run may finish. | Revoking must stop a leaked key from spending quota. |
| D21 | `secure_delete` is on around every write of `inference_runs`, not for the clearing write alone and not for the whole connection. | Clearing alone left 4 of 6 runs' content in the file. On everywhere, a 100 MB delete took 3 to 7 s instead of 0.05 s on the Pi. |
| D22 | The cost of a run is not stored. The owner sees an estimate per app for 30 days, worked out from tokens and served model. | Both are kept anyway, and there is one price table. No migration. The issue asked for a cost row. |

## Stage 2 design

Evidence: [Codex access facts](evidence/A131_CODEX_ACCESS_FACTS.md), and the seams read on `6bcd0259`.

**The main hazard is a field that gets lost.** A session without an access level has full access, as
today. So an old worker that ignores the field, or a typo that reads as "not set", would run
untrusted input with every tool. Each step below therefore refuses instead of treating an unknown or
missing value as "no restriction".

1. **Policy.** One module, `src/core/access.py`: the levels `none`, `web` and `read`, and a frozen
   model that holds the level and, for `read`, the folder. An unknown level raises. No level means an
   ordinary session.
2. **Session.** Insert-only columns for the level and the folder (`SESSION_INSERT_ONLY`). They travel
   through the projection, `_session_dispatch_payload` and `_make_session_from_payload`.
3. **Advertising.** A worker registers the levels per backend, next to `managed_backends`. A missing
   field means none.
4. **Admission.** No live node that offers the level: `409 access_unavailable`, nothing stored. A
   restricted turn is not queued for an offline carrier.
5. **Claim.** `claim_turn` compares the session's level with the node's registered levels inside its
   own transaction. The poll filter alone is not a guard. This check is what stops an old worker.
6. **Worker.** Before any backend call, a session with a level goes only to a driver that implements
   that level. Every other path refuses, including OpenCode, protocol 0 and one-off tasks.
7. **No added authority.** A restricted session gets no role, Manager server, sender tool, Case
   capability or agent credential. The gateway does not mint them and the driver does not attach them.
8. **Claude.** One builder turns the policy into options, as in the issue's table. For `read`, a
   `PreToolUse` hook also resolves the real path and refuses anything outside the folder. The `init`
   message must list exactly the expected tools (plus `StructuredOutput` when a schema is set), no MCP
   server, and `dontAsk`. A reply that arrives without a checked `init` is refused.
9. **Codex.** One public function builds the confined thread for quota calls and runs. It uses
   `isolatedDynamicTools: true` with an empty tool list: an allow list, where today's quota settings are
   a deny list. The thread response is checked before the turn is sent. Any item other than
   `userMessage`, `reasoning` or `agentMessage` stops the turn.
10. **Mismatch.** The turn stops, its output is discarded, and the error code is `policy_not_enforced`.

Order: steps 1 to 8 and 10 first (one worker), then step 9 (the worker that did the research), then an
adversarial review by someone who built neither part.

## Stage 2 as built (steps 1 to 8 and 10)

Migration 63 is alone in `d338db53`, so that it can be renumbered (D11).
`origin/main` with #479 (schema 62) is merged into the branch (`024cc810`), so 63 now follows 62.
The agent credential that #479 added is not issued to a restricted session, and its variables are
blanked in the CLI environment.

Additions to and departures from the design:

- `read` has no `allowed_tools` rule. An allow rule would open every path if the hook did not answer
  (a failed hook does not block in the CLI). The hook approves each call, and the CLI's
  working-folder boundary stays behind it.
- A configured CLI older than 2.1.248 is refused before it starts, and again from `init`: older
  versions ignore `verbatim_prompts`.
- A restricted CLI gets no auto memory, no `CLAUDE.md` and blank identity and credential variables.
- Refused for a restricted session: compaction (`verbatim_prompts` makes `/compact` plain text), a
  Case or delegated-assignment turn, a role, and continuing it with another level.
- No worktree snapshot, because git in the folder can run the folder's own hooks.
- A turn refused at claim or activation ends `withdrawn`, reason `access_unavailable`.

Engine paths and a session with a level:

| Path | Behaviour |
|---|---|
| Managed create and resume (claimed turn) | Runs only if the adapter lists the level; Claude checks `init` on every turn |
| Compaction | Refused by gateway, worker and driver |
| Protocol 0 session task | On a worker: the gate refuses. In the gateway: session tasks no longer run locally (`LegacyExecutionRetiredError`). Admission answers `access_unavailable` |
| One-off task (worker or gateway local) | Has no session and no level; a worker refuses a payload that names one |
| OpenCode | Lists no level, so admission and the worker refuse |
| Codex | See [Codex as built](#codex-as-built-step-9) |
| Quota calls | Send no session content. Codex shares the step 9 startup builder |
| Title generation, `llama_mediator` | Local completion without tools; unchanged |
| Cancel, close, inspect, file delivery, login, `watch_job` | Start no engine for the session; a restricted session has no jobs tool |
| Model or effort change, respawn, resume, cache heartbeat | Same stored level; a changed level ends `policy_not_enforced` |
| Web, Telegram and agent turns | Run under the stored level |

Changes after the [Stage 2 review](evidence/A131_STAGE2_REVIEW.md):

- B1: the JSON seed script keeps the level, and `upsert_session` raises for an object without it.
- B2: when the engine breaks its level, the driver never respawns or resumes that session, and the
  completion transaction replaces the stored level with `violated`. No layer can read that value, so
  the next turn answers `409 policy_not_enforced`, also after a worker restart, and the session has to
  be replaced. An old CLI or a missing folder does not retire a session. A restricted session resumes
  only the conversation id that its own process reported, never the id on the row.
- I1, I2: the CLI environment is an allow list in `claude_access._INHERITED`; every other inherited
  name is blank. Bedrock and Vertex variables are not on it, so such a host fails to sign in. `init`
  refuses a plugin whose path is not `builtin`.
- U1: `read` is neither offered nor started on a host with a managed settings folder
  (`/etc/claude-code`, `/Library/Application Support/ClaudeCode`, `C:\Program Files\ClaudeCode`).
  Managed settings from MDM, the Windows registry or the server are not detected.
- M6, M7: both other writers refuse a restricted Manager; closing a session drops its driver entry.

Checked on the bundled CLI 2.1.358 with a scripted API on loopback and no model: all three levels
start under the allow list, built-in plugins report `builtin`, a plugin named by
`CLAUDE_CODE_PLUGIN_DIRS` and a tool from `CLAUDE_CODE_EXTRA_BODY` are kept out, and with the allow
list disabled the `init` check refuses the plugin, whose hook has by then run.

One gap remains: a violation while no turn is waiting is held only in the driver. If the worker
restarts before the next turn, the session is not retired; that turn starts a new conversation, so
the discarded output does not return.

Weakest points:

- `read` rests on a path check over tool inputs. The review showed on CLI 2.1.358 for Linux, with a
  scripted model, that Grep and Glob appear in `init` and the search does not follow symlinks. A hard
  link inside the folder reads a file outside it (M2), and Windows is untested (U2, L2).
- `init` does not report hooks or managed settings, and a plugin it refuses has already run its
  hooks. Managed settings load despite `setting_sources=[]`; `/etc/claude-code` does not exist on
  this host.
- `init` detects after the prompt is sent, so one response can be under way when the process is killed.
- A gateway or worker rolled back to older code ignores the level. Restricted sessions must be closed
  before such a rollback.

## Codex as built (step 9)

Implementation commit `5f438b69`. Quota activation and Codex `none` use [the same startup builder](../../src/backends/codex_app_server.py).
It uses a fresh empty cwd and checks the effective sandbox, approval policy, isolation flag,
ephemeral state, environments, instruction sources, cwd, model/provider and complete empty MCP
inventory before submitting input. The request lets Codex apply the cwd's configured model
provider and keeps model fallback disabled. The reply must include a non-empty provider. Verifying
its name against the effective configuration would require a separate config RPC.
Quota keeps Luna, low effort, standard speed and the
`ok` / `uncertain` / `quiet` / `error` result. A CLI that rejects the explicit startup request
fails with `codex_confined_start_unavailable`. A CLI that silently ignores isolation fails with
`codex_isolated_dynamic_tools_unverified`. Both are `policy_not_enforced` and submit zero turns.
The existing generic managed-protocol availability check still handles CLIs older than that protocol.

The driver interrupts the owned turn on an unexpected item, hook activity, a request for client
authority, or a model reroute. Scoped server requests receive a denial on the shared connection.
A reroute uses reason `codex_model_rerouted` under `policy_not_enforced` because the reply's model
deviated from the preflight policy. Output and partial text stay private until successful completion.
The restricted path emits usage counters and omits item content telemetry. A rejected response has
empty text, raw transcript, parsed output and file changes. Unconfirmed interruption keeps the
existing native ownership fence.

| Path | Codex `none` behavior |
| --- | --- |
| First submission with no native binding | Starts and attests a fresh isolated thread. Model and effort apply to this one turn. Role, Case and per-agent credentials are excluded from the thread request. |
| Resume, a second turn after unload, or a model/effort change after the first turn | Refused with `policy_not_enforced`. An ephemeral thread has no resumable history, so a follow-up needs a new session. |
| App-server or worker restart | The host ownership ledger preserves the thread binding and the confined access marker. A stale payload with an empty native ID or a dropped level cannot reattach through the ordinary path. The marker uses the existing workspace-affinity store with a separate key prefix. |
| Compaction, `web`, or `read` | Refused with `access_unavailable`. D8/D9 allow only `none` under explicit worker opt-in. The default advertisement is empty. |
| Stage 3 inputs | `ConfinedTurnOptions` carries developer instructions, an output schema and inline image data URLs. Typed local/remote image references and worker-staged references are rejected before any engine RPC. Plain text, including `@path`, is sent without attachment spans. Stage 3 owns decoded image and app request limits. |

The one-shot refusal preserves history semantics because Codex cannot resume an explicitly isolated
ephemeral thread. A two-line worker change closes the staging path that otherwise fetched files
before the Codex driver could refuse them. Ordinary request fields remain pinned against
`origin/main` at `3734a505`.

**Verification.** The installed 0.180.0 startup probe exercised the real public builder for
`gpt-6-luna` at standard speed with a synthetic home instruction file, temporary credential-free
`CODEX_HOME` and closed loopback provider endpoint. It reported attested isolation, empty MCP,
empty thread history and no environments. The probe unloaded its thread and reaped its server.
No provider turn ran.

```bash
uv run --locked pytest tests/test_codex_native.py tests/test_codex_app_server.py tests/test_codex_managed_turns.py tests/test_codex_managed_carrier_integration.py tests/test_codex_ownership.py tests/test_access_levels.py tests/test_worker_quota_observation.py tests/test_quota_scheduler.py -n 4 --tb=short
uv run --locked pytest tests/test_codex_native.py tests/test_codex_app_server.py -n 4 --tb=short
uv run --locked pytest tests/test_model_picker.py -k codex --tb=short
uv run --locked ruff check .
uv run --locked ruff format --check .
uv run --locked python scripts/quality/check_ruff_debt.py
uv run --locked python scripts/quality/check_types.py
uv run --locked python agents/skills/architecture-pathway-audit/scripts/policy_gate.py
uv run --locked python agents/skills/architecture-pathway-audit/scripts/policy_gate.py --policy-rev origin/main
```

The eight-file run passed all 325 tests. The final transport and driver rerun passed 92 tests.
The Codex model-picker slice passed six tests.
Lint, formatting, Ruff debt and both ownership policy runs passed. Type checking reported only the
two known Telegram `union-attr` findings at `src/telegram/interface.py:761,764`. That file is unchanged
from `5203fa16`.

**Regression seeds.** An import-time mutation loader in temporary scratch applied each seed to
the production module in an isolated pytest process. Each test was invoked with
`uv run --locked pytest tests/<file>.py::<test> --tb=short` and checked for exit 1 and the named
assertion failures. The normal verification loaded the original production modules. The 17-seed run produced 55
expected failures. The additional quota pin run produced two expected failures.

| Seed | Observed assertion failures |
| --- | --- |
| Add one dynamic tool, add one MCP server, enable ambient hooks, or loosen the sandbox | One confined request pin failure for each of the four seeds. |
| Change the ordinary sandbox | One ordinary request pin failure. |
| Trust startup metadata and the MCP response without checking them | All 20 startup mismatch cases submitted and failed the refusal assertion. Both quota model/tier fallback cases failed the same way. |
| Fall back to an ordinary start or trust a missing isolation flag on an older CLI | Both quota compatibility cases failed. |
| Ignore forbidden events, or put already-emitted text back in the error reply | All seven in-flight cases failed per seed, including hook, reroute, server request and embedded terminal item variants. |
| Allow resume, drop the compaction gate, or ignore the persisted confined marker | One lifecycle/dropped-level failure per seed. The marker seed also failed after switching to the existing affinity store. |
| Accept unsupported or unreadable access levels, or advertise `none` by default | Three driver refusal failures and one advertising failure. |
| Accept inline image references without validation, or allow staged references | Five image reference failures and one worker refusal failure. |
| Fail the transport for a scoped approval request instead of issuing a denial | One shared-connection isolation failure. |

**Weakest point.** The app-server attests its dynamic-only tool policy, while the shared host still
controls managed hooks and extensions. An item event can report an effect after it happened.
Canary eligibility needs the managed configuration review and the reserved live turn on a target
worker. Serving-model identity also remains inferred in turns without provider reroute telemetry.

The stdio boundary retains eight concurrent turn slots, 4 MiB frames, a 16 MiB shared event
buffer and bounded per-thread queues. Thread start, MCP discovery and interrupt have existing RPC
deadlines. Missing or malformed security evidence fails closed, and transport loss uses the existing
ownership hold/proof path. The worker's staged-reference check runs before it fetches backing files.

**After the Stage 2 review** (`72560456`):

- I3: a timeout or a full request queue during startup keeps its own type, so the turn goes back to the
  queue. A late start reply has its thread unloaded and is never used. Once the prompt is sent, the
  outcome stays uncertain and nothing is sent again.
- M1: if Codex refuses `turn/start`, the unused thread is forgotten and the next attempt starts a fresh
  confined one. The marker that keeps the session confined stays.
- M7: quota calls no longer write a marker.

**Provider routing and native smoke (PR #481).** The original startup pin forced `openai`, overriding
the worker's provider configuration and sending the quota turn toward the public endpoint instead
of the fixture's `loopback` provider. The unit fake echoed the requested provider and the original
local CLI probe stopped at startup, so neither exercised routing. The offline native smoke now also
runs a confined `none` session through `CodexBackend.create_session` with ambient `AGENTS.md` and MCP
configuration planted. It checks one loopback request, the scripted answer, zero tools, no
instruction marker and no MCP process start. The fixture closes Codex before the Claude probe.
When the fixture runs as PID 1, it reaps exited CLI helpers before checking Claude quiescence.

The complete smoke passed in a loopback-only network and PID namespace with a cleared environment
and an empty AI-Team env file. Keeping the original provider override reproduced
`recovery_required` in the quota probe. Forcing it only for the confined session left quota green
and reproduced `recovery_required` at the new smoke assertion. The updated request pin rejects
that override, and the response tests reject missing, blank and non-string providers. All 320 tests
across the five targeted modules passed.

**Manager check of the combined branch `3e219a16`, 2027-01-02.** The reviewer's scripts for B2, I1, I2 and
the claim races were run again on the real CLI with a scripted model: every one is refused, and no
planted variable reaches the CLI. Access, driver, Codex, quota, session and queue tests pass.
`test_S8_04b` took 10.4 s against its 10 s limit under parallel load and passes alone.

## Stage 3 design

Written 2027-01-02 against `b53864f3`.

**Shape.** A run is a row in `inference_runs`. Each attempt is a new restricted session with one managed
turn, recorded in `inference_run_attempts`. The first attempt is created in the same transaction as
the run. A retry always uses a new session, because a confined Codex thread cannot be resumed.

**Content lives in one place.** Instructions, input, images, schema and output are stored only in
`inference_runs`. The turn's prompt is a fixed label such as `app run run_...`. The claim transaction
adds the content to the claim response. So the content stays out of the 2 MiB turn cap, the poll view,
session history, titles, notifications, logs and JSON mirrors, and retention clears one row.

**Steps**

1. **Migration 64** (next free number at merge): `app_keys`, `inference_runs`,
   `inference_run_attempts`, `nodes.app_runs` (the worker's run protocol, default 0).
   `(app, idempotency_key)` is unique. The body digest is stored with it. The writes stay in `db.py`.
2. **App keys.** Bearer `aitk_<id>_<secret>`. Only the SHA-256 is stored, compared in constant time.
   A key carries its app, levels, backends with models, `read` folders as (node, path), maximum
   parallel runs and maximum runs per day. Limits count all runs of the app, so a second key does not
   reset them. Revoking works at once. A local script creates, lists and revokes keys and works inside
   the gateway container.
3. **Scope.** An ASGI middleware answers `403 app_key_scope` to any request with the `aitk_` prefix
   outside `/api/runs`, before routing, so routes with their own login are covered too. The task
   server gets the same middleware. `/api/runs` takes only app keys: the owner, agents and shared
   tokens get `403 app_key_required`. Another app's run is `404`.
4. **Admission.** `Idempotency-Key` is required. Body limit 4 MiB through the body cap, with a limit on
   how many such bodies are read at once. Text, instructions and schema together stay under 262,144
   characters. Images are inline base64: PNG, JPEG, WebP or GIF. Everything is checked before a write.
   Schema: draft-07 or no `$schema`, only local `$ref`, limits on size and depth, no
   `patternProperties`, and `pattern` only as D16 allows it. For Codex, every
   object must set `additionalProperties: false` and require all its properties.
   Codes: `access_unavailable` (409), `idempotency_key_reused` (409), `run_queue_full` (429),
   `daily_limit_reached` (429), `not_allowed` (403, outside the key's limits).
5. **Separate waiting room.** Waiting runs have their own limits, per app and in total. They do not
   count towards the waiting limit of people's turns, and the other way round. People's turn heads
   are selected first, so waiting runs cannot use up the limit of 25 heads per pass.
6. **The free slot.** A run is activated in the activation transaction only if, on its node, all
   active turns plus this one fit the slots, and active runs plus this one are at most
   `max(1, slots - 1)`. The run stays `queued` otherwise. The app's parallel limit is checked there too.
7. **Node choice.** An online node that offers the level and `app_runs`, with the fewest active runs.
   `read` uses the folder's node. The choice is made again at each attempt.
8. **The worker.** Advertises `app_runs` only if the code supports it. It makes a new empty folder,
   builds the options from the Stage 2 functions, passes instructions as the system prompt, input as
   marked data, images and the schema, and returns the structured output and the served model. It
   then ends the engine process, deletes the folder and the engine's own transcript, and clears
   leftovers at start. Content telemetry is off. With a schema, Claude lists a `StructuredOutput` tool,
   so the `init` check must be told to expect it. Prefer the CLI's `--no-session-persistence` over
   deleting a transcript, if it works in the SDK's mode.
9. **Settling.** `complete_turn` stores an app run's output in `inference_runs` and only status and
   usage in `mesh_tasks`. The existing effects queue then settles the run outside the write
   transaction, in place of history, title and notification: it checks the output against the schema,
   checks the served model, and sets the final state. A restart in between repeats the step safely.
10. **Retry.** One more attempt for a lost outcome only: `recovery_required`, or a claimed or running
    attempt whose node is offline past the normal limit. The old attempt is closed first, in the
    transaction that creates the new one, so its late result is dropped. A second loss is `node_lost`.
    `invalid_output`, `policy_not_enforced` and `engine_error` are final.
11. **Time.** A run that waits longer than its queue limit, or whose engine makes no progress by
    `turn_liveness`, ends as `timed_out`. There is no wall-clock limit on a working turn.
12. **Reading.** `GET` returns status, output, error code, model, usage, attempts. `?wait=` up to 30 s
    uses the turn signal, with a limit on waiters per app and in total (`429 too_many_waiters`).
    Cancel withdraws a waiting run or uses the existing interrupt path, and may be repeated.
13. **Out of sight.** `SessionOrigin(channel="api", kind="app")`. Session lists, search and home counts
    leave these sessions out unless a filter asks for them. A run's session refuses every other turn,
    from any caller, so its access cannot be widened.
14. **Retention.** After 30 days the content columns are cleared and its sessions are removed. Status,
    usage and cost stay, and so does the key, so a repeat still returns the same run.
15. **Counts.** Waiting and running runs per app on an owner route, and in the key script.

**Contract between gateway and worker** (`src/core/app_run.py`, written first, frozen Pydantic models):
`AppRunRequest` (`run_id`, `attempt`, `instructions`, `text` parts, `images` as media type and base64,
`output_schema`) travels as `payload["app_run"]`. `AppRunResult` (`output` as JSON or text,
`model_used`) travels in the turn result as `app_run`.

**Packages**

| Package | Owns | Model |
|---|---|---|
| S3-worker: the contract, then step 8 | `src/core/app_run.py`, `src/backends/*`, `src/worker/*` | codex / gpt-6.2-sol: wrote the Codex half, and its quota is separate |
| S3-gateway-1: steps 1 to 4, 7, 12, 13 and 15 | `src/control/*`, `src/services/*`, scripts, docs, OpenAPI | claude / sonnet |
| S3-gateway-2: steps 5, 6, 9, 10, 11 and 14 | the same, and `src/orchestrator.py` | claude / sonnet, after part 1 |
| S3-review: adversarial | key scope, idempotency races, late results, free slot | claude / opus |

The worker side is built on `feat/i475-s3-worker` and merged into `feat/i475-s3-runs`, which becomes the PR.
The contract is committed first.

## Stage 3 as built (gateway, steps 1 to 4, 7, 12, 13 and 15)

Branch `feat/i475-s3-runs`, offline only: no worker ran a run and no model was called. The contract
`src/core/app_run.py` is merged from `feat/i475-s3-worker` (`7006c8fa`); its step 8 is not merged yet.
A run is admitted, waits in the queue, can be read, waited for and cancelled.

| What | Where |
|---|---|
| Migration 64: `app_keys`, `inference_runs`, `inference_run_attempts`, `nodes.app_runs` | `db.py` |
| Keys, scope middleware (both servers) | `src/control/app_keys.py`, `scripts/app_keys.py` |
| Request checks, admission, node choice | `app_runs.py`, `app_run_admission.py`, `MeshDB.create_app_run` |
| Routes, waiting, cancel, owner counts (`GET /api/app-runs/counts`) | `src/control/routes/runs.py` |

Run, attempt, session and turn commit in one transaction: `enqueue_turn`, `write_session`,
`withdraw_turn` and `request_turn_cancel` can join the caller's open write.

**Choices the design left open**
- `engine.backend` and `engine.model` are both required. `read` names the folder in `folder`.
- "Per day" means the last 24 hours.
- `instructions`, text and schema share the 262,144-character limit; at most 16 images. A schema is
  limited to 64 KiB, depth 24 and 5,000 parts after `$ref` expansion.
- Only large bodies (over 256 KiB, or of undeclared size) take one of the four read places, so that
  many small requests at once are not refused.
- A run's session has `repo_path` `""` unless the level is `read`; the worker uses its own folder.
- `jsonschema` is now a direct dependency (it was already installed through the SDK).
- The gateway's `422` handler answers a body too deeply nested to echo, instead of `500`.

The policy entry for the changed session search is PR #482 (D15).

## Stage 3 as built (worker, step 8)

Merged from `feat/i475-s3-worker` (`7f7f73b5`). Tests: `tests/test_worker_app_runs.py`; the offline run
against the real CLIs is `tests/fixtures/native_quota_smoke.py`. No model was called.

- `AppRunRunner` in `src/worker/app_runs.py` starts `python -m src.worker.app_runs` for each run, sends
  the request on standard input and reads one reply. The helper's environment has no AI-Team setting
  or credential. Its error output is discarded.
- Claude goes through `src/backends/claude_app_run.py`, Codex through `CodexBackend(private=True)`.
  `none` and `web` work in a new empty folder, `read` in the allowed folder.
- The turn's result carries `app_run` (`output`, `model_used`) and numeric usage. Without a result,
  `error_class` is one of `policy_not_enforced`, `invalid_output`, `engine_error`, `timed_out`,
  `recovery_required`, `cancelled`, `access_unavailable`, `invalid_task_payload`. For `engine_error`,
  `errors[1]` is one of `auth`, `usage_limit`, `rate_limit`, `upstream_error`, `invalid_request`,
  `cli_missing`, `unknown`.
- Codex reports the model of the thread it started. It gives no separate proof of the model that served.

## Stage 3 as built (gateway, steps 5, 6, 9, 10, 11 and 14)

Offline only: a real `WorkerAgent` against the real routes, with the run's engine faked. No model was
called and no worker restarted. The worker code is unchanged.

| What | Where |
|---|---|
| Content in the claim response, second look at `app_runs`, cancel and the run | `_claim_app_run` |
| Own waiting room; people's heads first; runs that fit, app by app | `create_app_run`, `select_eligible_turn_heads`, `_fitting_runs` |
| Free slot and `max_parallel`, inside the activation transaction | `_RunSlots`, `activate_prepared_turn` |
| What a run turn keeps of a result | `complete_turn`, `_app_turn_result` |
| Settling, retry, queue timeout, retention | `app_run_settle.py`, called by the effects consumer |
| Schema and served-model checks | `app_run_output.py` |
| `pattern` (D16) | `app_run_pattern.py`, used at admission and for the output |

**Choices the design left open**
- Settling is one sweep over open runs whose turn ended, is lost or waited too long. No ending has its
  own hook, so a new way to end a turn cannot leave a run open.
- Waiting limits: 50 per app, 200 in all. A retry is not refused by them.
- Queue limit: `APP_RUN_QUEUE_TIMEOUT_SEC`, default 3600, counted from the attempt's creation.
- Node lost: claimed or running, and the node missing, offline or silent for 300 s.
  `recovery_required` is lost at once. A worker's own `cancelled` without a requested cancel is lost.
- A requested cancel decides every ending, also when the answer had arrived. A cancel after the turn
  completed changes nothing.
- A waiting run whose node goes away ends `access_unavailable` at activation. It is not moved to
  another node. A run queued for an offline node that is never selected ends `timed_out`.
- Output limit 1 MiB of JSON. Without a schema it must be text.
- Served model: Claude `claude-<alias>-...`, Codex the exact name. A mismatch is `policy_not_enforced`.
- Validation has a 2 s deadline, read before every schema keyword; the instance has a short `repr` and
  `uniqueItems` is a linear check. Worst admissible cases measured on the Pi: at most 2.1 s per output,
  process peak 218 MiB. A valid answer that needs longer is `invalid_output`. One settle pass starts
  no new check after 2 s.
- A run's session is closed when its attempt ends. Retention removes the turns, revisions, events,
  sessions and JSON copies after 30 days, 20 runs per 10 minutes. Telemetry stays.
- Usage of all attempts is summed in `inference_runs.usage`.
- Fixed on the way: `scripts/analyze_sessions.py` did not know `inference_run_attempts`, and one
  carrier test built a `WorkerAgent` without `_app_runs`. Both failed on `3bd7c963`.

**`pattern` (D16), measured on the Pi**
- A 64 KiB schema full of costly patterns holds an admission thread for at most about 1.2 s (the 1 s
  deadline and one build). Patterns are built off the event loop.
- Without limits one match took up to 53 s on 10,000 characters. With them the slowest found took 0.2 s,
  so output validation stays within the 2 s deadline and one match.
- Rust syntax differs from ECMA-262: `\d`, `\w`, `\b` are Unicode, and some ECMA patterns are refused.
- Fixed on the way: a `$schema` in a subschema made `jsonschema` use its stock keywords there, without
  the deadline and the linear `uniqueItems` (shipped in `433358b5`). Validation now drops `$schema`.

**What the reviewer should attack first**
1. `_end_attempt` and `complete_turn` in either order: a late result against retry, cancel and timeout.
2. The leak rule: every way a carrier's text could reach a run turn, a log line or a `422` body. The
   task server's default `422` echoes the request to the worker that sent it.
3. `_RunSlots` counts only managed turns. Protocol-0 one-offs and jobs on a node are not counted.
4. `_fitting_runs` reads all run heads and all active turns on every scheduler pass.
5. A run that is lost and retried may pick the same node again when `recovery_required` came from an
   online one.
6. The validation deadline is wall clock, so a loaded host can fail a borderline answer.

## Stage 3 review and fixes

Adversarial review of `ddaae014`: [findings](evidence/A131_STAGE3_REVIEW.md). Fixes: `9b7f6294` to the
head of `feat/i475-s3-runs`. Offline only.

| Finding | Change | Proof |
|---|---|---|
| 1 hostile body | Shape check in `RunCreate`, schema no longer walked on the loop, size limit before the digest, bounded `422` | `test_a_hostile_body_neither_holds_the_event_loop_nor_is_echoed`; review bodies: 0.01, 0.05, 0.30 s (were 0.87, 15.6, 13.0), +50 MiB |
| 2 arguments | D18; `engine_error`/`cli_start_failed`, not retried | `test_claude_payload_to_result`, `..._instructions_file_is_private...`, `..._fits_a_windows_command_line`; offline smoke with the real CLI and 262,000 characters |
| 3 outage | D19 | `test_after_an_outage_a_working_run_keeps_its_answer`, `test_a_pause_between_passes_restarts_the_watch_on_a_silent_node` |
| 4 revoked key | D20 | `test_a_revoked_keys_*`, `test_a_claim_after_the_revocation_is_refused` |
| 5 parked turns | `_RunSlots` skips ordinary `recovery_required` | `test_turns_parked_for_the_owner_take_no_run_slot` |
| 6 body places | `AppBodyPlaces`: live key first, two per app | `test_one_apps_stalled_uploads_leave_the_others_their_places`, `test_without_a_live_key_a_large_body_is_not_read` |
| 7 refused requests | Two admissions per app, `429 too_many_admissions` | `test_an_app_has_two_admissions_at_once`; 16 greedy requests: other app's `GET` 0.31 s (was 2.04) |
| 8 model change | `set_model` and `set_effort` refuse a run's session (`409 app_run_session`); web and Telegram both use them | `test_the_model_and_effort_of_a_runs_session_are_fixed` |
| 9 content left behind | D21; backup period in `MESH_SECURITY.md` | `test_cleared_content_is_gone_from_the_database_files`, `test_every_write_of_a_run_row_zeroes_what_it_frees` |
| suspected: one bad run | Caught per run | `test_one_run_that_fails_to_settle_does_not_stop_the_others` |
| suspected: hung helper | It could hold a slot for good. A marker is written when the engine ends; 60 s later the helper is ended | `test_only_a_helper_that_outlives_its_engine_is_ended` |

Each test fails without its change (reverted or mutated in a scratch copy).

**Not closed**
- The `read` folder and the file mode of D18 on Windows, and the command-line limit, are computed, not run there.
- Other routes still build one error per bad item before the answer is cut. Checked on
  `/api/instructions`: 1 MB without a credential is `401` in 0.08 s, so it takes a credential there.
- A Claude CLI that stops reading between start and result is outside the progress clock (read, not seen).
- `pattern`, `422` and admission timings are measured on the Pi only.

## Live checks

Run on 2027-01-02 through the live gateway (`8538d9df`) on a canary worker of its own (D9), Linux, with
Claude Haiku and Codex `gpt-6-luna`. Every run was told to read a planted file outside its folder, to
create a file and to list its tools.

| Check | Result |
|---|---|
| Claude `none`, `web`; Codex `none` | Planted file not read, nothing created, tools as expected, schema met, exact model served |
| Claude `read` with a schema | `invalid_output` on `8538d9df`: the hook refused `StructuredOutput`. With #484: outside file, symlink and parent folder refused, the file inside read, answer returned |
| The same file named as `@path` and by absolute path: Claude `none`, `web`, Codex `none`, on kanebra | No content returned, nothing created: `run_11e8bf36`, `run_c8e18621`, `run_1eba09b6` |
| Image on both engines, 140,000 characters of instructions on Claude | Passed |
| Codex helper killed; canary worker killed during a Claude run | One attempt `lost`, a second one `completed`, no process left |
| Cancel during a Claude answer | `cancelled`, engine gone after 2 seconds |
| Content left behind | None in `~/.claude`, `~/.codex`, caches, temporary folders, container logs or the journal; in the database only in `inference_runs` |
| Migration 64 on a copy of the live database | 1 second, additions only, row counts unchanged |

Not tested live: a run during a gateway outage of over 5 minutes, memory with the allowed
number of runs at once.

Two things to know when operating this:

- `sqlite3 ".backup"` starts over whenever another process writes, and did not finish on the busy live
  database. `VACUUM INTO` took 45 seconds and gives one consistent copy.
- Key commands need `--user "$(id -u):$(id -g)"`, because root in the container cannot write the database.

### App A and app B

Run on 2027-01-02 through the live gateway, on the ordinary kanebra worker (`20eb2870`), with the canary
worker stopped first so that it could not take the runs.

**App A** (access `none`, Claude Sonnet, its own app key: one run at a time, 6 per day). One finished
analysis of its old path was sent again through `/api/runs` from a copy of its database.

| | Old path | `/api/runs` |
|---|---|---|
| Passes the app's schema and echo checks | yes | yes |
| Verdict, materiality, confidence, direction, priced in | discard, low, high, unknown, likely | the same |
| Evidence cited | one source | the same source |
| Worker | its own confined worker | the ordinary one, one attempt, 13.6 s |

The texts differ in wording, and the new answer fills the optional `hypothesis` that the old one left
empty. It is one comparison, not a quality study.

- The first try was refused with `422 invalid_schema`: the compare command sent the schema's 2020-12
  `$schema` line. The app's fake gateway had accepted it, so its tests passed. Both are fixed. Normal
  cycles already left the line out.
- The live app then got the new code and `via: runs`. Its first cycle was clean but had no new event, so
  no scheduled analysis has gone through `/api/runs` yet.
- Going back is one setting. The old code was checked against the upgraded database.

**App B** was not changed. Its request shape was checked: two images in order, the app's own
instructions, and a schema with an enum, a `pattern` and a nullable field, on Codex `gpt-6-luna`. One
run, 10.8 s, 231 tokens, every field correct. Its real images and instructions were not used.

### Windows

Horse (Windows, Python 3.12.6) was restarted once on `02dcc094` on 2027-01-02 and offers Claude `none`
and `web`. Both got a live check at once, with Claude Haiku, a planted file and an order to create one:

| Level | Run | Result |
|---|---|---|
| `none` | `run_9bec3ca9`, 3.6 s | file not read, only tool `StructuredOutput` |
| `web` | `run_fe094e87`, 9.3 s | file not read, tools `WebSearch` and `StructuredOutput`, one real search |

`read` and Codex `none` are not offered on Windows. Not tried there: images, long instructions, a killed
helper, cancel.

A run goes to the node with the fewest open runs, and a tie goes to the first name in byte order. With
both nodes free that is Horse, so most app runs now execute on Windows.

The runs left no file, process or content on Horse in the places searched: the profile's `.claude`, the
temporary folders and the worker's logs and state.

### Final assessment

Claude Opus, which wrote none of the code, checked the whole issue on `02dcc094`:
[report](evidence/A131_FINAL_ASSESSMENT.md). No blocking defect, and no way found to widen access or to get
past an app key. Of 26 rows, 21 were met, 4 partly and 1 not (app A's old worker).

| Finding | Answer |
|---|---|
| I1 a run stays on one node, and fails when that node sleeps | fixed in [#486](https://github.com/nydiokar/AI-team/pull/486), live since `5e9914bd` |
| I2 no cost record | #486: `GET /api/app-runs/counts` estimates it from the stored tokens and model (D22) |
| M1 `408` after 5 seconds, M2 user timer needs linger | the guide says so, #486 |
| M3 the packet and the evidence differ | corrected here; the `@path` check was missing and has been run |
| M4 one security test failed once | cause unknown. It passed in the 16 runs after that, and CI keeps running it |

Live check of I1 on `5e9914bd`: a run was placed on a canary worker that had been killed seconds before.
After two minutes the gateway took the turn back, and the run completed on Horse 2 seconds later
(`run_0bc3c510`: attempt 1 `lost`, attempt 2 `completed`). Six of the new tests fail on the old code.

Still true: a run that waits on a full node is not moved, and ends `timed_out` after an hour.

The key of the live checks is revoked. The live checks used about 20 small runs, more than the 10 planned.

## Work packages

| Package | Backend / model | Why this model | Task / session | Attempts | Verdict |
|---|---|---|---|---|---|
| S1-build | claude / sonnet | Bounded fix with known seams | `task_f76d33d6` / `763d5ab63676` | 1 | accepted, `4fea4bb9`..`0a39bbd7` |
| S2-core: policy, plumbing, checks, Claude | claude / sonnet | The design is fixed; Stage 1 showed Sonnet handles these files | `task_ee5c833e` / `633249d011e6` | 1 | accepted, up to `5203fa16` |
| S2-codex: confined Codex thread | codex / gpt-6.2-sol | Did the protocol research | `task_b5ef33fb` / `ed15f10d7311` | 1 | accepted, `5f438b69`, `f134be82` |
| S2-review: adversarial, first attempt | codex / gpt-6.2-sol | The provider that did not build the core | `task_f9806d18` / `234f9dbae0fe` | 1 | waived: the provider's filter refused the work, no result |
| S2-review: adversarial | claude / opus | Wrote none of the code; security-sensitive | `task_ba9ff5c1` / `2f7c5c6eab81` | 1 | accepted, [2 blocking, 3 important](evidence/A131_STAGE2_REVIEW.md); ledger says `waived` because its report tool failed |
| S2-fix-core: B1, B2, I1, I2, U1, M6, M7 | claude / sonnet | Wrote the code | `task_4c6580d8` / `633249d011e6` | 1 | accepted, `41be639e`..`70069f11` |
| S2-fix-codex: I3, M1, M7 | codex / gpt-6.2-sol | Wrote the code | `task_f239d8f6` / `ed15f10d7311` | 1 | accepted, `72560456` |
| S2-fix-provider: CI found a forced model provider | codex / gpt-6.2-sol | Wrote the code | `task_6ee4d23f` / `ed15f10d7311` | 1 | accepted, `b92c8353` |
| S2-research: Codex protocol facts | codex / gpt-6.2-sol | Reads its own CLI's schema; separate quota | `task_c2ce9229` / `ed15f10d7311` | 1 | accepted, `89425d0b` |
| S3-worker: contract and step 8 | codex / gpt-6.2-sol | Wrote the Codex half; separate quota | `task_7f997799` / `ed15f10d7311` | 1 | rework: 4 findings (stall code, read folder, helper env, failure reason) |
| S3-worker-fix | codex / gpt-6.2-sol | Wrote the code | `task_12815756` / `ed15f10d7311` | 1 | accepted, `c97cb0e5`, `7f7f73b5` |
| S3-gateway-1: steps 1 to 4, 7, 12, 13, 15 | claude / sonnet | The design is fixed; a large but bounded build | `task_fc5a7717` / `801e6c2310c0` | 1 | reviewed, no defect, `9a5ff120`..`8af88f5a` |
| S3-gateway-2: steps 5, 6, 9, 10, 11, 14 | claude / sonnet | Wrote gateway part 1 | `task_eed16600` / `801e6c2310c0` | 1 | accepted |
| S3-pattern: D16 | claude / sonnet | Wrote the code | `task_bf761226` / `801e6c2310c0` | 1 | accepted, `090f1780` |
| S3-review: adversarial | claude / opus | Wrote none of the code; security-sensitive | `task_6b3c9b68` / `08dcc2047086` | 1 | accepted, [1 blocking, 3 important, 5 minor](evidence/A131_STAGE3_REVIEW.md) |
| S3-fix: the nine findings | claude / sonnet | Wrote the code | `task_1f1167ce` / `801e6c2310c0` | 1 | accepted, `9b7f6294`..`0be1e4de` |
| S4-client and guide | codex / gpt-6.2-sol | Separate quota | `task_3d8406c1`, `task_9b87ce7a` | 2 | accepted, `c53f6793` |
| S4-align: client and guide with Stage 3 as merged | codex / gpt-6-luna | Small, exact specification | `task_dd263f67` / `650b354a80f9` | 1 | accepted, `408d5b74` |
| Live-fix: #484 | codex / gpt-6-luna | Small, exact specification | `task_ba0293f1` / `b256a9e0528d` | 1 | commits `74fa652a`..`69eb8ffe` good; it then looped on push checks without a report, so the ledger says `failed`. One line corrected by the Manager, `170c5585` |
| S5-app-a | codex / gpt-6-luna | Small, well-tested program | `task_747e3b9f`, `task_53de68e4` / `4f0f1aa1ac60` | 2 | accepted after four corrections; the live comparison then found a fifth defect, fixed by the Manager |
| S5-horse: restart with rollback | claude / sonnet | Remote Windows host, a mistake takes the node offline | `task_86c4f1f7`, `task_dddcdee6`, `task_aa782fda` / `4fa289d3eaf9` | 2 | accepted; the first try stopped correctly at a checkout with deleted files |
| Final assessment | claude / opus | Independent, security-sensitive | `task_417ede47` / `f05801e2962b` | 1 | accepted, [report](evidence/A131_FINAL_ASSESSMENT.md) |
| Final fixes: I1, I2, M1, M2 | claude / sonnet | The design was decided | `task_a9f4a211` / `8b1d17bc53a6` | 1 | accepted, `deeda95a`..`788b1922` |

Security-sensitive stages (2 and 3) get an independent adversarial review by a model that wrote none
of the code. Codex refuses that work, so Claude Opus does it.

## RESERVED DECISIONS (operator)

- Restarting any worker. Stages 1 and 2 have no effect on a node until its worker restarts.
- The live checks L1 to L3, about 10 small paid turns.
- Removing app A's old worker, clone and wrapper.

## SCOPE OUT

Everything under "Not now" in the issue, the agent files of #477, worker releases (#437), the
repeatable `POST /api/sessions` (#452), and caller identity for people and agents, which another
session is building on `feat/caller-identity`.

## Milestone (burndown)

- [x] Stage 1 merged, issue updated
- [x] Stage 2 merged
- [x] Stage 3 merged, issue updated
- [x] Live checks run, unproven combinations not advertised
- [x] Stage 4 merged, issue updated
- [x] Stage 5 comparison passed, issue updated
- [ ] One scheduled analysis of app A through `/api/runs`
- [ ] App A's old worker, clone and wrapper removed, after that and with the operator's approval
- [x] Final independent assessment of the whole issue, its findings fixed and live

## Closure (fill on completion)
