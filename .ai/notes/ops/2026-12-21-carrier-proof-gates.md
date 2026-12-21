# NOTE: Keep carrier promotion and natural acceptance distinct

Status: live
Category: ops
Date: 2026-12-21
Job: A102, A105, A117
So-what: For carrier-related work, verify the live build and the natural acceptance gates before claiming closure.

**What just happened.** The previous context bundled merged code, running controller builds
and pending carrier evidence. The packets carry the per-job record.

**What's hot.** [A102 carrier ownership](../../dispatch/AGENT_102_UNIFY_BACKEND_PATHWAYS.md),
[A105 cross-process wakeups](../../dispatch/AGENT_105_CROSS_PROCESS_TURN_SIGNAL.md) and
[A117 telemetry economics](../../dispatch/AGENT_117_TELEMETRY_CONTEXT_ECONOMICS.md)
each have a distinct acceptance gate.

**Exact next task.** Read the relevant packet and verify the current carrier and
controller builds. Check the latest recorded natural evidence before updating status.

**Watch out for.** Worker restarts require operator authorization. Preserve natural
acceptance criteria and avoid a paid proof turn or historical replay as a substitute.

**Done and closed.** The old rollout details remain in the
[historical snapshot](../_archive/legacy/context-before-notes-2026-12-21.md).
