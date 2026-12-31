# Dispatch protocol — how job state works here (read this before touching a dispatch file)

Job STATE is machine-tracked. You do **one thing**: keep the `status:` in a job's OWN
`.md` file correct. Everything else (rendering the board, gap/proof checks) is automatic.

## The one rule
Each `.ai/dispatch/<job>.md` has a ` ```yaml ` block at the top = its state. **That block is
the source of truth.** The folder is the registry — a file with no block is a detected gap.

> **This project (AI-Team):** invoke the tool with the repo venv on Linux —
> `uv run --locked python scripts/dispatch/dispatch_state.py <cmd>`. There is no pnpm wrapper here.
> The Markdown board and `--audit` work without pandas. The standard locked project
> environment includes Pandas and PyArrow, so the Parquet query view is available by default.
> Never hand-edit either generated view.

## The 3 commands (this is the whole workflow)
| When | Run |
|---|---|
| **Start a new job** | `uv run --locked python scripts/dispatch/dispatch_state.py --new JOB_ID` (stamps a canonical `created_at`, writes the brief stub). Then fill the brief. |
| **Change a job's state** | `uv run --locked python scripts/dispatch/dispatch_state.py --set <JOB_ID> status done` — statuses: `ready` \| `active` \| `blocked` \| `done` \| `dead`. Also `--set <ID> owner <name>` / `depends_on` / `results_ref` / `evidence`. |
| **See the honest board** | `uv run --locked python scripts/dispatch/dispatch_state.py --audit` — the query view + any gaps. |

You do **not** run `--render` by hand — the **git pre-commit hook** re-renders `_DISPATCH_STATE.md`
on every commit and warns you (never blocks) if state is dirty; it also auto-stages the fresh view
so it never drifts. (A Claude Code Stop hook does the same at session end where wired.) One-time
setup per repo: `uv run --locked python scripts/dispatch/dispatch_state.py --install-git-hook`.

## Non-negotiables
- **Top-level Markdown is a job unless explicitly excluded.** Keep progress, handoff and closure
  in the parent packet. When a separate supporting artifact is necessary, write it under
  `evidence/A<N>_<DESCRIPTION>.md`, identify and link its parent packet, and link it back from
  that packet's `TRAIL / EVIDENCE` section (`evidence:` for proof). Durable specs/maps belong in
  `docs/`. Never create a sibling report/proposal as another top-level dispatch file. Existing
  legacy support files are preserved in `.dispatch_not_a_job` so evidence paths remain valid;
  exclusions are not a way to hide an actual job with missing state.
- **NEVER hand-edit the yaml block with a regex/sed** — it corrupts them (control chars, mojibake).
  Use `uv run --locked --no-sync python scripts/dispatch/dispatch_state.py --set`. It verifies the block still parses.
- **NEVER hand-edit `_DISPATCH_STATE.md` or `_dispatch.parquet`** — generated, hook-denied.
- **`created_at` is CANONICAL** — written once at dispatch, never changed, never re-derived from git.
  Only `updated_at` bumps (automatically, on `--set`).
- **`status: done` needs proof.** Set `evidence:` to the artifact paths that prove the job ran
  (parquet/json/script). The audit flags `CLAIMED_DONE_NO_PROOF` if a `done` job's evidence is
  missing on disk. No evidence path = no automated proof; add one when you can.

## End-state contract (cutovers / unifications / retirements)
A packet that replaces or retires anything carries one ```` ```arch-contract ```` block: the names
the design deletes, layering bans, store ownership (see `managing-dispatch-jobs`). `--set <job>
status done` then runs `contract_check.py` at `HEAD` and **refuses** while the old path survives
anywhere in scope. Waivers need a reason and are printed; never weaken the contract to pass.
From then on (or earlier with `enforce: true`) CI checks the block on every pull request.

## What each file is (don't conflate them)
- `<job>.md` — the BRIEF (what to do) **+** its yaml state block. Your edit surface.
- `DISPATCH_LOG.md` — **the primary, authoritative human-readable dispatch Index + per-job
  closure line** (operator-loved, grep-searchable). It STAYS the human status+closure surface —
  do NOT demote, gut, or delete it, and keep its Index current. Point a job's `results_ref:` at
  its row/section here.
- `_DISPATCH_STATE.md` — a GENERATED, **complementary** machine/query view (the `--audit` board).
  Read, never write. It is an ADDITIVE query convenience, **never a replacement** for
  DISPATCH_LOG. (`_dispatch.parquet` is optional and depends on installed query-view packages.)

## Resolving a gap the audit shows you (on the go)
- `MISSING_STATE J` → restore the job's canonical state block; `--new` creates a brand-new job.
  `--set` requires an existing block. Do not infer or migrate an existing job's history blindly.
- `CLAIMED_DONE_NO_PROOF J` → the `done` job's `evidence:` path doesn't exist. Fix the path in
  `J.md`, or set `status` back if it isn't actually done.
- `BAD_STATUS J` → a parsed state block has a status outside the 5 valid words. `--set` it to a real one.
- `STALE_<n>d J` → an `active` job untouched >14d. Finish it, block it, or mark it dead.
