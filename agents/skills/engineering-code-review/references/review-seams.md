# AI-Team review seams

Verify these rules at the changed call site and authority. Treat the named files as starting points
at the reviewed revision.

## Shared state and Cases

- Controller `mesh.db` owns shared state. Workers use controller APIs and never open a
  checkout-local copy. Worker claim/result spools and host-local backend stores own recovery
  only. Use `MeshDB` transaction scopes and preserve DB-first reads, fallback provenance, and
  Session JSON records. File-only reads never reactivate retired local Session execution.
- Reuse `SessionService`, `submit_instruction` and managed admission, or `WorkflowService` for
  their operations. Transports use stable reason codes and own display wording. Task completion
  proves execution only. Case closure uses the authoritative transition, with required approvals,
  open child work, and criteria checked there.
- A shared worker bearer does not independently authenticate a submitted node ID. Preserve
  separate Control API and task-server auth and protected Case credential checks. Bind scoped
  authority to action, Case, Session, worker claim, and lifetime. Inspect
  `src/control/routes/cases.py` and the API's actual auth dependency.

## Durable and native work

- Machine-pinned Sessions are host-or-nothing. Wait, requeue, or use explicit operator re-pinning.
  Keep carrier-owned `TurnControl` and native thread/turn identity through resume and recovery.
  Unsubscribe, archive, cancel, and terminal settlement have different native semantics. Preserve
  partial reply, file changes, usage, and structured reasons through dispatch and presentation.
- Reuse managed turn admission and the single `agent_inbox` pending source. Never prune the
  result spool before a matching task/claim receipt. Keep paid actions behind admission, account,
  model and quota policy. An ambiguous native result cannot justify fresh-thread or model
  fallback. Start at `src/control/turn_admission.py` and the affected carrier.

## External service boundaries

- For HTTP, socket, IPC, or queue input, verify execution limits and saturation, memory at 100
  concurrent calls, pre-parse bytes, deadlines, malformed input, and backing failure. Record
  concrete deferrals in the owning packet or [service boundary register](../../../../docs/backend/SERVICE_BOUNDARY_DEFERRALS.md). Reuse
  `BodyCapMiddleware` and `run_turn_mutation_async` for the resources they protect. A SQLite VM
  budget bounds cooperative SQL only. Preserve API wire fields, Pydantic schemas, reason codes,
  and mixed-version worker capability negotiation. For API changes use the response coverage
  test and `scripts/api_docs/generate_api_docs.py` when the schema or errors change.

## Frontend state

- Frontend state owners are TanStack Query for server data, the SSE display feed, and Zustand for
  client-only state. Normalize in transport adapters before rendering.

## Build and rollout

- Use `pyproject.toml` and `uv.lock` for dependencies; `.pre-commit-config.yaml` selects
  the locked local tools for Python checks and
  dependency resolution. Verify Compose/worker image pins and flag precedence at the consuming
  process. Preserve capability gates when either side may still run an older image. When an
  admission flag changes, verify its default and that disabling it blocks new admission
  while allowing previously admitted work to settle. Preserve credential-free,
  network-disabled CI runs, including the native loopback fixtures.

## AI-Team verification

- Keep test guards intact. Use `--tb=short` with pytest. For web changes, check
  `web/tsconfig.app.json` and use `pnpm --dir web typecheck` and
  `pnpm --dir web exec vitest related --run <source>` as applicable. The Docker type check
  does not run Vitest. Use the existing `arch-contract` checker at the reviewed revision for
  declared retirement, layering, or store invariants. Never probe with `python main.py status`
  because it takes the live lock.
