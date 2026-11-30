```yaml
job_id: AGENT_119_OPENCODE_V2_FOUNDATION
created_at: "2026-11-26T10:21:20.724107+00:00"        # CANONICAL — set once at dispatch, never derive again
status: done              # ready | active | blocked | done | dead
owner: ""
depends_on: []
results_ref: null             # -> DISPATCH_LOG.md section with the verdict prose
evidence: [scripts/opencode_v2_probe.py, tests/test_opencode_v2_contract.py, docs/OPENCODE_V2_MIGRATION_AUDIT.md]                  # artifact paths that PROVE it ran (checked to exist)
updated_at: "2026-11-30T11:06:49.747079+00:00"
```

---

# DISPATCH — A119 · OpenCode V2 migration foundation

**Level:** 3 (auth/secret handling + service-boundary probe + >~5 files; authored ready, operator authorization required before execution) · **Type:** audit + test harness + docs
**Authored:** 2026-11-26 · **Packet state:** ready (authored, not executed)
**Issue:** [#310](https://github.com/nydiokar/AI-team/issues/310)
**Depends on:** none. Coordinate with **A118** (issue #298, active) and **A102** (backend unification, merged S1/S2); do not duplicate either.
**Branch:** `feat/opencode-v2-foundation` from current `origin/main`; PR + review + push + self-merge under project policy. No worker restart.

> **Read this first — why this packet exists.** The gateway's only live OpenCode backend
> (`src/backends/opencode.py`) still speaks the V1 unprefixed HTTP API. The installed CLI
> is V2 (`opencode v2.4.2`), and the V2 server answers the adapter's unauthenticated
> readiness probe with `401`. V2 also removes the assistant `parentID` the gateway uses
> to attribute a reply to a managed turn and renames every SSE event the activity/telemetry
> reader recognizes. The later refactor cannot be planned honestly from the old API
> assumptions. This job builds the offline contract harness and decision record that the
> refactor will consume; it does not perform the cutover.

## Why (intent)

After this job, an agent picking up the OpenCode refactor can trust three things without
rediscovering them: (1) a reproducible, paid-free V2 contract probe and fake server that
pin routes, auth, prompt idempotency, message/event shapes and byte/time bounds; (2) a
decision record naming which V2 capabilities are adopted, deferred or rejected and why;
(3) an explicit seam map between the V2 contract and the carrier's `TurnControl` /
`ExecutionResult` ownership contract. The literal request is "make the integration work
on V2"; the real goal is a **reviewable foundation** that prevents another silent
cross-layer success (a green adapter that loses replies or telemetry on a live turn).

## TASK

1. **Ground and reconcile.** Read `docs/OPENCODE_V2_MIGRATION_AUDIT.md` end to end,
   the V2 OpenAPI (<https://opencode.ai/docs/openapi.json>) and the V1 contract at tag
   `v1.18.32` (`packages/sdk/openapi.json`). Re-derive the §2/§3/§4 tables against those
   sources; cite exact schema names. Do not use the V1 website as an API source — its
   server URL now serves V2 docs. Update the audit doc where a claim is wrong or too
   strong, with evidence. Verification: doc diff cites schema/route names; no new claims
   about the unproven incident.
2. **Author a read-only V2 probe.** Add `scripts/opencode_v2_probe.py` (Python 3.12,
   venv stdlib only). It must: report installed `opencode --version`; check `serve --help`
   flags; call `/api/info`, `/api/config` and `/api/provider` against either a supplied
   base URL or a short-lived locally spawned `serve`; verify that no-auth gets `401` and
   that Basic auth with username `opencode` succeeds; report config normalization
   (`mcp` → `mcp.servers`); and emit a machine-readable JSON summary plus a short human
   summary. Accept the password only from an env var or the managed `service.json`,
   never from argv; **never print, log or persist the password**. Fixed short deadline per
   request, bounded response bytes, structured failures on malformed JSON, and no prompt/
   session/message mutation. Verification: `python scripts/opencode_v2_probe.py --help`,
   a run against the already-running local service (no model call), and
   `python -m py_compile scripts/opencode_v2_probe.py`.
3. **Build the fake V2 contract server + tests.** Add `tests/test_opencode_v2_contract.py`
   with an in-process HTTP/SSE fake that implements the minimal V2 surface the refactor
   needs: authenticated `/api/info`; `POST /api/session` with `id`/`parentID`/`location`;
   `POST /api/session/{id}/prompt` with native `id` idempotency (same id returns original;
   reuse elsewhere `409`), `text`, `metadata`, `delivery`, `resume:false`;
   `GET /api/session/{id}/message` returning `{data, cursor}` with `Session.Message.Info`
   items; `/api/session/{id}/interrupt?resume=...`; `/api/session/{id}/compact` with
   `{id?, delivery?}`; and an SSE stream using V2 names (`session.inbox.delivered`,
   `session.execution.succeeded`, `session.step.ended`, `session.tool.success`,
   `session.usage.updated`, `session.message.content.updated`). Tests must assert the
   contract, the auth rejection, bounded body/frame sizes and malformed-input rejection.
   They must not call a real CLI, a model, or a paid endpoint. Verification:
   `.venv/bin/python -m pytest tests/test_opencode_v2_contract.py -q`.
4. **Write the adoption decision record.** Extend `docs/OPENCODE_V2_MIGRATION_AUDIT.md`
   §4/§5 so every capability row has a final recommendation, rationale, owner and the
   evidence that settles it. Resolve at minimum: prompt `id` + `metadata` as the native
   submission identity; rejecting `parentID`/proximity attribution; event allow-list for
   `turn.touch()`, activity and telemetry; auth/secret ownership; whether `steer|queue`
   and `resume:false` stay off at first cutover; why `wait`, child sessions and a Node
   sidecar are deferred. Record unresolved items as explicit operator gates, not guesses.
   Verification: doc review + a short checklist in this packet's TRAIL mapping each
   decision to its evidence.
5. **Map seams, do not change turn behavior.** Add a concise seam table to the same doc:
   V2 contract element → adapter symbol/line → carrier ownership seam (`TurnControl`,
   `ExecutionResult`, late-capture sink, quota/usage projection). State which seams this
   job verifies offline and which still need a live natural turn. Do **not** edit
   `src/backends/opencode.py`, config, migrations, the worker daemon or the gateway
   runtime in this job. Verification: `git diff --stat` touches only the allowed files.
6. **Targeted verification only.** Use the `running-targeted-tests` skill to choose exact
   targets. Run the new contract tests plus the existing OpenCode managed-turn/backend/
   server-integration tests. Do not run the full suite, `pytest --run-e2e`, or any paid
   CLI call. Verification: exact commands and pass/fail counts recorded in TRAIL.

## TYPE

Code + audit + docs → cut `feat/opencode-v2-foundation`, commit the scoped diff, open a PR,
run CI, and self-merge to `main` yourself. No `src/` runtime change, no DB migration, no
config flag flip, no gateway redeploy, no worker restart.

## CONTEXT (reuse verbatim)

- `docs/OPENCODE_V2_MIGRATION_AUDIT.md` (2026-11-26) is the durable audit: V2
  removes unprefixed routes, requires Basic auth, changes prompt/message/event schemas and
  removes assistant `parentID`. Treat its §8 "verified vs unverified" table as the
  honesty boundary.
- `src/backends/opencode.py:225-238` derives the managed `msg_` id; `:1232-1255` accepts
  only an assistant whose `parentID` equals it; `:1173-1208` recognizes V1 event names;
  `:1376-1489` spawns and health-checks an unauthenticated `opencode serve`; `:1505-1595`
  enforces 8 MiB HTTP and 256 KiB SSE caps.
- `src/core/turn_liveness.py` and `src/control/turn_queue.py` own stall/hard-cap, fencing
  and typed ownership outcomes. `src/worker/agent.py:2031-2070` handles late managed
  results. Any V2 correlation design must preserve that ownership contract.
- A102 moved turn policy to the carrier and deleted the CLI backend + PrintResume;
  `src/backends/registry.py` keeps `opencode` retired and `opencode-server` active.
  Do not reintroduce a CLI path.
- A118 / issue #298 owns the reported reply-loss incident. Its review gate forbids
  proximity-only or synthetic-marker-only attribution. This job must not declare the
  incident fixed or claim its root cause.
- Cost guard: real e2e is opt-in only (`AI_TEAM_ALLOW_OPENCODE_E2E=1 pytest --run-e2e`)
  and is out of scope. No paid model turn is authorized by this packet.

## ACCEPTANCE (proof, not vibes)

1. `scripts/opencode_v2_probe.py` exists, compiles, passes `--help`, and a read-only run
   against the local V2 service produces JSON showing version, auth status (`401` →
   `200`), config normalization and bounded request/response behavior. Password is
   absent from the output by construction.
2. `tests/test_opencode_v2_contract.py` exists and passes offline; it fails if the fake
   drops auth, native prompt `id` idempotency/`409`, `{data,cursor}` message shape, V2
   event names, byte caps or malformed-input rejection.
3. `docs/OPENCODE_V2_MIGRATION_AUDIT.md` contains the completed §4 decision
   record and §5 seam map with explicit operator gates; every claim that depends on a
   live paid turn is marked unverified.
4. Targeted pytest commands and exact results (counts) are recorded in TRAIL; no full
   suite or e2e was run.
5. `git diff --stat` shows no change to `src/backends/opencode.py`, `src/worker/agent.py`,
   `config/`, migrations, schema or Compose files. No gateway redeploy and no worker
   restart occurred.
6. PR is open/merged under project policy and the packet's YAML `evidence:` lists the
   probe script, contract test and updated audit doc; `dispatch_state.py --audit` shows
   no new gap from this job.

## RESERVED DECISIONS (surface, do not guess)

- **R1 — Native submission identity.** Default: prompt `id` carries the carrier
  `turn_uuid` identity and `metadata` carries versioned ownership lineage; no assistant
  `parentID` reliance. Operator/A118 ruling needed before any live turn.
- **R2 — Inbox delivery policy.** Default: keep `steer|queue` and `resume:false` OFF at
  first cutover; document the trade-off. Enabling them changes ordering and ownership.
- **R3 — Auth ownership.** Default: gateway owns a generated password in memory via
  `OPENCODE_PASSWORD`, sends Basic auth on HTTP and SSE, never logs it. Whether to move
  from per-repo `serve` to the managed V2 service is an operator decision.
- **R4 — Experimental/large capabilities.** Default: defer `wait`, `interrupt?resume`,
  child-session `<background-result>`, `fork/revert`, plugins and a Node sidecar until a
  natural-turn proof exists. None of these is silently adopted by this foundation job.
- **R5 — Incident truth.** A118 owns the incident ruling. If its evidence changes the
  ownership contract, update this record; do not resolve it from proximity heuristics.

## SCOPE OUT

- No production flag, no route/prefix swap in the adapter, no V1 deletion, no
  `arch-contract`. The later cutover job owns cutover and retirement.
- No edits to `src/backends/opencode.py`, worker daemon, config, migrations, schema,
  Compose, dashboard, or Telegram surfaces.
- No gateway restart/redeploy, worker restart, paid CLI call, real e2e, or full test suite.
- No claim that issue #298 is fixed, no claim about the incident worker's OpenCode version.
- No rewriting of host `~/.config/opencode/` files or plugin porting.
- No new top-level Markdown support files; durable output is the existing `docs/` audit.

## Trail / evidence

- 2026-11-30. Compared the official V2 OpenAPI with the V1.18.32 SDK schema
  and verified the adapter against `60c6fff`. The audit now distinguishes
  the public event feed, durable log and separate inbox, step and execution
  identity fields. The working checkout contained only prior status edits.
  Work was isolated on a branch from `origin/main`.
- The shell's PATH resolved V1.18.32. The explicit V2.4.2 binary and both the
  managed and disposable services passed the redacted probe. Unauthenticated
  info returned 401. Authenticated info, config and provider requests returned
  200. The managed config exposed normalized `mcp.servers`. The legacy health
  URL returned an HTML shell on the managed service.
- A disposable V2.4.2 instance verified session ID/parent, paused prompt
  idempotency, metadata retention, 409 across sessions, and the pending
  inbox/history split. A separate disposable V1.18.32 empty session remained
  readable by its original ID after starting V2.4.2 against that data. The V2
  migration endpoint returned 200. A second rehearsal preserved a V1 user
  message's ID and text and confirmed the V1 store remained readable. No model
  ran. Full assistant/tool history and rollback after V2 writes remain unverified.
- `.venv/bin/python -m pytest tests/test_opencode_v2_contract.py tests/test_opencode_managed_turns.py tests/test_opencode_backend.py tests/test_opencode_server_integration.py --tb=short -o cache_dir=/tmp/ai-team-310-pytest-cache`
  passed **66**, skipped **12** e2e cases. Ruff, probe `--help`, byte compilation
  and `git diff --check` passed. The fake serves requests in-process without
  listening on a socket. The test suite covers auth, idempotency, shape,
  public versus durable SSE, request/response and frame caps, malformed input,
  deadlines and redaction.
- `.venv/bin/python -m pytest tests/test_turn_queue_4b_carrier.py tests/test_turn_queue_carrier_integration.py --tb=short -o cache_dir=/tmp/ai-team-310-pytest-cache`
  passed **30** carrier tests.
- [PR #323](https://github.com/nydiokar/AI-team/pull/323) merged to main as
  `81fb3ed` on 2026-11-30 after both [CI jobs](https://github.com/nydiokar/AI-team/actions/runs/46406823427)
  passed. PR #322 landed first. The three technical artifacts are identical
  to the reviewed revision, and the #323 merge diff has no runtime or config path.
  The six OpenCode/carrier targets reran against the merged tree and returned
  **96 passed, 12 skipped**. The two backend usage and telemetry targets from
  #322 returned **25 passed**. The read-only production health probe reported
  gateway build `4f5741d`.
- R1–R5 are recorded in the [audit](../../docs/OPENCODE_V2_MIGRATION_AUDIT.md).
  Delivery identifies the inbox item, assistant events identify assistant
  messages, and completion identifies the session. The durable log preserves
  order and supports replay, but its schema still exposes no input-to-reply
  relation for competing writers. The fixture exercises that ambiguity.

## Milestone

- V1 and V2 contracts reconciled against their published schemas.
- Read-only probe and in-process contract fixtures verified.
- R1–R5 and the existing carrier seams documented with live-runtime gates.
- Targeted tests passed and dispatch evidence registered.

## Closure

Foundation verified. The release gate remains open for native
causal provenance or an enforceable exclusive-writer design, populated-store
migration and carrier-to-transcript acceptance. A118 still owns the incident.
No production worker, gateway, config or runtime code was changed.
