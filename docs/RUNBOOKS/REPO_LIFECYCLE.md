# Repository lifecycle — branches, worktrees, stashes

Short-lived branches and worktrees are cheap to create and easy to abandon. This is the
one procedure for keeping them bounded without deleting unique work.

**Tool:** `scripts/repo_lifecycle.py` (read-only by default). It classifies every local
branch, registered worktree and stash from git state plus the registry:

| Status | Meaning | `--apply` |
|---|---|---|
| `active` / `primary` / `pm2` / `retained` / `dirty` | in use, registry-retained, loaded by PM2, or has uncommitted files | keep |
| `merged` / `ancestor` | already contained in `origin/main` | delete |
| `retired` | registry says the content is superseded and preserved | delete |
| `stale` | worktree registration points at a missing directory | `git worktree prune` |
| `unique` / `review` | commits not in `origin/main`, or clean worktree whose HEAD is only in a tag | **keep — classify** |

It never touches the primary checkout, never removes a worktree that PM2 executes from,
and never force-deletes. A failed `pm2 jlist` probe downgrades worktrees to `review`.

```bash
uv run --locked --no-sync python scripts/repo_lifecycle.py          # human table
uv run --locked --no-sync python scripts/repo_lifecycle.py --json   # machine view
uv run --locked --no-sync python scripts/repo_lifecycle.py --apply  # remove only proven-redundant resources
uv run --locked --no-sync python scripts/repo_lifecycle.py --check  # exit 1 if safe cleanup is pending
```

## Registry

`.ai/repo_lifecycle.yaml` records owner, purpose, status and retention for resources that
outlive their task. Unregistered resources are still classified from git state; register
one when you deliberately keep a branch, worktree or stash past closure (and say why, with
the preservation tag or PR). `status: retired` is the only way to delete a unique branch.

The registry is *not* a second dispatch board: dispatch status stays in
`.ai/dispatch/` (`dispatch_state.py`). Owners named there are picked up automatically when
a packet mentions the branch name.

## Closure wiring

- `dispatch_state.py --set … status done` prints the lifecycle hint (and the session-end
  hook surfaces it) — run the audit before declaring a job fully closed.
- `shipping-prs` skill step 7 runs the audit after merge; the worktree used for the task
  is removed there.
- `managing-dispatch-jobs` close step runs the audit and registers anything retained.

## Preservation before deletion

Unique content is preserved by a tag or merge, never by leaving a branch dangling:

```bash
git tag archive/<slug> <ref> && git push origin refs/tags/archive/<slug>
```

Stash states get `archive/stash-<n>-<topic>` tags before `git stash drop`. The 2026-12-08
consolidation also kept a full external bundle (`git bundle --all`, plus per-worktree
tarballs of ignored operational files) outside the repository.
