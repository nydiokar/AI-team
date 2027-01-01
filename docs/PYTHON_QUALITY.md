# Python quality

The supported floor is Python 3.12. The project metadata, Ruff target, mypy
target, CI runners and runtime image use 3.12. uv resolves the development and
test groups in `uv.lock`. This change keeps the runtime package versions from
PR #353 and uses the existing locked Ruff 0.17.7, mypy 2.5.0 and pytest 9.2.0.
Ruff handles lint and formatting at the existing 100-column setting. Black
and its hook were removed after converting the Python tree to Ruff's format.
Document examples and generated web assets are outside the Python formatter's
file types.

## Operator and contributor commands

Run from the repository root with uv 0.13.16 or newer.

```bash
uv sync --locked --extra telegram
uv run --locked ruff check .
uv run --locked python scripts/quality/check_ruff_debt.py
uv run --locked ruff check . --fix --no-unsafe-fixes
uv run --locked ruff format .
uv run --locked ruff format --check .
uv run --locked python scripts/quality/check_types.py
uv run --locked python scripts/quality/check_guard_unknown.py
uv run --locked python scripts/quality/check_async_blocking.py
uv run --locked python scripts/quality/check_openapi.py
uv run --locked python scripts/quality/check_route_contracts.py
uv run --locked python agents/skills/architecture-pathway-audit/scripts/policy_gate.py
uv run --locked pytest --tb=short tests/test_python_quality.py tests/test_registration_contracts.py agents/skills/architecture-pathway-audit/tests
uv run --locked pre-commit install
uv run --locked pre-commit run --all-files
```

The hooks apply safe fixes and format staged Python files. Review and re-stage
their edits. The CI `test` job runs check-only lint, formatting, type and
architecture checks before its full safe test collection. The
`isolated-docker` job runs the suite without external network access and
exercises the native agents against local fixtures. Use both PR checks for
complete verification. Keep local pytest invocations targeted under the
project test-cost guard.

## Workflow changes

A pull request may change CI workflows, but must not certify itself. **Put a
change under `.github/workflows/` or `.github/actions/` in its own pull request,
and merge it first.** Only other `.github` files, Markdown,
`scripts/quality/check_workflow_changes.py` and its test may go with it. A job
named `test`, `isolated-docker` or `workflow-gate` may exist only once, in the
workflow that owns it, and a job name may not be computed by an expression.

`workflow-gate.yml` enforces this. It runs on `pull_request_target`, so GitHub
takes its definition from the default branch, and it reads the head commit as
git data without running anything from it.

**These pass without a person:** a `run` step added at the end of a required job, a
newer version tag of the same action (`@v7` to `@v8`, as Dependabot does), and
changes to jobs and workflows that are not required. The log and step summary
list them.

**Everything else that can weaken a required check needs approval:** any other
change to `test`, `isolated-docker`, a job they `needs`, the other top-level keys
of `ci.yml`, a local action, a reusable workflow a required job calls,
`workflow-gate.yml` or the gate script (also without a workflow change). The
approval is a pull request review by a person with write access who did not open
the pull request, on exactly the head commit, not dismissed and not followed by
their request for changes. Then re-run the gate job: Actions, Workflow gate, the
latest run, "Re-run failed jobs". A re-run keeps the original commit and ref
([GitHub](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/re-run-workflows-and-jobs))
and is possible for 30 days; after that, close and reopen the pull request.

To repeat the verdict locally:
`uv run --locked python scripts/quality/check_workflow_changes.py --base origin/main --head HEAD`.

### Making it binding (repository owner)

Two settings, in this order, after `workflow-gate.yml` is on `main`.

1. **Allow the event.** GitHub
   [blocks `pull_request_target` by default](https://docs.github.com/en/actions/reference/security/securely-using-pull_request_target)
   in public repositories, so without an Actions policy the gate never runs
   ([policy API](https://docs.github.com/en/rest/actions/policies); also under
   Settings, Actions, Policies):

```bash
gh api --method POST repos/nydiokar/AI-team/actions/policies --input - <<'JSON'
{
  "name": "Allow the workflow gate",
  "enforcement": "active",
  "conditions": {"workflow_path": {
    "include": [".github/workflows/workflow-gate.yml"], "exclude": []}},
  "rules": [{"type": "restrict_action_events",
             "parameters": {"allowed_events": ["pull_request_target"]}}]
}
JSON
```

2. **Require the check**, only after a trial pull request shows `workflow-gate`.
   Open pull requests then need a new push or "Update branch". This replaces the
   ruleset with its current values plus the third check (compare first with
   `gh api repos/nydiokar/AI-team/rulesets/29750816`):

```bash
gh api --method PUT repos/nydiokar/AI-team/rulesets/29750816 --input - <<'JSON'
{
  "name": "Main quality gate",
  "target": "branch",
  "enforcement": "active",
  "bypass_actors": [],
  "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
  "rules": [
    {"type": "deletion"},
    {"type": "non_fast_forward"},
    {"type": "required_status_checks", "parameters": {
      "strict_required_status_checks_policy": true,
      "do_not_enforce_on_create": false,
      "required_status_checks": [
        {"context": "test", "integration_id": 15368},
        {"context": "isolated-docker", "integration_id": 15368},
        {"context": "workflow-gate", "integration_id": 15368}
      ]
    }}
  ]
}
JSON
```

### Limits

- The approval needs a second account, not a second mind: one person with two
  accounts, or any other writer, satisfies it, even one who pushed commits to the
  pull request.
- **Anyone with write access can still forge a required check.** The checks are
  pinned to the GitHub Actions app, and a workflow on any branch can request
  `checks: write` and report one under a required name. Forks get a read-only
  token. Closing this needs the gate to report through its own GitHub App.
- With no second account available, the owner removes `workflow-gate` from the
  ruleset, merges, and adds it back. The ruleset history shows it. The owner can
  also disable the ruleset, the event policy or the workflow at any time.
- `test` and `isolated-docker` still run code from the pull request: tests,
  checkers under `scripts/`, `pyproject.toml`, package scripts and the Dockerfile.
  A code-only change can weaken them and the gate passes it. Non-required jobs can
  reach required ones through caches.
- Third-party actions are referenced by tag, which its publisher can move.

## Baseline and remediation

At `0f149e9`, Ruff had a Python target and line length but used its default
lint selection, which omits UP. The uv migration preserved optional local
Ruff, Black and mypy hooks. GitHub CI checked tests and isolated Docker
without checking lint, formatting or type diagnostics. The local dispatch
hook renders the dispatch index on a best-effort basis and has no quality
enforcement role.

| Check | Base | Candidate |
|---|---:|---:|
| Ruff UP | 3,973 | 0 active, one documented UP036 guard |
| Ruff default selection on base | 6,123 | Replaced by the selected rule set |
| All proposed Ruff families combined | 23,494 before exceptions | Evaluated as individual rules |
| Configured Ruff lint and format | Previously unenforced | 0 diagnostics, format check passes |
| mypy, src and config | 1,023 | 1,013 inherited, 0 new |

`ruff check . --select UP --fix` fixed 3,791 diagnostics in commit
`396729a`. The existing GitHub workflow ran against that commit before
the remaining changes were published.

| Residual after safe fixes | Resolution |
|---|---|
| 174 UP035 | Removed unused typing aliases left after annotation modernization. The counts were Dict 79, List 76, Tuple 17, Set 1 and Deque 1. The replacement annotation types are `dict`, `list`, `tuple`, `set` and `collections.deque`. Ruff had already migrated 39 imports of Callable, Awaitable, Iterable, Iterator, Generator, Mapping and Sequence from `typing` to `collections.abc`. Consumers include Pydantic models, gateway and worker interfaces, adapters, scripts and tests. Python 3.12 supports these types directly. |
| 5 UP031 | Converted SQL placeholder construction, the Windows process-query argument and test strings. SQL values still use bound parameters. |
| 1 UP047 | Used 3.12 type parameters on the internal quota request helper. Its model bound and request execution stay the same. |
| 1 UP022 | Used `capture_output=True` for the process-query call with both pipes and the existing timeout. |
| 1 UP036 | Retained the direct-launch runtime version check in `src/__init__.py`. The version-guard test exercises the user-facing failure on older interpreters. |

The mypy gate fingerprints inherited diagnostics by file, rule and message,
including occurrence counts. New diagnostics fail CI. The baseline may be
reduced when errors are fixed. It does not change mypy's source coverage or
match arbitrary messages on opted-out files. Remove entries when addressing
type debt. The gate covers the historical `src` and `config` targets.

`check_guard_unknown.py` covers the functions that decide whether something may
happen (approval, closure, admission, claim, takeover, reaper). When such a
function cannot read its database, file or process table it must raise or return
its stated refusal, never "clear", "empty" or "allowed". Add a new guard to
`GUARDS` in that file, and update the entry when you rename one: a missing guard
fails the check. The module docstring describes the marker for a handler that is
legitimately best-effort.

`check_async_blocking.py` fails a new direct store call in an `async def` under
`src/`. Move the whole operation to a thread, as one function, so that its reads
and writes stay consistent. The calls that existed when the check landed are in
`async_blocking_baseline.py`, one line per occurrence of file, function and
call; CI compares it with the base revision and refuses added entries. After
removing a call, run it with `--reduce`. Declare a new synchronous function that
reads or writes the store, and is called from async code, in `WRAPPERS`. The
module docstring states what the check does not see.

## Rule selection

| Rules in the initial gate | Why |
|---|---|
| UP, selected F and E/W, I | Modernization, undefined names and invalid exports, unused imports, syntax and whitespace, consistent import groups |
| Selected B, RUF, PLE and PLW | Mutable defaults, invalid exceptions, likely ineffective expressions, invalid loop/mapping constructs and other correctness errors |
| DTZ003/004/006 | Deprecated UTC calls and implicit local conversion. Legacy UTC arithmetic retains its existing timestamp representation. |
| ASYNC210/221/222 | Blocking HTTP and process operations Ruff can recognize in async bodies |
| Selected S | Hardcoded credential patterns, insecure TLS options, dangerous execution APIs and shell-related calls |
| Selected PERF, SIM, A, T20, RET and TRY | High-signal iteration, boolean simplification, selected name shadowing, accidental pprint, and trivial return and re-raise cleanup |

Ruff's exact selectors and exceptions live in `pyproject.toml`.
E501 is deferred because the formatter handles suitable lines and long
strings or comments often need individual edits. E402 and several F rules
remain deferred because the repository deliberately configures imports in
some entry points, and the remaining redefinitions and unused values need
review for test coverage and import side effects. BLE001 and S110/S112
produced hundreds of hits, including intentional best-effort recovery
boundaries. Tightening them globally requires auditing what must propagate
at each boundary. T201 would flag intended CLI and operational output.
Full DTZ, ASYNC, SIM, PERF, TRY and RET contain findings that need separate
review of timestamp representations, thread and process ownership, or
control flow. Deferred S rules include dynamic SQL, temporary paths and
executable resolution where syntax alone cannot distinguish the contract
from a genuine defect.

S105–S107 are waived for synthetic credentials in tests and individually
named local test scripts. The SQL token scanner uses grammar tokens that
match the same heuristic. Inline exceptions cover literal accounting modes,
the direct Python version guard, the SDK and Ollama import probes, local
wall-time retention in the CLI and the watched-job shell command contract.
The shell exception retains support for intentional pipelines.

Pyright's `reportDeprecated` recognizes symbols marked deprecated. The
existing mypy checker supports PEP 702 through its `deprecated` error code,
so the gate uses that capability. It found two watcher uses of
`asyncio.iscoroutinefunction`, replaced by `inspect.iscoroutinefunction`.
Pylint's deprecated-module and deprecated-method diagnostics overlap with
this combination of Ruff, mypy and runtime warnings. No second analyzer is
required for the verified coverage.
[Pyright configuration](https://github.com/microsoft/pyright/blob/main/docs/configuration.md)
[Pylint diagnostics](https://pylint.readthedocs.io/en/stable/user_guide/messages/messages_overview.html)
[Mypy deprecated diagnostics](https://mypy.readthedocs.io/en/stable/error_code_list2.html#check-that-imported-or-used-feature-is-deprecated-deprecated)

## Deterministic boundaries and evidence

- The architecture gate enforces who may open the controller database and who
  may write its tables and contested columns, keeps retired names out, and
  prevents worker code from referencing or importing the controller's MeshDB
  entry points. [Changing a rule](../agents/skills/architecture-pathway-audit/README.md#change-a-rule)
  takes its own pull request. Tests exercise authorized ownership, prohibited access and
  the worker import rule using temporary repositories. Static SQL analysis
  reports unresolved sites. The existing database authority process tests
  exercise the runtime owner boundary.
- The Python quality tests require explicit socket timeouts in direct
  urllib calls under `src/`. Fixtures cover accepted bounded calls and
  rejected missing, zero and None values, including import aliases. The
  check covers direct syntax and cannot prove that a dynamic timeout is
  positive, or bound an entire response or retry sequence.
- Existing transition, recovery and quota-boundary tests exercise the
  actual service contracts. The new rules leave request concurrency, body
  size, timeouts, malformed input handling and backing-resource failure
  semantics in the existing quota helper and API implementation. Ruff
  can flag the selected hardcoded credential and blocking operation forms.
  Dynamic credentials in logs, swallowed exceptions, indirect blocking
  calls that `check_async_blocking.py` does not resolve and runtime-generated
  SQL still need review and behavioral tests.
- Pytest treats DeprecationWarning and PendingDeprecationWarning as errors.
  The clean-base four-file selection passed 31 tests and emitted one
  application warning from stale-claim cleanup. The replacement preserves
  the legacy UTC comparison. No dependency warning filter is configured.
- Failure-injection fixtures check that the configured Ruff command rejects
  a legacy annotation, that format check rejects bad formatting, that mypy
  rejects a new assignment error, and that pytest rejects a runtime
  deprecation. The same fixtures verify safe remediation and rerun lint and
  format on the corrected file.

GitHub branch settings were unprotected at baseline and the effective rules
endpoint returned no rules. A repository administrator must protect
`main` and require both `CI / test` and `CI / isolated-docker` to prevent
merging or direct pushes around the checks. The workflow itself propagates
a failure from every quality step.


## Deferred Ruff regression gate

CI checks `F811`, `F841`, `DTZ`, `ASYNC`, `S110`, `S112` and `BLE001`
with the locked Ruff JSON reporter. These rules cover redefinitions, lost
assignments, datetime representation, event-loop blocking, and exception
handling. The original clean checks still run directly. F811 is strict
there too after the fixture cleanup.

The debt scan includes tracked Python files even if ignored, plus visible
untracked Python files for local feedback. It uses an isolated Ruff policy
and processes inline waivers as findings. The ledger records a repository
path, rule, normalized message, and hash of the enclosing named scope and
syntax. F811 includes the original declaration and drops the absolute
origin line from its message. Formatting, comments and line movement do
not increase debt. Meaningful edits to an inherited statement or exception
handler can change its fingerprint. Resolve or review the affected finding
before moving it to a new source identity.

CI compares each occurrence in the committed ledger to the trusted base
commit's ledger. The first rollout uses the immutable snapshot in
`408fefe` while the base has no ledger. Adding ledger entries or restoring
retired entries fails CI, even when the edited ledger matches the source.
New findings print their location, rule and message. Once a finding is
resolved, retire its entries before committing:

```bash
uv run --locked python scripts/quality/check_ruff_debt.py --reduce
uv run --locked python scripts/quality/check_ruff_debt.py
uv run --locked pytest --tb=short tests/test_ruff_debt_gate.py
```

The failure-injection test exercises a newly added finding hidden behind
`noqa`, duplicate counts, ignore configuration, ledger expansion, stale
entries and retirement against both bootstrap and regular base commits.
Changes to the checker, selected policy or initial snapshot require review
of the enforcement files themselves. Require the existing CI jobs and
enforcement-file review through repository protections to make this policy
mandatory for all merges.

The initial isolated scan counted 1,367 findings, including pre-existing
inline waivers. The follow-up retires 90 and leaves 1,277 inherited.
Explicit pytest fixture re-exports preserve registration and retire 79
F811 findings. The mesh-health singleton test no longer redefines an
import, and the worker authorization test now expects the exact fencing
exception. Approval recovery skips malformed stored objects and still
recognizes rejected proposals. The claim reaper preserves legacy naive
UTC subtraction while handling offsets, and watcher path resolution
runs outside the event loop.

Intentional cleanup boundaries still include best-effort scheduler nudges
with polling as a backstop, rollback cleanup that preserves the primary
error, and parser fallbacks for known historical formats. They stay
visible in the ledger until their behavior is verified in context.

### Timestamp and async residue (issue #365)

The remaining `DTZ`/`ASYNC` findings were classified by caller contract
before any edit; only findings whose change was behavior-preserving were
retired:

- **Production clocks:** every `src/` clock already stores UTC-aware ISO
  through `now_iso()`; there are no production `DTZ` findings. The sample
  artifact writer in `main.py` now reads `datetime.now(UTC)` once for both
  the task id and the stored `timestamp`, so the schema-validated value
  carries an explicit `+00:00` offset (`tests/test_artifact_schema.py`).
- **Deliberate local wall time:** `_clean_artifacts` compares naive local
  `now()` against naive local mtimes on purpose, to keep calendar-day
  retention stable across DST. A one-sided tz fix would break retention,
  so it stays baselined with its existing explanatory comment.
- **Legacy naive UTC / historical fixtures:** the `DTZ001`/`DTZ005`
  findings in `tests/` are intentionally naive persisted fixtures. Readers
  (`parse_iso`, `db._parse_datetime_utc`, reaper clocks) normalize them, so
  rewriting them would erase the legacy-compatibility coverage. New tests
  in `tests/test_timeutil_native_time.py` pin non-UTC offsets and the
  historical naive contract instead. The naive value in
  `test_naive_timestamps_are_rejected` is the deliberate negative fixture
  for the telemetry validator and must remain naive.
- **Async filesystem work:** the per-task archive move in
  `TaskOrchestrator._task_worker` now calls the synchronous
  `archive_task_file()` seam through `asyncio.to_thread`, so `mkdir`,
  `exists` and `replace` no longer block the loop while the log/emit stay
  on-loop (`tests/test_orchestrator_archive.py`). Startup resume in
  `TaskOrchestrator.start` is a single bounded `stat` pass over a small
  pending set and remains a documented deferral. `ASYNC109` findings are
  `timeout` parameters forwarded to SDK/transport calls, not bare sleeps.
  `ASYNC110` findings are bounded readiness polls and bounded test spins
  (event-loop liveness, server readiness, mock synchronization); replacing
  them with `asyncio.sleep`-to-event rewrites would change cancellation
  semantics without removing real blocking work. The quota probe's
  `Path.resolve()` and test setup fixtures stay baselined — re-fingerprinting
  those function bodies would add unauthorized ledger entries.
- **Unused assignments:** the F841 pass dropped only dead bindings while
  keeping every RHS side effect; the one meaningful `context` binding in
  `test_context_is_immutable_and_scoped` was a lost assertion and its
  immutability/scoping assertions were restored.

### Recovery and configuration boundaries (issue #364)

The high-risk suppressed failures were resolved by disposition, not by lint
suppression:

- **Detached-turn reconciliation:** `MeshDB.fail_task` now returns a commit
  signal (`False` only when a `sqlite3.Error` was swallowed for legacy
  callers). `TaskOrchestrator._reconcile_stale_busy_sessions_once` checks it:
  without a commit it leaves the session BUSY, emits `detached_recovery_deferred`
  as a retry signal and emits no `detached_task_recovered`/reconciled event.
  `tests/test_mesh_self_awareness.py` covers both the deferred and committed
  paths.
- **Managed SQLite writes:** both `_write` and `_managed_write` now preserve the
  primary error when `ROLLBACK` fails (via `add_note` on the managed path) and
  drop the poisoned thread-local connection so the next write builds a fresh
  one. Busy-timeout restoration is logged separately as best-effort cleanup.
  `tests/test_db_rollback_recovery.py` pins error identity, connection discard
  and timeout restoration.
- **Scheduler nudge:** the fire-and-forget `create_task` catch is narrowed to
  `(ImportError, TypeError, RuntimeError)` with a debug diagnostic. Commit still
  happens in `_activate_head` before the nudge; polling remains the backstop,
  and `test_A103_03_nudge_failure_does_not_break_activation` still proves a
  failed nudge cannot mask the commit.
- **Authority configuration:** `_validated_default_model` now fails closed
  (returns `None` → catalog default) when the model catalog is unavailable,
  instead of passing an unvalidated env value to a strict backend. Diagnostics
  name only the backend and exception type. `_config_default` in
  `config/models.py` is narrowed to `ImportError`/`AttributeError`.
- **Observability:** `RedactFilter.filter` fails closed with a fixed
  placeholder when redaction raises, and never logs from inside the filter
  (which would recurse). `emit_event` now labels the failing stage, keeps
  payload values out of diagnostics, and reports local write/format failure
  separately from best-effort forwarding. Tests cover redaction failure,
  stage diagnostics and forwarder failure preserving the local line.

The remaining `settings.py` parser-family entries are intentional fallbacks
(numeric/bool floors) and raw-string assignments with no failure mode; they
stay baselined rather than being rewritten for lint alone. Worker recovery
catches retain their explicit retry signals (spool retention, 404/409-only
refusals).

| Risk | Remaining work |
|---|---|
| High | Watcher process ownership and blocking launch work. [Issue #363](https://github.com/nydiokar/AI-team/issues/363) |
| High | Silent and broad failure handling in recovery, storage, scheduler, and authority configuration. [Issue #364](https://github.com/nydiokar/AI-team/issues/364) |
| Moderate to low | Timestamp contracts, remaining filesystem and polling findings, and unused assignments. [Issue #365](https://github.com/nydiokar/AI-team/issues/365) |
