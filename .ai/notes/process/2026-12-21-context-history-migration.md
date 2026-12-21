# NOTE: Retire the append-only boot history

Status: live
Category: process
Date: 2026-12-21
So-what: Route handoffs through the notes skill and search the frozen boot snapshot for pre-migration history.

**What just happened.** The context became a boot pointer with generated recent
handoffs. The [doc map](../../DOC_MAP.md) defines the stable homes for new material.

**What's hot.** Agents may encounter older packets and plans that instruct them to
append a shipped entry to CONTEXT.md.

**Exact next task.** Use the current closure workflow when resuming an old packet.
Retire this note when it no longer changes a session's actions.

**Watch out for.** The frozen snapshot records past observations. Reconcile any
old status or activation gate with the relevant packet and current runtime first.

**Done and closed.** The [archive guide](../README.md#history) links the verbatim
snapshot and the original committed path.
