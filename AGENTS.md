# AI-Team — project orientation for agents

You are running inside the **AI-Team gateway** repo — a UI-controlled gateway for local
coding agents (see `.ai/context/production_vision.md`). This file is the **project layer**:
*where to look* and *the rules of this project*. Your *behavior* (who you are, how you act)
comes from your role system prompt; this file gives you *this project's* context. The two are
separate on purpose — do not expect your role prompt to name files or repo rules; they live here.

## Start a session

1. Read [`.ai/CONTEXT.md`](.ai/CONTEXT.md) first for current focus and pointers.
2. Open only what the task needs. For a handoff, skim the
   [notes index](.ai/notes/NOTES_INDEX_GENERATED.md) and open the relevant live note.
   For dispatch work, use the [dispatch log](.ai/dispatch/DISPATCH_LOG.md),
   `scripts/dispatch/dispatch_state.py --audit`, and the owning packet.
3. Reconcile claims against git and, when relevant, the running services. Use
   [the doc map](.ai/DOC_MAP.md) to find the owner of new information.

At session close, use the [notes skill](agents/skills/notes/SKILL.md) when the next
session has a meaningful handoff. Write one categorized note and render its pointers.
Keep closure and durable rules in their owning packets, runbooks or specs.

## Shared engineering skills

Edit skill packages in `agents/skills/`. The `.claude/skills/` and `.agents/skills/` entries point to
those packages for native discovery. For implementation review or self-review, use
[`engineering-code-review`](agents/skills/engineering-code-review/SKILL.md). For acceptance of a
worker delivery, use [`reviewing-worker-deliveries`](agents/skills/reviewing-worker-deliveries/SKILL.md).

## Orient cheaply — resolve symbols before reading whole files
Reading a whole module just to find where something is defined is the biggest avoidable token
sink. A prebuilt **ctags symbol index** resolves `symbol → file:line` in <1 ms; then read only
that span (±20 lines) instead of the file.
- Look up a definition: `python scripts/repo_index/symbol_lookup.py --defs-only <Symbol>`
  (drop `--defs-only` to also see imports/references).
- Do this **before** `Read`/`Grep` when you can name the class/function/method you want.
- **Freshness is automatic** — each lookup rebuilds the index first if any source file is newer,
  so you almost never need `--build` by hand (pass `--no-auto` to skip the check in a tight loop).
- **A miss suggests the real name.** `dispatch_worker` (wrong) prints `_dispatch_worker` and other
  near matches instead of a bare "no matches" — read the suggestion, don't jump straight to Grep.
The index is `.ctags_index` (gitignored, per-repo — each clone builds its own; never committed).
It is a short-lived CLI, not a service: zero idle cost, nothing to keep running. It is
regex-based, so it covers every Python/TS definition but can miss dynamically-generated names —
fall back to `Grep` for those, and for concept ("where do we handle X") rather than exact-symbol
searches.

## "Continue the work" — what it means here
When the objective is open-ended ("continue the project", "advance the work", "do what's next"):
1. Read **Current Focus** in CONTEXT.md, the dispatch audit, relevant log rows and recent git.
2. Identify the single highest-ranked **UNBLOCKED** item and drive it. As Manager: frame it as an
   outcome-based task, dispatch a worker, review the committed diff, and close on the evidence.
3. If nothing is genuinely unblocked, or the current milestone arc looks complete, **derive** the
   next direction instead of inventing busywork: propose 2-3 candidate directions with rationale,
   risk, and payoff, pick the one you would recommend, and **escalate the strategic choice to the
   operator**. Deciding the project's direction is a genuine fork — surface it, do not guess.

## Hard project rules (obey without exception)
- **TEST COST GUARD — safety-critical.** Tests can invoke the **paid** Claude CLI and have
  previously burned millions of tokens. Run `uv run --locked pytest <touched-test-files>` only. **NEVER**
  run the full or e2e suite "to verify" (real e2e is opt-in only: `AI_TEAM_ALLOW_OPENCODE_E2E=1
  uv run --locked pytest <targets> --run-e2e` — do not run it). Enforced by the `.claude/hooks/pytest_guard.py` PreToolUse
  hook; pick targets with the `running-targeted-tests` skill.
- **Python verification.** Before closing a Python change, run `uv run --locked ruff check .`,
  `uv run --locked ruff format --check .`, `uv run --locked python scripts/quality/check_ruff_debt.py`,
  `uv run --locked python scripts/quality/check_types.py`,
  and the targeted tests for the changed behavior. Run the architecture contract for ownership
  changes. See [Python quality](docs/PYTHON_QUALITY.md) for safe fixes and the full CI verification.
- **API routes.** A handler takes a typed request, returns a Pydantic model that FastAPI enforces,
  and refuses with `HTTPException(detail={"ok": False, "reason": "<stable_code>"})`. Every route
  authenticates. Do not return `JSONResponse` or only document a model with `responses=`.
  `scripts/quality/check_route_contracts.py` enforces the model and authentication parts; the error
  shape is not checked. Older routes are listed in its baseline. Converting one drops undeclared
  fields and rejects wrong types, so give it a test of the real response.
- **uv cache and scratch files.** Use uv's default shared cache (`~/.cache/uv`) and the checkout's own
  `.venv`. Do not point `UV_CACHE_DIR` or `UV_PROJECT_ENVIRONMENT` at `/tmp`; if the cache is not
  writable, report it instead of redirecting. Put unavoidable scratch work in one per-task directory
  and remove it when done.
- **Checking the running gateway.** Use `curl http://127.0.0.1:9003/health` — a read-only
  liveness/status probe that reflects the actual running gateway.
- **Branch policy.** Every change, docs included, reaches `main` through a PR: the `Main quality gate`
  ruleset requires the `test` and `isolated-docker` checks and has no bypass. Cut one branch per change
  (`feat/<slug>`, `fix/<slug>` or `docs/<slug>`) and open a PR at close — never dangle a local branch, never
  carry another loop's edits. A change to `.github/workflows/` or
  `.github/actions/` goes in its own PR, first; weakening a required check needs another account's approval
  ([Workflow changes](docs/PYTHON_QUALITY.md#workflow-changes)). **You own the full close: commit, push, open the PR, AND merge it to
  `main` yourself. Do NOT sit on an open PR "awaiting operator sign-off" — pushing, opening, and
  merging PRs are yours, not the operator's. `--force` still stays out (§0 above), and don't carry
  another loop's unmerged edits into your merge.**
- **Restart policy (restart the gateway freely; NEVER a worker reflexively).** Restarting the
  **gateway** (it runs in Docker Compose: rebuild + recreate via the `deploying-the-gateway` skill —
  `pm2 restart ai-team-gateway` is a retired PM2-era command) to make merged code live is delegated to you — the
  operator is fine with it; just do it when a deploy needs it. **Do NOT restart a worker / node-carrier
  process (e.g. the `ai-team-worker` daemon or the worker on `Horse`) on your own** — that disrupts
  live worker sessions. If a worker restart is genuinely needed, surface it to the operator as a
  decision instead of doing it silently. (Still never take a gateway/global lock to "verify", e.g.
  `python main.py status`, which kills the live gateway as a side-effect — that is distinct from a
  clean, intentional redeploy.)
- **Minimal diff / least action.** Change only what the task requires; preserve existing structure
  and formatting; no drive-by refactors.
- **Ground in git before you change; cross-layer honesty.** A green test on *your* layer does not
  prove the objective holds end-to-end — another layer can render a correct-looking change inert.
  Trace the value from where you changed it to where the goal is actually observed, and state which
  seams you verified and which you did not.
- Convert relative dates to absolute in anything you write (run `date` if unsure).

### Long commands: `watch_job`

Use the `mcp__jobs__watch_job` tool for a command that will probably run for more than 5 minutes, or
whose result must reach you even if the worker restarts. Then do other work or end your turn: the
result wakes this session. Use your backend's own background option for shorter waits inside the
current turn. A native background task dies with the worker, and queued operator messages wait for it.

```
watch_job(label="CI for PR 401", command="gh pr checks 401 --watch --interval 60",
          cwd="/path/to/checkout", expected_runtime_sec=600)
```

`job_result` reads recent output or the result, and `cancel_job` stops the job. `timeout_sec` sets a limit.

### CI verification

Run equivalent checks locally before pushing. Hand `gh run watch <run-id> --interval 60 --exit-status` to `watch_job` instead of repeating status queries. Delegate waiting to deterministic tooling and suspend reasoning when no actionable work remains. Investigate shared failures once. Never rerun unchanged failing revisions without justification. Verify CI results against the exact candidate SHA.

If you cannot see this project guidance in your context (no project `CLAUDE.md` loaded), **stop and
surface that** before running anything paid or destructive — do not guess your way past it.
