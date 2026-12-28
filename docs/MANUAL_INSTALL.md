# Install by hand

The [Quick Start](QUICK_START.md) does all of this with one command. Use this page on arm64, without
Node.js, to build from source, or to see each step. `update` and `uninstall` of the setup command do
not work for an install made by hand.

You need everything in the [Quick Start list](QUICK_START.md#what-you-need) except Node.js, and also
`curl` and `openssl`.

If AI-Team already runs on this machine, stop here. These steps would replace its containers. Check
that this prints nothing:

```bash
docker compose ls --all --quiet | grep -x ai-team
```

## 1. Get AI-Team

Choose one. A [release](https://github.com/nydiokar/AI-team/releases) is faster, because its image is
already built. It supports x86_64 only.

**Release.** Download it, check it and unpack it:

```bash
VERSION=1.0.0-rc.5
URL=https://github.com/nydiokar/AI-team/releases/download/v$VERSION
curl -fL --remote-name-all "$URL/ai-team-$VERSION.tar.gz" "$URL/manifest.json" "$URL/SHA256SUMS"
sha256sum --check --ignore-missing SHA256SUMS
tar -xzf "ai-team-$VERSION.tar.gz"
cd "ai-team-$VERSION"
uv sync --locked --no-default-groups
```

**Source.** Clone it. Step 5 then builds the image:

```bash
git clone https://github.com/nydiokar/AI-team.git ai-team
cd ai-team
uv sync --locked --no-default-groups
```

Run all later commands in this folder.

## 2. Create a projects folder

Each folder directly inside it appears as a project you can open. Create one before you start the
worker:

```bash
mkdir -p ~/projects/hello
git -C ~/projects/hello init --quiet --initial-branch=main
```

## 3. Create the data directories

Sessions, results and logs are stored here, outside the install folder:

```bash
./scripts/prepare_docker_data_dirs.sh "$HOME/ai-team-data"
```

## 4. Write the configuration

The gateway, the task server and the worker all read `.env` in this folder. This creates it with two
new secrets, readable only by you. It stops if the file already exists.

```bash
( umask 077; set -o noclobber; cat > .env <<EOF
DOCKER_DATA_ROOT=$HOME/ai-team-data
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

If you chose the release, also add its image:

```bash
echo "AI_TEAM_IMAGE=$(sed -n 's/^ *"image": "\(.*\)",$/\1/p' ../manifest.json)" >> .env
```

## 5. Start the gateway and task server

From a release:

```bash
docker compose up -d --no-build --wait
```

From source, where the first build takes several minutes:

```bash
AI_TEAM_GIT_SHA=$(git rev-parse HEAD) docker compose up -d --build --wait
```

Both services should answer:

```bash
curl http://127.0.0.1:9003/health
curl http://127.0.0.1:9002/health
```

## 6. Start the worker

This installs the worker as a systemd service of your user. It keeps running after you log out and
starts again after a reboot:

```bash
./scripts/install_worker_service.sh
```

The service reads `.env` and remembers your current `PATH`. It does not see other variables exported
in your shell. If an agent gets its key from one, such as `ANTHROPIC_API_KEY`, add it to `.env`.

Without systemd, run the worker in a second terminal and leave it open:

```bash
uv run --locked --no-sync python worker_main.py
```

Check that the worker is connected. The output should include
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

After the worker restarts, for example after a reboot, a Claude session continues with a short summary
of its last turns, not with the whole conversation. Repeat important details in your next message.

## Check and change it

Run the checks in the install folder. [Troubleshooting](TROUBLESHOOTING.md) explains each result:

```bash
uv run --locked --no-sync python main.py doctor
```

After changing `.env`, run `docker compose up -d` and `systemctl --user restart ai-team-worker`.
Restarting the worker interrupts sessions that are working.

Do **not** run `python main.py status` next to a running gateway. It takes the gateway lock and stops
the running process.

[Docker operations](RUNBOOKS/OPERATIONS_DOCKER.md) covers Tailscale access, upgrades and rollback.
