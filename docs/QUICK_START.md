# Quick Start

Install AI-Team on one Linux machine and run a first agent session. Docker runs the gateway and the
task server. A worker process on the host runs the agents. Both listen on this machine only.

> **Agents run without permission prompts.** An agent can edit files and run commands as your user
> without asking first. Use a machine and a projects folder where that is acceptable.

## Before you start

You need:

- Linux with [Docker Engine and Compose v2](https://docs.docker.com/engine/install/), usable by your
  user without `sudo`
- `git`, `openssl` and [uv](https://docs.astral.sh/uv/getting-started/installation/) 0.13.16 or newer
- [Claude Code](https://code.claude.com/docs/en/setup), logged in as the same user. Check with
  `claude auth status`.

If AI-Team already runs on this machine, stop here. These steps would replace its containers. Check
that this prints nothing:

```bash
docker compose ls --all --quiet | grep -x ai-team
```

## 1. Get the code

```bash
git clone https://github.com/nydiokar/AI-team.git ai-team
cd ai-team
uv sync --locked --no-default-groups
```

## 2. Create a projects folder

Each folder directly inside it appears as a project you can open. Create one before you start the
worker:

```bash
mkdir -p ~/projects/hello
git -C ~/projects/hello init --quiet --initial-branch=main
```

## 3. Create the data directories

```bash
sudo APP_UID=$(id -u) APP_GID=$(id -g) ./scripts/prepare_docker_data_dirs.sh /srv/ai-team
```

## 4. Write the configuration

The gateway, the task server and the worker all read `.env` in this folder. This creates it with two
new secrets, readable only by you. It stops if the file already exists.

```bash
( umask 077; set -o noclobber; cat > .env <<EOF
DOCKER_DATA_ROOT=/srv/ai-team
MESH_TAILSCALE_IP=127.0.0.1
MESH_ENABLED=true
MESH_EMBEDDED_SERVER=false
MESH_LOCAL_CARRIER_NODE_ID=local
GATEWAY_LOCAL_EXECUTION_ENABLED=false
WORKER_TOKEN=$(openssl rand -hex 32)
DASHBOARD_TOKEN=$(openssl rand -hex 32)
WORKER_NODE_ID=local
WORKER_TAILSCALE_IP=127.0.0.1
WORKER_BACKENDS=claude
WORKER_PROJECTS_ROOT=$HOME/projects
CONTROLLER_URL=http://127.0.0.1:9002
CLAUDE_BASE_CWD=$HOME/projects
CLAUDE_ALLOWED_ROOT=$HOME/projects
EOF
)
```

- `MESH_ENABLED=true` is required. Without it every session is refused with `carrier_required`.
- `MESH_LOCAL_CARRIER_NODE_ID` and `WORKER_NODE_ID` must be the same.
- For Codex as well, log in to it and set `WORKER_BACKENDS=claude,codex`.
- Variables already exported in your shell override this file.

## 5. Start the gateway and task server

The first start builds the image, which takes several minutes.

```bash
AI_TEAM_GIT_SHA=$(git rev-parse HEAD) docker compose up -d --build --wait
curl http://127.0.0.1:9003/health
curl http://127.0.0.1:9002/health
```

## 6. Start the worker

Run it in a second terminal, in the same folder, and leave it running:

```bash
uv run --locked --no-sync python worker_main.py
```

To keep it running after you log out or reboot, see
[Native Worker](RUNBOOKS/OPERATIONS_PM2.md#native-worker-canonical-execution-node).

Back in the first terminal, check that the worker is connected. The output should include
`"node_id":"local"` and `"live":true`:

```bash
curl -s -H "Authorization: Bearer $(sed -n 's/^DASHBOARD_TOKEN=//p' .env)" http://127.0.0.1:9003/api/nodes
```

## 7. Open the web UI and run a session

A browser has to be paired once. Print the pairing link and open it:

```bash
echo "http://127.0.0.1:9003/#token=$(sed -n 's/^DASHBOARD_TOKEN=//p' .env)"
```

The link gives full control of the gateway, so treat it like a password. To use a browser on another
computer, first run `ssh -L 9003:127.0.0.1:9003 <this-machine>` there.

Then:

1. Create a session: choose Claude Code, then the `hello` project.
2. Send `Create hello.txt containing one friendly sentence.` Use the arrow button or Ctrl+Enter;
   Enter alone starts a new line.
3. Check the result with `cat ~/projects/hello/hello.txt`.
4. Send a second message. The conversation continues in the same session.

An idle worker can take up to 30 seconds to pick up a message.

## Install from a release instead

A [release](https://github.com/nydiokar/AI-team/releases) needs no clone and no image build. It
supports x86_64 only. Follow the steps above with three changes.

Instead of step 1, download the release, check it and unpack it. Set `VERSION` to the release you want:

```bash
VERSION=1.0.0-rc.1
URL=https://github.com/nydiokar/AI-team/releases/download/v$VERSION
curl -fL --remote-name-all "$URL/ai-team-$VERSION.tar.gz" "$URL/manifest.json" "$URL/SHA256SUMS"
sha256sum --check --ignore-missing SHA256SUMS
tar -xzf "ai-team-$VERSION.tar.gz"
cd "ai-team-$VERSION"
uv sync --locked --no-default-groups
```

After step 4, add the published image to the configuration:

```bash
echo "AI_TEAM_IMAGE=$(sed -n 's/^ *"image": "\(.*\)",$/\1/p' ../manifest.json)" >> .env
```

Instead of step 5, start without building:

```bash
docker compose up -d --no-build --wait
curl http://127.0.0.1:9003/health
curl http://127.0.0.1:9002/health
```

## If something looks wrong

Run the checks first. They cover the settings, both services, the worker and the agent login, and
print a fix for each problem:

```bash
uv run --locked --no-sync python main.py doctor
```

Add `--json` for a machine-readable result. The exit code is 1 when a check fails.

| You see | Cause |
|---|---|
| `carrier_required` | `MESH_ENABLED` is not `true` in the gateway's environment |
| `no managed carrier` or `no registered managed-capable carrier` | The worker is not running, or the two node IDs differ |
| `DASHBOARD_TOKEN not configured` | `.env` has no token, or the containers started before it was written |
| `invalid_repo_path` | The project is not directly inside `WORKER_PROJECTS_ROOT`, or was created after the worker started |
| The web UI asks for a token | Open the pairing link from step 7 |
| Compose stops with `set DOCKER_DATA_ROOT` | Run it from the folder that contains `.env` |

Logs: `docker compose logs --tail=200 gateway task-server`, and the worker's own terminal.

After changing `.env`, run `docker compose up -d` and restart the worker.

Do **not** run `python main.py status` next to a running gateway. It takes the gateway lock and stops
the running process.

## Next steps

- [Docker operations](RUNBOOKS/OPERATIONS_DOCKER.md) covers Tailscale access, upgrades and rollback.
- [Mesh security](backend/MESH_SECURITY.md) explains what the two tokens allow.
- Telegram is optional. Set `GATEWAY_TELEGRAM_BOT_TOKEN` and `GATEWAY_TELEGRAM_ALLOWED_USERS` in
  `.env`, then run `docker compose up -d`.
