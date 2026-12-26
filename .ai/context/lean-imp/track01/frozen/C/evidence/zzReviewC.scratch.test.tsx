// @vitest-environment jsdom
/** Reviewer-C scratch UI conformance probes (review evidence only, not production). */
import { act, type ReactNode } from "react";
import { createRoot, type Root } from "react-dom/client";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const apiMock = vi.hoisted(() => ({
  recoveryAttention: vi.fn(),
  approveNativeRecovery: vi.fn(),
  resolveTurnRecovery: vi.fn(),
}));
vi.mock("../../transport/apiClient", async (importOriginal) => {
  const real = await importOriginal<typeof import("../../transport/apiClient")>();
  return { ...real, api: { ...real.api, ...apiMock } };
});

import { RecoveryAttention } from "./RecoveryAttention";
import { TurnQueuePanel } from "../timeline/TurnQueuePanel";
import { useAuthStore } from "../../stores/authStore";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
let container: HTMLDivElement;
let root: Root;
let client: QueryClient;
beforeEach(() => {
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  for (const fn of Object.values(apiMock)) fn.mockReset();
  useAuthStore.getState().setToken("t");
});
afterEach(() => { act(() => root.unmount()); container.remove(); });
async function render(node: ReactNode) {
  await act(async () => {
    root.render(<QueryClientProvider client={client}><MemoryRouter>{node}</MemoryRouter></QueryClientProvider>);
  });
  await act(async () => { await new Promise((r) => setTimeout(r, 0)); });
}
const buttons = () => [...container.querySelectorAll("button")].map((b) => b.textContent?.trim());
const base = {
  session_id: "b7a91a5d12ca", status: "recovery_required", started_at: "2026-12-12T22:16:55Z",
  partial: "", observed_at: "2026-12-24T13:29:21Z", approved_at: "2026-12-24T13:29:07Z",
  requested_decision: null,
};

describe("reviewer C UI probes", () => {
  it("U2 live-row shape (opencode, attention, native unknown): only Approve is offered", async () => {
    apiMock.recoveryAttention.mockResolvedValue({ items: [{ ...base, task_id: "task_29c34416",
      backend: "opencode-server", state: "attention", native_state: "unknown", revision: 5,
      reason: "The original native admission checkpoint is unavailable" }], next: null, recent: [] });
    await render(<RecoveryAttention />);
    console.log("U2 buttons:", JSON.stringify(buttons()));
    expect(buttons()).toEqual(["Approve reconciliation"]);
  });

  it("U3 non-native recovery row (no native record): no action, says observation pending", async () => {
    apiMock.recoveryAttention.mockResolvedValue({ items: [{ ...base, task_id: "task_c",
      backend: "claude", state: "waiting", native_state: "unknown", revision: null, approved_at: null,
      observed_at: null, reason: "carrier: invoked attempt without a delivered result" }], next: null, recent: [] });
    await render(<RecoveryAttention />);
    console.log("U3 buttons:", JSON.stringify(buttons()), "| text has 'Automatic observation pending':",
      container.textContent?.includes("Automatic observation pending."));
    expect(buttons()).toEqual([]);
    expect(container.textContent).toContain("Automatic observation pending.");
  });

  it("U1 running active turn: the session panel offers no Resolve (backend accepts one)", async () => {
    const t = { id: "r", turn_id: "r", session_id: "s1", status: "running", revision: 1, queue_sequence: 1,
      queue_position: 1, turn_source: "human", turn_kind: "instruction", sender_session_id: null,
      blocked_reason: null, created_at: "2026-10-02T00:00:00Z", activated_at: null, started_at: null, preview: "p" };
    const page = { turns: [t], count: 1, queued: 0, active_turn_id: "r", active_status: "running",
      next_cursor: null, enrolled: true, paused: false, hold: null };
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    await render(<TurnQueuePanel sessionId="s1" backend="claude" page={page as any} ownedIds={new Set()} />);
    console.log("U1 buttons:", JSON.stringify(buttons()));
    expect(buttons().some((b) => b?.startsWith("Resolve"))).toBe(false);
  });
});
