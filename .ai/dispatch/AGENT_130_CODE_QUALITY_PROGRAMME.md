```yaml
job_id: AGENT_130_CODE_QUALITY_PROGRAMME
created_at: "2026-12-30T10:46:36.286848+00:00"        # CANONICAL — set once at dispatch, never derive again
status: done              # ready | active | blocked | done | dead
owner: "manager session 8cd8daab457b"
depends_on: []
results_ref: DISPATCH_LOG.md#A130             # -> DISPATCH_LOG.md section with the verdict prose
evidence: [".ai/dispatch/evidence/A130_DISPOSITION.md","scripts/quality/check_async_blocking.py","scripts/quality/check_guard_unknown.py","scripts/quality/check_invented_attrs.py","scripts/quality/check_openapi.py","agents/skills/architecture-pathway-audit/contracts/controller_db.yaml"]                  # artifact paths that PROVE it ran (checked to exist)
updated_at: "2026-12-31T22:14:39.137617+00:00"
```

# DISPATCH — 130 · Repair recurring code-quality failures and enforce their controls (#325)

**Level:** 3 (crosses database, API, CI and web boundaries) · **Type:** code and docs
**Authored:** 2026-12-30 · **Depends on:** none. Coordinates with [A111](AGENT_111_INTENT_ALIGNED_VERIFIED_CLOSURE.md)
**Branch:** one `fix/a130-*` branch, worktree and PR per work package
**Authorization:** on 2026-12-30 the operator directed autonomous completion of [#325](https://github.com/nydiokar/AI-team/issues/325).

> **Read this first.** [#325](https://github.com/nydiokar/AI-team/issues/325) is the programme tracker. Its
> comment titled **"A130 execution ledger"** holds live task state: worker, model, commits, verification,
> defects and next action. This packet holds the plan and the reconciled baseline. The
> [design](../../docs/CODE_QUALITY_CONTROLS_DESIGN.md) and
> [control map](../../docs/harness/CODE_QUALITY_FAILURE_CONTROL_MAP.md) define P1–P6, E1–E17 and X1–X23.

## Why (intent)

Agents copy the patterns they find. Remove the defects that still exist and make each category fail a
required check, so the next change cannot bring it back unnoticed.

## Baseline reconciled against `31d8e22f` on 2026-12-30

The design was written against `c26c4da` (2026-11-15). Read from source unless a command is named.

| Evidence | State now |
|---|---|
| E2 | Open. `list_stale_claims` and `list_stale_managed_children` still open raw connections, closed only on success |
| E3 | Partly fixed. Terminal status and event share one transaction, and protected Cases check everything inside it. The ordinary `close_case` path still checks children, approvals, criteria and rework before the transaction, and commits approval cancellation before those gates can refuse |
| E4 | Open. `_case_has_unresolved_approval` returns `False` on a database error |
| E5 | Open. `SessionStore._shadow_write` logs a mirror failure at debug level and `save` returns nothing |
| E8 | Fixed in production: `_detect_node_restarts_once` imports `get_db`, and its test patches a real attribute. The control is missing: 130 `setattr`/`delattr` calls with `raising=False` remain in 34 test files |
| E9 | Open. Keep, effort and upload read the whole body first. The upload gap is also a recorded deferral |
| E10 | Open. Ignored raw events stay in the web dedupe set |
| E11, E16 | Mostly fixed. Ruff is the only formatter, versions come from `uv.lock`, and an active ruleset requires `test` and `isolated-docker` with no bypass actors. No CI job runs the `web/` type check or unit tests. A deliberate failing change has not been observed |
| E12 | Open. Response schemas are declared but actual payloads are not checked |
| E13 | Mostly fixed. Missing scope, malformed, oversized, docstring, schema-qualified, quoted and CTE probes all give the right result. An aliased call (`e = c.execute; e(Q)`) still reports `CONTRACT MET` with no unresolved site |
| E14 | Open. `set_keep` saves the whole session, and `upsert_session` overwrites status, model, effort and keep fields |
| E15 | Open. `LIMIT 25` is applied before the staleness predicate, always from the oldest row |
| E17 | Open. Keep and effort handlers call the store on the event loop |
| A114 | Withdrawn by the operator on 2026-11-26. Its #325 items are recorded as retired, not rebuilt |

## Work packages

Order follows #325: P5 → P1 → P2 → P3 → P4 → P6. The design allows confirmed database and guard repairs
to start without waiting for lint adoption. W4 touches neither the database nor the checker, so it also
runs early.

| ID | Family | Scope | Depends on |
|---|---|---|---|
| W1 | P5 | `TEST-NO-INVENTED-ATTR`, checker alias gap, `web/` checks in CI, response payload conformance, failing-change rehearsal, docs-only branch rule | none |
| W2 | P1 | E2, E3 remainder, E4, E15 with typed unavailable results | none |
| W3 | P1 | E5, E14 field ownership and honest persistence results | W2 (same file, same worker) |
| W4 | P4 | E9, E10, and E17 in the handlers it touches | none |
| W5 | P2 | `DB-CONNECT-OWNER`, `DB-SQL-OWNER`, `DB-FIELD-OWNER`, `ARCH-*`, registration contracts in CI | W1, W2, W3 |
| W6 | P3 | `GUARD-UNKNOWN`, failure matrices for X5, X11, X16, retry identity | W2, W3 |
| W7 | P6 | Consumer-side evidence for the X records, intake template, stale guidance | W1–W6 |
| W8 | all | Independent adversarial review, disposition of every #325 item, closure | W1–W7 |

## ACCEPTANCE

The completion criteria in #325 apply unchanged. For each package:

1. The defect is reproduced by a test that fails on the parent commit and passes on the candidate.
2. The matching control rejects a bad fixture and accepts a legitimate near-match.
3. The manager has read the diff and re-run the critical checks. W2, W3 and W5 also need an independent
   review by a session that did not write them.
4. Merged, deployed, worker-loaded and observed are reported as separate facts.

## RESERVED DECISIONS (surface, do not guess)

- Retiring the JSON session fallback, any database migration or engine change, credentials, worker restarts.
- Changing repository ruleset settings. The current ruleset may be tested, not edited.
- Absolute limits for native I/O and stored history. Record bounded deferrals instead.

## SCOPE OUT

A second queue, reviewer, approval path or state registry. SDK budget enforcement (A114). Mass reformatting.
Paid or e2e test runs.

## Resume protocol

1. Read the ledger comment on #325, then `get_case_brief` for the Case named there.
2. Compare each open row with `git worktree list`, its branch, its PR and the worker inbox. Git decides.
3. Continue from the row's next action. Do not redo a row marked accepted.

## TRAIL / EVIDENCE

- [Disposition of every #325 requirement](evidence/A130_DISPOSITION.md), with limits and the final review's findings.
- Task history, workers and probes: the ledger comment on [#325](https://github.com/nydiokar/AI-team/issues/325#issuecomment-8218417320).

## Closure

### A130 — SHIPPED, with recorded limits (2027-01-01)

**What changed** (each package closed its defects together with a check in the required `test` job):

| Package | PRs | Result |
|---|---|---|
| W1 | #440, #442 (#441 was the rehearsal, closed unmerged) | Tests cannot invent production attributes; responses are checked against their contract; a failing change is blocked |
| W2, W3 | #438, #443 | Atomic Case close, typed database failures, fair reaping, field-owned session writes |
| W4 | #439 | Body caps, upload bounds, bounded event identities |
| W5 | #446, #448, #449 | One owner per table, field, connection and operation, judged by the base revision's rules |
| W6 | #447 | 47 guards refuse when they cannot tell; retries converge; dead Managers recover per Case |
| W7 | #451 | Consumer evidence for the X records, intake template, API schema check |
| W8 | #453, #454 | Repairs of the independent final review, and `ASYNC-BLOCKING` |

**Verification:** six CI checks were green on the exact head of the last code change, #454 at `a0ceca84`, and its `test` job ran
every new check. The manager reran lint, format, debt, types, the ownership gate and the new tests on that head. The gateway runs
`7a4080a0`; nothing merged after it changes runtime code. Not observed: a rendered browser, a second machine, a paid
turn, and a real dead Manager or refused write in production. The native workers predate A130.

**Final review findings:** M1 to M6 → fixed or corrected; the table is in the disposition document. M1 was a regression this programme
introduced in #447 and had live for 82 minutes on 2026-12-31.

**What follows / continuation plan:**
1. [#452](https://github.com/nydiokar/AI-team/issues/452) owns every remaining limit. Start with the blocking store calls in the
   wake dispatcher and the reapers: they run on every tick.
2. #452 also holds four operator decisions: workflow edits in a PR, durable request keys (needs a migration), `analyze_sessions.py --apply`,
   and the JSON session fallback.
3. The next worker restart, when the operator chooses it, loads the bound on proactive-turn text from #453.
4. Priority returns to the Current Focus in [`.ai/CONTEXT.md`](../CONTEXT.md): A111, then A128.
