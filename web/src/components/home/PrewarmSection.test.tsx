// @vitest-environment jsdom
import { act, createElement } from "react";
import { createRoot, type Root } from "react-dom/client";
import { QueryClient, QueryClientProvider, notifyManager } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({ read: vi.fn(), write: vi.fn() }));
vi.mock("../../transport/apiClient", () => ({ api: { quotaConfig: mocks.read, setQuotaConfig: mocks.write } }));
vi.mock("../../stores/authStore", () => ({ useAuthStore: (select: (s: { token: string }) => string) => select({ token: "test" }) }));

import { PrewarmSection } from "./PrewarmSection";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
notifyManager.setScheduler((callback) => queueMicrotask(callback));

let root: Root;
let container: HTMLDivElement;
let client: QueryClient;

const policy = { observation_enabled: true, prewarm_enabled: false, node_id: "kanebra", principal_hash: "", max_per_day: 8, min_interval_sec: 3600, delay_after_reset_sec: 120, model: "" };
const status = (over: object = {}) => ({
  providers: { claude: {
    revision: 4, policy, capabilities: { prewarm: true }, reason: "", next_prewarm: 0,
    state: { window_open: false, reset_at: "", activations_today: 0, circuit_open: false, circuit_reason: "", history: [] },
    available_runtimes: [{ node_id: "Horse", principal_hash: "" }, { node_id: "kanebra", principal_hash: "a".repeat(64) }],
    ...over,
  } },
});

beforeEach(() => {
  client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  container = document.createElement("div"); document.body.append(container); root = createRoot(container);
  mocks.read.mockResolvedValue(status());
  mocks.write.mockResolvedValue({});
});
afterEach(() => { act(() => root.unmount()); client.clear(); container.remove(); vi.resetAllMocks(); });

const flush = async () => { for (let i = 0; i < 4; i++) await act(async () => { await Promise.resolve(); }); };
const render = async () => {
  act(() => root.render(createElement(QueryClientProvider, { client }, createElement(PrewarmSection, { backend: "claude" }))));
  await flush();
};
const click = async (label: string) => {
  await act(async () => { Array.from(container.querySelectorAll("button")).find((b) => (b.getAttribute("aria-label") ?? b.textContent) === label)!.click(); });
  await flush();
};

it("asks before turning on, then binds the node's account at the read revision", async () => {
  await render();
  await click("Window pre-warming");
  expect(mocks.write).not.toHaveBeenCalled();
  await click("Turn on");
  expect(mocks.write).toHaveBeenCalledWith("test", "claude", {
    expected_revision: 4,
    policy: { ...policy, prewarm_enabled: true, principal_hash: "a".repeat(64) },
  });
});

it("turns off without a confirmation and keeps the binding", async () => {
  const on = { ...policy, prewarm_enabled: true, principal_hash: "b".repeat(64) };
  mocks.read.mockResolvedValue(status({ policy: on }));
  await render();
  await click("Window pre-warming");
  expect(mocks.write).toHaveBeenCalledWith("test", "claude", { expected_revision: 4, policy: { ...on, prewarm_enabled: false } });
});

it("cannot be turned on when no node reports an account", async () => {
  mocks.read.mockResolvedValue(status({ available_runtimes: [{ node_id: "Horse", principal_hash: "" }] }));
  await render();
  expect(container.querySelector<HTMLButtonElement>('[role="switch"]')!.disabled).toBe(true);
  expect(container.textContent).toContain("No online node reports an account");
});

it("shows the last five cycles newest first and an open circuit", async () => {
  const history = Array.from({ length: 7 }, (_, i) => ({ at: `2026-12-0${i + 1}T10:00:00Z`, outcome: i === 6 ? "failed" : "opened" }));
  mocks.read.mockResolvedValue(status({ state: { window_open: false, reset_at: "", activations_today: 2, circuit_open: true, circuit_reason: "three failures", history } }));
  await render();
  const rows = container.querySelectorAll('[aria-label="Recent cycles"] li');
  expect(rows).toHaveLength(5);
  expect(rows[0].textContent).toContain("failed");
  expect(container.textContent).toContain("three failures");
});

it("reports a revision conflict instead of overwriting", async () => {
  mocks.read.mockResolvedValue(status({ policy: { ...policy, prewarm_enabled: true } }));
  mocks.write.mockRejectedValue(new Error("quota_revision_conflict"));
  await render();
  await click("Window pre-warming");
  expect(container.querySelector('[role="alert"]')!.textContent).toContain("changed elsewhere");
  expect(mocks.read.mock.calls.length).toBeGreaterThan(1);
});
