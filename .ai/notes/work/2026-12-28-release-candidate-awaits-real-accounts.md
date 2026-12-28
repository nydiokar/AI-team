# NOTE: Release candidate awaits real accounts

Status: live
Category: work
Date: 2026-12-28
Job: [A128](../../dispatch/AGENT_128_PRODUCTIZATION.md)
Supersedes:
So-what: Read issue #419 first: its ticked boxes and comments say what a person has already tested with real Claude and Codex.

**What just happened.** `v1.0.0-rc.5` is public and passed its VM test: setup, `update`, `uninstall`, a full disk
and crashes. All agent replies in every test so far were stand-ins.

**What's hot.** Setup, update and uninstall work in a clean VM. The validator is session `bcf2220acdba` on Horse, and
the operator or a tester may run [#419](https://github.com/nydiokar/AI-team/issues/419) at any time.

**Exact next task.** Read #419 and fix failures first. The guide and #419 use `rc.5`. After that, WP5 is next.

**Watch out for.** An unticked box without a comment means not tested. The operator chose a summary after a restart, so do
not build a full resume. Do not deploy the live gateway before `SESSION_METADATA_BASE_URL` is confirmed, see the packet.
kanebra is arm64 and runs the live system: never run setup there.

**Done and closed.** WP0, WP1 and WP2, with evidence in the packet.
