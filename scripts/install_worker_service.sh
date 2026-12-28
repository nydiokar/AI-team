#!/usr/bin/env bash
# Keep the worker of this install running after logout and reboot, as a systemd user service.
#
#   ./scripts/install_worker_service.sh           install and start it
#   ./scripts/install_worker_service.sh --print   show the unit and change nothing
set -euo pipefail

name=ai-team-worker.service
root=$(cd "$(dirname "$0")/.." && pwd)
unit="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/$name"

stop() {
  echo "$1" >&2
  exit 1
}

if [ "$(id -u)" -eq 0 ]; then
  stop "Run this as the user that is logged in to the agents, without sudo."
fi
[ -f "$root/.env" ] || stop "There is no .env in $root. Write the configuration first."
[ -x "$root/.venv/bin/python" ] || stop "There is no .venv in $root. Run uv sync first."
case "$root$PATH" in
  *[\"\\]* | *$'\n'*) stop "The install folder and PATH must not contain quotes, backslashes or new lines." ;;
esac

# systemd reads % as a specifier everywhere, and $ as a variable in ExecStart.
root_escaped=${root//%/%%}
content="[Unit]
Description=AI-Team worker
# Keep trying: the worker must come back by itself after any outage.
StartLimitIntervalSec=0

[Service]
WorkingDirectory=$root_escaped
ExecStart=\"${root_escaped//\$/\$\$}/.venv/bin/python\" worker_main.py
# The agents and the tools they run are found through the PATH of the installing shell.
# The install's own commands come last, so its Python never replaces the user's.
Environment=\"PATH=${PATH//%/%%}:$root_escaped/.venv/bin\"
Restart=always
RestartSec=10
# Jobs started by an agent outlive the worker. It closes its own agents on stop.
KillMode=process
TimeoutStopSec=35

[Install]
WantedBy=default.target"

if [ "${1:-}" = --print ]; then
  echo "$content"
  exit 0
fi
[ "$#" -eq 0 ] || stop "Usage: $0 [--print]"

systemctl --user show-environment >/dev/null 2>&1 ||
  stop "Your systemd user session is not available. Log in directly as $(id -un), not through su or sudo."
if [ -f "$unit" ] && ! grep -qxF "WorkingDirectory=$root_escaped" "$unit"; then
  stop "The worker service belongs to another install: $(sed -n 's/^WorkingDirectory=//p' "$unit")
To replace it, first run: systemctl --user disable --now $name && rm '$unit'"
fi
if ! systemctl --user --quiet is-active "$name" &&
  pgrep -u "$(id -u)" -f 'python[0-9.]* ([^ ]*/)?worker_main\.py' >/dev/null; then
  stop "A worker is already running. Stop it first, for example with Ctrl+C in its terminal."
fi

# Written only when it differs, so its date tells whether the running worker is older.
if [ ! -f "$unit" ] || [ "$content" != "$(cat "$unit")" ]; then
  mkdir -p "$(dirname "$unit")"
  printf '%s\n' "$content" >"$unit"
fi
systemctl --user daemon-reload
systemctl --user enable --now "$name"

# A worker that cannot start exits within seconds, and Restart= would hide that.
sleep 8
if ! systemctl --user --quiet is-active "$name"; then
  journalctl --user -u "$name" -n 20 --no-pager >&2 || true
  stop "The worker did not stay running. Fix the problem above. The service keeps retrying."
fi

loginctl enable-linger >/dev/null 2>&1 || true
if [ "$(loginctl show-user "$(id -un)" --property=Linger --value 2>/dev/null)" != yes ]; then
  stop "The worker is running, but it will stop when you log out. To prevent that, run:
sudo loginctl enable-linger $(id -un)"
fi
echo "The worker is running, and starts again after a reboot."
started=$(systemctl --user show "$name" --timestamp=unix --property=ActiveEnterTimestamp --value | tr -d @)
if [ -n "$started" ] && [ "$(stat -c %Y "$unit")" -gt "$started" ]; then
  echo "Its service settings changed. They apply after: systemctl --user restart ${name%.service}"
  echo "That interrupts working sessions."
fi
echo "Log: journalctl --user -u ${name%.service} -f"
