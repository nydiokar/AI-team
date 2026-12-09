# Engineering details

## Python

- Check the supported Python floor before using syntax. Prefer built-in generics and `X | None`
  where supported. Annotate parameters and return types, including `-> None`, at changed
  contracts. Narrow `Any` at entry. Use the project's validated model for structured input and
  explicit defaults or bounds where the caller depends on them.
- Group standard-library, third-party, and local imports. Let the configured sorter and formatter
  decide details. A local import needs a reason such as an optional extra or a verified cycle.
  Verify startup with the optional package absent. Prefer module-level helpers for stateless
  behavior over a class that just namespaces functions.
- Catch specific recoverable exceptions and chain translated errors. A broad isolation catch
  must preserve cancellation and required failure semantics. Inspect callable support before
  invoking an effect. Catching an internal `TypeError` and replaying with a different signature
  can execute twice.
- Pair acquisitions with `with`, `async with`, or `finally`, including partial acquisition.
  Check the actual lifetime contract. A SQLite connection context handles transactions and
  leaves the connection open. Track and reap owned children on shutdown and exception paths.

## TypeScript and UI

- Use strict types, `import type` where required by module settings, and erasable syntax where
  configured. Narrow `unknown`, nullable values, and discriminated unions. Replace double casts,
  unguarded non-null assertions, and broad suppressions with an enforced check or typed adapter.
- Normalize wire fields, statuses, and units once at the adapter. Keep server state under its query
  owner. Include every response-shaping input in the cache key and gate requests on prerequisites.
  On identity change, verify placeholder data cannot show another record. Invalidate affected
  queries and refetch after a stream gap.
- Bound dedupe state independently of the visible event list. Abort obsolete requests, clean up
  subscriptions and timers, and verify stale responses cannot win. For changed interactions,
  check loading and failure feedback, keyboard operation, and accessible names.

## Runtime boundaries

- Bind permissions to stored resource ownership and operation scope. Test denied mutations as
  well as denied responses. Check containment where paths are resolved, use parameterized SQL
  and structured subprocess arguments, and keep credential values out of build inputs and
  diagnostics. Redact discovered secrets and distinguish removal from rotation.
- Check streamed size before parsing, aggregate memory under concurrent load, saturation behavior,
  and dependency failure. Offload blocking work to an existing bounded executor. Separate body,
  lock, operation, and response deadlines or explicitly record which work remains unbounded.
- Test response loss after commit, duplicate delivery, stale claims, and death before
  acknowledgement when relevant. Bound retries and back off when a dependency must recover.
  Protect read-modify-write with conditional updates. Batch repeated data access and ensure
  bounded scans progress beyond their first page.

## Verification

- Use strict fakes at the expensive edge, real validation/adapters/transactions at the seam in
  question, and representative error shapes. A fixture that creates a missing attribute or always
  starts ready can hide broken production wiring. Coordinate races with a barrier or injected
  clock. Hold backing work open when testing that cancellation preserves capacity or ownership.
- For migrations, start from historical data and run the real upgrade. For interfaces, inspect
  actual bytes and read them with the consumer. Open generated artifacts with their intended
  parser. Run changed executable examples from clean state with safe fixtures and check the
  documented output. Assert counts or durable state after retry or rejection when results
  alone can lie.
- Use project-declared format, lint, type, and test commands on implicated files. Check
  suppressions for narrow scope and a concrete reason. Report a check that was skipped, advisory,
  or polluted by an existing base failure distinctly from a passing gate.

## Dependencies and CI

- Demonstrate a gap in the current stack before adding a package. Check provenance, license,
  maintenance, advisories, transitive costs, and supported runtimes. For upgrades inspect
  breaking changes and changed defaults. Update the manifest and lock/constraints together.
  Verify a fresh frozen or constrained install, including affected extras and images.
- Verify event, PR base/head, permissions, and checkout ref before trusting a workflow. For manual
  PR reruns resolve PR metadata explicitly. Never couple untrusted checkout code to privileged
  credentials. Fetch enough history for the diff. Scope optional jobs by affected paths only when
  their dependency closure is understood. Preserve required check results for affected changes.
- Key caches on dependency and build inputs. Blocking steps must propagate failures. Use
  `continue-on-error` only for advisory work, `$GITHUB_OUTPUT` for step values, and
  `$GITHUB_STEP_SUMMARY` for safe results with a local reproduction command. Verify migration
  compatibility, rollout order, and rollback using representative supported versions.
