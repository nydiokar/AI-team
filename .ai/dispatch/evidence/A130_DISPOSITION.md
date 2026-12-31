# A130 — Disposition of every requirement in #325

Parent packet: [`AGENT_130_CODE_QUALITY_PROGRAMME.md`](../AGENT_130_CODE_QUALITY_PROGRAMME.md) ·
Issue: [#325](https://github.com/nydiokar/AI-team/issues/325) · Revision: `a16cef68` · 2026-12-31

**Fixed**: repaired here, with a regression test. **Protected**: already right; current test or gate named.
**Limit**: what is left. Unless a row names another owner, open limits belong to
[#452](https://github.com/nydiokar/AI-team/issues/452). A PR number is the evidence index: its body holds the failing-before
runs. `REG` is `tests/test_registration_contracts.py`; `gate` is
`agents/skills/architecture-pathway-audit/scripts/policy_gate.py`.

## 1. Verification (P5)

| # | Requirement | Disposition | Evidence | Limit |
|---|---|---|---|---|
| 1.1 | E8/X7 invented `get_db` | Fixed (production was already right; the control was missing) | #440: `check_invented_attrs.py`, 130 calls cleaned | `delenv`/`delitem` are not checked: they cannot create an attribute |
| 1.2 | Harden the architecture checker | Fixed | #440, #446, #449: aliases, lambdas, defaults, scope, parse and size failures exit 2 | Computed names and SQL built in another module are not followed; README lists 22 such executions |
| 1.3 | Fixtures for each promoted check | Fixed | Tests of the invented-attribute, ownership, guard, async and schema checks (the last two in #454). 35 planted faults caught on #446, 16 more on #449 | |
| 1.4 | One formatter, pinned versions, check-only | Protected | Ruff from `uv.lock`, `check_ruff_debt.py` with an attributable baseline | 1,164 inherited findings stay in the baseline |
| 1.5 | Enforcement seam | Fixed | Rehearsal #441: failing change blocked. Ruleset requires `test` and `isolated-docker`, no bypass. Docs rule corrected in #442. On #448 GitHub ran the base revision's rules against the PR | A PR can edit its own workflow: operator decision 1 |
| 1.6 | E12 real responses match their contract | Fixed | #440: `tests/test_response_conformance.py` | Agent-credential and write routes, error bodies and `Any` fields are not sampled |

## 2. Database operations (P1)

| # | Requirement | Disposition | Evidence | Limit |
|---|---|---|---|---|
| 2.1 | Map connections and owners | Fixed | #446: `contracts/controller_db.yaml` is the map, checked on every PR | Transaction scope (`DB-SCOPE`) is not checked statically |
| 2.2 | E2 raw reaper connections | Fixed | #438; `DB-CONNECT-OWNER` rejects a new one | The old stale-read claim could not be reproduced in 300 commits |
| 2.3 | E3 atomic closure | Fixed | #438: checks, status, event and cleanup in one transaction. Same for the respawn close in #447 | |
| 2.4 | E4 approval lookup | Fixed | #438, #447: an unreadable answer raises; callers answer 503 | |
| 2.5 | E5 persistence acknowledgement | Fixed | #443: commands fail visibly, turn saves are kept as pending and replayed | JSON fallback stays: operator decision |
| 2.6 | E14 stale whole-session writes | Fixed | #443, both orders; `DB-FIELD-OWNER` in #446 | |
| 2.7 | E15 starvation | Fixed | #438: `2*ceil(N/25)` passes from any moment | Position is in memory; a process that never ends a lap has probabilistic coverage |
| 2.8 | E17 blocking handlers | Fixed for the three handlers E17 names, uploads, compact, respawn and resume; the rest **deferred** | #439, #443, #447, #453: `tests/test_loop_responsiveness.py`. `ASYNC-BLOCKING` (#454) refuses a new call | 184 existing calls are listed in `async_blocking_baseline.py`, which may only shrink |
| 2.9 | File-backed transaction evidence | Fixed | #438, #443, #447 (`tests/commit_faults.py`: lost, refused and cut-off commits) | |

## 3. One owner per operation (P2)

| # | Requirement | Disposition | Evidence | Limit |
|---|---|---|---|---|
| 3.1 | Keep A102/A104 assertions running | Fixed | #446: five packets and two contracts judged in the `test` job | |
| 3.2 | Record each cutover | Protected | `arch-contract` block, `enforce: true`, checked by the gate | |
| 3.3 | Ownership, retirement, layer and registration contracts | Fixed | #446, `REG` | |
| 3.4 | Bad and valid fixture for each rule | Fixed | #446, #449 | |
| 3.5 | X23 authority at the process boundary | Fixed | `REG` starts the real MCP server against a loopback API with the node credential; #451 puts the defects back | A second machine was not used |

## 4. Truthful failures (P3)

| # | Requirement | Disposition | Evidence | Limit |
|---|---|---|---|---|
| 4.1 | `GUARD-UNKNOWN` | Fixed | #447: 47 named guards, `tests/test_guards_fail_closed.py` | Reads each guard alone; helpers it calls are outside |
| 4.2 | E4/E5, X5, X11, X16 matrices | Fixed | #447 body, five failure kinds by three areas | |
| 4.3 | Retries converge | Fixed for managed turns, respawn, wakes, closure, approval decisions and session settings | #447, `tests/test_retry_identity.py` | Four uncovered operations: operator decision 2 |
| 4.4 | Consumers agree on one outcome | Fixed | #447, `tests/test_outcome_consumers.py` | Not checked in a rendered browser |
| 4.5 | A111 closure, A114 budget | Reused / retired | Closure checks stay in A111 (#292). A114 was withdrawn by the operator on 2026-11-26 | Whether reported work was delivered (X21) stays with A111. Issue #294 is still open although its job is withdrawn; left to its owner |

## 5. Bounded work (P4)

| # | Requirement | Disposition | Evidence | Limit |
|---|---|---|---|---|
| 5.1 | E9 body caps and uploads | Fixed | #439 | Refusals to a `Connection: close` client over 64 MiB or 10 s can be lost |
| 5.2 | E10 identity retention | Fixed | #439: newest 1,000 keys | |
| 5.3 | Boundary policy for touched entry points | Fixed | #439: keep, effort, upload. #453: task result, proactive turn, approval create and resolve (`tests/test_result_body_caps.py`) | Registration and claim have no raw cap. Upload memory was measured for one parse and multiplied by the four that may run, not measured at 100 callers |
| 5.4 | Slow, chunked, oversized, cancelled | Fixed | `tests/test_ingress_bounds.py`, `tests/test_ingress_refusals_real_server.py` | |
| 5.5 | Reuse pools, permits and `turn_liveness` | Protected | #439 uses the existing middleware and write pool. It adds read deadlines for bodies, no turn timeout | |
| 5.6 | Record deferrals | Fixed | `docs/backend/SERVICE_BOUNDARY_DEFERRALS.md`; each names an owner that stays open (#454) | |

## 6. The real consumer (P6)

| # | Requirement | Disposition | Evidence | Limit |
|---|---|---|---|---|
| 6.1 | Trace value to consumer | Fixed for one path: controller setting to worker client | #451: exact value and revision, stale and unreachable controller | Not followed to a result or the UI. The worker side runs inside the test process. The other changed paths have the consumer tests of row 6.2 |
| 6.2 | Consumer tests for X2, X3, X4, X9, X10, X11, X23 | Fixed | #451: table with defects put back, in the control map | Listed per row there |
| 6.3 | Separate merged, deployed, loaded, observed, accepted | Fixed | Ledger; intake template in #451 | The template is prose; nothing validates it |
| 6.4 | Correct stale guidance | Fixed | #442, #451 | |
| 6.5 | Source-backed adversarial review | Done, not equally for every PR | A separate review session read #438, #443 and #446. For #447 it stopped at an early revision, and its repairs were first reviewed in the final review below | #439, #440, #448, #449, #451, #453 and #454 were reviewed by the manager, who did not write them, and by no third session |

## Cross-cutting

| # | Requirement | Disposition | Evidence | Limit |
|---|---|---|---|---|
| 7.1 | Child-task intake template | Fixed | #451: `docs/harness/packet_template.md` | |
| 7.2 | Consequential choices (FM-1/X19) | Documented: a required block in the intake template; decisions use the existing Case and approval surfaces | #451 | Nothing exposes or checks it. Enforcement was A114, withdrawn by the operator |
| 7.3 | Isolated worktrees | Done | One worktree and branch per package | |
| 7.4 | Promote only deterministic rules | Done | Five checks and the ownership gate; the graph explorer stays advisory | |
| 7.5 | Boundary checklist for touched handlers | Fixed | #439, #447, #453 | As row 5.3 |

## Deployment

| Claim | State |
|---|---|
| Merged | All packages, `main` = `a16cef68` |
| Gateway deployed | `7a4080a0` (#453); later commits change only tests, checks and documents |
| Worker loaded | No. `kanebra` runs `63e24828`, Horse an older build, both from before A130. The gateway works with them. One line of #453 that bounds the text of a proactive turn starts with their next restart, which is the operator's choice; until then the gateway refuses a body over 18 MiB |
| Observed live | Health, schema 60, both nodes, real session closes, oversized bodies refused, running turns kept across the switch. A dead Manager or a refused write was not caused on purpose |

## Remaining W5 verification gaps

| Gap found in W5 | Disposition |
|---|---|
| 16 planted faults in the checker that no test caught | Closed in #449: each has a named test. The manager put all 16 back and each was caught |
| A conditional target with `mode=ro` in one branch passed as read-only | Defect, fixed in #449 |
| SQL run in a function default argument was not seen | Fixed in #446 |
| Names computed at run time, SQL built in another module, a read-only target chosen by a dictionary lookup | Accepted limit of a source check. The checker's README lists the 22 executions it cannot resolve |
| Transaction scope (`DB-SCOPE`) | Not built. The design already rests this on review and fault tests, not on source analysis; the fault tests are in row 2.9 |

## Decisions left to the operator

None blocks this programme. Alternatives and impact of each are in #452.

1. **A PR can edit its own workflow.** Code-owner review by a second account, or accept it.
2. **Four requests can repeat after a lost answer:** `POST /api/approvals`, `POST /api/sessions`, unprotected
   `POST /api/manager`, a worker's proactive turn. A durable key needs a migration. Recommended: approvals first.
3. **`scripts/analyze_sessions.py --apply`** deletes sessions from a checkout-local database. Keep, restrict or remove.
4. **JSON session fallback.** Keep it or retire it.

## Independent final review

By an Opus session that wrote none of the code, at `dd3c2f28`, 2026-12-31. Its verdict was **not complete**. Each finding and its result:

| Finding | Result |
|---|---|
| M1: since #447, a replacement Manager that hit its quota before its first round could not be resumed by default | Fixed in #453 and deployed. The manager reproduced it before and after |
| M2: a handler named in E17 and `resume_case` blocked the event loop; `ASYNC-BLOCKING` was never built | Fixed in #453 and #454; remaining calls deferred (row 2.8) |
| M3: six deferrals were owned by the closing programme | Moved to #452 (#454), and the same line in `.ai/CONTEXT.md` with this document |
| M4: four routes read a body without a cap | Fixed in #453 |
| M5: the API schema check had no test | Fixed in #454 |
| M6: the independent review was overstated | Row 6.5 corrected |
| Limits on the resume lease, memory at 100 callers, rows 6.1 and 7.2 | Recorded in those rows and #452 |
| Three correct lines that no test it ran protects | #452 |

The repairs in #453 and #454 were read and probed by the manager. No second independent review was made.

The first version of the blocking-call check in #454 missed annotated, walrus and conditional aliases. The manager found the
annotated case; `a0ceca84` finds all three, which exposed four calls that had been hidden and are now in the baseline.
