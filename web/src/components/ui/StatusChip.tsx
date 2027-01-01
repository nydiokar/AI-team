/**
 * StatusChip — the SIGNATURE element. A live status pill: a state dot (which
 * breathes when running) + an uppercase label. This is the one place
 * SessionOpState / TaskState / TargetHealth map to a color + label (spec §8.2).
 * Color is never the only signal — the label always carries the meaning
 * (acceptance #13, no color-only meaning).
 */
import { cn } from "../../lib/cn";
import type {
  SessionOpState,
  TaskState,
  TargetHealth,
} from "../../domain/status";
import type { SessionReason } from "../../domain/models";

type Role = "running" | "ok" | "warn" | "bad" | "idle";

// Each role is a tinted TOKEN: a faint role-colored fill + matching text, not an
// outline around empty space. The status reads as a small colored object.
const ROLE: Record<Role, { dot: string; text: string; fill: string; pulse: boolean }> = {
  running: { dot: "bg-running text-running", text: "text-running", fill: "bg-running/12", pulse: true },
  ok: { dot: "bg-ok text-ok", text: "text-ok", fill: "bg-ok/12", pulse: false },
  warn: { dot: "bg-warn text-warn", text: "text-warn", fill: "bg-warm-dim/70", pulse: true },
  bad: { dot: "bg-bad text-bad", text: "text-bad", fill: "bg-bad/12", pulse: false },
  idle: { dot: "bg-ink-muted text-ink-muted", text: "text-ink-soft", fill: "bg-surface-3/70", pulse: false },
};

function opMap(s: SessionOpState): { role: Role; label: string } {
  switch (s) {
    case "running": return { role: "running", label: "Running" };
    case "waiting_for_input": return { role: "warn", label: "Waiting" };
    case "waiting_for_approval": return { role: "warn", label: "Needs approval" };
    case "failed_attention": return { role: "bad", label: "Failed" };
    case "idle": return { role: "idle", label: "Idle" };
    case "background_jobs": return { role: "running", label: "Background jobs" };
    case "activity_unknown": return { role: "idle", label: "Activity unknown" };
  }
}

function taskMap(s: TaskState): { role: Role; label: string } {
  switch (s) {
    case "queued": return { role: "idle", label: "Queued" };
    case "dispatching": return { role: "running", label: "Dispatching" };
    case "running": return { role: "running", label: "Running" };
    case "waiting_for_input": return { role: "warn", label: "Waiting" };
    case "waiting_for_approval": return { role: "warn", label: "Needs approval" };
    case "succeeded": return { role: "ok", label: "Succeeded" };
    case "failed": return { role: "bad", label: "Failed" };
    case "cancelled": return { role: "idle", label: "Cancelled" };
    case "connection_unknown": return { role: "warn", label: "Unknown" };
  }
}

function healthMap(h: TargetHealth): { role: Role; label: string } {
  switch (h) {
    case "online": return { role: "ok", label: "Online" };
    case "offline": return { role: "bad", label: "Offline" };
    case "unknown": return { role: "warn", label: "Unknown" };
  }
}

// [A83] The secondary-reason sub-label appended to a session's pillow. Turns a
// blunt "Waiting"/"Idle" into "waiting · on workers / on a script / paused:
// quota / idle", "open case · nothing pending", and "held for node <id>". The
// primary label always carries the meaning (acceptance #13); this only refines.
export function reasonSublabel(reason: SessionReason | null | undefined): string | null {
  if (!reason) return null;
  switch (reason.kind) {
    case "paused_quota":
      return reason.detail === "decision_needed" ? "paused: quota · needs your decision" : "paused: quota";
    case "manager_replaced": return "replaced · Case moved to a new Manager";
    case "paused_retry": return "paused: retry";
    case "waiting_workers": return "on workers";
    case "waiting_job": return "on a script";
    case "open_case_idle": return "open case · nothing pending";
    case "work_in_flight": return "work in flight";
    case "node_offline": return reason.detail ? `held for node ${reason.detail}` : "held for node";
    case "unavailable": return "activity unavailable";
    case "idle": return null; // plain idle needs no refinement
    default: return null;
  }
}

function Pill({ role, label, sublabel }: { role: Role; label: string; sublabel?: string | null }) {
  const r = ROLE[role];
  return (
    <span
      className={cn(
        "inline-flex shrink-0 items-center gap-1.5 rounded-full py-1 pl-2 pr-2.5 text-[11px] font-medium",
        r.fill,
        r.text,
      )}
    >
      <span className={cn("size-1.5 rounded-full", r.dot, r.pulse && "pulse-dot")} />
      {label}
      {sublabel ? <span className="opacity-70">· {sublabel}</span> : null}
    </span>
  );
}

export function SessionStatusChip(
  {
    state,
    closed,
    reason,
    showReason = true,
    stopping = false,
  }: {
    state: SessionOpState;
    closed?: boolean;
    reason?: SessionReason | null;
    /** Header chrome has one line of scarce space; keep diagnostics in Info. */
    showReason?: boolean;
    stopping?: boolean;
  },
) {
  if (closed) return <Pill role="idle" label="Closed" />;
  if (stopping && state === "running") return <Pill role="warn" label="Stopping" />;
  const { role, label } = opMap(state);
  return <Pill role={role} label={label} sublabel={showReason ? reasonSublabel(reason) : null} />;
}

export function TaskStatusChip({ state, stopping = false }: { state: TaskState; stopping?: boolean }) {
  if (stopping && state === "running") return <Pill role="warn" label="Stopping" />;
  const { role, label } = taskMap(state);
  return <Pill role={role} label={label} />;
}

export function HealthChip({ health }: { health: TargetHealth }) {
  const { role, label } = healthMap(health);
  return <Pill role={role} label={label} />;
}

/** Bare status dot (no pill) for inline use, e.g. the target selector. */
export function StatusDot({ live }: { live: boolean }) {
  return (
    <span
      className={cn(
        "size-2 rounded-full",
        live ? "bg-ok text-ok pulse-dot" : "bg-ink-muted",
      )}
    />
  );
}
