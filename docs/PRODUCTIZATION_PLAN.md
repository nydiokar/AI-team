# Productization plan

- **Status** Approved 2026-12-28. Progress, ownership and evidence are in the [A128 packet](../.ai/dispatch/AGENT_128_PRODUCTIZATION.md). See [Decisions](#decisions).
- **Baseline** `e678146e`. Findings come from source at that commit unless marked otherwise.
- **Outcome** Someone who has never seen the code installs AI-Team and completes a first agent task within ten minutes. Prerequisite installation and provider login are excluded.

## Scope

**Reference environment:** Ubuntu 24.04 LTS, x86_64, systemd, Docker Engine with Compose v2, Node.js 22 or newer, and Claude Code already logged in. Other systems may work but are not supported in the first release.

**Topology:** the one that runs today. Compose runs the gateway and task server. A native worker on the host runs the agents.

**Out of scope:** new orchestration features, a containerized worker, Windows and macOS installers, controller failover, and changes to existing deployments. Every change below is additive or a default that existing deployments already override.

## Findings

### What stops a new user today

| # | Finding | Evidence |
|---|---|---|
| F1 | **The README and Quick Start cannot run an agent session.** They leave `MESH_ENABLED` at its default of false. Every session turn is then refused with 503 `carrier_required`. | `src/orchestrator.py`, `_REFUSE_SESSION_TURNS_WITHOUT_MESH`; `MeshConfig.enabled` |
| F2 | The same guides never mention `DASHBOARD_TOKEN` or `WORKER_TOKEN`. Without them the API returns 500 `DASHBOARD_TOKEN not configured`. | `src/control/control_api.py`, `src/control/task_server.py` |
| F3 | The Docker runbook exports `DEPLOY_DATA_ROOT`, `CONTROLLER_ENV_FILE` and `CONTROL_BIND_IP`. Compose reads `./.env`, `DOCKER_DATA_ROOT` and `MESH_TAILSCALE_IP`, and stops when the last two are missing. | `docs/RUNBOOKS/OPERATIONS_DOCKER.md`, `compose.yaml` |
| F4 | There are no releases, published images or packages. Installing means cloning and building; the deploy skill allows about 20 minutes for the image on a Raspberry Pi. | `gh release list`, deploy skill |
| F5 | `main.py health` fails without Telegram, which is optional. `main.py doctor` checks Claude and directories, but not mesh, tokens, worker or controller. | `main.py`, `_health` and `_doctor` |
| F6 | `/health` reports `ok` without saying whether any worker can take a turn. | live `/health` response |
| F7 | A browser on the controller itself is not trusted automatically. It must be paired with `/#token=…`, which the install guides do not explain. | `_ui_request_trusted` |

### Undocumented manual steps

- Generate two different secrets and copy `WORKER_TOKEN` to every worker.
- Create the data directories as root with the correct owner.
- Set `MESH_LOCAL_CARRIER_NODE_ID` to exactly the local worker's `WORKER_NODE_ID`.
- Set the five variables without which the worker crashes: `WORKER_NODE_ID`, `WORKER_TOKEN`, `WORKER_TAILSCALE_IP`, `CONTROLLER_URL`, `WORKER_BACKENDS`.
- Install PM2, run the command printed by `pm2 startup`, then `pm2 save`.
- Allow Docker bridge traffic to the worker's port 9001 when the host runs UFW.

### Host-specific assumptions

- **A private tailnet address is a shipped default.** Session metadata falls back to `http://100.112.245.29:8085/v1`. The feature is off by default, but enabling it without a URL sends session data to that address. (`src/services/session_metadata.py`)
- Relative state paths tie data to the checkout. The worker's claim store defaults to `logs/carrier_state`, so versioned release directories would lose it unless `WORKER_STATE_DIR` is set.
- `scripts/backup/backup_dbs.sh`, `scripts/safe_worker_deploy.py` and `scripts/worker_context.py` assume this host's paths or PM2.
- `scripts/auto_deploy.sh` is a retired PM2 path that still ships.
- Account management accepts only tailnet worker addresses, so it is unavailable in a loopback-only install. Log in with the provider CLI there.

### Settings that conflict

| Combination | Result |
|---|---|
| `MESH_ENABLED=false` with agent sessions | Every turn is refused |
| `MESH_ENABLED=true`, embedded server off, no task server | Workers cannot connect |
| `MESH_EMBEDDED_SERVER=true` with a separate task server on the same host | Both bind port 9002 |
| `GATEWAY_LOCAL_EXECUTION_ENABLED=false` with no worker | Nothing can execute |
| Local carrier ID differs from the worker's node ID | Unpinned sessions get 503 |
| `WORKER_CANARY=true` on the only worker | The worker never takes work |
| `JOBS_READ_MODE=federated` without a controller URL and token | Startup fails |
| `SESSION_METADATA_ENABLED=1` without a base URL | Uses the private address above |
| `CLAUDE_SKIP_PERMISSIONS=false` with the default SDK driver | **No effect.** The driver always uses `bypassPermissions` |

Presets keep the two switches that spend money unattended off: `CACHE_HEARTBEAT_ACTIVE` and quota prewarming.

### Minimum working deployments

| | Standalone | Distributed |
|---|---|---|
| Processes | gateway, task server, one local worker | the same, plus one worker per extra machine |
| Tailscale | not needed; `MESH_TAILSCALE_IP=127.0.0.1` resolves cleanly in the current Compose file | required on every machine |
| Ports | 9002 and 9003 on loopback | workers reach 9002 and 9003; the controller reaches each worker on 9001 |
| Known limit | The gateway container cannot wake a loopback worker, so an idle worker can take up to 30 s to pick up a task | A firewall that blocks 9001 causes the same delay and disables account management |

### Existing tooling to reuse

| Need | Already present |
|---|---|
| Hardened Compose services, locked dependencies | `compose.yaml`, `uv.lock` |
| Worker dependency sync that refuses a mismatched environment | `src/worker_environment.py` |
| Verified SQLite snapshots with a pinned mode | `scripts/backup/backup_dbs.sh` |
| Deployed build identity | `/health` `build`, worker heartbeat |
| Agent test with no paid calls | `tests/fixtures/native_quota_smoke.py` (loopback inference) |
| Update, verify and rollback sequence | `deploying-the-gateway` skill |

Missing: installer, presets, release pipeline, uninstall, service definition other than PM2, and protection against running old code on a newer database schema.

### Licensing

- The project is MIT and the repository is already public.
- **The controller image contains a 336 MB Claude Code binary**, bundled in `claude-agent-sdk`. The controller never runs it. The SDK's metadata points to Anthropic's Commercial Terms, so do not publish an image containing it. Workers install the SDK directly from PyPI.
- `python-telegram-bot` is LGPL-3.0, and `certifi`, `pywebpush` and `py-vapid` are MPL-2.0. A published image needs third-party notices.
- `SECURITY.md`, `CONTRIBUTING.md`, `CHANGELOG.md` and a notices file do not exist.

### Secrets

- Pushed history has no match for Anthropic, OpenAI-style, GitHub, AWS, Telegram or Tailscale tokens, or private keys. The scan was checked against a known string. It is a pattern scan, not a full audit.
- **Checked 2026-12-28:** every secret-named value in the root `.env.example`, `deploy/controller.env.example` and `deploy/worker.env.example`, across all revisions on `main`, is empty or made of ordinary placeholder words. The check printed only lengths and word shapes. Nothing needs rotating.
- CI has no secret scanning. The repository's GitHub security settings were not checked.
- `WORKER_TOKEN` is one shared secret. Any holder can run code on every node, and removing one worker means rotating it everywhere. See [Mesh security](backend/MESH_SECURITY.md).
- Per-node credentials (A71) exist only on the unmerged branch `feat/security-per-node-credentials`. `MESH_NODE_CREDENTIALS_ROLLOUT.md` applies only after that merge and calls a script that is not on `main` yet.

## Distribution design

One version number covers four artifacts, published together from a tag:

| Artifact | Contents |
|---|---|
| Controller image on GHCR | New `release-controller` build target without the bundled Claude binary. The current `controller` target stays as it is. |
| Worker archive on GitHub Releases | Runtime source, `pyproject.toml`, `uv.lock` and `scripts/`. The worker already syncs itself from these. |
| Release manifest | Version, image digest, archive checksum, schema version and Compose file |
| npm package | The TypeScript CLI |

**Host layout.** Releases live in versioned directories with a `current` link. Configuration (mode 0600) and data live outside them, so updates and uninstalls never touch either by accident.

**Worker service.** Use a systemd user unit, which removes the PM2 dependency for new installs. Existing PM2 workers are unaffected. The unit must use `KillMode=process`: watched jobs detach into a new session but stay in the service's cgroup, so systemd's default would kill them on every restart. Two facts measured on a clean Ubuntu 24.04 VM: the unit must set `PATH`, because the user manager's `PATH` lacks `~/.local/bin`, where Claude Code's installer puts `claude`; and setup must enable linger, or the unit does not start at boot before login.

**CLI.** A `cli/` package with Clack as its only runtime dependency. Every prompt has an equivalent flag so CI can run it unattended. It orchestrates Docker, systemd and the existing API. Configuration rules stay in Python so there is one authority.

| Command | Purpose |
|---|---|
| `setup` | Choose a preset, check prerequisites, install, start, verify |
| `status` / `doctor` | Show state / diagnose and suggest a fix |
| `verify` | Run the first-task check |
| `worker invite` / `worker join` | Add a machine over Tailscale |
| `update` | Update with a snapshot and rollback |
| `uninstall` | Remove the software and keep data unless told otherwise |

## Work packages, in priority order

### WP0 — Correct what is already public

Independent of every decision below.

1. Remove the private default URL. Metadata refuses to start without an explicit one.
2. Correct the README, Quick Start and Docker runbook (F1–F3, F7). State at the top of the per-node credential rollout that the feature is not on `main`.
3. Make Telegram optional in `main.py health`.
4. Check the two env templates and add secret scanning to CI.
5. State plainly that agents run without permission prompts, and mark `CLAUDE_SKIP_PERMISSIONS` as having no effect under the SDK driver.

**Done when** the corrected Quick Start completes a session turn from a fresh clone.

### WP1 — Validated presets and diagnostics

1. Define three presets as data: `standalone`, `controller` and `worker`. Each lists fixed values, generated secrets and required inputs.
2. Add one pure Python validator covering the conflict table.
3. Extend `main.py doctor` with `--json`, stable check IDs, a fix for each failure and a non-zero exit code. Keep its current text output.
4. Check in order: configuration, ports, API authentication, a live worker offering a usable backend, provider login, then controller-to-worker reachability as a warning.

**Done when** each conflict has a failing test, every preset passes, and doctor never prints a secret.

### WP2 — Packaged releases

1. Add the `release-controller` target without the bundled binary. Test that the binary is absent and that the gateway starts.
2. Move `pandas` and `pyarrow` out of the runtime dependencies. Only `scripts/dispatch/dispatch_state.py` imports them, and they take about 270 MB of the image with NumPy. Confirm no controller path calls that script first.
3. Add a tag-triggered workflow that builds the image, worker archive, checksums, manifest and notices, and publishes the npm package with provenance.
4. Publish a pre-release and install from it.

**Done when** the published artifacts install without a clone or a local build.

### WP3 — CLI and setup wizard

1. Check prerequisites and report missing ones with the command to run. Do not install Docker, Node or provider CLIs.
2. Refuse to continue if an `ai-team` Compose project, a worker on the same node ID or a used port already exists. **This protects existing deployments.**
3. Ask for a preset, a projects folder and consent to unprompted agent execution. Generate everything else.
4. Install the service, start everything, and print the pairing link.
5. Run `verify`: create a small sample repository, state that one real provider turn will be used, run it, and confirm the expected file exists.

Setup must be safe to run again after an interruption.

**Done when Gate A passes.**

### WP4 — Safe update and uninstall

**Update:** check the manifest, checksums and disk space; wait for active turns; stop services; take a pinned snapshot; switch the controller; check health and build; switch the worker; run doctor.

**Rollback:** restore the previous image and worker. If the schema advanced, restore the snapshot too, but only before new work is accepted. Migrations are forward-only and old code does not detect a newer schema, so the CLI must compare schema versions from the manifest.

**Uninstall:** remove containers, service and releases. Keep configuration, data and backups by default. `--purge` lists the exact paths and requires typed confirmation. Never touch provider logins, projects or Tailscale.

**Done when Gate B passes.**

### WP5 — Tailscale worker onboarding

1. Require Tailscale to be installed and logged in on both machines. Do not handle Tailscale auth keys.
2. `worker invite` moves a standalone controller to its tailnet address if needed and prints a join code.
3. `worker join` reads the code from a hidden prompt, not an argument, so it stays out of shell history. It checks the path to the controller, installs the worker and waits for its first heartbeat.
4. Test the return path on port 9001 and print the exact firewall rule when it is blocked.
5. Run `verify` pinned to the new machine.

The join code carries the shared `WORKER_TOKEN` and must be described as equivalent to shell access. Label distributed mode **beta** until A71 is merged.

**Done when Gate C passes.**

### WP6 — Public documentation and demonstration

1. A one-page install guide, with the README leading to it.
2. Short pages for adding a worker, updating and removing, and troubleshooting by doctor check ID.
3. `SECURITY.md` with the trust model and a private reporting route, plus a changelog.
4. One unedited recording from a clean machine to a finished task.

**Done when Gate D passes.**

## Validation gates

| Gate | Test | Machine |
|---|---|---|
| A · Standalone | Install from published artifacts, first task, reboot, task again | Disposable local Ubuntu 24.04 x86_64 VM, reset to a clean snapshot |
| B · Lifecycle | Update across a schema change with data intact; forced failure rolls back; uninstall leaves only the retained paths; reinstall finds the data | Same VM type |
| C · Distributed | Second VM joins and completes a pinned task; blocked 9001 is diagnosed | Two disposable local VMs on a test tailnet |
| D · Acceptance | A person who has not worked on AI-Team uses only the public guide, timed, with no help | New VM, their own provider login |

**Clean means** no clone, no copied configuration, no developer credentials and no cached images. A GitHub-hosted runner repeats an unattended install on every release using loopback inference, so it makes no paid calls. It supplements the gates but does not replace them, because runners come with tools already installed.

The development host cannot serve as the reference machine. It is arm64, holds a live deployment and has no VM tooling installed.

**Time budget (targets to measure at Gate A, not results):**

| Step | Target |
|---|---|
| Start CLI and check prerequisites | 1 min |
| Answer the wizard | 1.5 min |
| Download image and worker dependencies | 3 min |
| Start and become healthy | 1 min |
| Pair browser and finish the first task | 1.5 min |
| Margin | 2 min |

Download is the main risk. Today's image is about 400 MB compressed before the WP2 reductions.

## Order and dependencies

WP0 → WP1 → WP2 → WP3 → **Gate A** → WP4 → **Gate B** → WP5 → **Gate C** → WP6 → **Gate D**

WP0 can ship at once. A standalone-only release is possible after Gate B, with WP6 covering standalone and WP5 following later.

## Decisions

Made by the operator on 2026-12-28.

| # | Decision |
|---|---|
| D1 | Ubuntu 24.04 x86_64 is the reference environment. Claude Code is the first validated provider. Existing Codex compatibility is preserved. |
| D2 | The npm name and publishing account are deferred until packaging is validated. WP2 builds and tests the package but does not publish it. |
| D3 | Clean machines are disposable local VMs on a dedicated Windows host, not cloud VMs. The Gate D tester is still to be named before WP6. |
| D4 | Standalone ships first. Distributed deployment stays beta until per-node credentials are implemented and verified. |

## Main risks

| Risk | Control |
|---|---|
| The installer damages an existing deployment | It refuses when it finds one; no changes to the current Compose targets or PM2 definitions |
| Old code runs on a newer schema after rollback | Manifest schema check and snapshot restore |
| Users do not realise agents act without prompts | Explicit consent in setup, stated in the README |
| A leaked join code exposes every node | Hidden input, clear warning, beta label until A71 |
| Setup creates a second configuration authority | Rules live only in the Python validator |
