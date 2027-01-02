// @vitest-environment jsdom
/** The machine step lists connected workers only: a session always runs on one. */
import { act, createElement } from "react";
import { createRoot, type Root } from "react-dom/client";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  targets: [] as unknown[] | undefined,
  failed: false,
  projects: vi.fn(),
}));
const mutation = vi.hoisted(() => () => ({ mutate: () => {}, isPending: false, isError: false }));
const create = vi.hoisted(() => vi.fn());

vi.mock("../../hooks/useLiveData", () => ({
  useTargets: () => ({ data: mocks.targets, isError: mocks.failed }),
  useProjects: (nodeId: string) => {
    mocks.projects(nodeId);
    return { data: [{ name: "demo", path: "/repo/demo" }], isLoading: false };
  },
  useModels: () => ({ data: undefined, isLoading: false }),
}));
vi.mock("../../hooks/useSessionActions", () => ({
  useCreateSession: () => ({ mutate: create, isPending: false, isError: false }),
  useInvokeManager: mutation,
}));

import { ApiError } from "../../transport/apiClient";
import { NewSessionSheet } from "./NewSessionSheet";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const worker = (id: string, live = true) => ({ id, live, tailscaleIp: "127.0.0.1" });
let root: Root;

function click(label: string) {
  const button = [...document.querySelectorAll("button")].find(
    (b) => b.getAttribute("aria-label") === label || b.textContent?.includes(label),
  );
  if (!button) throw new Error(`no button: ${label}`);
  act(() => button.click());
}

function show(targets: unknown[] | undefined) {
  mocks.targets = targets;
  act(() =>
    root.render(createElement(MemoryRouter, null, createElement(NewSessionSheet, { onClose: () => {} }))),
  );
}

function chooseClaude(targets: unknown[] | undefined) {
  show(targets);
  click("Claude Code");
}

beforeEach(() => {
  mocks.projects.mockClear();
  create.mockReset();
  mocks.failed = false;
  const container = document.createElement("div");
  document.body.append(container);
  root = createRoot(container);
});
afterEach(() => {
  act(() => root.unmount());
  document.body.replaceChildren();
});

it("uses the only connected worker without asking for a machine", () => {
  chooseClaude([worker("local"), worker("gone", false)]);
  expect(document.body.textContent).not.toContain("Which machine");
  expect(mocks.projects).toHaveBeenLastCalledWith("local");

  click("Back");
  expect(document.body.textContent).toContain("Claude Code");
});

it("offers only connected workers when there are several", () => {
  chooseClaude([worker("one"), worker("two"), worker("gone", false)]);
  expect(document.body.textContent).toContain("Which machine");
  expect(document.body.textContent).not.toContain("This server");
  expect(document.body.textContent).not.toContain("gone");
  click("two");
  expect(mocks.projects).toHaveBeenLastCalledWith("two");
});

it("waits for the worker list instead of assuming there is none", () => {
  chooseClaude(undefined);
  expect(document.body.textContent).toContain("Looking for connected workers");
  expect(document.body.textContent).not.toContain("No repos found");

  show([worker("local")]);
  expect(mocks.projects).toHaveBeenLastCalledWith("local");
  expect(document.body.textContent).toContain("Repos on local:");
});

it("says when no worker is connected, and continues once one is", () => {
  chooseClaude([worker("gone", false)]);
  expect(document.body.textContent).toContain("No worker is connected");
  expect(document.body.textContent).not.toContain("No repos found");

  show([worker("gone")]);
  expect(mocks.projects).toHaveBeenLastCalledWith("gone");
});

it("says when the worker list cannot be loaded", () => {
  mocks.failed = true;
  chooseClaude(undefined);
  expect(document.body.textContent).toContain("Couldn't load the workers");
});

it("sends the same key when the same create is pressed again after a lost answer", () => {
  chooseClaude([worker("local")]);
  const press = (error: Error) => {
    click("demo");
    const [vars, handlers] = create.mock.lastCall!;
    handlers.onError(error);
    return vars.idempotencyKey as string;
  };

  const first = press(new TypeError("Failed to fetch"));
  expect(press(new ApiError(503, "unavailable"))).toBe(first);
  expect(press(new ApiError(409, "did not finish"))).toBe(first);
  expect(press(new TypeError("Failed to fetch"))).not.toBe(first);
});
