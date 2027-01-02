// @vitest-environment jsdom
/**
 * HomeScreen smoke tests for the redesigned landing view: accounts/usage is the
 * hero (inline meters, honest unknown), attention is a compact approvals pill
 * that links to the real /approvals decisions view (NOT the Work tab), nodes
 * show ONLINE only with offline folded to a count, and there are no duplicate
 * tab-shortcut buttons.
 */
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { createElement } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

const hooks = vi.hoisted(() => ({
  targets: { data: [] as unknown[], isLoading: false, isError: false },
  quota: { data: undefined as unknown },
  sessions: { data: [] as unknown[] },
  approvals: { data: [] as unknown[] },
  cost: { data: undefined as unknown },
}));

vi.mock("../hooks/useLiveData", () => ({
  useTargets: () => hooks.targets,
  useQuotaWindows: () => hooks.quota,
  useSessions: () => hooks.sessions,
  useApprovals: () => hooks.approvals,
}));
vi.mock("../hooks/useCost", () => ({ useCostExplorer: () => hooks.cost }));
vi.mock("../components/sessions/NewSessionSheet", () => ({
  NewSessionSheet: () => createElement("div", null, "new-session-sheet"),
}));
vi.mock("../components/home/BackendAccountSheet", () => ({
  BackendAccountSheet: ({ backend }: { backend: string }) => createElement("div", { role: "dialog" }, `${backend} accounts`),
}));

import { HomeScreen } from "./HomeScreen";
import { useAuthStore } from "../stores/authStore";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let container: HTMLDivElement;
let root: Root;

beforeEach(() => {
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(() => {
  act(() => root.unmount());
  container.remove();
  useAuthStore.getState().clear();
  vi.unstubAllGlobals();
  hooks.targets = { data: [], isLoading: false, isError: false };
  hooks.quota = { data: undefined };
  hooks.sessions = { data: [] };
  hooks.approvals = { data: [] };
  hooks.cost = { data: undefined };
});

function render() {
  act(() => {
    root.render(createElement(QueryClientProvider, { client: new QueryClient() },
      createElement(MemoryRouter, null, createElement(HomeScreen))));
  });
}

const node = (id: string, health: string) => ({
  id,
  health,
  live: health === "online",
  heartbeatAgeSec: 12,
  backends: ["claude", "codex"],
  tailscaleIp: "",
  maxConcurrent: 8,
  slotsUsed: 1,
  slotsTotal: 8,
  activeTasks: [],
  activity: { counts: { running: 1, queued: 0, waiting: 2, failed: 0, idle: 0 }, sessions: [] },
});

const quotaWith = (fiveH: number | null, sevenD: number | null) => ({
  enabled: true,
  mode: "observe_only",
  adapters: [],
  buckets: [
    { bucket_id: "b5h", window_duration_seconds: 18000, provider: "claude", principal_hash: "x", bucket_name: "", window_semantics: "", telemetry_quality: "", first_seen_at: "", last_seen_at: "" },
    { bucket_id: "b7d", window_duration_seconds: 604800, provider: "claude", principal_hash: "x", bucket_name: "", window_semantics: "", telemetry_quality: "", first_seen_at: "", last_seen_at: "" },
  ],
  latest_snapshots: [],
  window_states: [
    { provider: "claude", principal_hash: "x", bucket_id: "b5h", telemetry_state: "ok", telemetry_quality: "", window_semantics: "", classification_status: "", used_percent: fiveH, observed_at: null, window_start_at: null, window_start_inferred_at: null, window_start_source: "", window_end_at: null, active_session_state: "false", window_known: true, automation_ready: false, blockers: [], observed_reset_count: 0, current_reset_observed_since: null, last_reset_change_at: null, reset_boundary_evidence: [] },
    { provider: "claude", principal_hash: "x", bucket_id: "b7d", telemetry_state: sevenD == null ? "unavailable" : "ok", telemetry_quality: "", window_semantics: "", classification_status: "", used_percent: sevenD, observed_at: null, window_start_at: null, window_start_inferred_at: null, window_start_source: "", window_end_at: null, active_session_state: "false", window_known: true, automation_ready: false, blockers: [], observed_reset_count: 0, current_reset_observed_since: null, last_reset_change_at: null, reset_boundary_evidence: [] },
  ],
});

it("always shows the brand and a New action, and no tab-shortcut buttons", () => {
  render();
  expect(container.textContent).toContain("AI-Team");
  expect(container.textContent).toContain("New");
  // The dead shortcut buttons from the first version are gone.
  expect(container.textContent).not.toContain("Dispatch work");
  expect(container.textContent).not.toContain("Everything healthy");
});

it("opens the selected provider account sheet from accessible Home buttons without telemetry", () => {
  render();
  const claude = container.querySelector<HTMLButtonElement>('button[aria-label="Manage claude accounts"]')!;
  expect(claude.type).toBe("button");
  act(() => claude.click());
  expect(container.querySelector('[role="dialog"]')?.textContent).toBe("claude accounts");
  act(() => container.querySelector<HTMLButtonElement>('button[aria-label="Manage codex accounts"]')!.click());
  expect(container.querySelector('[role="dialog"]')?.textContent).toBe("codex accounts");
});

it("renders accounts/usage meters and an honest dash when unknown", () => {
  hooks.quota = { data: quotaWith(31, null) };
  render();
  expect(container.textContent).toContain("Claude Code");
  expect(container.textContent).toContain("31%");
  expect(container.textContent).toContain("—"); // 7d unknown — never a fake 0%
});

it("describes worker polling without claiming an agent message is needed", () => {
  render();
  expect(container.textContent).toContain("Codex limits come from account reads on the selected worker.");
  expect(container.textContent).not.toContain("latest session observation");
});

it("flags a near-limit window", () => {
  hooks.quota = { data: quotaWith(31, 81) };
  render();
  expect(container.textContent).toContain("81%");
});

it("approvals pill links to the real /approvals decisions view, not Work", () => {
  hooks.approvals = { data: [{ id: "a1" }, { id: "a2" }] };
  render();
  const link = container.querySelector('a[href="/approvals"]');
  expect(link).not.toBeNull();
  expect(link?.textContent).toContain("2");
  expect(container.querySelector('a[href="/work"]')).toBeNull();
});

it("shows only online nodes and folds offline into a count", () => {
  hooks.targets = {
    data: [node("kanebra", "online"), node("horse-canary", "offline"), node("lp-1", "offline")],
    isLoading: false,
    isError: false,
  };
  render();
  expect(container.textContent).toContain("kanebra");
  expect(container.textContent).not.toContain("horse-canary");
  expect(container.textContent).toContain("2 offline");
});

it("uses one text account control per backend and shows both windows without terminal glyphs", () => {
  hooks.quota = { data: quotaWith(31, 81) }; render();
  expect(container.querySelectorAll('button[aria-label="Manage claude accounts"]')).toHaveLength(1);
  const section = container.querySelector('[aria-label="Accounts and usage"]')!;
  expect(section.querySelectorAll('[role="meter"]')).toHaveLength(2);
  expect(section.querySelectorAll("img")).toHaveLength(3);
  expect(section.textContent).not.toMatch(/[█░$]/);
  expect(section.textContent).toContain("5 hours");
  expect(section.textContent).toContain("7 days");
});
it("shows node session states from the complete server summary, without the generic attention pill", () => {
  hooks.targets = { data: [{ ...node("kanebra", "online"), activity: {
    counts: { running: 2, queued: 1, waiting: 3, failed: 1, idle: 4 },
    sessions: [{ id: "failed-session", backend: "codex", state: "failed", summary: "Fix release", repoPath: "/repo" }],
  } }], isLoading: false, isError: false };
  render();
  const section = container.querySelector('[aria-label="Active nodes"]')!;
  expect(section.textContent).toContain("11open sessions");
  expect(section.textContent).toContain("1 session to check");
  expect(section.querySelector('a[href="/sessions/failed-session"]')?.textContent).toContain("Fix release");
  expect(container.textContent).not.toContain("need attention");
  expect(section.querySelector('[aria-label="Node online"]')).not.toBeNull();
  expect(section.querySelector('button[aria-label="Change kanebra picture"]')).not.toBeNull();
  act(() => section.querySelector<HTMLButtonElement>('button[aria-label="2 running sessions on kanebra"]')!.click());
  expect(section.textContent).toContain("No running sessions.");
  expect(section.querySelector('a[href="/sessions/failed-session"]')).toBeNull();
});

it("shows unavailable activity explicitly and reveals offline cards on demand", () => {
  hooks.targets = { data: [{ ...node("unreported", "online"), activity: null }, node("horse", "offline")], isLoading: false, isError: false };
  render();
  const section = container.querySelector('[aria-label="Active nodes"]')!;
  expect(section.textContent).toContain("Session activity unavailable");
  expect(section.textContent).not.toContain("Waiting for workload report");
  expect(section.textContent).not.toContain("horse");
  act(() => section.querySelector<HTMLButtonElement>('button[aria-expanded]')!.click());
  expect(section.querySelector('[aria-label="Node offline"]')).not.toBeNull();
});

it("opens accessible picture settings with storage instructions", () => {
  hooks.targets = { data: [node("kanebra", "online")], isLoading: false, isError: false };
  render();
  act(() => container.querySelector<HTMLButtonElement>('button[aria-label="Change kanebra picture"]')!.click());
  expect(document.querySelector('[role="dialog"]')?.textContent).toContain("Saved on this browser only");
  expect(document.querySelector('input[type="file"]')?.getAttribute("accept")).toContain("image/png");
});


it("shows a durable recovery and sends a revision-bound decision only after confirmation", async () => {
  const started = "2026-12-09T09:24:31Z";
  const item = {
    task_id: "task-held", session_id: "session-held", backend: "opencode-server",
    status: "recovery_required", state: "attention", native_state: "quiescent", started_at: started,
    observed_at: started, approved_at: null, requested_decision: null, reason: "Checkpoint mismatch",
    partial: "Partial response", revision: 4, no_native_session: false,
  };
  let resolved = false;
  const fetchRecovery = vi.fn(async (path: string, init?: RequestInit) => {
    expect((init?.headers as Record<string, string>).Authorization).toBe("Bearer dashboard");
    if (path.startsWith("/api/recovery-attention?")) {
      return Response.json(resolved ? {
        items: [], next: null, recent: [{
          task_id: item.task_id, session_id: item.session_id, status: "failed", reason: item.reason,
          resolved_at: started, resolved_by: "dashboard_operator", partial: item.partial, result_preview: null,
          late_preview: "Late result retained",
        }],
      } : { items: [item], next: null, recent: [] });
    }
    expect(path).toBe("/api/turn-requests/task-held/resolve-recovery");
    expect(JSON.parse(String(init?.body))).toEqual({
      decision: "failed", acknowledge_uncertain: true, note: "", native_revision: 4,
    });
    resolved = true;
    return Response.json({ ok: true, status: "recovery_required", task_id: item.task_id });
  });
  vi.stubGlobal("fetch", fetchRecovery);
  useAuthStore.setState({ token: "dashboard", hasToken: true });
  render();
  await act(async () => { await vi.waitFor(() => expect(fetchRecovery).toHaveBeenCalled()); });
  await vi.waitFor(() => expect(container.textContent).toContain("Checkpoint mismatch"));
  expect(container.querySelector('a[href="/sessions/session-held"]')).not.toBeNull();
  expect(container.textContent).toContain("Native quiescence verified");
  expect(container.textContent).toContain("Partial response");
  const button = (label: string) => [...container.querySelectorAll("button")].find((candidate) => candidate.textContent === label)!;
  act(() => button("Resolve as failed").click());
  expect(container.textContent).toContain("After a fresh quiescence check");
  expect(fetchRecovery.mock.calls.some(([, init]) => init?.method === "POST")).toBe(false);
  await act(async () => button("Confirm failed").click());
  await vi.waitFor(() => expect(container.textContent).toContain("Dashboard operator"));
  expect(container.textContent).toContain("Late result retained");
});


it("lets the operator clear an attempt that never had a native session", async () => {
  const item = {
    task_id: "task-blank", session_id: "session-blank", backend: "opencode-server",
    status: "recovery_required", state: "attention", native_state: "unknown", started_at: "2026-12-12T22:16:55Z",
    observed_at: "2026-12-27T13:39:24Z", approved_at: null, requested_decision: null,
    reason: "The original native admission checkpoint is unavailable", partial: null, revision: 8,
    no_native_session: true,
  };
  let resolved = false;
  const fetchRecovery = vi.fn(async (path: string, init?: RequestInit) => {
    if (path.startsWith("/api/recovery-attention?")) {
      return Response.json({ items: resolved ? [] : [item], next: null, recent: [] });
    }
    expect(path).toBe("/api/turn-requests/task-blank/resolve-recovery");
    expect(JSON.parse(String(init?.body))).toMatchObject({ decision: "cancelled", native_revision: 8 });
    resolved = true;
    return Response.json({ ok: true, status: "cancelled", task_id: item.task_id });
  });
  vi.stubGlobal("fetch", fetchRecovery);
  useAuthStore.setState({ token: "dashboard", hasToken: true });
  render();
  await vi.waitFor(() => expect(container.textContent).toContain("never recorded an OpenCode session"));
  const button = (label: string) => [...container.querySelectorAll("button")].find((candidate) => candidate.textContent === label);
  expect(button("Approve reconciliation")).toBeUndefined();
  act(() => button("Resolve as cancelled")!.click());
  expect(container.textContent).not.toContain("After a fresh quiescence check");
  await act(async () => button("Confirm cancelled")!.click());
  await vi.waitFor(() => expect(container.textContent).toContain("No unresolved turn recoveries"));
});
