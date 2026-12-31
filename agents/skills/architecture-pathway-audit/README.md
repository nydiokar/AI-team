# Architecture Pathway Audit

Inspect execution paths and check whether an architectural cutover has reached its
declared end state. Three tools serve different purposes:

| Tool | Purpose | Output |
|---|---|---|
| `scripts/contract_check.py` | Retired symbols, layer boundaries, database connection, table and column ownership at a git revision | File/line violations and exit status |
| `scripts/policy_gate.py` | Every binding contract at once, judged by this revision's rules or the base revision's | The same, plus every change to the rules |
| `scripts/pathway_explorer.py` | FastAPI routes, calls, shared SQL tables and competing implementations | Browser explorer, HTML snapshot and JSON report |

The explorer produces structural facts and candidates. Confirm defects by reading
the implicated implementations, callers, configuration and consumers. No tool here
proves runtime correctness or deployment state.

## Requirements

Use the repository's configured Python version and development environment
(`pyproject.toml`; AI-Team requires Python 3.12+). The contract checker uses
Pydantic 2 and PyYAML. Follow the project's dependency installation workflow.

The explorer also requires `codebase-memory-mcp`. Supply `--cbm /absolute/path`,
set `CBM_BIN`, or put it on `PATH`; Linux also checks
`~/.local/bin/codebase-memory-mcp`. Obtain the binary from the
[upstream releases](https://github.com/DeusData/codebase-memory-mcp/releases) and
verify its published checksum. Tested versions and measurements live in
[MEASUREMENTS.md](MEASUREMENTS.md).

## Check a declared end state

Run from the repository root:

```bash
uv run --locked --no-sync python .claude/skills/architecture-pathway-audit/scripts/contract_check.py --contract .ai/dispatch/AGENT_102_UNIFY_BACKEND_PATHWAYS.md --rev HEAD --json /tmp/architecture-contract.json
```

`--contract` accepts YAML or a Markdown packet containing exactly one
`arch-contract` fenced YAML block. `--repo` selects the repository. Omit `--rev`
to inspect working files, including untracked files that are not ignored.

```yaml
scope: [src, scripts]
retired: [old_send]
retired_patterns: ['^run_legacy_']
forbidden_in:
  src/backends: ['^timeout_seconds$']
stores:
  agent_inbox:
    writers: [src/control/agent_inbox.py]
waivers:
  - match: 'retired:old_send'
    path: scripts/migrate_legacy.py
    reason: 'Reads the old format for the documented one-time migration.'
```

Scope entries select git paths; `exclude` skips path prefixes/globs. Store rules
accept file globs or `path::qualified_function` globs. An omitted reader/writer
constraint permits that access; an empty list permits nobody. Choose constraints
around actual responsibilities: lifecycle queries are not necessarily competing
pending-state read models.

For AI-Team inbox ownership, use `contracts/agent_inbox.yaml` with
`tests/test_a104_single_pending_source.py`. The contract checks store access.
The repository test checks that wake production and activation consult
`pending_for` and agree on message state.

Exit statuses: **0** completed applicable checks with no unwaived violations;
**1** completed checks with violations; **2** invalid or incomplete required
analysis. Required scope paths that resolve to no scanned files, skipped input
and Python parse errors prevent a passing verdict. SQL access facts retain the
execution site and declaration where available. Schema-qualified and quoted
identifiers are recognized, CTE references respect statement scope and SQL
examples in docstrings do not create accesses. Unsupported dynamic SQL remains
visible as a coverage limitation. Comments are ignored. Tests and historical
references may require explicit, reasoned waivers.

In AI-Team, `scripts/dispatch/dispatch_state.py --set <job> status done` runs the
checker against `HEAD` when the packet contains an `arch-contract` block. This is
an opt-in check of declared assertions. Frozen examples in `benchmark/history/`
preserve historical intent and need not match a maintained packet's later waivers.

## Rules every pull request must meet

The `test` CI job runs the gate twice. First the base revision's copy of the scripts and
contracts reads the change as data, before any of its code is installed or run. Then the
change's own copy runs.

```bash
uv run --locked python agents/skills/architecture-pathway-audit/scripts/policy_gate.py
uv run --locked python agents/skills/architecture-pathway-audit/scripts/policy_gate.py --policy-rev origin/main
```

Binding contracts are `contracts/*.yaml` and the `arch-contract` block of every dispatch packet
that is `status: done` or says `enforce: true`. `contracts/controller_db.yaml` holds the rules for
the controller database:

| Key | Rule |
|---|---|
| `connections` | Who may open a database. Built-in drivers and the listed constructors count, also through aliases. |
| `stores` | Who may read or write a table. `'*'` covers every table without its own entry. |
| `fields` | Who may write a column. |
| `callers` | Which functions may call, define or otherwise reference a function that writes for others. |
| `named_in` | Where caller names may appear as literal data. References and direct attribute lookups still require a caller allowance. Connection and SQL checks still run there. |
| `dynamic_sql` | The reviewed list of SQL statements the checker cannot read. |

### Change a rule

1. **Tightening** a rule may travel with the code that makes it true.
2. **Loosening** a rule, or changing it in a way the checker cannot prove at least as strict, goes
   in its own pull request first. The `POLICY CHANGE` warning identifies the differences. Use
   `--json` for the full list if the terminal report is truncated. The code that needs the rule
   follows in the next PR. Loosening a rule and changing governed code together fails.
3. **SQL the checker cannot read** fails with its file and function. Prefer writing the statement
   so it can be read, using a constant or `?` placeholders. To add or change a listed statement,
   commit the draft SQL code on a separate local branch. Run this from a policy-only checkout with
   access to that revision:

```bash
uv run --locked python agents/skills/architecture-pathway-audit/scripts/contract_check.py \
  --contract agents/skills/architecture-pathway-audit/contracts/controller_db.yaml \
  --rev <draft-sql-revision> --sql-list add
```

Commit only the list in the policy PR. `add` keeps the old entry, so both versions of a changed
statement are covered during rollout. Once the list lands, update the code branch from the new
base and submit the code PR. When the old statement is gone, run the same command with
`--rev HEAD --sql-list prune` on a checkout containing the landed code. For a removal alone,
land the code first and then prune the unused entry.

The list matches the resolved SQL text or template, along with the unresolved parts. Entries
with known SQL identity can move if their old occurrence is gone. Copies require their own
entries. Entries with unknown tables or unread SQL are bound to their file and function.
The current list has 22 such executions:

- `scripts/a104_seed_inbox.py::_q`
- `scripts/db_authority_report.py::_table_divergence` (4)
- `scripts/prototypes/consequential_decision.py::PaletteConsumer.initialize`
- `src/backends/opencode.py::_native_store`
- `src/control/db.py::MeshDB` methods `_add_column_if_missing`, `_ensure_merged_schema`,
  `_ensure_substrate_columns`, `_run_migrations` (2), `_stale_claim_page`,
  `_stale_claim_page.page`, `count_flow_events`, `has_flow_event`, `latest_spec_review`
  and `list_session_case_links`
- `src/control/telemetry_store.py::TelemetryStore.list_turns`
- `src/services/quota_window_coordinator.py::QuotaWindowStore._delete_batched` and
  `QuotaWindowStore._init_schema`
- `src/services/session_search.py::search_sessions`

### What the gate cannot do

- A pull request runs its own `ci.yml`, so it can remove the step. Edits to workflows, the scripts
  here and `scripts/quality/` are reported, not blocked. Only repository settings can block them.
- It does not see names computed at runtime, SQL or connections reached through a helper in another
  module, or `sqlite3` started as a program.
- An owner that is allowed to open a database is not checked for which file it opens.
- A read-only place is judged from the source of the target: `uri=True`, `mode=ro` in every
  branch of a conditional written there, and no `mode=rw`. A target built elsewhere, or a
  `mode=ro` that is only an argument to a call, is not followed, so it can accept a connection
  that opens writable.
- Python outside `src`, `scripts`, `config` and the top-level entry points is not covered by
  `controller_db.yaml`. Add a new code directory to its `scope`.

## Explore execution paths

```bash
uv run --locked --no-sync python .claude/skills/architecture-pathway-audit/scripts/pathway_explorer.py --repo . --scope src --project ai-team-local-audit
```

Indexes only `src/`, serves `http://127.0.0.1:8766/` and opens a browser. In the 2D
explorer, select a route, expand downstream/upstream and inspect Coverage alongside
the evidence. Ctrl+C stops the explorer; CBM 0.11.0 uses a session-managed daemon that stops with its last session.
Use a disposable native cache for a test run.

For a bounded batch sweep without a server:

```bash
uv run --locked --no-sync python .claude/skills/architecture-pathway-audit/scripts/pathway_explorer.py --repo . --scope src --project ai-team-local-audit --no-serve --sweep-depth 6 --sweep-cap 600 --roots all --out .arch-audit/pathways.html --report .arch-audit/findings.json
```

| Option | Purpose |
|---|---|
| `--scope` | Existing folder inside `--repo`; `.` selects the repository |
| `--roots routes` / `--roots all` | Routes only, or routes plus unreferenced public callables; private entry points are not all-root seeds |
| `--sweep-depth`, `--sweep-cap` | Bound recursive exploration per root |
| `--neighbors`, `--timeout` | CBM page size and query timeout |
| `--cache-dir` | Explicit cache; Linux default is under `~/.cache/architecture-pathway-audit/` |
| `--refresh` | Reindex and drop cached expansions |
| `--no-open`, `--port`, `--no-serve` | Browser launch, local port, or write artifacts and exit |
| `--baseline` | Reviewed acknowledgements; default `.arch-audit/baseline.json` |
| `--baseline-update` | Acknowledge the emitted findings on a completed sweep after review |
| `--findings-offset` | Return the next evidence page using the previous report’s `next_findings_offset` |

The logical project name identifies graph nodes. Native indexes are keyed by source, scope and CBM binary identity. Parser or
tool changes discard the explorer cache. A new native index generation discards
adjacency but keeps AST facts whose file contents match. The Python AST adapter resolves
router prefixes, factories and `include_router` chains, supplementing CBM's graph
with nested-function calls and SQL accesses. Findings retain evidence provenance.

Rules cover convergence and diverge/rejoin facts; bypass, configuration divergence,
multiple writers, package cycles, similar/sibling implementations, behavioral twins
and matching footprints; orphan SQL media, truncated windows and split readers.
Similar structure can be intentional. Baselines mark findings `known` without
hiding them; vanished IDs appear as `stale_ids`.

## Interpret coverage before findings

Read the JSON report’s `run`, `coverage` and `analysis_scope` fields together.
The run identifies the current attempt, source digest, effective scope, analysis
stage and errors. The JSON report is the canonical artifact. Match its
`run.id` to the run shown in the HTML snapshot before using that snapshot as
evidence. A batch run returns **2** when required analysis is incomplete
or failed, including a deliberately bounded partial batch. Exit **0** means the
declared sweep completed. An interactive server can show partial coverage and
continue to serve. Inspect `run.status` and finding omissions together. A completed zero means
only that the declared static checks emitted no matching findings on the
specified input. Consumers should read `run.required_analysis_complete` and check the report counts.

The report includes the number of findings before and after per-kind output
bounds and the continuation offset for omitted evidence. To retrieve additional
evidence, repeat the command against the same source and options, with
`--findings-offset` set to the previous report’s `next_findings_offset`. Match
source digest and settings before comparing pages. Known/stale baseline metadata
and mechanical facts remain distinct from candidate findings. Baseline updates
require a completed, unpaged result. SQL candidates disclose capped per-finding samples; the canonical
JSON provides the checked SQL edges for reviewing omitted source evidence.
Semantic defects require source and behavioral review.

Dynamic dispatch, unknown receiver types, callbacks, conditional registration and
sub-app mounts limit coverage. Scope may exclude scripts, config, frontend code
or another process that changes behavior. A call graph cannot prove statement
order, authorization, transactions or failure recovery.

## Verify the tool

Run only the skill's tests; they use disposable fixtures and do not invoke a paid
coding-agent CLI:

```bash
uv run --locked --group dev --group test pytest .claude/skills/architecture-pathway-audit/tests --tb=short
```

`test_real_cbm.py` exercises the real binary, expansion, cache reuse/invalidation
and competing-path detection. It skips when CBM is missing.

Run and score the bundled corpus using the verified CBM release and a disposable
results directory. The runner records one manifest per invocation and returns
nonzero if any required analysis fails or omits findings.

```bash
audit_dir=.claude/skills/architecture-pathway-audit/benchmark
audit_out=$(mktemp -d)
uv run --locked --no-sync python "$audit_dir/run_corpus.py" "$audit_dir/corpus" "$audit_out"
uv run --locked --no-sync python "$audit_dir/score.py" "$audit_dir/corpus" "$audit_out"
```

The exact source labels identify candidate localization independently from
verified contract violations. Structural facts never count as localization.
Benign controls have their own flagged and unknown counts. See
`tests/test_benchmark.py` for independent SQLite replay of the ledger witnesses
and [MEASUREMENTS.md](MEASUREMENTS.md) for results.
