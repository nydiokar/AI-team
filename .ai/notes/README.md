# Cross-session handoffs

Adapted from Flow's `portable/notes-system` and its ADR-019. One note per handoff
goes in `.ai/notes/<category>/YYYY-MM-DD-<slug>.md`. The [notes index](NOTES_INDEX_GENERATED.md)
routes the next session by one-line summaries, and the boot file shows up to six
recent live pointers. The 5 KiB boot budget covers pointers and current focus,
including the generated list.

Read [the boot file](../CONTEXT.md) first. Use the recent list or search the live
table for the job or subsystem you are touching. Read the matching notes and follow
their links to the source records. Verify statuses and deployment claims against
their current authorities before acting.

The [notes skill](../../agents/skills/notes/SKILL.md) owns write, supersession, and
archive. The [template](NOTE_TEMPLATE.md) defines the header and five-part handoff.
Choose a category from [notes.config.json](notes.config.json), in order of keyword
match, with `work` as the fallback.

```bash
uv run --locked python scripts/notes/notes_tool.py --new "Title" --category work
uv run --locked python scripts/notes/notes_tool.py --render
uv run --locked python scripts/notes/notes_tool.py --selftest
```

New notes use the UTC date unless you pass `--date YYYY-MM-DD`. Render after filling the note. Stage the note and both generated views. The
Claude edit hook redirects direct edits, and pre-commit and CI compare the
checked-in views against the source notes without rewriting files. `--init`
restores the configured directories and rebuilds the projections in an existing
installation.

## History

Keep a note live while it would change the next session's actions. When the arc
settles and its durable content has a home, move the note verbatim to `_archive/`
and set its status to `settled`. Archive by relevance, regardless of age or count.

The [full pre-migration context](_archive/legacy/context-before-notes-2026-12-21.md)
is preserved byte for byte, including older shift notes, incident evidence and
rollout details. Its original relative paths resolve from `.ai/`. For a browsable
copy at that path, use the [original committed file](https://github.com/nydiokar/AI-team/blob/8b21c0f67278cbbb03624924b00431b601ec3dc8/.ai/CONTEXT.md).
Use the frozen snapshot for historical evidence, and verify any action or gate
against the linked packet, runbook, git or live state.
