# Writing and reading handoffs

- Use the [notes skill](../../agents/skills/notes/SKILL.md) and [template](NOTE_TEMPLATE.md).
- Search for the same arc before writing. Record `Supersedes:` on the new note
  and move the superseded note to `_archive/` in the same commit, with its body intact.
- Keep results and confidence intervals in dispatch evidence, and standing decisions
  in specs or ADRs. Link to those records from the handoff.
- Keep a note live while it changes what the next session should do. Archive by
  relevance with the durable record in place. Verify the moved body on disk.
- Run `uv run --locked python scripts/notes/notes_tool.py --render` and
  `uv run --locked python scripts/notes/notes_tool.py --selftest`.
- At boot, use the generated index to select the relevant live notes. Search
  `_archive/` only for historical evidence.
