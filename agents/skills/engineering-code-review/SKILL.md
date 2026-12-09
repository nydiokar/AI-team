---
name: engineering-code-review
description: Review AI-Team implementations for correctness, maintainability, security, compatibility, and safe operation. Use after substantial code, configuration, migration, test or CI changes, during worker self-review, or when reviewing a delivery or diff.
---

# Engineering code review

Judge whether the implementation meets AI-Team's engineering standards under supported inputs,
versions, and failure conditions. Record engineering findings independently of the Manager's
delivery verdict.

Adapted from [Anthropic's Cookbook code reviewer](https://github.com/anthropics/claude-cookbooks/blob/f2de38eee4a862419700643a7b72ee6821a3155f/.claude/agents/code-reviewer.md), licensed under MIT. The upstream notice is included at the end of this file.

## Core review areas

1. **Correctness and readability.** Verify observable behavior, edge cases, and regressions. A
   maintainer unfamiliar with the change should be able to follow its control flow, ownership, and
   failure paths.
2. **Language and interface discipline.** Check Python types and resource lifetimes, TypeScript
   boundaries and state, and compatibility across API, storage, and worker versions.
3. **Security and operational safety.** Check authentication, acting identity, sensitive data,
   workload bounds, and the behavior of asynchronous or paid operations when work fails or is
   retried.
4. **Verification and delivery.** Use focused checks that can expose regressions. Check dependency
   changes, reproducibility, and whether CI still runs and reports the intended gates.

## Specific checklist

### Code quality and maintainability

- Keep the implementation focused on the behavioral change. Reuse an existing service, adapter,
  validator, or transaction when it already owns the behavior. Extract logic when it removes genuine
  duplication or clarifies an invariant. Avoid pass-through layers, speculative extension points,
  and unrelated refactors.
- Use clear names for exported symbols and consistent names for IDs, status values, and units across
  callers. Name elapsed intervals with units such as `timeout_sec`. Distinguish a requested turn,
  an admitted turn, and a running native turn. Prefer explicit inputs and return values over hidden
  writes or in-place changes to caller-owned data.
- Prefer guard clauses for rejected inputs or unavailable prerequisites when they make the normal
  path easier to follow. Document why a non-obvious ordering, fallback, or compatibility branch
  exists. Check empty, missing, oversized, stale, and boundary values where they change the result.
- Verify that errors and status survive the whole path. An unavailable authority, a valid empty
  result, a partial result, and a completed operation must remain distinguishable. Use stable,
  bounded reason codes and enough nonsecret identity for an operator to locate the failed operation.
  Avoid noisy logs on hot paths and catch-and-continue around required effects.

### Python and code style

- Target Python 3.12. Annotate new or changed function parameters and return types. Include
  `-> None` and annotate local collections when inference is unclear. Prefer `X | None` and `list[X]`
  or `dict[K, V]` in new code. Keep `Any` at unavoidable untyped seams and narrow it as data enters
  typed code. Use Pydantic models for new structured boundary data, with explicit defaults and
  bounds where the caller contract needs them. Use module-level functions for stateless helpers
  instead of adding static methods.
- Group imports as standard library, third party, and local, with blank lines between groups and
  alphabetical ordering within them when consistent with the surrounding file. Keep imports at
  module scope unless a verified cycle, optional dependency, test bootstrap, or expensive import
  requires a local import. Check optional imports against each supported extras combination.
  Preserve surrounding syntax outside touched code.
- Catch specific exceptions at the layer that can recover or translate them. Avoid bare catches. At
  a top-level isolation or cleanup boundary, a broader catch needs a clear exception policy and must
  preserve cancellation and any failure reason the caller needs. Preserve exception causes when
  translating failures. An internal `TypeError` is never evidence that calling the same effect with
  fewer arguments is safe.
- Use `with` or `async with` for context-managed resources and `try/finally` for cleanup of
  resources acquired outside one. Check files, sockets, cursors, transactions, locks, processes, and
  child tasks on success, exceptions, and cancellation. Follow each resource's contract. A SQLite
  connection context commits or rolls back and still needs an owner responsible for closing the
  connection.
- Follow the configured 100-character target. Use conventional spacing after commas and around
  operators, and the formatter's default double quotes where it normalizes strings. Format code near
  class and function boundaries consistently and keep decorators adjacent to their declarations.
  Quote changes, import shuffles, and converting legacy annotations should stay within lines
  affected by the change.

### TypeScript and frontend

- Keep TypeScript strict under `web/tsconfig.app.json`. Use `import type` for type-only imports with
  `verbatimModuleSyntax`, use erasable types, and narrow `unknown`, nullable fields, and
  discriminated unions explicitly. Avoid new `any`, double casts, non-null assertions without an
  enforced guard, and broad suppression comments. A type assertion supplies no runtime validation.
- Keep HTTP request and wire types in `web/src/transport/apiClient.ts` and `rawApi.ts`,
  raw-to-domain conversion in transport adapters, and rendering against `web/src/domain/` types.
  Normalize backend names, nullable values, status, and units in the adapter. Keep shared display
  rules in the existing presentation helpers. Components should consume the normalized field instead
  of interpreting raw JSON or rewriting the same status rule.
- Keep server data in TanStack Query, rolling SSE display state in the event stream, and client-only
  state in Zustand. Include identity and all response-shaping parameters in query keys. Disable
  queries until required credentials and identities exist. Never display one Session's previous data
  as another Session's. Distinguish loading, empty, stale, and failed reads.
- Invalidate affected queries after a mutation or relevant event. Recover missed SSE events by
  resynchronizing the authoritative read models, and retain the existing bounded polling safety net.
  Bound event deduplication independently of the rendered list. Clean up fetches, listeners, timers,
  and subscriptions on teardown or dependency changes. Preserve keyboard access and accessible
  control names for changed interactions.

### Package management

- Add a dependency only when its required behavior is absent from the existing stack or standard
  library. Verify the source, license, maintainers and release history, advisories, compatibility
  with Python 3.12 or the web/worker image, and material transitive dependencies. Check relevant
  major-version changes when updating a package, including deprecations, changed defaults, and
  migration requirements.
- Put Python requirements and optional extras in `pyproject.toml`. Maintain the pinned closure in
  `constraints.txt` alongside dependency changes. Resolve in a clean virtual environment with all
  supported extras and run `pip check`. Keep optional integrations importable with their extra
  absent. Use the repository venv for installation and keep production environments out of
  dependency resolution.
- Use pnpm in `web/`, commit its lockfile when the manifest changes, and verify a frozen
  installation. Keep worker CLI versions at the existing Docker build arguments and verify the
  installed versions and supported native protocol. Model and provider selection belongs in the
  existing backend configuration or policy and must reach the native call. Avoid an unrelated
  package upgrade to resolve a local review finding.

```bash
.venv/bin/python -m pip install -e ".[dev,test,telegram,push,dispatch,llama]" -c constraints.txt
.venv/bin/python -m pip check
pnpm --dir web install --frozen-lockfile
```

### Testing and quality assurance

Use the relevant checks from the repository root in an environment that has the declared dev
tools installed. Replace the illustrative file arguments with the changed files or affected
tests. The Python dev extra provides Ruff, Black, and mypy. These are local tools, with older
hook pins in `.pre-commit-config.yaml`. The current GitHub workflow does not enforce a separate
Python lint/type gate. The Docker web build runs TypeScript checking and bundling.

```bash
git diff --check
.venv/bin/ruff check src/core/backend_call.py
.venv/bin/ruff format --check src/core/backend_call.py
.venv/bin/black --check src/core/backend_call.py
.venv/bin/mypy src/core/backend_call.py
.venv/bin/pytest tests/test_backend_call.py --tb=short
pnpm --dir web exec vitest related --run src/transport/sessionAdapter.ts
pnpm --dir web typecheck
pnpm --dir web build
```

- Keep lint and type exceptions narrow, explain why they are needed, and confirm the current rule is
  actually enabled. In a review, use check-only formatter commands. For authorized edits, apply
  `ruff check --fix` or the formatter only to intended files and inspect the resulting diff.
  Attribute failures to the proposed change by checking the same target at the base when needed.
- Read what tests assert. Use the normal entry point or exercise production wiring at the changed
  seam. Assert returned data, persisted transitions, emitted events, and side-effect counts where
  appropriate. Check both success and the failure or boundary that the change handles. A test that
  would still pass if the fix were removed is weak regression evidence.
- Mock time, process/RPC boundaries, network, or provider responses as needed. Keep the validation,
  adapter, ownership check, or transaction under test real. Use realistic statuses and payloads,
  strict mocks or spies, and a temporary SQLite database for persistence tests. Avoid creating
  missing attributes with `raising=False` or returning a ready state that production may never
  enter. Use events, barriers, or an injected clock instead of fixed sleeps. Inspect the resulting
  state after failure and on a second invocation.
- Verify serialized output at its actual consumer. If the change generates a file, check that the
  receiving parser or viewer can open it and that required contents survive. Test API status/body,
  MCP or worker payloads, and adapter/presentation results with representative missing fields,
  unknown enum values, and previous payloads where supported. For schema changes, seed a historical
  DB and run the real migrations. For races, hold the backing operation open, cancel the waiter,
  then check admission and eventual cleanup.
- Run only explicit, inspected pytest targets locally with `--tb=short`. Keep `tests/conftest.py`
  isolation, the file-watcher guard, and `AI_TEAM_TEST_MODE` / `AI_TEAM_BLOCK_LIVE_CLI` intact. Use
  fakes or isolated loopback fixtures. Never run the full local Python suite, enable paid CLI calls,
  or pass `--run-e2e` to verify a review. Run targeted Vitest tests separately from the Docker
  build's type check.

### Security, authentication, and authorization

- Load credentials through `config/settings.py` and the existing deployment environment or dotenv
  setup. Keep only placeholders in `.env.example`. Never hardcode a real credential or echo it in a
  log, test artifact, CI summary, exception, URL, or review finding. Keep server secrets out of
  public build-time `VITE_*` configuration and client caches. If a credible exposed credential is
  found, identify its location with the value redacted and treat removal and rotation as separate
  observable requirements.
- Preserve distinct authentication boundaries for the Control API and task server. Reuse their
  existing credential dependencies. Keep intentional public endpoints such as `/health` minimal, and
  preserve the private bind/exposure policy. Verify missing and invalid credentials and distinguish
  them from authenticated access denied to a particular resource. Backend checks matter even when
  the UI hides an action.
- Verify resource ownership using trusted authority and stored relationships. Bind scoped Case
  capabilities to the permitted operation, Case, Session, worker claim, and lifetime. Bind
  completion and result receipts to their task and claim token. Treat a submitted node ID as routing
  metadata under the shared worker bearer credential. A valid shared token alone supplies no
  independent node identity. Preserve the stronger credential and capability requirements of
  protected Case routes.
- Validate and bound external IDs, paths, command arguments, uploaded names, and serialized data
  before use. Enforce filesystem containment in the process with filesystem access. Parameterize SQL
  and pass structured argv for subprocesses. Preserve transport permissions, role/tool allowlists,
  and nonsecret structured errors. Scope an auth or permission change to the actual surface and
  assert a wrong-actor denial with no mutation.

### Concurrency, cancellation, and retries

- Keep blocking SQLite, filesystem, provider SDK, and subprocess waits off the async event loop at
  the existing bounded execution seam. Reuse the shared `run_turn_mutation_async` permit pool for
  the managed mutation class it protects. A detached thread per request is insufficient. Verify
  permits cover actual executing work through cancellation and response construction when those
  consume the protected resource. Release resources exactly once when the work settles. Keep
  admission bounded before queues, parsers, or buffers allocate.
- For changed external-input handlers, establish who can call them concurrently, the execution limit
  and behavior on saturation, aggregate memory at 100 callers, the pre-parse request size limit,
  read and operation deadlines, malformed-input handling, and backing-service failure behavior.
  Limit unbounded callers when work is CPU-bound, memory-heavy, or holds scarce resources. Use
  `BodyCapMiddleware` or the endpoint's existing streamed limit so the cap applies before decoding,
  including requests without `Content-Length`. Distinguish body deadline, SQLite lock wait,
  cooperative SQL deadline, native I/O, and slow response delivery. Record the measured bound or
  existing concrete deferral for each relevant limit.
- Give retries finite budgets and operate on stable identities. Use backoff where the next attempt
  depends on external recovery. A timeout after a commit or native start is an unknown outcome until
  reconciled. Use an existing ledger, receipt, or native identity to reconcile before replay. Verify
  concurrent repeats, response loss after commit, stale claims, and process death between effect and
  acknowledgement where the change can encounter them.
- Use the existing managed turn admission and durable queue and the single agent inbox for pending
  activations. For queued work, trace admission → claim → native start → terminal result →
  acknowledgement/recovery. Reuse a stable idempotency key and enforce the uniqueness or conditional
  transition at the effect's authority. Avoid a second pending-work store, in-memory retry loop for
  durable work, or premature deletion of a recovery spool. Acknowledge and prune carrier results
  only for the matching task and claim token.
- Preserve carrier-owned `TurnControl` and exact turn/thread identity through attach, resume,
  progress, interrupt, and terminal settlement. Unsubscribe, archive, cancel, and process exit mean
  different things. A cancelled wrapper has not proved the native operation stopped. Keep ownership
  and cleanup scoped to the correct process, thread, and turn until the native result or recovery
  contract settles. Preserve partial output and propagate structured failure reasons through
  dispatch and presentation.

### API contracts, serialization, and persistence

- Keep inbound commands transport-neutral. Use `SessionService` for lifecycle and binding,
  `orchestrator.submit_instruction` and managed admission for dispatch, and `WorkflowService` for
  workflow events. HTTP, Telegram, web, and MCP are consumers of those seams. Preserve stable reason
  codes and leave user-facing wording to the surface. Keep documented HTTP status codes, event
  envelopes, and resource identifiers stable.
- Use Pydantic request models and meaningful API success schemas. Verify actual JSON at the
  boundary, including omitted versus null fields, enum encodings, aliases, identifiers, and
  timestamp units. OpenAPI response annotations and TypeScript casts alone do not prove the bytes
  match. When changing the public Control API, check `tests/test_response_model_coverage.py` and
  refresh the reference with `.venv/bin/python scripts/api_docs/generate_api_docs.py` when the
  schema or error map changes.
- Keep shared state canonical in the controller's SQLite `mesh.db`, shared by gateway and task
  server on the controller volume. Workers access it through controller APIs, never a checkout-local
  `state/mesh.db`. Worker-private claim and result spools and host-local native ownership stores
  serve recovery. They must not become alternative shared authorities.
- Use existing `MeshDB` transaction scopes for changes to related durable facts. Check that rollback
  cannot leave a receipt, status, audit record, or projection disagreeing with its associated
  mutation. Protect read-modify-write paths against stale snapshots with the existing atomic update,
  revision, or claim fence. Reuse read snapshots for coordinated queries. Batch writes and lookups
  and avoid N+1 queries, scans with no progress, and filtering only after allocating an unbounded
  result.
- Keep DB-first reads and the supported Session JSON fallback. Preserve Session record files and
  expose fallback, stale, partial, or unavailable data distinctly from genuine absence. File-only
  reads do not restore the retired local Session execution path. Preserve canonical per-turn reply,
  file-change and usage evidence, including usable output from a failed turn where the outcome model
  supports it.
- Treat old DB rows, old clients, and mixed gateway/worker versions as supported unless the change
  explicitly narrows the contract. Prefer additive migrations and defaults or explicit capability
  negotiation. Verify startup/registry/environment flag precedence at the consuming process. For
  incompatible changes, require a deliberate upgrade order and rollback story. Exercise default-off
  behavior and drain of in-flight work when flags are involved.

### CI/CD and GitHub Actions

- Protect the existing `test` and `isolated-docker` checks. Preserve constrained Python 3.12
  installs, all extras, isolated fixtures, native loopback smoke, and credential-free,
  network-disabled test containers where the jobs rely on them. Review caches against the actual
  manifest, lock, constraints, or image inputs. Compare warmed and clean behavior when a cache
  change can hide a missing dependency.
- Use changed-path filters or targeted work for optional jobs when the dependency closure is
  understood. Preserve required job/check reporting on every affected PR, including shared code,
  lockfiles, scripts, and workflow changes. Fetch enough history to compute the correct diff.
  Use `fetch-depth: 0` when full history is required. Budget expensive privileged jobs to trusted events
  or same-repository PRs where appropriate. Preserve safe required verification for fork
  contributions.
- For a workflow meant to serve PRs and manual reruns, define `workflow_dispatch` inputs explicitly
  and resolve the PR ID, base, and head from the actual event. On manual runs, resolve metadata
  with `gh pr view "$PR_NUMBER" --json baseRefName,headRefOid` or an equivalent check. Pass scoped
  `GH_TOKEN` to `gh` only when needed. Untrusted PR content must not run with a privileged token or
  release secrets. Review checkout refs, event triggers, action provenance, permissions, and shell
  interpolation.
- Let blocking failures fail the job. Limit `continue-on-error` to documented advisory steps. Use
  `$GITHUB_OUTPUT` for step values and `$GITHUB_STEP_SUMMARY` for concise, safe results. When an
  authorized workflow posts a PR comment, include the failing check and the exact local command for
  reproducing it. Avoid adding model calls or third-party comment actions just to present a result.
- Review deploy changes across both controller containers, upgrade order, backups, rollback, and
  worker compatibility. The gateway and task server share an image and schema in Compose. A
  controller restart runs its installed image. A new revision needs a rebuild/recreate. A healthy
  service is only corroboration for behavior verified on the actual build, schema, flags, and
  consumer path. Worker restart or a live paid backend call requires its own authorization.

### Development workflow and AI-Team invariants

- Use the current project branch policy and conventional commit subjects such as
  `fix(queue): retain mutation permits until completion`. Give the reason in the commit or PR body.
  For multi-commit or workflow changes, describe what changed, why, how it runs, and its deploy
  or permission impact.
  Include exact verification and gaps, issue links as applicable, and observable evidence such as a
  fixture, API assertion, or screenshot when it demonstrates the behavior.
- Put runtime code under the owning `src/` package, orchestration/maintenance utilities in
  `scripts/`, workflows in `.github/workflows/`, web sources in `web/`, and skill sources in
  `agents/skills/`. Use temporary paths for generated review evidence. Keep unrelated formatting,
  cached artifacts, private review materials, and environment files out of the diff.
- Route unpinned Sessions through eligible carriers. Machine-pinned Sessions are host-or-nothing
  because native IDs are machine-local. Wait, requeue, or use explicit operator re-pinning. Never
  substitute a different host or silently create a fresh thread to hide a failed resume. Preserve
  the existing registration and capability checks when selecting a carrier. Check ownership and
  provenance across Session, node, task, and Case IDs rather than relying on a compatible shape.
- Task or worker completion is execution evidence. Case acceptance and closure use separately
  authorized durable transitions. Verify required approvals, open child work, and unresolved
  criteria through the authority. Never infer Case completion from a task terminal state or make
  an authority failure look like a satisfied prerequisite.
- Keep paid or native operations behind their real admission and quota checks. Verify
  provider/account identity, requested model, budget and feature gates, and claim/receipt handling
  before a paid action. Do not retry a possibly started paid turn on an alias or fallback that
  changes its contract. Never start, restart, or change a live service merely to verify a code
  review. Do not run `python main.py status` as a probe because it takes the gateway lock.

## Review process

1. Start with `git diff` and `git status --short`, or compare the requested committed head and base.
   Include `git diff --cached` and relevant untracked files for a worktree review. Record the scope
   and examine only callers, contracts, and consumers needed to understand it.
2. Check safety, correctness, breaking contracts, and ownership first. Apply the relevant checklist
   sections to the changed behavior and test the most consequential edge or interleaving. Inspect
   dependencies and workflow gates when changed. For a declared layer, store, or retirement
   invariant, run the existing `arch-contract` checker for the reviewed revision when it can answer
   the question.
3. Run applicable focused checks and inspect the assertions or output. Report revision, results,
   material limits, and any unverified dependency or native behavior. Stop when you can support or
   dismiss the specific risks in scope.

## Feedback format

Lead with findings ordered by severity. **Critical** covers confirmed exposure, data loss, or
failure of a core path. **High** covers material regressions, supported contract breaks, or
uncontrolled resource use. **Medium** covers a bounded defect that still needs a fix.
**Optional** covers a concrete maintainability or performance improvement with no blocking
defect. Include the changed `path:line`, invariant, triggering state or input, user-visible
consequence, and a verifiable resolution. For a useful preserved pattern, cite what was checked.
Skip preference-only comments and unsupported concerns. If there are no material findings, say
so and state the strongest verification and remaining coverage limits.

## Example review findings

**Critical · Blocking — A changed route drops the protected Case credential check.** At the
changed `src/control/routes/cases.py` decorator and dependency, a caller with only a shared worker
bearer can take an action reserved for a scoped Case capability. Reuse the protected authorization
seam and verify that the same request is refused with no Case mutation, while the correctly bound
capability succeeds. Cite the diff line and the denial test. This is an illustrative finding.

**High · Blocking — Request cancellation bypasses the executing-work cap.** In historical
`421e961:src/control/task_server.py:2132`, `consume_job_result` releases its slot in the cancelled
waiter's `finally` while the SQLite worker thread can still be active. A replacement request can
then enter the saturated pool. Transfer the permit to the actual executor operation. Hold four DB
calls open, cancel their waiters, and verify that a fifth gets 429 until a backing call completes.

**Optional — Reuse the existing presentation helper for the same status mapping.** In a changed
`web/src/screens/` component, an inline mapping currently renders the same labels as the shared
helper, with equivalent tests. Call the helper so the next label change has one owner. Verify
that the adapter/presentation tests still give the same output. This is an illustrative finding.

<!-- Upstream copyright and permission notice
MIT License

Copyright (c) 2023 Anthropic

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
-->
