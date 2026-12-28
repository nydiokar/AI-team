# Troubleshooting

Run the checks first. They print a fix for each problem and change nothing:

```bash
npx --yes ./ai-team-cli-<version>.tgz doctor
```

For an [install by hand](MANUAL_INSTALL.md), run `uv run --locked --no-sync python main.py doctor` in the
install folder. Add `--json` there for a machine-readable result. The exit code is 1 when a check fails.

`doctor` sends no request to your agent account. Only `verify` runs a real task.

## Services

| Check | Meaning when it fails |
|---|---|
| `docker.access` | Docker is stopped, or your user may not use it |
| `gateway.health` | The gateway, which serves the web UI, does not answer |
| `task_server.health` | The task server, which hands work to the worker, does not answer |
| `task_server.auth` | The task server refuses the worker's token. It started before the token changed |
| `api.auth` | The gateway refuses the web UI token. It started before the token changed |

A check that depends on a failed one is shown as skipped. Fix the first failure and run it again.

## Worker and agents

| Check | Meaning when it fails |
|---|---|
| `worker.online` | No worker is connected, or it does not offer the agents in the settings |
| `worker.return_path` | A warning. The gateway cannot call a worker on another machine, so work can start late |
| `provider.claude`, `provider.codex` | The agent is not installed or not logged in, or only this shell has the login |
| `provider.claude_package` | A part of the worker is damaged, for example after the disk was full |

## Settings

The settings are in `~/.ai-team/config/.env`. After a change, run `docker compose up -d` in
`~/.ai-team/current` and `systemctl --user restart ai-team-worker`. Restarting the worker interrupts
sessions that are working.

| Check | Meaning when it fails |
|---|---|
| `config.worker_token`, `config.dashboard_token` | A token is missing, still holds example text, or both are the same |
| `config.mesh_disabled` | `MESH_ENABLED` is off, so every session is refused |
| `config.local_carrier` | `MESH_LOCAL_CARRIER_NODE_ID` and `WORKER_NODE_ID` are not the same |
| `config.two_task_servers` | Two task servers are configured for the same port |
| `config.worker_required` | A setting that the worker needs is missing |
| `config.projects_root` | A warning. No projects folder is set, so the web UI lists none |
| `config.worker_canary` | The worker is in test mode and takes no work |
| `config.skip_permissions` | A setting suggests that agents ask first. They do not |
| `config.jobs_read_mode`, `config.session_metadata` | An optional feature is on but not fully configured |

## Messages in the web UI

| You see | Cause |
|---|---|
| `carrier_required` | `MESH_ENABLED` is not `true` in the gateway's environment |
| `no managed carrier` or `no registered managed-capable carrier` | The worker is not running, or the two node IDs differ |
| `DASHBOARD_TOKEN not configured` | The settings have no token, or the containers started before it was written |
| `invalid_repo_path` | The project is not directly inside your projects folder, or was created after the worker started |
| It asks for a token | Open the link again. Print it with `link` |
| "This turn was interrupted before it finished" | The worker stopped during the turn. Send `continue` or the message again |

## Logs

```bash
cd ~/.ai-team/current && docker compose logs --tail=200 gateway task-server
journalctl --user -u ai-team-worker --since "1 hour ago"
```

Logs can contain parts of your conversations and paths. Read them before you share them.
