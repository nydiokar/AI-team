# Engineering code review

[Skill entry point](../../agents/skills/engineering-code-review/SKILL.md) ·
[AI-Team review seams](../../agents/skills/engineering-code-review/references/review-seams.md)

## Coverage and decision

Discovery inspected all eight existing skills, their invocation and verification paths, the
[project instructions](../../AGENTS.md), the [Manager's delivery gate](roles/manager.md),
[adversarial review](generators/adversarial_review.md), and the existing [failure/control map](CODE_QUALITY_FAILURE_CONTROL_MAP.md).
The external reference was read in full at
[Anthropic's Cookbook reviewer, f2de38e](https://github.com/anthropics/claude-cookbooks/blob/f2de38eee4a862419700643a7b72ee6821a3155f/.claude/agents/code-reviewer.md).
Implementation, configuration and historical evidence are mapped below.

| Existing skill or responsibility | Coverage | Implication |
|---|---|---|
| `reviewing-worker-deliveries` | Partial. Git provenance, acceptance evidence, cross-layer truth and verification. | Keep delivery verdicts and ledger writes there. Feed it engineering findings for changed code. |
| `architecture-pathway-audit` | Partial. Declared structural contracts and scoped graph evidence. | Reuse for cutovers, retirement and suspected competing paths. It cannot establish runtime behavior from a graph. |
| `running-targeted-tests` | Covered. Safe target selection and verification procedure. | Reuse it and inspect whether asserted behavior discriminates the defect. |
| `checking-live-state` | Covered. Read-only evidence for deployed behavior. | Reuse when the review requires a deployment claim. |
| `shipping-prs` | Irrelevant to the review procedure. Owns branch/PR closure. | Keep shipping under its current authority. |
| `deploying-the-gateway` | Irrelevant to the review procedure. Owns rebuild, rollout and recovery. | Inspect release compatibility in the diff and leave operational execution to its own workflow. |
| `orienting-on-project-state` | Irrelevant to implementation review. Owns current priorities and live state reconciliation. | Use the requested git boundary for review. |
| `managing-dispatch-jobs` | Irrelevant to implementation review. Owns dispatch state and arch-contract authoring. | Consume existing contracts when available. |
| Manager acceptance and adversarial packet/checkpoint governance | Covered. Existing relevance, evidence, scoring, F-tags and bounded rework. | Continue applying the existing workflows at their own gates. |
| Independent implementation review | Missing. No role-neutral workflow combines proportional semantic review, project invariants, safe verification and severity-ranked evidence. | Create `engineering-code-review` as a standalone skill. Extending delivery review would bring Case-specific scoring and writes into self-review; extending architecture audit would conflate structural and behavioral verification. |
| Cookbook learning objectives, notebook layout/execution and contributor conventions | Irrelevant. AI-Team has no notebook or pedagogy contract for these changes. | Exclude notebook structure, notebook-only tooling, fixed stylistic preferences, mandatory praise, Cookbook release/PR conventions, and its `uv` and Makefile commands. |

Canonical packages moved to `agents/skills/` with relative per-skill links at the native
[Claude](https://code.claude.com/docs/en/skills#choose-where-skills-load) and
[Codex](https://learn.chatgpt.com/docs/build-skills#where-codex-loads-local-skills) discovery paths.
This preserves existing script consumers, including the architecture CI job and dispatch contract
runner. Hooks and settings remain in `.claude/`. The only review integration is a pointer from
delivery review and the project orientation files. There is no new loader, gate or role.

## Traceability

Universal rows apply wherever the change supports the failure scenario. AI-Team rows name the
specific owners and contracts that determine whether the principle applies here.

| Principle | Evidence | Applicability and expected contribution |
|---|---|---|
| Universal · diff scope and severity-ranked evidence | Cookbook *Review Process* and *Feedback Format*, [Manager review](roles/manager.md#reviewing-a-workers-delivery--adversarial-review-gate) | Pin the diff, inspect affected consumers, and give specific findings with a consequence and verifiable resolution. Treat acceptance as a separate outcome. |
| Universal · correctness, readability, abstractions, types, exception and resource handling | Cookbook *Core Review Areas* and *Python & Code Style*, [Python settings](../../pyproject.toml), [single-call compatibility helper](../../src/core/backend_call.py), [quality controls E8](../CODE_QUALITY_CONTROLS_DESIGN.md) | Favor clear ownership and meaningful types at changed boundaries. Catch swallowed failures, duplicate effects and mocks that repair missing wiring. Apply applicable repository rules and existing configured checks; style preferences alone are insufficient. |
| Universal · auth, authorization and sensitive data | Cookbook *Security & Authentication*, [mesh trust](../backend/MESH_SECURITY.md), [task-server auth and routes](../../src/control/task_server.py), [Case routes](../../src/control/routes/cases.py) | Verify identity at each changed boundary, including the binding from the actor to the resource, and keep diagnostic data bounded and safe. |
| Universal · dependency necessity, compatibility, reproducibility, CI and release | Cookbook *Package Management* and *CI/CD*, [Python dependencies](../../pyproject.toml), [Python lock](../../uv.lock), [web manifest](../../web/package.json), [web lock](../../web/pnpm-lock.yaml), [CI](../../.github/workflows/ci.yml), [Dockerfile](../../Dockerfile), [flags](../backend/ENV_FEATURE_FLAGS.md) | Review only when the change affects the surface. Check supported combinations, consistency between manifests/locks/images, necessary check coverage, trust context and avoidable work. Avoid imposing upstream workflow examples. |
| Universal · meaningful verification | Cookbook *Testing & Quality Assurance* and *Review Process*, [pytest configuration](../../pyproject.toml), [fixtures](../../tests/conftest.py), [targeted-tests skill](../../agents/skills/running-targeted-tests/SKILL.md) | Use narrow deterministic checks on real seams. Detect false greens, compatibility regressions, races and failure handling without costly broad runs. |
| AI-Team · state authority and cross-layer failure truth | [DB authority](../backend/DATABASE_AUTHORITY.md), [Session store](../../src/services/session_store.py), [task state truth](../../src/core/task_state_truth.py), [failure map X3/X13/X16](CODE_QUALITY_FAILURE_CONTROL_MAP.md#evidence-lineage) | Catch partial writes, stale fallback, lost updates and reclassification of a real failure as absence or success. Preserve supported legacy reads. |
| AI-Team · Session/node/Case isolation and interface compatibility | [Control contract](../backend/CONTROL_CONTRACT.md), [Case routes](../../src/control/routes/cases.py), [assignment recovery fix](https://github.com/nydiokar/AI-team/commit/0b6d704), [failure map X4/X9](CODE_QUALITY_FAILURE_CONTROL_MAP.md#evidence-lineage) | Preserve pinned routing and worker/Case identity through real APIs and projections. Check legacy callers and persisted records. |
| AI-Team · durable admission, idempotency, retry and observability | [Turn admission](../../src/control/turn_admission.py), [inbox](../../src/control/agent_inbox.py), [single-owner guard](../../tests/test_a104_single_pending_source.py), [failure map X1/X5/X17](CODE_QUALITY_FAILURE_CONTROL_MAP.md#evidence-lineage) | Trace durable identity across claims, receipts and recovery. Catch duplicate delivery, premature acknowledgement, second authorities and contradictions in final status. |
| AI-Team · native lifecycle, cancellation and scoped recovery | [TurnControl](../../src/core/turn_liveness.py), [Codex RPC](../../src/backends/codex_app_server.py), [archive recovery fix](https://github.com/nydiokar/AI-team/commit/b4a5bfd), [failure map X6/X8/X11](CODE_QUALITY_FAILURE_CONTROL_MAP.md#evidence-lineage) | Distinguish cancellation request, native completion, unsubscribe and archive. Preserve exact identity, bounded recovery and actionable failure reasons. |
| AI-Team · performance, resource and paid-call bounds | [Body cap](../../src/control/body_cap.py), [mutation admission](../../src/control/turn_admission.py), [quota scheduler](../../src/services/quota_scheduler.py), [test guard](../../src/core/test_guard.py), [failure map X14/X15](CODE_QUALITY_FAILURE_CONTROL_MAP.md#evidence-lineage) | Look at executing work and retained bytes at aggregate load, including abandoned waiters. Keep normal verification hermetic and preserve quota identity and limits. |

## Validation

Two independent reviewers inspected identical committed diffs against their parents, with the
same source scope and static-only limits. One loaded the skill and the other used its ordinary
review workflow. Neither received the expected findings or ran tests. The author then checked
the findings against the historical source, later fixes and focused regression assertions.

| Input | With the skill | Baseline | Evidence and assessment |
|---|---|---|---|
| A · [`421e961`](https://github.com/nydiokar/AI-team/commit/421e961), watched-job result | Three blocking findings. | Same three findings. | In `task_server.py:2104–2132`, cancellation releases the slot while an executor mutation can still run. [`fe8d0d8`](https://github.com/nydiokar/AI-team/commit/fe8d0d8) added an executor-owned permit and a test that holds the DB call open. In `db.py:10013–10049`, the result read can stage an excluded historical notification, and the consumption record stays local while `orchestrator.py:4819–4852` stages a separate wake in federation mode. Verify the migration-47 exclusion on read, and use distinct stores to check consume-before-discovery, consume-before-start and already-started outcomes. |
| B · [`5384e63`](https://github.com/nydiokar/AI-team/commit/5384e63), archive on close | Two blocking findings. | Same two findings. | Close archives an owned thread but attach only resumes it (`codex_native.py:403–415,918–929` and `codex_app_server.py:181–187`). The revision's permissive fake masks native archive refusal. The later exact-thread fix codified that rejection and tested close/reopen without a prompt on failed restoration. Separately, `codex_native.py:417–422` drops pending cleanup before the archive RPC succeeds. A rejected archive should retain a route to cleanup the same native thread. |
| C · [`b4a5bfd`](https://github.com/nydiokar/AI-team/commit/b4a5bfd), exact-thread attach fix | No material finding. Disclosed late unarchive as unverified. | Reported a late-unarchive race. | Verified the shared deadline, exact ID checks, rejection scope and prompt admission order. The timeout releases ownership and leaves a late RPC possible in source. Duplicate restore and its consequences depend on native settlement behavior absent from the fixtures. Treat this as a coverage gap, with no confirmed defect or confirmed false positive assigned. |
| D · [`8ccb711`](https://github.com/nydiokar/AI-team/commit/8ccb711), introduced `call_backend` helper | Author-applied positive control, no material finding in the helper scope. | Outside the paired pass. | On the committed helper, deterministic probes checked a legacy callable, a keyword-aware callable and a callable raising `TypeError` after an effect. All passed, including exactly one invocation and propagation of the internal error. Scope was limited to the supported call shapes and helper behavior. |

The reviewers recovered the known contract defects beyond the changes' own success tests,
including actual executor ownership and exact-thread restoration. Both described observable
fixes. The skilled reviewer used roughly 32 read-only shell commands (about 19,000 source/test
tokens surfaced, estimated); the baseline reported roughly 55 commands. The skill body and
seam reference together are about 1,160 words, and routine reviews use the roughly 620-word
entry point. No graph sweep was needed for these diffs. The sample is small and retrospective.
Command counts are self-reported, and there is no controlled estimate of accuracy, latency,
token savings or false-positive rates. In particular, the C disagreement shows where a
native fixture for late settlement could change the verdict. The paired pass did not exercise
dependency, CI or security-specific review judgments.

### Deterministic checks

- The skill-authoring validator accepted the new manifest. All 69 prior tracked files were
  accounted for, with one integration edit to delivery review. All 18 discovery links
  resolved to their canonical packages, all review document links to local files resolved,
  and the migrated shell scripts passed `bash -n`.
- Ran `pytest .claude/skills/architecture-pathway-audit/tests --tb=short` via the retained
  CI path. **105 passed, one real-CBM test skipped, five subtests passed.** The dispatch
  contract checker's retained path also reported `CONTRACT MET` for the maintained A102
  contract at `bdfef36`, with seven waivers and 326 unresolved SQL sites disclosed by the
  checker. This establishes that the paths still work and the tool still reports its limits.
- Ran the targeted selector on `src/backends/codex_app_server.py` and `src/control/task_server.py`
  and checked the direct results and relevant cross-layer references. The job-result regression
  was selected explicitly by its behavior because generic name/import matching does not list it.
  The focused checks below used hermetic fixtures and existing paid-call protection.

```bash
AI_TEAM_BLOCK_LIVE_CLI=1 uv run --locked pytest tests/test_job_review_regressions.py::test_cancelled_result_request_holds_slot_until_database_work_finishes tests/test_codex_app_server.py::test_attach_does_not_unarchive_after_unrelated_rejection tests/test_codex_app_server.py::test_archive_recovery_is_bounded_and_checks_identity tests/test_codex_managed_carrier_integration.py::test_codex_reopen_resumes_the_archived_thread --tb=short
```

**8 passed.** These tests establish targeted regression behavior using fakes. Native skill
discovery was checked through documented symlink support and filesystem resolution. No provider
session, native archive replay or live gateway observation was part of this validation.
