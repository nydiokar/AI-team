// @vitest-environment jsdom
/** The machine step lists connected workers only: a session always runs on one. */
import { act, createElement } from "react";
import { createRoot, type Root } from "react-dom/client";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({ targets: [] as unknown[], projects: vi.fn() }));
const mutation = vi.hoisted(() => () => ({ mutate: () => {}, isPending: false, isError: false }));

vi.mock("../../hooks/useLiveData", () => ({
  useTargets: () => ({ data: mocks.targets }),
  useProjects: (nodeId: string) => {
    mocks.projects(nodeId);
    return { data: [], isLoading: false };
  },
  useModels: () => ({ data: undefined, isLoading: false }),
}));
vi.mock("../../hooks/useSessionActions", () => ({
  useCreateSession: mutation,
  useInvokeManager: mutation,
}));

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

function chooseClaude(targets: unknown[]) {
  mocks.targets = targets;
  act(() =>
    root.render(createElement(MemoryRouter, null, createElement(NewSessionSheet, { onClose: () => {} }))),
  );
  click("Claude Code");
}

beforeEach(() => {
  mocks.projects.mockClear();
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
