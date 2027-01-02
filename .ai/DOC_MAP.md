# Doc map

Give each fact one home. Link to it from the boot file, handoffs or related
records when the reader needs it. Prefer a section in an existing owner.

| What you are recording | Where it goes |
|---|---|
| Current focus and the first place to look | [CONTEXT.md](CONTEXT.md). Keep it to a short focus list, pointers and the generated recent handoffs. Update the focus when the priority changes. |
| Deferred or unscheduled work | [Roadmap](../docs/ROADMAP.md). Date the rationale and name the condition for reopening. |
| Dispatch state, closure and evidence | [Dispatch log](dispatch/DISPATCH_LOG.md) gives humans one line per job. The owning packet holds scope, milestones, verification, closure and operator gates. Put separate evidence under `dispatch/evidence/` with parent and evidence links. |
| Machine-readable job state | A packet's YAML via `scripts/dispatch/dispatch_state.py --set`. Use `--audit` for the queue. The generated index and optional parquet are query views. [Dispatch protocol](dispatch/CLAUDE.md) |
| The insight the next session needs to act on | [Notes](notes/README.md). One categorized handoff per arc with pointers to source records. Settle and archive by relevance. |
| Durable decision, architecture, runbook or measured service bounds | [Docs](../docs/INDEX.md), including [service boundary deferrals](../docs/backend/SERVICE_BOUNDARY_DEFERRALS.md) for cross-cutting limitations. Record findings with their evidence and keep the handoff to a pointer. |
| Connecting a workflow to the app-run API | [Add a workflow](../docs/ADD_A_WORKFLOW.md), with the copyable Python client and HTTP examples. |
| Harness workflow and templates | [Harness docs](../docs/harness/README.md). Keep a dispatch's actual milestone and closure in its single packet. |
| Previously loaded boot history | [Frozen context archive](notes/README.md#history). Search on demand and reconcile with the source of truth before acting. |

Use the [notes skill](../agents/skills/notes/SKILL.md) when a session leaves a
meaningful handoff. The renderer owns the generated index and recent-notes
block. Keep CONTEXT.md within its 5 KiB budget by moving detail to the owner above.
