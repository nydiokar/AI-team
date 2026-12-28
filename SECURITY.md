# Security

## Report a vulnerability

Please report it privately with **Report a vulnerability** on the
[Security tab](https://github.com/nydiokar/AI-team/security) of this repository. If that button is not
there, open an issue that asks for a private contact and says nothing about the problem itself.

Never put a token, a key or a private conversation in an issue.

Only the newest release gets fixes.

## What you should know before you install

**Agents run without permission prompts.** They can read and change every file that your user can, run
any command, and use the network and your logged-in tools. The projects folder decides where a session
starts. It is not a wall. Use a separate user or machine for code or instructions that you do not trust.

**Access to the web UI is access to your user account.** Anyone who has the link can tell an agent to run
commands. The link holds `DASHBOARD_TOKEN`.

**The worker token has the same power.** `WORKER_TOKEN` is accepted by the task server and by the
gateway. Every worker uses the same one.

Neither token expires. Both are in `~/.ai-team/config/.env`, readable only by your user.

**Members of the `docker` group control the whole machine.** Setup needs Docker without `sudo`, so your
user has to be in it, and agents run as your user.

## What listens where

| Port | Service | Address |
|---|---|---|
| 9003 | Gateway and web UI | `127.0.0.1` |
| 9002 | Task server | `127.0.0.1` |
| 9001 | Worker | `127.0.0.1` |

The setup command opens nothing to your network. There is no built-in HTTPS, so do not publish these
ports. To use another computer, use an SSH tunnel as in the [Quick Start](docs/QUICK_START.md).

Workers on other machines are **beta**. They share one token and are not told apart, so add only
machines that you would give a shell on all the others. See [Mesh security](docs/backend/MESH_SECURITY.md).

## If a token may have leaked

1. Replace `DASHBOARD_TOKEN` and `WORKER_TOKEN` in `~/.ai-team/config/.env`. Create each value with
   `openssl rand -hex 32`.
2. Apply it. This interrupts sessions that are working:

   ```bash
   cd ~/.ai-team/current && docker compose up -d
   systemctl --user restart ai-team-worker
   ```

3. Open the new link. `link` prints it.
4. Check your projects and accounts for changes that you did not make.

## What is stored and sent

Conversations, results and logs stay in `~/.ai-team/data` and `~/.ai-team/backups`, without encryption.
Your agent sends prompts and code to its own provider, as it does without AI-Team. Optional features
such as Telegram send data to their own services only after you configure them.
