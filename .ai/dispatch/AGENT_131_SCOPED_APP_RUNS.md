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
| 1 | No silent model or CLI fallback | - | `feat/i475-s1-no-silent-fallbacks` | in progress |
| 2 | Access levels, enforced in three checks | 1 merged | | research started |
| 3 | Runs and app keys, shipped together | 2 merged | | |
| 4 | Python client and the guide page | 3 merged | | |
| 5 | App A moved, app B confirmed | 4 merged, live checks passed | | |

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
| W5 | Policy type, three levels, Claude and Codex translations; quota calls and runs share the Codex function | 2 | |
| W6 | Access survives session row, `_session_dispatch_payload`, `_make_session_from_payload` (whole path tested) | 2 | |
| W7 | Advertising, admission check, claim check, engine-report check | 2 | |
| W8 | `inference_runs`, three routes, schema check, limits, one retry, cleanup, 30-day retention | 3 | |
| W9 | App keys: scope, limits, hash only, revoke, local command; `MESH_SECURITY.md` updated | 3 | |
| W10 | One slot left free for people; waiting and running counts per app | 3 | |
| W11 | Python client without AI-Team imports: `run`, `wait`, typed errors | 4 | |
| W12 | Guide page "Add a workflow", including the rules for choosing access | 4 | |
| W13 | App A on `/api/runs`, one real cycle compared | 5 | |
| W14 | App A's extra worker, clone and wrapper removed (after W13, operator approval) | 5 | |
| W15 | App B's request fits: images, system prompt, schema, Codex | 5 | |
| A1 | Real option builder test fails if a tool, MCP server, settings source or sandbox level is added | 2 | |
| A2 | A worker that does not advertise a level never gets such a run, including a downgrade before claim | 2, 3 | |
| A3 | Engine reports an extra tool: `policy_not_enforced`, no output | 2, 3 | |
| A4 | Web, Telegram and agent turns cannot widen access | 2, 3 | |
| A5 | One key sent 20 times at once and again after a gateway restart gives one run | 3 | |
| A6 | Worker restart during a run gives one result or one clear failure | 3 | |
| A7 | App key: `403` on every other route (list generated from the app), `404` on another app's run | 3 | |
| A8 | Run queue full: a person's turn still starts on a two-slot node | 3 | |
| A9 | Oversized, malformed and wrong-draft requests refused before anything is stored | 3 | |
| A10 | Ordinary sessions, Managers and workers build the same engine options as before | 2 | |
| L1 | Live: `none` and `web` on Claude and Codex read no planted file and create none | after 3 | |
| L2 | Live: `read` on Claude reads inside the folder only, also through a symlink | after 3 | |
| L3 | Live: `model_used` matches the requested model | after 3 | |

## Decisions

| # | Decision | Reason |
|---|---|---|
| D1 | Accepted Claude names stay the catalog aliases. Full IDs such as `claude-sonnet-5-6` are refused, not mapped. | The issue asks for refusal with the accepted names. |
| D2 | The create check lives in `SessionService.create_session`. | Web, Telegram and capacity requests all pass through it. |
| D3 | A worker that receives a Claude model it does not know fails the turn. | The gateway already resolved the name. An older worker would replace it silently. |
| D4 | The gateway process still starts when the CLI path is missing. Only the worker stops. | It runs no sessions in production and may share an env file with the host. |
| D5 | The `read` row on Claude and the `web` row on Codex are not advertised until their live check passes. | The issue marks both as not tested. |

## Work packages

| Package | Backend / model | Why this model | Task / session | Attempts | Verdict |
|---|---|---|---|---|---|
| S1-build | claude / sonnet | Bounded fix with known seams | | | |
| S2-research: Codex protocol facts | codex / gpt-6.2-sol | Reads its own CLI's schema; separate quota | | | |

Security-sensitive stages (2 and 3) get an independent adversarial review on the other provider than
the one that built them.

## RESERVED DECISIONS (operator)

- Restarting any worker. Stages 1 and 2 have no effect on a node until its worker restarts.
- The live checks L1 to L3, about 10 small paid turns.
- Removing app A's old worker, clone and wrapper.

## SCOPE OUT

Everything under "Not now" in the issue, the agent files of #477, worker releases (#437), the
repeatable `POST /api/sessions` (#452), and caller identity for people and agents, which another
session is building on `feat/caller-identity`.

## Milestone (burndown)

- [ ] Stage 1 merged, issue updated
- [ ] Stage 2 merged, issue updated
- [ ] Stage 3 merged, issue updated
- [ ] Live checks run, unproven combinations not advertised
- [ ] Stage 4 merged, issue updated
- [ ] Stage 5 comparison passed, old worker removed with approval, issue updated
- [ ] Final independent assessment of the whole issue

## Closure (fill on completion)
