# Update or remove AI-Team

This page is for an install made with the [setup command](QUICK_START.md). Everything is in
`~/.ai-team`.

## Update

Download the command of the [newer release](https://github.com/nydiokar/AI-team/releases) and run it
with `update`:

```bash
VERSION=<new version>
curl -fLO https://github.com/nydiokar/AI-team/releases/download/v$VERSION/ai-team-cli-$VERSION.tgz
npx --yes ./ai-team-cli-$VERSION.tgz update
```

- It needs 3 GB of free disk space, and more if your data is large.
- It downloads first, then waits until no session is working. `--now` does not wait and interrupts them.
- It copies your data to `~/.ai-team/backups` before it switches. Backups are never deleted, so remove
  old ones yourself.
- If the new version does not start, it goes back to the old one. If the new version had changed the
  format of the data, messages sent during the attempt are only in the folder that it names.
- If it was interrupted, run it again. It first undoes the unfinished update.

An older version cannot be installed over a newer one.

## Remove

```bash
npx --yes ./ai-team-cli-<version>.tgz uninstall
```

This removes the worker service, the containers, the images and the program files. It keeps your
settings, data and backups, and a later `setup` continues with them. Your projects and your agent
logins are never touched.

To delete the settings, data and backups too, add `--purge`. It asks you to type the folder name first,
and it cannot be undone.
