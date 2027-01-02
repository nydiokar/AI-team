# MESH_SECURITY.md — Mesh/relay security model

> Describes the **designed** security model of the AI-Team mesh and its honest limits,
> in the spirit of hcom's relay-security writeup. This is a threat model, not a finding
> dump: it states what the operator is trusted with, what a leaked token means, and how
> to respond. It contains no instructions for breaking an unpatched path.

## Trust domain & membership

The mesh is **one trust domain for one operator's machines**. It has exactly two classes
of peer, and membership is all-or-nothing:

- **The gateway** (hosts the orchestrator, the control API on `:9003`, and — when
  `MESH_ENABLED=true` — the embedded mesh task server on `:9002`).
- **Nodes** (the gateway itself when embedded, plus worker daemons on other machines,
  e.g. a worker node on the tailnet). Nodes register, heartbeat, claim tasks, execute
  them, and report results back through the task server.

The intended trust boundary is the **Tailscale tailnet**: the task server binds the
gateway's `MESH_TAILSCALE_IP` (fallback `127.0.0.1`), and the control API binds
`127.0.0.1` **plus** the Tailscale IP — never the LAN/public interface by default.
Setting `CONTROL_API_HOST` is an explicit operator override; a value like `0.0.0.0`
there is a deliberate LAN-exposure choice and exposes the UI (and its in-page
credential) to anything on that network.

Be honest, like hcom: **the dispatch surface is code execution on a node.** A
Manager (or anyone who can post an instruction) causes arbitrary Claude/Codex sessions
to run inside a repo on a worker, and those sessions run without permission prompts.
Neither `CLAUDE_SKIP_PERMISSIONS=false` nor `GUARDED_WRITE=true` changes that. Only enroll machines you would
give shell access to.

## What the tokens mean

Two shared bearer credentials, one effective authority (app keys, below, are neither):

| Token | Authenticates | Fallback | What a leak grants |
|---|---|---|---|
| `WORKER_TOKEN` | Every mesh task-server surface (`:9002`): nodes/register, heartbeat, claim, result, `/files` staging, jobs, telemetry. **Also accepted as a control-API credential** (`:9003`). | n/a | Full read + write on the mesh task server **and** the control API — including `/api/instructions`, `/api/manager`, `/api/cases`. That is arbitrary instruction dispatch = shell-equivalent on every enrolled node. |
| `DASHBOARD_TOKEN` | The owner, when signing a device in to the control API (`:9003`). Every other use is counted, and refused once `OWNER_TOKEN_RETIRED` is on ([Caller identity](../RUNBOOKS/CALLER_IDENTITY.md)). | Falls back to `WORKER_TOKEN` when unset. | Full control-API read + write (sessions, instructions, cases, cost, nodes). Does **not** by itself authenticate the `:9002` task server. |

Both are static, single-value secrets stored in `.env` (mode `0600` on the gateway, as of
2026-08-05). There is **no per-node key**: every node carries the same `WORKER_TOKEN`, and
node identity (`node_id` in register/claim/result payloads) is **self-reported**, not
verified. There is no token expiry, no scope, and no revocation list — a leaked token is
valid until it is rotated by hand.

Concretely, a leaked `WORKER_TOKEN` (the analog of hcom's join token on a public broker):

- can read all sessions, turns, cases, flows, node inventory, and cost data,
- can dispatch instructions → run sessions → execute code on any node,
- can claim and forge task results (identity is self-reported),
- can poison the node registry and knock a live node's in-flight claims loose.

Treat `WORKER_TOKEN` and `DASHBOARD_TOKEN` **exactly like an SSH key or API key**.

## App keys

An app that needs one checked answer gets its own key (#475) instead of a shared token.

- **What it reaches.** `POST /api/runs`, `GET /api/runs/{id}` and
  `POST /api/runs/{id}/cancel`, for that app's own runs. Another app's run reads as `404`.
  Every other request that carries the key, on either port and on any path, is
  `403 app_key_scope` before routing: an ASGI middleware with an allow list, so a route
  added later is covered. The run routes refuse the owner, agents and both shared tokens
  (`403 app_key_required`).
- **What it may ask for.** Fixed when the key is made: access levels, backends and models,
  folders for `read` as (node, path), maximum parallel runs and maximum runs in 24 hours.
  The limits count all runs of the app, so a second key does not reset them. A request has
  no field for tools, engine flags, nodes or directories.
- **What is stored.** Only the SHA-256 of the key, compared in constant time. The raw key
  is printed once by the command that creates it. Revoking works at once: the key opens
  nothing more, its waiting runs end `access_unavailable` and no lost run of it is tried
  again. A run that is already working may finish.
- **Replacing a key without losing runs.** Create the new key, give it to the app, wait
  until the app has no waiting or running runs (`GET /api/app-runs/counts`), then revoke the
  old one. Runs, limits and idempotency keys belong to the app, so the new key reads and
  repeats the runs the old one made.
- **Commands.** In production, run each command as the account that owns the data directory so
  the database is writable:
  `docker compose exec --user "$(id -u):$(id -g)" gateway python scripts/app_keys.py create <app> --access none,web --engine claude:sonnet`,
  then `docker compose exec --user "$(id -u):$(id -g)" gateway python scripts/app_keys.py list`
  and `docker compose exec --user "$(id -u):$(id -g)" gateway python scripts/app_keys.py revoke <key_id>`.
- **Content.** Instructions, input, images, schema and output are stored only in the run's
  row, not in the turn, session history, notifications or logs. The worker gets the content
  in the claim response; of its result the gateway keeps the output, and on the turn only
  status, error codes and usage numbers. Content and output are deleted 30 days after the
  run ends, with its sessions and turns; the run's row keeps its token counts and model
  names. No cost is stored: `GET /api/app-runs/counts` estimates it from tokens and model
  for the runs that ended in the last 30 days. It counts the runs with no price or no
  usage apart, and leaves out an attempt that reported no usage. The run's
  session is hidden from session lists and takes no other turn, model or effort from
  anyone.
- **What stays after deletion.** The database zeroes what a write of a run row frees
  (`secure_delete`), so a deleted value is not left in its file; the write-ahead log holds
  old pages until they are overwritten. **Backups keep their own copies**
  (`scripts/backup/backup_dbs.sh`): the daily snapshots cover the last 30 days with a
  backup, so a copy can hold a run's content for about 60 days after the run ended. A
  snapshot pinned with `--pin`, and a copy taken by hand before a deploy, are never pruned
  and keep what they hold until someone removes them.
- **What the worker's process list shows.** For Claude, the **output schema** is a
  command-line argument of the CLI: anyone who can list processes on the worker can read it
  while the run works. Do not put private data in a schema. Instructions, input and images
  are not arguments: instructions go through a file in the run's own `0700` folder, which is
  deleted as soon as the CLI has read it (on Windows the folder's access rules are those of
  the worker's state folder).
- **Capacity.** Waiting runs have their own limits (50 per app, 200 in all) and take nothing
  from people's. A run starts only into a free slot, and on a node with more than one slot
  the runs leave one to people.
- **If a key leaks.** Revoke it at once and make a new one. Its holder could spend the app's daily
  allowance on the listed engines and levels, and read or cancel the app's runs, including
  their answers. With `read` access that includes the listed folders. It is not a way to
  the shared tokens' authority.

## Limits by design

The honest list, adapted from hcom's relay section:

- **No forward secrecy / static credentials.** Tokens are static strings in `.env`. A
  leak is a leak of everything until manually rotated. There is no automatic rotation.
- **No per-device attribution.** Sender `node_id` is routing metadata, not an
  authorization identity. Every device holding the shared token speaks with full
  authority; a task's "claiming node" is what the caller says it is.
- **Prompt injection from an authenticated peer is by design.** A Manager peer can
  dispatch arbitrary work — that is the product. Only admit peers you would let run code
  in your repos.
- **Local OS compromise is out of scope.** Anyone who can read the `.env` or the mesh DB
  (`state/mesh.db`) on the gateway or a node is fully trusted. The mesh does not defend
  against another local user or filesystem-level malware. This is why the secrets and DB
  are chmod `0600` and why `.env` must never be world-readable on any node.
- **Token comparisons are not constant-time.** Bearer checks are plain string equality;
  a LAN-side timing attacker is not part of the threat model.
- **A device credential is served in-page.** The served `index.html` carries a 90-day owner
  credential, never the token itself. Any tailnet device that can fetch `/` gets one, except
  a device that hosts agents. This is the reason the control API refuses to bind the LAN
  interface by default.
- **Agents are told apart, not contained.** All agents on a host run as one OS user, so one
  that sets out to do it can read `.env` or another session's credential file.
- **No rate limits.** Neither surface throttles authentication attempts or dispatch
  volume; a holder of a valid token can flood the queue.
- **No enforced spend ceiling in the live default.** The SDK governor knobs
  (`CLAUDE_SDK_MAX_TURNS`, `CLAUDE_SDK_MAX_BUDGET_USD`) exist but are not configured in
  the live environment (`/health` reports `sdk_max_budget_usd: null`). Cost bounding is
  operator-configured, not on by default.

## Bounded execution — as it actually is

- **Local cwd/repo scope.** `PathResolver` resolves a session's `repo_path` against the
  configured allowed root (`CLAUDE_ALLOWED_ROOT`). Local sessions are validated at create
  time (`invalid_repo_path` → 400). Remote (node-pinned) sessions skip that check because
  the gateway cannot stat a path that lives on another machine — the node is trusted with
  its own paths.
- **Tool / role bounds.** The `claude_driver` grants Manager tools only when
  `MANAGER_TOOLS_ENABLED` **and** a configured `manager` MCP server both pass, and role
  boot is gated by `MANAGER_ROLE_ENABLED`. These are flag-gated; in the live env they are
  ON. There is no per-turn or per-session tool allowlist beyond the role gates.
- **Input caps.** The Manager MCP client bounds its own arguments (`objective` ≤ 8000
  chars, path/id/files caps, `wait_for_worker` timeout ≤ 600 s). The HTTP API bounds
  `continue_inline` (48 000), `continuation_plan` (8 000), and — since 2026-08-05 (PR #73) —
  the write surface server-side: `description`, Manager/Case `objective`,
  `completion_criteria`, M4 case-spec `body` ≤ 256 KB, plus the semantic fields (case/spec
  `reason`, spec `title`, artifact `title`/`uri`/`kind`, commit `task_description`); oversized ⇒
  422. These sit at-or-above every legitimate caller (real instruction history max ≈ 38 KB,
  server-generated Manager boot; user descriptions ≈ 5 KB). No request rate limit is imposed:
  the Manager can legitimately dispatch several workers in parallel. Uploads are capped only
  when `GATEWAY_UPLOAD_MAX_MB` (control API) or `telegram.upload_max_mb` is set, and the
  `:9002` `/files` staging endpoint has no size cap of its own.
- **Staged uploads.** Uploaded filenames are sanitized to a safe charset and
  containment-checked against the staging root (hardened 2026-08-05, PR #72) on both the
  control-API and task-server paths, so a hostile filename cannot escape the upload
  directory.
- **Proactive-turn ownership (2026-08-05, PR #75).** A session pinned to a node accepts
  proactive turns only from that node (mismatch ⇒ 403); unpinned sessions accept any
  worker. This closes the forged-turn-in-pinned-session vector under the shared token;
  the full per-node credential model (A71) is the authoritative fix.

## Incident response

Best-effort damage control, like hcom — no single switch is a guarantee, but the
sequence below is the runbook:

1. **Assume total compromise.** A leaked `WORKER_TOKEN`/`DASHBOARD_TOKEN` means code
   execution on every node. Stop trusting the mesh until rotated.
2. **Stop new instruction flow.** Kill any runaway Case with the `interrupt_case` kill
   path (PR #50). Suspend the harness admission gate (Level-3) so unapproved tasks queue
   instead of executing. If you need an absolute stop, set `MESH_ENABLED=false` and
   restart the gateway — the `:9002`/`:9003` surfaces are gone until re-enabled.
3. **Rotate both tokens.** Generate new `WORKER_TOKEN` and `DASHBOARD_TOKEN`, write them
   into `.env` on the gateway **and on every node**, restart the gateway, and redeploy the
   node workers. The old tokens remain valid on any machine you miss — rotation is only
   complete when every enrolled machine carries the new value. There is no server to
   notify and no denylist. A new `DASHBOARD_TOKEN` also signs every owner device out.
4. **Disconnect a node.** Revoke the node's tailnet access (Tailscale admin) so it can no
   longer reach the gateway; the registry will mark it offline after its heartbeat
   timeout and pinned tasks wait / requeue rather than migrate to another host.
5. **Know what survives.** Sessions and task/result rows live in `state/mesh.db`
   (canonical) with per-session JSON fallbacks that are never deleted; `results/` and
   `tasks/` are droppable. Rotation does not invalidate stored history.

## Storage & file modes

- `WORKER_TOKEN` / `DASHBOARD_TOKEN` live in `.env` — mode `0600` on the gateway
  (hardened 2026-08-05). Verify the same on every node.
- **Node deploy guard (2026-08-05, PR #74).** `scripts/safe_worker_deploy.py` refuses to
  load a `.env` that is group/other-readable, so the next surfaced worker deploy enforces
  `0600` on every node automatically; `AI_TEAM_ALLOW_LOOSE_ENV=1` is the explicit
  acknowledged override. Backups must preserve modes (`tar --preserve-permissions`).
- `state/mesh.db` — mode `0600` (hardened 2026-08-05). Holds session turns, task
  payloads, node state. Anyone who can read it sees the mesh's history.
- Tokens are **not** logged by application code and are **not** stored in the DB or in
  task payloads. Exceptions to watch: the SSE event stream accepts the token as a query
  parameter (a browser `EventSource` limitation) — it can land in access logs or browser
  history.
- `state/uploads/` is the staging root for `/files`. The chat reads uploads back from it
  (`GET /api/uploads/{file_id}`, always served as a download), so files stay for up to
  30 days or 2 GB in total (`src/control/staged_uploads.py`).

## Review & history

- 2026-08-05 — Adversarial security review of the mesh surfaces (private findings in
  `.security/`, git-ignored; see the A67 dispatch packet). P0 fixed in PR #72
  (staged-upload filename hardening). Secrets and mesh DB chmod to `0600`.
- Open, escalated design items: per-node credentials (replaces the shared token and
  self-reported node identity), server-side dispatch bounds + rate limits, and moving the
  dashboard token out of the served HTML. See `.security/mesh_findings_2026-08.md`.
