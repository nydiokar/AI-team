import { describe, it, expect } from "vitest";
import { toSessions, deriveLifecycle, deriveOpState } from "./sessionAdapter";
import { toTargets, deriveHealth } from "./nodeAdapter";
import { toTasks, toTaskSections } from "./taskAdapter";
import { adaptEvents, adaptEvent } from "./eventAdapter";
import { toApproval } from "./approvalAdapter";
import {
  rawSessions,
  rawNodes,
  rawTasks,
  rawEvents,
} from "../fixtures/rawFixtures";

describe("sessionAdapter — lifecycle/op split (gap-doc §3)", () => {
  it("splits the flat backend status into lifecycle + op state", () => {
    const sessions = toSessions(rawSessions);
    const busy = sessions.find((s) => s.id === "sess_gateway_ui")!;
    expect(busy.lifecycle).toBe("open");
    expect(busy.opState).toBe("running"); // busy → running
    const closed = sessions.find((s) => s.id === "sess_closed_migration")!;
    expect(closed.lifecycle).toBe("closed");
  });

  it("derives needsAttention only for open sessions needing a human", () => {
    const sessions = toSessions(rawSessions);
    expect(sessions.find((s) => s.id === "sess_review_build")!.needsAttention).toBe(true); // awaiting_input
    expect(sessions.find((s) => s.id === "sess_deploy_failed")!.needsAttention).toBe(true); // error
    expect(sessions.find((s) => s.id === "sess_gateway_ui")!.needsAttention).toBe(false); // busy
  });

  it("maps each backend status correctly", () => {
    expect(deriveOpState({ status: "awaiting_input" } as never)).toBe("waiting_for_input");
    expect(deriveOpState({ status: "error" } as never)).toBe("failed_attention");
    expect(deriveLifecycle({ status: "cancelled" } as never)).toBe("open");
  });
});

describe("nodeAdapter — trust derived live, not stale status (gap-doc §2)", () => {
  it("maps live/age to health, ignoring the stale status column", () => {
    const targets = toTargets(rawNodes);
    expect(targets.find((t) => t.id === "main-pc")!.health).toBe("online");
    // pi5: status column says "online" but live=false by heartbeat age → offline
    expect(targets.find((t) => t.id === "pi5")!.health).toBe("offline");
    // laptop: never heard from (age null) → unknown
    expect(targets.find((t) => t.id === "laptop")!.health).toBe("unknown");
  });

  it("parses the JSON-encoded backends string", () => {
    const targets = toTargets(rawNodes);
    expect(targets.find((t) => t.id === "main-pc")!.backends).toEqual(["claude", "codex"]);
  });

  it("adapts Home activity previews into domain fields", () => {
    const target = toTargets([{ ...rawNodes[0], activity: {
      counts: { running: 1, queued: 0, waiting: 0, failed: 0, idle: 0 },
      sessions: [{ session_id: "s-home", backend: "codex", state: "running", summary: "Working", repo_path: "/repo" }],
    } }])[0];
    expect(target.activity?.sessions[0]).toEqual({ id: "s-home", backend: "codex", state: "running", summary: "Working", repoPath: "/repo" });
    expect(target.activity?.counts.running).toBe(1);
  });

  it("deriveHealth boundary cases", () => {
    expect(deriveHealth({ live: true } as never)).toBe("online");
    expect(deriveHealth({ live: false, heartbeat_age_sec: null } as never)).toBe("unknown");
    expect(deriveHealth({ live: false, heartbeat_age_sec: 200 } as never)).toBe("offline");
  });
});

describe("taskAdapter — mesh status → TaskState (gap-doc §4)", () => {
  it("maps mesh statuses to the canonical lifecycle subset", () => {
    const tasks = toTasks(rawTasks);
    const byId = Object.fromEntries(tasks.map((t) => [t.id, t]));
    expect(byId["task_a1"].state).toBe("dispatching"); // claimed
    expect(byId["task_b2"].state).toBe("queued"); // pending
    expect(byId["task_c3"].state).toBe("failed");
    expect(byId["task_d4"].state).toBe("succeeded"); // completed
  });

  it("carries no progress field (⛔ task.progress dropped)", () => {
    const t = toTasks(rawTasks)[0] as unknown as Record<string, unknown>;
    expect("progressPct" in t).toBe(false);
    expect("progress" in t).toBe(false);
  });
});

describe("taskAdapter — sectioned (Move G′): trust backend ui_state", () => {
  it("maps each section and overrides state with the backend ui_state", () => {
    const res = {
      sections: {
        attention: [
          // mesh status 'claimed' would map to 'dispatching', but the backend
          // overlaid the session → ui_state waiting_for_input. We must TRUST it.
          {
            ...rawTasks[0],
            id: "t_attn",
            status: "claimed",
            ui_state: "waiting_for_input",
            section: "attention",
          },
        ],
        running: [
          { ...rawTasks[0], id: "t_run", status: "processing", ui_state: "running", section: "running" },
        ],
        queued: [],
        recent: [
          { ...rawTasks[0], id: "t_done", status: "completed", ui_state: "succeeded", section: "recent" },
        ],
      },
    };
    const out = toTaskSections(res as never);
    expect(out.attention[0].id).toBe("t_attn");
    expect(out.attention[0].state).toBe("waiting_for_input"); // backend wins over mesh map
    expect(out.running[0].state).toBe("running");
    expect(out.queued).toHaveLength(0);
    expect(out.recent[0].state).toBe("succeeded");
  });

  it("tolerates missing section arrays", () => {
    const out = toTaskSections({ sections: {} } as never);
    expect(out.attention).toEqual([]);
    expect(out.recent).toEqual([]);
  });
});

describe("approvalAdapter — RawApproval → ApprovalRequest (Move H)", () => {
  const raw = {
    id: "appr_1", session_id: "s1", task_id: null, action: "deploy to prod",
    risk: "high", reversible: 0, status: "pending", requested_by: "agent",
    resolved_by: null, payload: null, created_at: "2026-06-24T10:00:00Z",
    resolved_at: null, expires_at: null,
  };

  it("maps the int reversible to a bool and narrows risk", () => {
    const a = toApproval(raw as never);
    expect(a.reversible).toBe(false);
    expect(a.risk).toBe("high");
    expect(a.sessionId).toBe("s1");
    expect(a.action).toBe("deploy to prod");
  });

  it("defaults an unknown risk to medium", () => {
    expect(toApproval({ ...raw, risk: "weird" } as never).risk).toBe("medium");
  });

  it("shows what an agent capacity request commits to", () => {
    const payload = JSON.stringify({
      objective: "Review the parser", backend: "codex", model: "gpt-5.6-luna", effort: "low",
      node_id: "kanebra", repo_path: "/srv/app", request_hash: "x",
    });
    expect(toApproval({ ...raw, action: "agent_capacity", payload } as never).capacity).toEqual({
      objective: "Review the parser", backend: "codex", model: "gpt-5.6-luna", effort: "low",
      nodeId: "kanebra", repoPath: "/srv/app",
    });
    expect(toApproval({ ...raw, payload } as never).capacity).toBeNull();
    expect(toApproval({ ...raw, action: "agent_capacity", payload: "{" } as never).capacity).toBeNull();
  });

  it("treats reversible=1 as true", () => {
    expect(toApproval({ ...raw, reversible: 1 } as never).reversible).toBe(true);
  });
});

describe("eventAdapter — snake→dotted translation (gap-doc §6)", () => {
  it("keeps both current session/task IDs for the live activity pill", () => {
    expect(adaptEvent({
      event: "task_activity",
      timestamp: "t",
      session_id: "session-current",
      task_id: "task-current",
      label: "Using Bash",
    })).toEqual({
      type: "task.activity",
      sessionId: "session-current",
      taskId: "task-current",
      label: "Using Bash",
    });
    expect(adaptEvent({
      event: "task_activity", timestamp: "t", session_id: "session-current", label: "Using Bash",
    })).toBeNull();
  });

  it("swallows heartbeat", () => {
    expect(adaptEvent({ event: "heartbeat", timestamp: "t", node_id: "main-pc" })).toBeNull();
  });

  it("collapses task_received into a task.state_changed", () => {
    const ev = adaptEvent({ event: "task_received", timestamp: "t", session_id: "sess_1", task_id: "task_a1" });
    expect(ev).toEqual({
      type: "task.state_changed",
      sessionId: "sess_1",
      taskId: "task_a1",
      state: "running",
    });
  });

  it("keeps task lifecycle out of system.notice", () => {
    const ev = adaptEvent({ event: "mesh_dispatch", timestamp: "t", task_id: "task_a1", node_id: "main-pc" });
    expect(ev).toEqual({ type: "task.state_changed", taskId: "task_a1", state: "dispatching" });
  });

  it("preserves correlation on typed cancellation and approval events", () => {
    expect(
      adaptEvent({
        event: "run_cancelled",
        timestamp: "t",
        session_id: "sess_1",
        task_id: "task_a1",
      }),
    ).toEqual({
      type: "run.cancelled",
      runId: "task_a1",
      sessionId: "sess_1",
      taskId: "task_a1",
    });
    expect(
      adaptEvent({
        event: "approval_granted",
        timestamp: "t",
        session_id: "sess_1",
        task_id: "task_a1",
      }),
    ).toEqual({
      type: "approval.resolved",
      approvalId: "task_a1",
      decision: "granted",
      sessionId: "sess_1",
      taskId: "task_a1",
    });
  });

  it("treats mesh health transitions as visible operator states", () => {
    const degraded = adaptEvent({ event: "mesh_degraded", timestamp: "t" });
    const restored = adaptEvent({ event: "mesh_restored", timestamp: "t" });
    expect(degraded).toMatchObject({ type: "system.notice", notice: { severity: "warning" } });
    expect(restored).toMatchObject({ type: "system.notice", notice: { severity: "success" } });
  });

  it("drops the heartbeat from a batch but keeps the rest", () => {
    const out = adaptEvents(rawEvents);
    expect(out.some((e) => e.type === "system.notice")).toBe(true);
    expect(out.some((e) => e.type === "task.state_changed")).toBe(true);
    // 8 raw events, 1 heartbeat and 1 redundant summarized event swallowed → 6 out
    expect(out).toHaveLength(6);
  });

  it("emits NO tool.* or task.progress types", () => {
    const out = adaptEvents(rawEvents);
    for (const e of out) {
      expect(e.type.startsWith("tool.")).toBe(false);
      expect(e.type).not.toBe("task.progress");
    }
  });

  it("keeps SSE activity live-only, without durable timeline authority fields", () => {
    const ev = adaptEvent({
      event: "tool.call.started",
      timestamp: "2026-07-01T00:00:00Z",
      session_id: "sess_live",
      task_id: "task_live",
    });

    expect(ev).toMatchObject({
      type: "system.notice",
      notice: {
        sessionId: "sess_live",
        taskId: "task_live",
        kind: "tool.call.started",
      },
    });
    expect("durability" in (ev as Record<string, unknown>)).toBe(false);
    expect("confidence" in (ev as Record<string, unknown>)).toBe(false);
    expect("source" in (ev as Record<string, unknown>)).toBe(false);
  });
});
