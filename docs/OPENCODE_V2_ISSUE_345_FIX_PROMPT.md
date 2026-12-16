# Prompt: fix OpenCode v2 managed-turn false `recovery_required` (issue #345)

Use this prompt when handing the work to an implementation agent.

---

Work on GitHub issue #345 in `nydiokar/AI-team`: **“opencode-v2: benign native transcript messages abort managed turns as recovery_required”** (https://github.com/nydiokar/AI-team/issues/345). Read the issue first — it is the source of truth. Do **not** redo the incident DB/log investigation already recorded there.

## Context (already established — don’t duplicate)
- Real incident: AI-Team session `65947b01dcff` (kanebra, `opencode-server`, `opencode/big-pickle`), task `task_474afd01` (`2026-12-09T09:24:31Z`) went `recovery_required` ~21s later. Carrier claim reason: `"unexpected native message inside the owned execution"`. No result/summary; task error empty.
- Native OpenCode session referenced by claim: `ses_da5e19979ffev3HWB0t5fYl5oD` (scope `/home/cifran/ai-team-data/deployments/opencode-v2-kanebra-c1c45b0a03/native`). Exact offending native message type/payload is **unknown** (not persisted in the inspected local/native DB state).
- Root path (verified): `src/backends/opencode_v2.py:native_outcome()` raises `InvalidTranscript("unexpected native message inside the owned execution")` -> `src/backends/opencode.py` (`_native_outcome/_await_native_reply/_recover_native_entry`) converts to `RecoveryRequiredError`/`recovery_required` -> `src/worker/agent.py` enters managed recovery (`/tasks/{id}/enter-recovery`, `src/control/task_server.py`). Introduced by `a670e29` (#327).
- This is a **failure class**, not one bad message type. P0/P1 antipatterns are already documented in the issue; fix the class.

## Objective
Definitively fix this class so OpenCode v2 turns are accommodated naturally (including additive/benign protocol message kinds and streaming-era transcript shapes) without weakening ownership/attribution safety. No one-off whitelist-only patch.

## Non-negotiable constraints
- Follow repo rules (`AGENTS.md`, `CLAUDE.md`). Read `.ai/CONTEXT.md` first; verify against code/git before changing.
- Minimal diff, no drive-by refactors. Keep existing structure/patterns.
- **No paid runs. No full pytest. No e2e** (`AI_TEAM_ALLOW_OPENCODE_E2E` must not be used). Run only targeted tests for touched modules.
- No destructive commands, no `--force`. Do not restart gateway/workers. Do not guess.
- Keep fail-closed on real ownership ambiguity. Do **not** “fix” by accepting proximity attribution, session-level success, or foreign/ambiguous output.

## What to implement (B+E from issue, required)
1. **Refactor `src/backends/opencode_v2.py:native_outcome()` to invariant-based validation (primary).**
   - Strict (must remain fatal): owned input/compaction identity + metadata match; predecessor/admission checkpoint; duplicate/repeated IDs; malformed page/cursor; foreign ingress/admission evidence inside owned interval; ambiguous terminal attribution.
   - Tolerant (must not fail the turn): unknown/benign additive message kinds that do not prove foreign ingress/ownership ambiguity; benign compaction-reason variants where ownership is still proven. Unknown kinds default to ignorable-unless-ownership-relevant.
   - Keep result extraction correct for normal assistant completions; do not fail just because extra benign kinds exist.
2. **Audit/fix same-class P1 brittleness called out in issue** (only where justified by code evidence): over-strict finish/status enum handling that turns valid/observable protocol evolution into opaque `InvalidTranscript`/recovery. Preserve safety; prefer explicit diagnostics/clear handling over silent misattribution.
3. **Add bounded diagnostics (required).** On invariant failure, include actionable metadata (message type/id/role/reason/has_owner_metadata/nearby ids+kinds as appropriate) — never message content/text. Make it visible where useful (exception/log/recovery reason) within existing bounded fields; do not leak secrets/content.
4. **Make recovery use the same tolerant logic** (it already goes through `native_outcome()`; confirm no parallel strict path remains).
5. **Tests (targeted, regression-first).** Update/add tests in `tests/test_opencode_v2_ownership.py` (and only other directly relevant tests if needed):
   - benign unknown message kind inside owned interval => completion/attribution still succeeds (regression for this incident class);
   - benign compaction-reason/shape variants tolerated when ownership is proven (as applicable);
   - existing foreign-ingress / checkpoint / identity-mismatch / malformed cases still fail closed;
   - diagnostic context present for real invariant failures (bounded, no content).
   Use golden/fixture transcript shapes; do not depend on live OpenCode.

## How to work (avoid duplication/churn)
- Start with: issue #345 + `src/backends/opencode_v2.py` + `src/backends/opencode.py` + `tests/test_opencode_v2_ownership.py` + `docs/OPENCODE_V2_MIGRATION_AUDIT.md` (R1/R4 context only).
- Use symbol lookup before reading whole files (`python scripts/repo_index/symbol_lookup.py --defs-only native_outcome` etc.).
- If you need to infer plausible benign message kinds, base it on OpenCode V2 protocol evidence already cited in the audit/tests; do not invent runtime facts. If you add diagnostics, ensure they would capture the missing offending-kind evidence next time.
- Run only targeted pytest for touched tests/modules; report exact command(s) and results.

## Deliverable
- Code + tests implementing the invariant-based tolerant fix (B+E), with no safety regression.
- Brief handoff: what changed, why it fixes the class (not just this incident), what remains strict, exact tests run/results, and any residual risk explicitly stated. If you open a PR, follow branch/PR policy in AGENTS.md. Do not claim “flawless” without evidence.
