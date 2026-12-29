# Changelog

Versions before 1.0.0 were not published. Release candidates are for testing.

## Unreleased

- Sessions: search the complete history by title, summary, project, path, model or Case. Filters can be combined.
- Sessions: new cards show the full title, project and path first, on phones and desktops.
- Pinning a session asks for the note at once. Older sessions open correctly from search and links.
- After several crashes in a row, the agent learns every request that was interrupted, not only the last.

## 1.0.0-rc.5 — 2026-12-28

- An update needs 3 GB of free space. Before, a full disk could leave AI-Team unable to run agents.
- A worker connects again by itself after a full disk.
- After a crash, the agent also learns which request was interrupted.
- Updating and uninstalling remove old images.
- `doctor` finds a damaged Claude package.

## 1.0.0-rc.4 — 2026-12-28

- Ctrl+C stops the running step and says how to continue.
- New `link` command. Without a terminal, setup no longer prints the link.
- A Claude key that only your shell has can be saved for the worker.
- After a worker restart, an agent gets a summary of the last turns, also after more than 24 hours.

## 1.0.0-rc.3 — 2026-12-28

- One command to install, check, update and uninstall AI-Team on one machine.

## 1.0.0-rc.2 — 2026-12-28

- The worker can run as a systemd user service and starts again after a reboot.

## 1.0.0-rc.1 — 2026-12-28

- First public release files, with a controller image and checksums.
