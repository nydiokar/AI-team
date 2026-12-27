# OpenCode v2 migration audit — gateway/task-server integration

**Initial audit:** 2026-11-26 · **Rechecked:** 2026-11-30 against `60c6fff`
**Role:** durable reference doctrine for the OpenCode refactor. It is not a live status
surface; current work lives in `.ai/CONTEXT.md` and `.ai/dispatch/`.

## Executive summary

The current `opencode-server` adapter is a **V1-era HTTP client**. V2 is not a URI-prefix
rename: it removes the unprefixed routes the adapter uses, changes authentication,
replaces the prompt/ack contract, removes the assistant `parentID` that the gateway's
managed-turn attribution depends on, and renames almost every SSE event the activity
and telemetry reader recognizes. A V2 `serve` started the way the adapter starts it
answers `401` on unauthenticated `/api/info`. The legacy health path is absent from
the V2 API. The managed service returned an HTML UI shell with status 200 for that
path, so an HTTP 200 alone is insufficient.

V2 prompt admission has native identity. V2 reply ownership still requires proof,
including across foreign writers, stream loss and compaction. The migration cannot
be enabled until the existing carrier can enforce that proof. A118 owns incident #298.

---

## 1. Evidence base and limits

Verified here:

- Official migration doc: <https://opencode.ai/docs/migrate-v1/> (read 2026-11-26).
- Official V2 API/OpenAPI: <https://opencode.ai/docs/api>, <https://opencode.ai/docs/openapi.json>.
- V1 contract: `anomalyco/opencode` tag `v1.18.32`, `packages/sdk/openapi.json`
  (the version the current adapter code says it mirrored).
- Local CLI: PATH resolves `/usr/local/bin/opencode` (1.18.32) in the audit shell.
  `~/.opencode/bin/opencode` and the managed service both report 2.4.2.
  V2 `serve --help` exposes `--hostname`, `--port`, `--service`, `--stdio`.
  The worker resolves its own PATH via `shutil.which`; the shell result does not
  establish the worker's runtime version.
- Local V2 probes (read-only, no model calls):
  - managed background service `/api/info`: `401` without Basic auth, `200` with
    username `opencode` and the configured password.
  - freshly spawned `opencode serve --hostname 127.0.0.1 --port <free>`: `401` with no
    auth and `401` with the *background service's* password; stderr prints a separate
    generated server password. Setting `OPENCODE_PASSWORD=<test>` makes the same probe
    `401` without auth and `200` with `opencode:<test>`.
  - `opencode api get /api/config` shows the host's V1 `mcp` block normalized to
    `mcp.servers`; V1 config files are still read (no repo `opencode.json` exists).
- Repo map: `src/backends/opencode.py` is the only live OpenCode backend; the CLI
  backend is retired (`src/backends/registry.py`, A102 R3).

Not verified, and not claimed:

- The incident runtime for session `a5940c108ba8` / task `task_f0cd17ef`, or the
  OpenCode version on the worker that produced it. A118 owns that evidence gap.
- Any paid model turn, real completion, or live e2e. Real e2e is opt-in only
  (`AI_TEAM_ALLOW_OPENCODE_E2E=1 pytest --run-e2e`) and is out of scope here.
- Production worker binary selection, V2 data/store continuity, and managed
  service behavior under worker launch conditions.
- End-to-end persisted-result → UI projection for V2 message shapes.

---

## 2. Breaking changes that hit this integration

### 2.1 Routes: unprefixed V1 routes are gone

`v1.18.32` exposes both unprefixed and `/api/`-prefixed routes. V2 serves the relevant
public operations under `/api/`. The adapter currently calls
the unprefixed family exclusively. V2 still exposes other non-API paths, including
browser authentication and the web UI.

| Adapter call (`src/backends/opencode.py`) | V2 route | Notes |
|---|---|---|
| `GET /global/health` (`:1469`) | `GET /api/info` | V2 has no JSON health operation at `/global/health`. `/api/info` still requires Basic auth. |
| `POST /session` (`:620`) | `POST /api/session` | V2 accepts `id`, `parentID`, `location`, `metadata`, `permissions` and `Model.Ref` (`id`, `providerID`, optional `variant`). Returns `{data: Session.Info}`. Location defaults to the server cwd and is ignored for a child. |
| `POST /session/{id}/prompt_async` (`:805`) | `POST /api/session/{id}/prompt` | Contract changed, see §2.3. |
| `GET /session/{id}/message?limit=N` (`:854`, `:890`, `:957`) | `GET /api/session/{id}/message` | Response is `{data, cursor}`; each item is a `Session.Message.Info`, not `{info, parts}`. |
| `GET /session/{id}/message/{id}` (`:937`) | same under `/api/` | Returns `{data: Session.Message.Info}`. Pending items are visible via `GET /api/session/{sessionID}/inbox`; history alone cannot prove absence. |
| `POST /session/{id}/abort` (`:974`, `:1551`) | `POST /api/session/{id}/interrupt` | Optional `resume=true\|false` controls subsequent pending work. Returns `SessionInterruptResponse` with `interrupted`. |
| `GET /session/status` (`:927`) | no direct route | Inspect `GET /api/session/{id}` (`time.busy`/`time.idle`, `outcome`) and `SessionStatusUpdated` events; `POST /api/experimental/session/{id}/wait` is available but experimental. |
| `GET /config/providers` (`:879`) | `GET /api/provider` | V2 response is `{location, data}`. |
| `POST /session/{id}/summarize` (`:905`) | `POST /api/session/{id}/compact` | Body is `{id?, delivery?}`, response is `{data: Session.Inbox.Compaction}`. The operation queues work; the ack is not a summary. |
| `DELETE /session/{id}` (`:412`) | same under `/api/` | — |
| `GET /event` SSE (`:1127`) | `GET /api/event` | Event names changed, see §2.5. |

**Impact:** every HTTP path in the adapter is stale. A route-prefix-only patch would still
fail on auth, payload, response shape, and event names.

### 2.2 Authentication: V2 is always authenticated

V1 allowed a local unauthenticated `serve`; the adapter sends no `Authorization` header
and deliberately skips an `auth.json` pre-flight (`:1387-1391`). V2 servers use HTTP
Basic with the fixed username `opencode`; `OPENCODE_PASSWORD` (or legacy
`OPENCODE_SERVER_PASSWORD`) sets the password, `OPENCODE_SERVER_USERNAME` is ignored.
A standalone `serve` generates a password and prints it to stderr — which this adapter
captures into a pipe and never drains until process death.

**Impact:** current readiness probe cannot pass on V2; all subsequent calls fail before
any turn is submitted. Any migration must own password generation/injection without
writing it to logs, argv, DB, or the dashboard, and must add Basic auth to HTTP *and*
SSE requests.

### 2.3 Prompt/ack contract changed

| V1 `prompt_async` body | V2 `prompt` body |
|---|---|
| `parts: [{type:"text", text}]`, required | `text: string`, required |
| `messageID` (client-chosen id) | `id` (native idempotency key) |
| `model`, `agent`, `system`, `tools`, `variant`, `noReply` | `files`, `agents`, `skills`, `metadata`, `delivery: steer\|queue`, `resume: false` |
| `204 No Content` | `200 {data: Session.Inbox.User}` |

V2 semantics matter for the gateway's retry/fencing logic:

- Re-sending the same `id` in the same session returns the original item; reusing it in
  another session or for a different item **kind** returns `409`. The original
  item is returned even if the retry body differs. Verify its identity and lineage.
- `metadata` is stored on the message and is opaque to the model — a native home for
  gateway `turn_uuid`, session/task identity, and ownership version.
- `resume:false` admits the item to the inbox without starting the agent.
- `delivery` defaults to `steer`; `queue` waits for the current work to finish and then
  delivers one item at a time. This is a native alternative to the current
  "busy/unknown ⇒ pre-submit `OwnershipConflictError`" policy, but it changes turn
  ownership and must not be enabled silently.

### 2.4 Correlation: assistant `parentID` is gone

V1 assistant messages required `parentID` (verified in the v1.18.32 schema); the
gateway derives a deterministic `msg_…` id from the carrier's `turn_uuid` and accepts
only a terminal assistant message whose `parentID` equals it
(`managed_message_id` at `:225-238`, `_find_correlated_response` at `:1232-1255`).

V2 `Session.Message.Assistant` has no `parentID`; it carries `id`, `metadata`, `type`,
`agent`, `model`, `content`, `finish`, `native`, `cost`, `tokens`, `error`, `retry`, and
timestamps. Assistant text is in `content[{type:"text", text}]`, not `parts[]`.

**Impact:** the current attribution key cannot survive the protocol change. This is a
separate, stronger break than A118's known compaction-continuation defect: the field
the current code reads does not exist in V2 at all. The replacement must be designed
and reviewed, not inferred:

- `session.inbox.delivered.data` has `sessionID` and `inboxID`.
- `session.execution.succeeded.data` has only `sessionID`. `session.step.ended.data`
  has `assistantMessageID`; `session.message.content.updated.data` has `messageID`.
  Neither contains the input ID. User-written metadata is not documented as
  propagating to assistant output. A shared session can deliver steering input mid-run.
- `/api/event` is volatile. The experimental per-session log can replay durable
  aggregate sequence numbers and signal a `log.synced` watermark. That helps
  detect missing events but does not add the missing join key. Carrying an inbox ID
  forward to the next assistant step would still be proximity attribution.

### 2.5 Events: the current SSE reader will see almost nothing

The adapter uses V1 `properties` payloads for `session.status`,
`message.part.updated`, `session.idle`, `permission.asked`, and `session.error`
(`:1173-1208`). V2 `V2EventEncoded` uses a `data` envelope and typed SSE records.
`permission.asked`, `session.status`, and `session.idle` still exist in the schema.
The unchanged names do not make the V1 parser compatible.

- `message.part.updated`, `session.error`, `message.updated`, `message.part.delta`,
  `file.edited`, and `command.executed` are absent from the OpenAPI event types.
- Replacements include `session.tool.called|input.*|progress|success|failed`,
  `session.step.started|first-token|streamed|ended|failed`, `session.text.*`,
  `session.reasoning.*`, `session.execution.started|succeeded|failed|interrupted`,
  `session.inbox.enqueued|delivered|cancelled|delivery.changed`,
  `session.message.content.updated`, `session.usage.recorded\|updated`, and
  `session.compaction.started|ended|failed`.

**Impact:** the V1 parser misses V2 activity and telemetry, so a working turn can
hit the carrier's stall limit. The V2 `types` selector and `V2Event` union differ.
`session.message.content.updated` and `session.usage.recorded` are in
`Session.Event.Durable`, outside the public `V2Event` union. The managed 2.4.2
service emitted data-only SSE frames for both `server.connected` and the
per-session `log.synced` watermark.

### 2.6 Configuration and default behavior

- V1 `opencode.json(c)` files and `.opencode/` definitions remain readable; conversion
  to native V2 shape is optional. Do not rewrite host config from the gateway.
- Native V2 renames: `permission`→ordered `permissions`; `bash`→`shell`, `task`→`subagent`,
  `write`/`patch`→`edit`; `agent`/`mode`→`agents`; `prompt`→`system`; `snapshot`→`snapshots`;
  `attachment`→`media`; `mcp`→`mcp.servers`; `plugin`→`plugins`; `command`→`commands`;
  `reference`→`references`; `provider`→`providers`; `npm`→`package`; `api`→`settings.baseURL`;
  model `id`→`modelID`; compaction `preserve_recent_tokens`/`reserved`→`keep.tokens`/`buffer`.
- V2 groups MCP under `mcp.servers`, inverts `enabled` to `disabled`, and splits timeouts.
  The host's existing V1 `mcp` block was normalized on load; `scripts/setup_mcp.py` still
  writes the compatible V1 shape.
- V1 plugin implementations do not run in V2; this repo uses MCP, not plugins, so no
  plugin port is currently required.
- V2 does not ask before `external_directory`; add an explicit `ask` permission rule to
  preserve V1 behavior if that matters for a workspace.
- Todos are off unless `experimental.todo`; LSP config is accepted but not run.
- Terminal `tui.json(c)` → global `cli.json`; the host already has `cli.json`. No repo
  file needs this migration.

### 2.7 Generated clients

V2 ships `@opencode/client` (network) and `@opencode/sdk` (embedded, no listener), with
types generated from the same OpenAPI contract. The gateway is Python and currently
hand-rolls `urllib` HTTP/SSE plus 8 MiB / 256 KiB caps. A Node sidecar would remove
schema drift but add a process boundary and new resource/secret surface; defer it until
the Python adapter's contract tests prove drift is a recurring cost.

---

## 3. Current workarounds and fallacies the refactor must retire or re-justify

| Current assumption | Why it was reasonable | Why V2 breaks it |
|---|---|---|
| Module docstring: `POST /session/{id}/message` is blocking send+receive (`:6`) | V1 had that route; A102 later moved live code to `prompt_async` | Stale even on V1; V2 removes the blocking route. Delete the claim. |
| Deterministic `msg_` id mirrors V1 `Identifier`; attribution via assistant `parentID` (`:225-238`, `:1232`) | V1 assistant messages required `parentID` | V2 assistant schema has no `parentID`; native idempotency moved to prompt `id` + `metadata`. |
| No auth pre-flight because `auth.json` is an unreliable logout signal (`:1387-1391`) | Avoided false negatives in V1 | V2 auth is the Basic service password; no auth means 401 before any prompt. |
| Event stream is advisory; status + history are authority (`:1201-1207`) | Still sound in principle | The status/history *shapes* changed and all recognized event names vanished. Reconciliation must be rewritten, not merely kept. |
| Session-wide `abort` is safe only while our latest user message is running (`:952-981`) | V1 had a latest-user-message hint and `parentID` | V2 inbox messages have no assistant parent link; "latest user" is no longer exclusive ownership. Use native id/metadata/inbox provenance or keep fail-closed. |
| `prompt_async` returns 204; a lost ack is reconciled by polling for the message id (`:797-824`) | V1 contract | V2 returns the admitted inbox item; id reuse is a native `409`. Reconcile with native semantics. |
| Compaction via `POST /summarize` with provider/model and pre-snapshot ids (`:869-920`) | V1 contract plus A118's known compaction gap | V2 `compact` takes `{id?, delivery?}`. A118's structural defect is independent and must be resolved by its own reviewed ownership contract. |
| One unauthenticated server per repo dir, max 8 slots (`:1415-1489`) | V1 loopback service | V2 still permits standalone `serve`, but requires password; if the managed service is adopted instead, re-certify slot/FD/memory bounds and shared-service isolation. |
| No per-session MCP (`:494-496`) | OpenCode config is per process/directory | Configuration is still shared, but 2.6.7 stamps every MCP call with the native session ID. `src/backends/opencode_mesh.py` resolves that to the active managed turn and keeps the credential in worker memory. 2.6.7 also always offers built-in tools that prompt, stop, move or schedule work in any session on the server, so the adapter denies them on every session it runs. |
| `OPENCODE_SERVER_ENABLED=false` in `.env.example` | Legacy flag | Dead since A102; remove from examples/docs when touching config. |

---

## 4. V2 capabilities this integration is not using (adopt / defer)

| Capability | Evidence | Why it matters here | Recommendation |
|---|---|---|---|
| Prompt `id` idempotency + `409` on reuse | V2 prompt schema | Replaces hand-rolled deterministic-id reconciliation; duplicate admission is prevented while the native store retains the item | **Adopt** as the primary submission identity, with gateway `turn_uuid` also in `metadata`. |
| Opaque `metadata` on prompt/user message/session | V2 prompt + `Session.Message.User` | Carries ownership/task lineage without relying on message genealogy | **Adopt**; define a versioned key namespace and never expose secrets there. |
| `delivery: steer\|queue`, `resume:false` | V2 prompt schema | Native backpressure and deferred admission | Ordinary managed input uses `queue` after the carrier verifies idle and an empty inbox. Recovery can wake the sole owned pending item by changing delivery on the same ID. Deferred admission remains outside the normal turn path. |
| `session.inbox.*` events | V2 OpenAPI | Identifies delivery for the ID we submitted | The SSE reader accepts owned delivery as a progress hint using `inboxID`. The admitted item and durable history determine recovery and completion. |
| `session.execution.*`, `session.step.*`, `session.text.*`, `session.tool.*` | V2 OpenAPI | Restores progress, activity and tool telemetry | The reader filters by native session and event family. Activity uses registered labels and excludes tool inputs. Completion comes from committed history. |
| `session.usage.recorded\|updated`, assistant `tokens`/`cost` | V2 OpenAPI | Carries available model usage | Final usage comes from owned assistant or compaction records. SSE usage remains advisory and contributes no duplicate totals. Missing fields remain unavailable. |
| `/api/experimental/session/{id}/wait` (204) | V2 OpenAPI | Could replace 1s poll + idle grace loops | **Defer**: experimental, 204 has no payload, must be proven against retry/compaction. |
| `/api/session/{id}/interrupt?resume=true\|false` | V2 OpenAPI | More controlled cancellation than old abort | Send `resume=false` only after proving the running interval belongs to the claim. An ambiguous interval keeps cancellation held. |
| Session `parentID` + automatic `<background-result kind="subagent">` to parent | V2 session create schema | Native child-session result delivery | **Do not adopt for gateway mesh delegation** in this refactor; gateway workers/tasks remain the ownership layer. Evaluate separately. |
| `fork`, `revert`, `diff`, `synthetic`, `inbox` routes | V2 OpenAPI | Native checkpoints/recovery/visibility | **Evaluate** the read-only inbox for ack reconciliation. **Defer** mutations and other recovery APIs. |
| `@opencode/client` / `@opencode/sdk` | V2 docs | Generated contract, fewer parser bugs | **Defer** a Node sidecar; revisit only if contract drift is proven recurring. |
| Native V2 compaction `keep.tokens`/`buffer`, `snapshots` | Migration doc | Config-level retention control | **Evaluate** with A118, not as a workaround for correlation. |
| V2 plugin API (`id` + `setup(ctx)`) | Plugin migration guide | Only relevant if custom hooks/tools are added | **Not needed** today; MCP is unchanged and V1 plugin code must not be assumed portable. |

---

### Decision ownership

| Decision | Owner | Disposition and evidence |
|---|---|---|
| R1 submission and result identity | OpenCode adapter and A118 | Adopt `Session.Message.ID` and versioned, non-secret inbox metadata for admission. Reject proximity, synthetic markers and session-level success as proof of reply ownership. The delivered, step and execution schemas expose distinct keys. Activation requires durable causal provenance or an enforceable, independently reviewed exclusive-writer contract. |
| R2 inbox policy | Carrier | Preserve one admitted gateway turn per session. Check an empty inbox and the same history head around admission, queue the exact input, and reject competing writers after admission. Paused admission remains outside the normal turn path. |
| R3 auth and process | OpenCode adapter / worker operations | Prefer private per-worker servers with generated credentials in memory and loopback-only listeners. Use authenticated JSON readiness and HTTP/SSE requests. A managed-service cutover requires a separate decision on store migration, writer isolation and process/FD bounds. |
| R4 optional APIs | Adapter and carrier | Defer wait, session-wide interruption, fork/revert, native child-session delegation and a Node sidecar. Read-only inbox/log APIs deserve evaluation for reconciliation. Keep cancellation fail-closed when ownership is unknown; session-wide `resume` control is not fencing. |
| R5 incident and release | A118 / worker operations | V1 structural findings and V2 schema analysis do not identify the reported incident's runtime. V2 promotion requires independent ownership review, a version- and store-specific migration rehearsal, and observed carrier-to-transcript results. |

---

## 5. Migration sequencing and gates

| V2 seam | Current adapter boundary | Existing carrier or result boundary | Evidence |
|---|---|---|---|
| Basic auth, typed `ServerInfo`, per-location config | `_ensure_server`, `_http`, `_read_activity_events` | Keep worker-owned process identity and bounded server slots | V2.4.2 GETs verified. Runtime process and secret wiring unmodified. |
| `Session.Info`, native ID, model/agent selectors | `_managed_create_native`, `_managed_native_session`, `_session_model` | Session affinity and write-ahead native ID | Shapes reviewed. V2 resume and V1 native-store migration unverified. |
| Prompt admission `Session.Inbox.User`; pending inbox and history | `_submit`, `_message_exists`, `_managed_presubmit` | Existing non-blocking admission, `OwnershipConflictError` and `RecoveryRequiredError` | Wire fixtures cover duplicate IDs and 409. Ack loss against the native service unverified. |
| Session events, work progress and permission state | `_read_activity_events`, `_native_status` | `TurnControl.touch()`, carrier stall/hard cap, activity labels | Wire shapes validated offline. Stream loss, layout, filtering and permission latency during a native turn need proof. |
| Assistant reply, errors and usage | `_await_reply`, `_find_correlated_response`, `_managed_outcome`, `_emit_usage` | `ExecutionResult`, persisted transcript and quota/usage events | Reply provenance gate remains. Usage-delta semantics and persistence need end-to-end proof; cumulative session usage must not be counted as per-turn costs. |
| Compact, interrupt, hold and late capture | `_managed_compaction_body`, `_abort_if_ours`, `_entry_in_flight`, `_capture_late` | Fenced turn queue and worker `_capture_late_managed_result` | Wire shapes validated offline. Recovery under compaction, timeout, reconnect, and restart still needs native and persisted-result proof. |

Sequence the runtime migration after the ownership gate. Establish native ID and
version/store continuity first, then implement a single protocol boundary under
the existing backend operations. Validate the carrier through persisted results
and adversarial late-capture/cancellation tests before worker activation. Retire
V1 only after a drained rollout and natural acceptance. Inspect the native
`GET /api/experimental/migration/v1` progress and verify old native IDs on a
copy before changing worker binaries or their OpenCode data directory. A substitute worker on a
different node cannot automatically take pinned sessions with machine-local IDs.

---

## 6. Service-boundary checklist for the V2 adapter

The probe admits one synchronous GET at a time per invocation. It caps successful
bodies at 8 MiB, the service descriptor at 16 KiB and each external HTTP request
with a five-second Linux alarm and socket timeout, including HTTP headers. Native code that delays signal delivery can extend the wall time. Non-200 bodies are closed unread. Invalid
origins, malformed JSON and unavailable dependencies fail with fixed diagnostic
codes. The probe runs no receiver and has no cross-process limiter. One hundred
independent invocations can retain up to 800 MiB of raw response bytes plus parsed
JSON and interpreter overhead, so this is a single-invocation operator tool. The
offline fake runs inside the test process, caps request bodies at 8 MiB and checks
256 KiB fixtures, and uses no native model or listening socket.

Runtime checks remain required for a later V2 adapter:

- **Concurrency:** 8 resident servers/slots today. If switching to one managed service,
  bound concurrent prompt/inbox calls and re-measure memory/FDs. Drain any worker before promotion.
- **Memory at scale:** keep 8 MiB request/response caps and 256 KiB SSE frame/payload
  caps; V2 event volume is higher, so confirm no unbounded per-session buffers.
- **Request size:** cap prompt `text`, `files`, and `metadata` explicitly; opaque metadata
  must not become a secret smuggling channel.
- **Timeout:** keep `TurnControl` stall/hard-cap authority; read-only auth probes get a
  fixed short deadline. A V2 `409` is not a timeout and must not trigger resubmission.
- **Malformed input:** reject unknown event shapes early; never treat a synthetic
  marker, latest-by-time reply, or unauthenticated 200 as success.
- **Backing failure:** a 401 on authenticated readiness means credentials were rejected (fail per request, do not
  spawn loops); a dead process or continuous refusal streak keeps the current
  restart/fencing policy but must be re-certified with Basic auth on the health probe.

---

## 7. Verification plan for the foundational job

Read-only discovery and offline tests. The separate disposable paused-inbox
check used a fresh data directory and did not start a model:

```bash
# Environment facts
opencode --version
~/.opencode/bin/opencode --version
~/.opencode/bin/opencode serve --help | head -20

# Redacted version, authentication, route, and config summary. No model call.
.venv/bin/python scripts/opencode_v2_probe.py --binary ~/.opencode/bin/opencode
.venv/bin/python scripts/opencode_v2_probe.py --binary ~/.opencode/bin/opencode --spawn

# Targeted tests only — use the running-targeted-tests skill before choosing targets
.venv/bin/python -m pytest tests/test_opencode_managed_turns.py \
  tests/test_opencode_backend.py tests/test_opencode_v2_contract.py --tb=short
```

Never run the full suite or `pytest --run-e2e` to "verify" this work. The paid CLI cost
guard and the A102/A118 ownership contracts remain authoritative.

---

## 8. Seams verified vs unverified

| Verified in this checkout / locally | Not verified |
|---|---|
| V1 (v1.18.32) vs V2 (2.4.2 docs/OpenAPI) route and schema differences | Incident runtime, incident OpenCode version, A118 root cause |
| V2 auth, config and provider reads on managed service and disposable `serve` | Worker-managed V2 server behavior under production load |
| Disposable V2.4.2 creation, paused prompt idempotency, cross-session 409 and inbox/history split | Real execution, model selection, compaction and cancellation |
| Disposable V1.18.32 sessions and a user message kept their IDs and text in V2.4.2. The V1 store remained readable after import. | Assistant/tool history migration, worker-specific storage and rollback after accepting new V2 writes |
| Public vs durable event inventory and observed data-only connection/watermark frames | Real V2 SSE stream during a long turn |
| V2 message/assistant schema and absence of `parentID` | End-to-end reply attribution with V2 |
| Current adapter code map, config/env wiring, retirement registry | Natural live turns, worker promotion, any paid e2e |

---

## 9. References

- <https://opencode.ai/docs/migrate-v1/>
- <https://opencode.ai/docs/api> · <https://opencode.ai/docs/openapi.json>
- <https://opencode.ai/docs/build/client/> · <https://opencode.ai/docs/build/sdk/>
- <https://opencode.ai/docs/compaction/> · <https://opencode.ai/docs/network/>
- <https://opencode.ai/docs/build/plugins/migrate-v1>
- <https://github.com/anomalyco/opencode/tree/v1.18.32> (`packages/sdk/openapi.json`)
- Repo: `src/backends/opencode.py`, `config/settings.py`, `src/worker/agent.py`,
  `src/core/turn_liveness.py`, `src/control/turn_queue.py`, `src/backends/registry.py`
- Jobs: A102 (backend unification), A118 (reply recovery, issue #298), A119 (foundation, issue #310)

## 10. Worker cutover and rollback

The existing `opencode-server` backend speaks V2 and requires OpenCode **2.6.7**
(`V2_VERSION`) first on the worker's actual PATH. On 2026-12-27 the adapter ran create,
resume after a server restart, compact, cancel and a follow-up on it with a free model.
An OpenCode self-update stops new OpenCode turns until the new release is verified,
which includes checking its built-in tools for new ways to reach another session
(`SESSION_RULES`). The native worker deploy preflight
and authenticated readiness check both enforce the pin. The default private
store is `opencode-data` under the carrier state directory. Set
`OPENCODE_V2_DATA_HOME` in the worker's env file to retain an existing private
store at another location. This setting changes the store location. The
controller keeps the same backend name, turn claims, results, and session affinity.

### Ownership and recovery

A V2 worker runs one authenticated loopback server against a dedicated,
worker-owned 0700 XDG data directory. A Linux file lock is inherited by the
native process, and remains held after a carrier exit as long as the native
server can write. A successor cannot attach to a still-owned store. Use a
distinct store per canary or worker. Keep terminal clients, the background
service, and other writers off that store. Processes under the worker's
trusted host UID can access its local files by design.

New V2 sessions reserve an ID in the OpenCode 2.4.2 native format in the
existing carrier write-ahead store before asking OpenCode to create it.
A lost create response is reconciled by that exact ID. Existing and imported
sessions retain their native IDs, including old write-ahead records whose
workspace and native session match. Hosted trials with both the old hash-derived
IDs and these native-format IDs returned the provider's free-tier 429, so ID
shape alone is not evidence of provider access or remaining quota; the hosted
canary gate stays open.

The worker records the server identity, store scope, workspace and native
session ID on the existing claim before sending input. It also records the
exact native history head observed on both sides of the idle/inbox admission
checks. The deterministic message ID and private native admission bind one
claim to one input. Canonical completion requires the exact input and
predecessor, a valid bounded page and the first committed native idle
after that input. It rejects competing admissions within the interval.
Pinned V2.4.2 can project an internal instruction, shell, or child-result
notice as a synthetic message. The same shape can come from the native
synthetic HTTP endpoint. Attribution depends on the private, authenticated
writer boundary. Trusted processes under the worker's UID, including local
native tools, must keep other API clients and writers off that store.
Native background executions after the first idle cannot contribute to the
original result. A new gateway input still requires an active check and an
empty inbox under the existing lock.

Assistant content and tool results remain in the native store. The original
attributable result and available usage go through the ordinary result spool
and receipt exchange. Recovery reports carry bounded diagnostics and an
excerpt of available partial output for Home. SSE supplies activity and
telemetry. The installed V2.4.2 log returned a watermark without the durable
event rows, so it supplies no correctness evidence for this path.

A lost acknowledgement is reconciled by the admitted ID. The successor
reads the same native history and can submit a recovered result through the
original claim. Before touching native recovery, it revalidates the token and
its currently registered incarnation through the existing controller recovery
route. It wakes an exact, sole pending item only when the native history head
still matches the admission checkpoint. A delivered input without a committed
idle outcome remains held, even when the activity snapshot reports idle.
This prevents a concurrent commit or pending wake from becoming a false
terminal failure. The carrier never resubmits that input or repeats its tools.

A clean worker restart may have no recovery claim to open the store. The
carrier's pre-start quiescence check can open the same fenced private V2
server for an existing native session. It requires an authenticated idle
state and an empty native inbox before the carrier starts the claim. An
unavailable store, unknown state or pending native input keeps the turn queued.

### Acceptance and rollback

1. Run the focused unit suite and the opt-in
   `tests/test_opencode_v2_live.py` rehearsal. The deterministic scenarios
   require V2.4.2 and, for the populated snapshot, V1.18.32. Set
   `AI_TEAM_ALLOW_OPENCODE_E2E=1` and use `--run-e2e` only for that test file.
   Run the explicit real-provider test with an authorized model and store
   or a loopback model, then use the intended live provider for the canary.
2. Deploy a controller with the incarnation-verifying recovery response
   before activating any V2 worker. Keep the existing worker on its current
   profile until the provider gate passes. Use a distinct canary identity,
   disposable workspace and private XDG data directory. Confirm the actual worker's resolved binary is a listed release. Enqueue
   a gateway turn, verify its canonical result and native session ID, then
   drain and restart the canary. Verify that a follow-up is claimed and uses
   the same native ID after the restart. Inspect one native tool result,
   activity, usage, and a compact/cancel on representative provider settings.
   Require committed receipts and writable carrier state through rollover.
3. Before promoting a production node, stop new admissions to it and drain
   active turns and held claims. Preserve its worker checkout, environment,
   V1 binary, original OpenCode XDG data and carrier state. Run
   `scripts/prepare_opencode_v2_store.py SOURCE_XDG_DATA_HOME NEW_PRIVATE_XDG_DATA_HOME`
   against the drained V1 store. The script makes a consistent SQLite
   copy, including committed WAL records. For the candidate, wait for native
   V1 migration to settle. Verify representative pinned IDs through both
   the session and history APIs, including assistant and tool content.
4. Publish the V2 worker profile with that private store and the tested
   PATH. Use the [native worker procedure](RUNBOOKS/OPERATIONS_PM2.md) for
   the drained restart. Keep the same node, workspace path, and carrier
   state. Recheck the gateway result, active-claim release, and transcript
   against an approved turn. Fail the gate on an unresolved claim, native
   ID change, auth error, quota failure or unexplained result.
5. Before the first V2 write to a production session, rollback can restore
   the saved V1 binary, worker checkout and env, with the original native
   store. Retain the V2 directory and result spool. After V2 writes, keep
   V2-touched sessions pinned to a V2-capable worker and drain or hold them
   during rollback. The V1 snapshot cannot carry those writes. Never point
   canonical V2-advanced sessions back at the pre-promotion V1 snapshot.

### Runtime bounds

The existing eight-call admission semaphore and per-workspace lock gate
normal turns. V2 uses one native server and a bounded carrier recovery batch.
Each ordinary HTTP response/request is limited to 8 MiB, with one 200-message
history window and 256 KiB SSE lines. Eight concurrent history reads can
hold up to 64 MiB of raw bodies plus Python decoding overhead. A turn outside
the verified history window stays held. HTTP sockets have operation timeouts.
`TurnControl` owns the in-flight stall and hard-cap policy, while SQLite and
the native binary can still delay an individual operation. Auth failures,
invalid envelopes, a busy or nonempty inbox and loss of the native process
fail closed. The existing managed recovery route keeps its 16 KiB body
limit and adds a five-second total body-read deadline and four concurrent
handler slots. Up to 100 connections can buffer about 1.6 MiB of raw request
bodies plus decoded input and connection overhead before handler admission.
A busy route returns a retryable 503. The optional incarnation check adds
at most one indexed node read. SQLite retains its existing lock budget.
Native I/O still has no cumulative hard deadline.

Cold quiescence runs in the carrier's existing execution slots, shares one
serialized V2 startup with a 15-second readiness polling budget, and uses
the existing 8 MiB HTTP response cap and five-second operation timeouts
for status and inbox. Concurrent reads remain bounded by the worker's
configured execution capacity, with up to 8 MiB of raw response data per
read plus decode and socket overhead. At 100 configured slots that is up
to 800 MiB of raw response data, before overhead. The production worker
must remain within its established slot configuration. Native I/O can
exceed an individual readiness or read budget.

The disposable acceptance run exercised real V2.4.2 against the real carrier
and SQLite, including a native read tool, result loss before spooling, worker
rollover, acknowledgement loss, overlapping writes, pending recovery and
cancellation. Importing a populated V1.18.32 transcript preserved its native
IDs, assistant text and tool result in V2. The original V1 store stayed
readable. A separate real inference run with a loopback Qwen 2.5 model
recalled the first turn after a native server restart. The hosted trials on
this host returned quota or model-availability errors. A successful run on
the production provider remains a canary gate.

For the hosted gate, use the exact configured model ID from a pinned-only
canary worker with its own native store. Compare a provider error with the
same binary and model in the interactive profile before changing account
configuration. Any model replacement requires explicit operator approval.

The executing worker advertises its current `opencode models --standalone`
catalog instead of a gateway-maintained list; the gateway's local view falls
back to a live worker's advertisement when the control-plane image has no CLI.
On 2026-12-01 that catalog had 11 names and only `opencode/big-pickle`
overlapped the old static five; a turn using the retired
`opencode/north-mini-code-free` failed with `Model unavailable`. The same day's
`opencode/big-pickle` turn hit the provider's real free-tier 429 with a
~11.8 h retry-after, so model enumeration fixes stale IDs, not quota.
