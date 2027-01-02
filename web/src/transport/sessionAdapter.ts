/**
 * RawSessionView → canonical Session. This is where the backend's ONE flat
 * status enum is split into lifecycle + operational state (gap-doc §3,
 * acceptance #4 — the two must not be conflated).
 */
import type { Session, SessionReason, SessionReasonKind } from "../domain/models";
import type { SessionLifecycle, SessionOpState } from "../domain/status";
import type { RawSessionReason, RawSessionView } from "./rawApi";
import { queueOpState, toSessionTurnQueue } from "../lib/turnQueue";

const REASON_KINDS: ReadonlySet<string> = new Set<SessionReasonKind>([
  "paused_quota",
  "paused_retry",
  "waiting_workers",
  "waiting_job",
  "open_case_idle",
  "work_in_flight",
  "idle",
  "node_offline",
  "unavailable",
]);

/**
 * [A83] Normalize the raw secondary reason. Returns null for absent/unknown
 * kinds so an unrecognized future backend value degrades to "no extra label"
 * rather than rendering a raw string.
 */
export function deriveReason(raw: RawSessionView): SessionReason | null {
  const r: RawSessionReason | null | undefined = raw.reason;
  if (!r || typeof r.kind !== "string" || !REASON_KINDS.has(r.kind)) return null;
  const confidence = r.confidence === "medium" ? "medium" : "high";
  return {
    kind: r.kind as SessionReasonKind,
    confidence,
    detail: r.detail ?? null,
  };
}

/**
 * lifecycle: open vs closed only (archived ⛔ dropped). `cancelled` is a turn
 * outcome, not a session lifecycle: a stopped task must leave the session
 * resumable, while `closed` remains the only explicit close state.
 */
export function deriveLifecycle(raw: RawSessionView): SessionLifecycle {
  return raw.status === "closed" ? "closed" : "open";
}

/** Combine the ledger's ownership state with the carrier's runtime report. */
export function deriveOpState(raw: RawSessionView): SessionOpState {
  if (raw.status === "closed") return "idle";
  const queue = toSessionTurnQueue(raw.turn_queue);
  const fromQueue = queueOpState(queue);
  const native = raw.native_status;
  if (fromQueue === "failed_attention") return fromQueue;
  if (native?.state === "needs_input") return "waiting_for_input";
  if (native?.state === "working" || fromQueue === "running") return "running";
  if (native?.state === "idle") return native.background_jobs ? "background_jobs" : "idle";
  if (native) return "activity_unknown";
  if (queue && raw.status === "busy") return "idle";
  switch (raw.status) {
    case "busy":
    // A18: pinned node briefly offline, gateway is holding + polling for it to
    // return (bounded grace). The turn is still in-flight and needs no operator
    // action, so present it as running like any other live turn.
    case "paused_pinned_node_offline":
      return "running";
    case "awaiting_input":
      return "waiting_for_input";
    case "error":
    // A18: grace window expired with the pinned node still down. Honest,
    // resumable terminal state — the operator must retry (once the node returns)
    // or re-pin to another node, so it belongs in "Needs attention" like error.
    case "pinned_node_offline":
      return "failed_attention";
    case "idle":
    case "closed":
    case "cancelled":
    default:
      // closed/cancelled have no live op-state; report idle. Only `closed`
      // carries lifecycle truth. waiting_for_approval is never derivable today
      // — it arrives with Move H, set by the approval adapter, not from status.
      return "idle";
  }
}

/** Attention = anything a human must look at (drives "Needs attention" group). */
export function deriveNeedsAttention(op: SessionOpState): boolean {
  return (
    op === "waiting_for_input" ||
    op === "waiting_for_approval" ||
    op === "failed_attention"
  );
}

export function toSession(raw: RawSessionView): Session {
  const lifecycle = deriveLifecycle(raw);
  const opState = deriveOpState(raw);
  return {
    id: raw.session_id,
    backend: raw.backend,
    workspace: { path: raw.repo_path, targetId: raw.machine_id },
    backendSessionId: raw.backend_session_id || null,
    lastBackendSessionId: raw.last_backend_session_id || raw.backend_session_id || null,
    lifecycle,
    opState,
    ...(raw.native_status && {
      nativeActivity: {
        tool: raw.native_status.tool,
        backgroundJobs: raw.native_status.background_jobs,
        backgroundLabels: raw.native_status.background_labels,
      },
    }),
    needsAttention: lifecycle === "open" && deriveNeedsAttention(opState),
    model: raw.model ?? null,
    effort: raw.effort ?? null,
    defaultModel: raw.default_model ?? null,
    modelReplacement: raw.model_replacement ?? null,
    lastTaskId: raw.last_task_id || null,
    lastSummary: raw.last_summary ?? "",
    navigation: raw.navigation_metadata,
    lastFilesModified: raw.last_files_modified ?? [],
    originChannel: raw.origin_channel,
    originKind: raw.origin_kind,
    updatedAt: raw.updated_at,
    continuedFrom: raw.continued_from ?? null,
    keepPinned: Boolean(raw.keep_pinned),
    keepNote: raw.keep_note ?? "",
    agentName: raw.agent_name ?? null,
    reason: deriveReason(raw),
    turnQueue: toSessionTurnQueue(raw.turn_queue),
    caseRole: raw.case_role ?? null,
    currentCaseId: raw.current_case_id ?? null,
  };
}

export function toSessions(raws: RawSessionView[]): Session[] {
  return raws.map(toSession);
}
