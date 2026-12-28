# Docker Operations

> **Scope note (2026-09-25).** Docker is canonical for the **control plane only**
> (gateway + task-server, `compose.yaml`). The **execution worker is NO LONGER
> containerized** — it runs as a native host process supervised by PM2. See
> [`OPERATIONS_PM2.md` → "Native Worker"](OPERATIONS_PM2.md#native-worker-canonical-execution-node).
> The containerized-worker sections below (`deploy/compose.worker.yaml`, Codex/Claude
> login *inside the container*, `/app/.codex`, `/app/.claude`,
> `DOCKER_DATA_ROOT/workers/...`) are **non-canonical / experimental** and retained
> for reference only. Do not run a container worker for a node already served by the
> native `ai-team-worker` PM2 process.

This is the supported Linux production deployment for the AI-Team **control plane**
(gateway + task-server). It replaces PM2 for the control plane with Docker Compose.
Read [`DEPLOYMENT_DOCKER_DESIGN.md`](../DEPLOYMENT_DOCKER_DESIGN.md)
for scope and non-goals before deploying.

## Controller machine

Prerequisites: Docker Engine with Compose v2, a local filesystem for persistent
data, and Tailscale if workers or remote browsers will connect. Do not place the
data directory on a network share or synced folder.

```bash
git clone <release-repository-url> ai-team
cd ai-team
sudo APP_UID=$(id -u) APP_GID=$(id -g) ./scripts/prepare_docker_data_dirs.sh /srv/ai-team
install -m 600 deploy/controller.env.example .env
```

Compose reads `.env` in the repository root, both for its own settings and for the
containers. Edit it: generate distinct `WORKER_TOKEN` and `DASHBOARD_TOKEN` values
with `openssl rand -hex 32`, set any optional Telegram/VAPID settings, and set
`MESH_LOCAL_CARRIER_NODE_ID` to the `WORKER_NODE_ID` of the worker that should take
sessions not pinned to a machine. Agents always run on a worker: Compose fixes
`GATEWAY_LOCAL_EXECUTION_ENABLED=false` for both services.

Set these in `.env`. Compose stops if either of the first two is missing. Variables
exported in the shell override the file.

| Variable | Value |
|---|---|
| `DOCKER_DATA_ROOT` | The data root created above, `/srv/ai-team` |
| `MESH_TAILSCALE_IP` | Address where workers and remote browsers connect: the controller's Tailscale IPv4, or `127.0.0.1` for one machine or an SSH tunnel |
| `DASHBOARD_PORT` | Gateway port, default 9003. Also published on `127.0.0.1` |
| `MESH_TASK_SERVER_PORT` | Task server port, default 9002 |

```bash
AI_TEAM_GIT_SHA=$(git rev-parse HEAD) docker compose up -d --build
docker compose ps
curl http://127.0.0.1:9003/health
curl http://<MESH_TAILSCALE_IP>:9002/health
```

Open `http://<controller-tailscale-ip>:9003/` from another device on the tailnet. A
browser on the controller itself, or one using an SSH tunnel, must be paired once with
`http://127.0.0.1:9003/#token=<DASHBOARD_TOKEN>`. The Web UI is in the gateway
image—there is no separate frontend container or PM2 process.

### Home account management and native-worker connectivity

Home's Claude/Codex marks open accounts for online supporting nodes. The gateway
must reach each native worker's advertised tailnet address and `WORKER_API_PORT`
(default 9001), in addition to workers reaching the task-server for heartbeats.
An online heartbeat alone does not prove this reverse RPC path works.

For a native worker on the controller host, UFW can drop Docker bridge traffic
to the host's tailnet address. Inspect the Compose network's subnet and bridge
before adding a rule scoped to that bridge, source subnet, worker address and
TCP port. The rule applied on Kanebra is:

```bash
sudo ufw allow in on br-42c355b9d2c7 proto tcp from 172.26.0.0/16 to 100.88.11.88 port 9001 comment 'AI-Team controller to Kanebra worker auth'
```

Recheck the subnet/bridge after recreating the Docker network. Keep the listener
bound to the tailnet address and its worker-token authentication enabled. For
remote nodes, check routing and the remote host's inbound worker-port policy.
Home reports unavailable per node when that RPC path fails. Worker code updates
also require an operator-authorized worker restart.

## Worker machine (Codex target)

Clone the same release, create an independent data root and secret file, and mount
only the projects this worker may modify.

```bash
cd ai-team
sudo APP_UID=$(id -u) APP_GID=$(id -g) ./scripts/prepare_docker_data_dirs.sh /srv/ai-team-worker <worker-node-id>
install -m 600 deploy/worker.env.example /srv/ai-team-worker/worker.env
install -m 600 deploy/worker.compose.env.example /srv/ai-team-worker/compose.env
```

Set a unique `WORKER_NODE_ID`, the controller's Tailscale URL, and the matching
mesh token in `/srv/ai-team-worker/worker.env`. Set `WORKER_PROJECTS_ROOT`,
`CLAUDE_BASE_CWD`, and `CLAUDE_ALLOWED_ROOT` to the same absolute host projects
path used below. That one declared root is mounted read-write at the same path,
so the worker can use existing repositories or create new ones beneath it but
cannot see files outside its declared mounts.

Use this canonical command for build, login, and lifecycle actions; it loads all
required non-secret Compose inputs from one stable file:

```bash
docker compose --env-file /srv/ai-team-worker/compose.env -f deploy/compose.worker.yaml up -d --build
docker compose --env-file /srv/ai-team-worker/compose.env -f deploy/compose.worker.yaml logs -f worker
```

The entrypoint starts as root only to drop to the owner of the mounted
`/app/state` directory (never root; falls back to `10001`). `APP_UID`/`APP_GID`
in `.env` override it. Own the data root as the host owner of the projects root
so the worker can write and commit there; `safe.directory` only silences git's
ownership warning, it does not grant write access:

```bash
sudo APP_UID=$(id -u) APP_GID=$(id -g) ./scripts/prepare_docker_data_dirs.sh "$DOCKER_DATA_ROOT" "$WORKER_NODE_ID"
```

If the projects root must stay owned by another user, keep the default `10001`
and grant it access with ACLs instead:

```bash
sudo setfacl -Rm u:10001:rwX /srv/worker-projects
sudo setfacl -Rm d:u:10001:rwX /srv/worker-projects
```

### One-time ChatGPT login for the self-contained Codex worker

The worker image contains the pinned Codex CLI and starts `codex app-server
--stdio` inside the container. Its persistent, worker-owned `CODEX_HOME` is
`$WORKER_DATA_ROOT/codex`; never mount the host user's `~/.codex` or put a
token in `worker.env`.

Bootstrap ChatGPT authentication once, using the device flow displayed by the
container. Complete browser approval as the intended ChatGPT user, then start
the normal worker. The persistent volume survives container replacement.

```bash
docker compose --env-file /srv/ai-team-worker/compose.env -f deploy/compose.worker.yaml run --rm --no-deps worker codex login --device-auth
docker compose --env-file /srv/ai-team-worker/compose.env -f deploy/compose.worker.yaml run --rm --no-deps worker codex login status
docker compose --env-file /srv/ai-team-worker/compose.env -f deploy/compose.worker.yaml up -d worker
```

`localhost` inside this worker is container-local. The normal worker needs only
the controller URL declared in `worker.env`; do not assume host-local MCP
servers or APIs are reachable. Add a specific route only when a named
integration requires one. Host-wide maintenance remains a separate host-native
operation outside this container's filesystem boundary.

Do not mount the controller `state` directory on a worker. A worker may be updated
only after its active claims are drained or intentionally abandoned according to
the mesh lease policy.

## Validate, upgrade, and recover

Use `docker compose ps` and `docker compose logs --tail=200 gateway task-server`
for liveness. A healthy process is not a full readiness guarantee: verify an
authenticated API call and a worker registration before use.

Before upgrading, stop new work and make a quiesced SQLite backup. Retain the
previous immutable image digest. Recreate only controller services, verify both
health endpoints and worker registration, then resume work. Rollback recreates the
prior image digest against the unchanged state directory; never copy SQLite WAL
files while services are running.

For rollback, check the owning feature's migration and packet against the target
image and carrier builds. When a job watch is active, prefer a forward repair:
a pre-schema-50 gateway can read a ready job watch as a worker completion.
See [the A109 packet](../../.ai/dispatch/AGENT_109_WATCHED_JOB_CONSUMPTION.md)
and [A102 carrier ownership](../../.ai/dispatch/AGENT_102_UNIFY_BACKEND_PATHWAYS.md).

For scheduled database backups, inspect the host's jobs and the backup tool's
`LATEST` stamp. The historical daily backups were on-host. Verify an independent
off-host copy and per-worker coverage before counting on disk-loss recovery.
The [2026-10-22 backup record](../../.ai/notes/_archive/legacy/context-before-notes-2026-12-21.md)
contains the original cron, retention and coverage.

Automatic controller failover is unsupported. Docker restarts a failed controller
on its original host; promoting another host requires future leader fencing and a
replicated canonical store.
