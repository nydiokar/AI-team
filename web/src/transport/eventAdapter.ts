/**
 * Canonical event adapter — the snake→dotted translation layer (spec §11.1,
 * gap-doc §6). This is the "mandatory and non-trivial" piece: a real
 * translation (rename + collapse scattered transitions + route operational
 * "job" events to SystemNotice), NOT a pass-through.
 *
 * Input:  RawEvent (backend `event` snake_case name + correlation ids).
 * Output: GatewayEvent | null  (null = deliberately swallowed, e.g. heartbeat).
 *
 * Three buckets (gap-doc §6 table):
 *   1. RENAME      — direct 1:1 to a dotted type (task_created → task.created).
 *   2. COLLAPSE    — several backend names fold into one typed transition
 *                    (task_received/timeout/cancelled/retry → task.state_changed).
 *   3. OPERATIONAL — infrastructure/health events with no session home become
 *                    system.notice cards. Routine task lifecycle stays typed so
 *                    System does not become a task-progress feed.
 *
 * ⛔ The backend emits NO tool.* and NO task.progress, so there is nothing to map
 *    to them — the canonical union doesn't even contain them.
 */
import type { GatewayEvent, SystemNotice } from "../domain/events";
import type { TaskState } from "../domain/status";
import type { RawEvent } from "./rawApi";

let _noticeSeq = 0;
function noticeId(ev: RawEvent): string {
  return `notice-${ev.timestamp ?? "t"}-${_noticeSeq++}`;
}

// ── bucket 2: which backend names collapse into a task.state_changed, and to
//    what TaskState. (gap-doc §6: "task_received/timeout/cancelled/retry".)
const TASK_STATE_TRANSITIONS: Record<string, TaskState> = {
  task_received: "running",
  task_claimed: "dispatching",
  mesh_dispatch: "dispatching",
  validated: "running",
  timeout: "failed",
  task_timeout: "failed",
  retry: "queued",
  cancelled: "cancelled",
  run_cancelled: "cancelled",
};

// ── bucket 3: infrastructure/health events → SystemNotice severity. Session or
//    task lifecycle events should stay in typed task/run channels.
const OPERATIONAL_SEVERITY: Record<string, SystemNotice["severity"]> = {
  mesh_routing_failed: "error",
  worker_pool_scaled: "info",
  throttled: "warning",
  dropped_low_priority: "warning",
  security_violation: "error",
  mesh_degraded: "warning",
  mesh_restored: "success",
};

// Events deliberately SWALLOWED (too noisy / pure infra) → return null.
const SWALLOW = new Set(["heartbeat", "session_native_status_changed"]);

function severityToText(ev: RawEvent): string {
  // Human one-liner. Kept terse; the raw kind is preserved on the notice.
  const where = ev.node_id ? ` @${ev.node_id}` : "";
  return `${ev.event.replace(/_/g, " ")}${where}`;
}

function toNotice(ev: RawEvent): GatewayEvent {
  const severity = OPERATIONAL_SEVERITY[ev.event] ?? "info";
  const notice: SystemNotice = {
    id: noticeId(ev),
    sessionId: (ev.session_id as string) ?? null,
    taskId: (ev.task_id as string) ?? null,
    kind: ev.event,
    text: severityToText(ev),
    severity,
    timestamp: ev.timestamp,
  };
  return { type: "system.notice", notice };
}

function toTaskState(ev: RawEvent, state: TaskState): GatewayEvent | null {
  if (!ev.task_id) return null;
  return {
    type: "task.state_changed",
    taskId: String(ev.task_id),
    state,
    ...(ev.session_id ? { sessionId: String(ev.session_id) } : {}),
  };
}

/**
 * Translate a single backend event. Returns null when the event is
 * intentionally dropped (heartbeat) or carries no usable correlation.
 */
export function adaptEvent(ev: RawEvent): GatewayEvent | null {
  const name = ev.event;
  if (!name || SWALLOW.has(name)) return null;

  // bucket 1 — direct renames -----------------------------------------------
  switch (name) {
    case "task_created":
      // We don't reconstruct a full Task from the event (the read API owns the
      // object); emit a state transition + a notice. A full task.created is
      // synthesised by the store from /api/tasks, not here.
      if (ev.task_id) {
        return toTaskState(ev, "queued");
      }
      return toNotice(ev);
    case "artifacts_written":
      // ✅ rename → artifact.created. The event lacks the full Artifact object;
      // surface as a notice carrying the correlation. (UI-4 binds the real
      // listing API for the typed Artifact.)
      return toNotice({ ...ev, event: "artifact_written" });
    case "approval.requested": // already dotted backend-side (M4)
    case "approval_requested":
      return toNotice({ ...ev, event: "approval_requested" });
    case "approval.granted":
    case "approval_granted":
      return ev.task_id || ev.session_id
        ? {
            type: "approval.resolved",
            approvalId: String(ev.task_id ?? ev.session_id),
            decision: "granted",
            sessionId: ev.session_id ? String(ev.session_id) : null,
            taskId: ev.task_id ? String(ev.task_id) : null,
          }
        : null;
    case "mesh_result":
      if (ev.task_id) {
        return toTaskState(ev, ev.success === false ? "failed" : "succeeded");
      }
      return toNotice(ev);
    case "summarized":
      return ev.task_id || ev.session_id ? null : toNotice(ev);
  }

  // bucket 2 — collapse scattered transitions into one typed change ----------
  const transition = TASK_STATE_TRANSITIONS[name];
  if (transition) {
    if (name === "cancelled" || name === "run_cancelled") {
      const runId = String(ev.task_id ?? ev.session_id ?? "");
      if (runId) {
        return {
          type: "run.cancelled",
          runId,
          sessionId: ev.session_id ? String(ev.session_id) : null,
          taskId: ev.task_id ? String(ev.task_id) : null,
        };
      }
    }
    if (ev.task_id) {
      return toTaskState(ev, transition);
    }
    return toNotice(ev);
  }

  // bucket 3 — operational presence → SystemNotice --------------------------
  if (name in OPERATIONAL_SEVERITY) {
    return toNotice(ev);
  }

  // ── task.activity — real-time agent state from the SDK stream ---------------
  // Emitted by the SDK driver for each content block (ToolUseBlock, ThinkingBlock,
  // TextBlock). Scoped to task_id + session_id so stale events from prior turns
  // are filtered client-side. NOT surfaced as a notice — it only feeds the pill.
  if (name === "task_activity") {
    if (ev.task_id && ev.session_id) {
      return {
        type: "task.activity",
        sessionId: String(ev.session_id),
        taskId: String(ev.task_id),
        label: String((ev as Record<string, unknown>).label ?? "Working…"),
      };
    }
    return null;
  }

  // Unknown backend event: don't lose it — surface as an info notice so the
  // timeline never silently drops signal (diagnostics value).
  return toNotice(ev);
}

/** Adapt a batch, dropping the swallowed ones. */
export function adaptEvents(raws: RawEvent[]): GatewayEvent[] {
  const out: GatewayEvent[] = [];
  for (const ev of raws) {
    const adapted = adaptEvent(ev);
    if (adapted) out.push(adapted);
  }
  return out;
}
