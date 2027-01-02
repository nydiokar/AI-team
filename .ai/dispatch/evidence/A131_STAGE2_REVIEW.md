# A131 Stage 2: adversarial review

Parent packet: [A131](../AGENT_131_SCOPED_APP_RUNS.md). Reviewed: `git diff origin/main...HEAD` at
`f134be82`, on 2027-01-02. No source file was changed.

## Result

No app input, tool call, later turn or worker race that I tried gave a restricted session more than
its level. Two findings meet the definition of blocking. Each needs a special condition: an operator
script, or a CLI that stops sending `init`.

| # | Severity | Finding | Proof |
|---|---|---|---|
| [B1](#b1) | blocking | `seed_db_from_json.py` restores a restricted session without its level | reproduced |
| [B2](#b2) | blocking | Output discarded as `policy_not_enforced` on Claude is back in the model's context on the next turn | reproduced, with the missing `init` simulated |
| [I1](#i1) | important | Variables in the worker's environment can add hooks and tools to a restricted CLI, and the `init` check passes | reproduced |
| [I2](#i2) | important | The blanked list names the wrong Telegram variable and misses other secrets | reproduced |
| [I3](#i3) | important | One slow Codex startup call ends a confined turn for good, as `policy_not_enforced` | reproduced |
| M1-M7 | minor | [Listed below](#minor) | mixed |
| U1-U5 | unproven | [Listed below](#unproven) | - |

## How it was tested

The production drivers ran against the real engines, with a scripted "model" on loopback:

- **Claude:** `ClaudeSDKClientDriver`, SDK 0.2.205, bundled CLI 2.1.358. A local HTTP server answered
  `/v1/messages` with the tool calls I chose, and recorded each request.
- **Codex:** `CodexBackend`, CLI 0.180.0, my own app-server process, a temporary `CODEX_HOME`, and a
  local `/v1/responses` server.
- Both used an emptied environment, a temporary HOME, a dummy key and a proxy to a closed port.
  No model call was made.

An ordinary session ran in the same fixture as a positive control for the configuration and Codex
tool tests. It loaded the planted files and wrote files, so the refusals below mean something.

One exception: my first run of the B1 script imported `config`, which loaded the main checkout's
`.env` into that process. Nothing was printed or contacted, and the database path was a temporary
file. Every later reproduction used the emptied environment.

## Blocking

### B1

**The JSON seed script drops the access level.**

- **Where:** `scripts/seed_db_from_json.py:190-211` (`_DictSession` copies no `access`), together with
  `src/control/db.py:2333` (`getattr(session, "access", None)` reads a missing attribute as "ordinary").
- **Sequence:** a session with level `none` exists and its JSON mirror says `"access": "none"`. The
  database is lost or recreated. The operator runs the script, which its header calls the way to
  backfill and "safe to re-run".
- **Wrong result:** the row has no level. Claim and worker both treat the session as ordinary, so its
  next turn has full access. The script has no effect on rows that already exist.

```text
mirror access: none
row after seed: access = None status idle
claim: (False, None)   worker refusal: None
```

- **Fix:** copy `access` and `access_read_root` in `_DictSession`. Also read both as plain attributes in
  `upsert_session`, so that an object without them raises instead of becoming ordinary.

### B2

**A refused Claude turn returns through the resumed conversation.**

- **Where:** `src/backends/claude_driver.py:2744-2775`. `_stop_for_violation` (line 1164) closes the
  process. The next turn finds a closed process and starts a new one with
  `resume=existing.backend_session_id`.
- **Sequence:** turn 1 is fine. Turn 2 sends a reply without a checked `init`, so the driver refuses it
  and kills the CLI. The CLI had already saved the reply in its transcript. Turn 3 resumes it.
- **Wrong result:** turn 3 succeeds, and its request contains the discarded text. The model can repeat it.
- **What was simulated:** I hid the `init` of turn 2 from the check. The CLI, its transcript and the
  resume were real. A CLI that sends `init` only once per process would do this on every second turn.

```text
turn 2 False '' ['policy_not_enforced: a reply arrived before a checked init message']
turn 3 True 'THREE'
turn 3 context: ... {"role":"user","content":"SECOND-PROMPT"},
                    {"role":"assistant","content":[{"type":"text","text":"DISCARDED-OUTPUT"}]}, ...
```

- **Limits:** when `init` itself showed the violation, the kill came before the request was sent, in
  4 of 4 trials, and nothing came back. A Stage 3 run has one turn, so apps cannot reach this. Restricted
  sessions with several turns can.
- **Fix:** in `_get_or_create`, when `existing.policy_violation` is set, raise `PolicyNotEnforcedError`
  instead of respawning. The session then needs to be replaced, as on Codex.

## Important

### I1

**The worker's environment can widen a restricted CLI without being noticed.**

- **Where:** `src/backends/claude_access.py:52-63` (`restricted_env` only blanks a list) and `:225-243`
  (`init_violation` ignores `plugins`). The SDK passes the whole worker environment to the CLI.
- **Input:** level `none`, with one of these set for the worker:

| Variable | Observed in the `none` session |
|---|---|
| `CLAUDE_CODE_PLUGIN_DIRS=<dir>` | The plugin's `SessionStart` and `UserPromptSubmit` shell hooks ran. `init` listed the plugin, and the check passed. |
| `CLAUDE_CODE_EXTRA_BODY={"tools":[...]}` | The API request carried the extra tool. `init` reported `tools: []`, and the check passed. |

```text
as built    True | hooks fired ['plugin-hook', 'plugin-ups'] | extra tools in request [web_search]
allow list  True | hooks fired []                            | extra tools in request []
```

- **Reach:** only someone who sets the worker's environment can cause this. Neither variable appears in
  the worker environment I checked. It matters because the packet says check 3 notices widening.
- **Fix:** use an allow list. Blank every inherited name except those the CLI needs (`PATH`, `HOME`,
  `CLAUDE_CONFIG_DIR`, the Claude credential and base URL, proxy, locale and temp variables, and the
  Windows system variables). The second output line is that fix, tried in the harness. The Windows names
  were not tested. As a second barrier, refuse an `init` plugin whose `path` is not `builtin`; the CLI
  always lists several built-in ones, so an empty list cannot be required.

### I2

**The blanked list misses real secrets.**

- **Where:** `src/backends/claude_access.py:38-49`.
- **Input:** a worker whose environment holds the variables of `.env.example`, which is the case here
  because the worker loads that file into its own environment.
- **Wrong result:** `TELEGRAM_BOT_TOKEN` is blanked, but nothing in the project uses that name. The real
  one is `GATEWAY_TELEGRAM_BOT_TOKEN`, and it reaches the CLI.

```text
canary reached CLI: CLAUDE_QUOTA_PRINCIPAL_KEY, GATEWAY_TELEGRAM_BOT_TOKEN,
                    SESSION_METADATA_API_KEY, VAPID_PRIVATE_KEY
```

- **Can a restricted session read them?** Not by any route I found. `none` and `web` have no tool that
  reads the environment, and `read` refuses `/proc/self/environ`. The blanking is a second barrier, and
  for these names it is missing.
- **Fix:** the allow list of I1 closes this too. Adding names to the current list would need repeating
  for every new secret.

### I3

**A slow Codex startup call is reported as broken confinement and is not retried.**

- **Where:** `src/backends/codex_app_server.py:425` and `:464` turn every `CodexProtocolError`, including
  `CodexRPCTimeout`, into `CodexPolicyError`. `src/backends/codex_native.py:1679` returns that before
  `_managed_failure` can classify it.
- **Input:** `thread/start` (30 s limit) or `mcpServerStatus/list` (5 s limit) times out once.
- **Wrong result:** the turn fails for good. The same timeout on an ordinary turn goes back to the queue,
  because nothing was submitted.

```text
none  mcpServerStatus/list times out  -> policy_not_enforced ['codex_confined_mcp_unverified']
none  thread/start times out          -> policy_not_enforced ['codex_confined_start_unavailable']
None  thread/start times out          -> managed_conflict ['not_submitted: ...']     (requeued)
quota mcpServerStatus/list times out  -> {'ok': False, 'quiet': True, 'error': 'policy_not_enforced'}
```

- **Effect:** it fails safe. But `policy_not_enforced` should mean that confinement failed, and under load
  it will also mean "slow". The quota call changed in the same way.
- **Fix:** let `CodexRPCTimeout` and `codex_rpc_capacity_exceeded` pass through both handlers unchanged,
  after unloading the thread. Nothing was submitted, so the existing requeue path applies.

## Minor

| # | Finding | Where | Proof |
|---|---|---|---|
| M1 | If Codex refuses `turn/start` ("Server overloaded"), sending the turn again gives `codex_confined_thread_cannot_resume`, because the unused thread was already recorded. An ordinary session succeeds on the second try. | `codex_native.py:1390` | reproduced |
| M2 | `read` returns a file that is a hard link to a file outside the folder. The session cannot create links, so the folder's owner must have done it. Name it in the guide. | `claude_access.py:_path_refusal` | reproduced |
| M3 | Hooks from `/etc/claude-code/managed-settings.json` run in a restricted session and receive its prompt on stdin. `init` does not show them. The packet already names this; it is now confirmed. Managed MCP servers are safe: the CLI refuses to start. | CLI behaviour | reproduced in a private mount namespace |
| M4 | The worktree snapshot is skipped because git can run the folder's own programs, but the `git_status` inspection of the same folder still runs them (`core.fsmonitor`). A person must open that view. Ordinary sessions have the same issue. | `inspect_ops.py:92` | reproduced |
| M5 | Prompts and discarded output stay in the CLI's transcript files. Stage 3 promises deletion after 30 days, so it must cover them. `--no-session-persistence` exists and suits one-turn runs. | `claude_driver.py:_restricted_sdk_options` | reproduced |
| M6 | Two writers can make a restricted session a Case Manager in the database; only `set_session_case` has the guard. The level stays, and the driver ignores the role. | `db.py:9233`, `:13056` | read only |
| M7 | Each Codex quota call leaves a permanent `confined:quota-<id>` row, and `_access_levels` keeps one entry per restricted Claude session until the worker restarts. | `codex_ownership.py:136`, `claude_driver.py:2716` | row seen; second part read only |

## Unproven

| # | Question | What would prove it |
|---|---|---|
| U1 | Managed settings with `disableAllHooks` or `allowManagedHooksOnly` may switch off the `read` path hook, which leaves only the CLI's own folder boundary. I prepared this test, but running it was not permitted. | Run the `read` calls below with each setting in `/etc/claude-code`, in a container. Until then, refuse `read` on a host where that directory exists. It does not exist here. |
| U2 | How the Windows CLI converts paths. The project's rule refused every outside path in a string-level simulation with `ntpath`, without a Windows file system. | The `read` calls below on the Windows worker. Do not offer `read` there before that. |
| U3 | A symlink swapped between the hook's check and the CLI's open. It needs another process that writes to the folder at that moment. | A loop that swaps the link during repeated reads. |
| U4 | An old Codex CLI that ignores `isolatedDynamicTools`. Only the project's tests with a fake server cover it. | The startup check against an older binary. |
| U5 | Behaviour with a real model and the real providers, including `WebSearch` results. | The live checks L1 to L3. |

## What held

### 1. Losing the level

| Check | How |
|---|---|
| Row, JSON mirror, projection, dispatch payload and worker rebuild keep the level, and `""` is refused rather than read as ordinary | Read each writer and builder of `Session`; ran `tests/test_access_levels.py` |
| A save, a pending-change replay and a worker result cannot change the level | Read `write_session`, `_changes_of`, `_merge` and the column list of the result writer |
| Payload without the level, with another level, or with a level that the row lacks | `claim_turn` on a real database: each turn withdrawn, `access_unavailable` |
| A changed or missing level on a later turn (`None`, `""`, another level) | Real Claude driver: `policy_not_enforced` each time |
| Codex payload without the level, also after a backend restart | Real app-server: `codex_confined_access_changed` |

### 2. Races

All run against `claim_turn` and `start_turn` on a real database.

| Sequence | Result |
|---|---|
| The worker registers again without levels before the claim | withdrawn |
| An old worker replaces it under the same name and claims | withdrawn |
| The replaced worker claims, or a claim has no incarnation or a wrong one | refused |
| Repeated claim | new token; the old token cannot start |
| Repeated claim after a downgrade | withdrawn |
| Replaced between claim and start | start refused |
| Row for another backend, or a malformed advertisement | withdrawn |

An old gateway with a new worker ignores the level. The packet already lists that as a rollback rule.

### 3. Widening

| Check | How |
|---|---|
| Role, Case capability, sender tool and effort change handed to a restricted Claude session | Real CLI: still `--tools=` with no `--mcp-config` |
| Compaction, including `/compact` and `/cost` as prompt text | Real CLI: delivered as plain text |
| Continuing a restricted session under another level | Read all callers of `create_session`: web, Telegram, Manager, respawn and capacity use the one check |
| Scheduler, heartbeat and recovery | Read: they admit ordinary queue turns or write rows without a session. Protocol 0 session execution is refused in `claim_task`. |

### 4. The `read` path rule

56 tool calls through the real CLI and hook. Apart from M2, no outside content came back.

- **Read:** absolute, relative and `..` paths, file and folder symlinks, `~`, `$HOME`, `file://`, `%2e%2e`, a
  Unicode dot, `/proc/self/environ`, `/dev/stdin`, 4,500 and 5,000 characters, an extra parameter, and a pipe.
- **Grep and Glob:** outside paths, symlinked folders, braces (`{.,.}./`), character classes (`[.][.]/`),
  option injection through `glob`, `type`, `-A`, `-C` and `context`, and `--follow` through
  `RIPGREP_CONFIG_PATH`. The search did not follow symlinks inside the folder.
- Grep and Glob appear in `init`, so the level works on this CLI. This settles one point that the packet
  lists as open.

### 5. The `init` check and other output routes

| Check | How |
|---|---|
| `init` arrives on every turn, also after a resume | Real CLI, several turns |
| A second prompt while one runs | Refused as busy, with native-next input off and on |
| Other tools called at `none` and `web`: Read, Bash, WebFetch, Task, Skill, SendMessage | Real CLI: "No such tool available" |
| A refused turn returns no text, transcript or native ID | Inspected the result object |
| Unrequested replies are dropped; activity events carry only tool names | Read the reader loop and dispatch |

### 6. What the engine inherits

- User, project and local settings, hooks, skills, agents, commands, rules, output style, `CLAUDE.md`,
  `AGENTS.md`, `.mcp.json`, user MCP servers, key helper, memory and a git `fsmonitor` were planted in HOME
  and in the folder. At all three levels none ran and none reached the prompt. The ordinary session
  loaded nearly all of them.
- `@/path` in the prompt attached nothing.

### 7. Codex

| Check | How |
|---|---|
| A confined turn advertises no tools, home `AGENTS.md`, skills or MCP servers | Recorded request. The ordinary thread advertised 14 tool entries. |
| Ten tool calls by the model, two of them with a namespace: shell, patch, image, plan and agent tools | "unsupported call", no file created. Three of the same calls wrote files on the ordinary thread. |
| A web search item after partial text | Turn refused, no partial text anywhere in the result |
| The same violation while an ordinary turn runs on the shared app-server | The ordinary turn finished, same process |
| Second turn, `web`, `read`, unreadable level, no model | Refused |
| Quota call | Succeeds with one request; only its timeout result changed (I3) |
| This host's managed Codex hook matches only shell and patch calls | Read `/etc/codex/requirements.toml`; it does not fire in a confined turn |

D8 says the isolation had only been checked at thread start. It has now also held during a turn, against a
scripted model. The live check is still needed.

### 8. Ordinary sessions

- The ordinary Claude and Codex sessions above behaved as expected, and their request pins pass.
- Passed: `test_access_levels`, `test_codex_native`, `test_codex_app_server`, `test_codex_managed_turns`,
  `test_codex_ownership`, `test_codex_managed_carrier_integration`, `test_worker_quota_observation`,
  `test_quota_scheduler`, `test_turn_queue_stage8a`, `test_claude_driver`,
  `test_claude_driver_manager_tools`, `test_worker_managed_turns_default`, `test_session_service`,
  `test_session_service_lifecycle`.
- Not run: the web and Telegram routes end to end. They were read, and their admission step is shared.
