# Quick Start

Install AI-Team on one Linux machine and run a first agent task. Everything listens on this machine
only.

> **Agents run without permission prompts.** An agent can edit files and run any command as your user
> without asking first. It is not limited to your projects folder. Use a machine where that is
> acceptable.

## What you need

- Linux on x86_64 with systemd. Ubuntu 24.04 is tested.
- 3 GB of free disk space
- [Docker Engine and Compose v2](https://docs.docker.com/engine/install/). `docker version` must show
  a `Server` section without `sudo`. If it says `permission denied`, an administrator has to
  [add you to the docker group](https://docs.docker.com/engine/install/linux-postinstall/).
- [Node.js](https://nodejs.org/en/download) 22.18 or newer, `git`, and
  [uv](https://docs.astral.sh/uv/getting-started/installation/) 0.13.16 or newer
- [Claude Code](https://code.claude.com/docs/en/setup). Log in with `claude auth login`. Codex is
  optional.

Setup checks all of this and changes nothing until it is complete. It also stops if another AI-Team
runs on this machine.

## 1. Install

```bash
curl -fLO https://github.com/nydiokar/AI-team/releases/download/v1.0.0-rc.5/ai-team-cli-1.0.0-rc.5.tgz
npx --yes ./ai-team-cli-1.0.0-rc.5.tgz setup
```

It asks for your projects folder and for permission to run agents without prompts. Then it installs
and starts everything. At the end it offers a small first task, which uses your agent account once.

If it stops, fix what it names and run the same command again.

## 2. Open the web UI

Open the link that setup prints. It gives full control, so treat it like a password. To see it again,
use `link` instead of `setup` in the command above.

To use a browser on another computer, first run this there and keep it open:

```bash
ssh -L 9003:127.0.0.1:9003 <this-machine>
```

## 3. Run a session

1. Create a session: choose Claude Code, then the `ai-team-hello` project.
2. Send `Create note.txt containing one friendly sentence.` Use the arrow button or Ctrl+Enter;
   Enter alone starts a new line.
3. Check the file in the `ai-team-hello` folder inside your projects folder.
4. Send a second message. The conversation continues in the same session.

To work on your own code, put its folder directly inside your projects folder.

After the worker restarts, for example after a reboot, a Claude session continues with a short summary
of its last turns, not with the whole conversation. Repeat important details in your next message.

## If something looks wrong

Use `doctor` instead of `setup`. It checks the settings, the services, the worker and the agent login,
and prints a fix for each problem. `verify` runs a small task again. See
[Troubleshooting](TROUBLESHOOTING.md) for more.

## Next steps

- [Update or remove AI-Team](UPDATE_AND_REMOVE.md)
- [Security](../SECURITY.md): what the link, the tokens and the agents can do
- [Install by hand](MANUAL_INSTALL.md), for arm64 or from source
- **Long background jobs.** Agents can start a long command, end their turn, and continue when it
  finishes. This adds the tool to the settings of Claude Code, OpenCode and Codex:

  ```bash
  cd ~/.ai-team/current
  .venv/bin/python scripts/setup_mcp.py
  systemctl --user restart ai-team-worker
  ```
