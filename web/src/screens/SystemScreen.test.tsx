// @vitest-environment jsdom
import { act, createElement } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({ backendsUsage: vi.fn() }));
vi.mock("../hooks/useLiveData", () => ({
  useMeshHealth: () => ({ data: undefined, isLoading: false, error: undefined }),
}));
vi.mock("../components/shell/CompactTopBar", () => ({ CompactTopBar: () => null }));
vi.mock("../components/system/IdentityPanel", () => ({ IdentityPanel: () => null }));
vi.mock("../components/system/PushSetting", () => ({ PushSetting: () => null }));
vi.mock("../transport/apiClient", () => ({ api: { backendsUsage: mocks.backendsUsage } }));
vi.mock("../stores/authStore", () => ({
  useAuthStore: (select: (state: { token: string }) => string) => select({ token: "test" }),
}));
import { SystemScreen } from "./SystemScreen";

let root: Root;
let container: HTMLDivElement;

beforeEach(() => {
  (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
  container = document.createElement("div");
  document.body.append(container);
  root = createRoot(container);
  mocks.backendsUsage.mockResolvedValue({ backends: [{
    backend: "codex",
    configured_model: null,
    observed_models: ["gpt-6.2-sol"],
    recent_usage: { input_tokens: 20 },
    recent_turn_count: 1,
    usage_aggregation: "peak",
    model_usage: [{
      model: "gpt-6.2-sol",
      recent_usage: { input_tokens: 20, total_tokens: 20 },
      recent_turn_count: 1,
      usage_aggregation: "peak",
    }],
    account_identity: null,
    account_identity_reason: "no_backend_identity_source",
    daily_limit: null,
    weekly_limit: null,
    limit_reset_at: null,
    limit_reason: "no_backend_limit_source",
    usage_coverage: "observed",
  }] });
});

afterEach(() => {
  act(() => root.unmount());
  container.remove();
  vi.resetAllMocks();
});

it("mounts backend model usage on the System screen", async () => {
  await act(async () => {
    root.render(createElement(SystemScreen));
    await Promise.resolve();
  });

  expect(mocks.backendsUsage).toHaveBeenCalledWith("test");
  expect(container.textContent).toContain("Backends");
  expect(container.textContent).toContain("gpt-6.2-sol");
  expect(container.textContent).toContain("20 tok peak");
});
