---
name: scaffold-notes
description: Repair or port the categorized, generated shift-log system used by AI-team and derived from Flow's portable notes system.
---

# Restore or port the notes system

1. Locate the tool in `scripts/notes/notes_tool.py`, the file-edit guard in
   `.claude/hooks/guard_notes_generated.py`, and the config, rules, and template
   under `.ai/notes/`. Preserve existing notes and their archive.
2. For a port, install those files and both notes skills in the target's
   native skill locations. The AI-team CLI uses Python 3.12 and Pydantic via
   the locked uv environment. Set the target context path, byte budget,
   recent-pointer limit and category keywords in `notes.config.json`.
   Keep the default category last.
3. Put the generated marker pair in the boot file. Point its readers to the
   notes index and update the root session guidance and closure workflow to use
   the `notes` skill. Keep the queue, durable rules, and handoff bodies in their
   established homes. Archive any old boot history verbatim before trimming.
   Move still-relevant handoffs by subject so their next action stays discoverable.
4. Merge the file-edit guard into the target's hooks. Add the read-only
   `--selftest` to pre-commit and CI so edits made through any harness are checked.
5. Run `uv run --locked python scripts/notes/notes_tool.py --init` to restore
   folders and projections, then `--selftest`. Verify a test handoff renders
   and then leaves the live list when settled. Preserve its body in the archive.
