---
name: notes
description: Write, update, audit, or archive cross-session handoffs in AI-team's .ai/notes store. Use for shift notes, handoffs, and keeping the boot context bounded.
---

# Cross-session notes

Read [the notes rules](../../../.ai/notes/AGENTS.md) and [category config](../../../.ai/notes/notes.config.json).

1. Search for the job or arc with `rg` in `.ai/notes/`. Open the relevant live
   note and confirm current state in its packet, git or runbook.
2. Write one note per handoff. Run
   `uv run --locked python scripts/notes/notes_tool.py --new "<title>" --category <category>`
   or copy the template. Fill the five prompts and a one-line `So-what` that
   makes the next move clear. Link the job, evidence and durable decisions.
   Results and confidence intervals belong with their evidence.
3. When a note replaces another, set `Supersedes:` to the prior filename. When
   rereading a note would no longer change the next action and its durable
   content is captured, `git mv` it to `.ai/notes/_archive/` and set
   `Status: settled`. Verify that the body is identical. Leave still-relevant
   notes live independent of age or how many there are.
4. Run `uv run --locked python scripts/notes/notes_tool.py --render` and then
   `uv run --locked python scripts/notes/notes_tool.py --selftest`. Commit the
   source notes, the generated index and the updated boot projection together.

Dispatch closure belongs in the packet and dispatch log. Change the short focus
in CONTEXT.md when project direction changes. Keep handoff bodies in the notes
store. At boot, skim summaries and pull only the notes you need.
