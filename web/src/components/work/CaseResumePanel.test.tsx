import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter } from "react-router-dom";
import { expect, it, vi } from "vitest";
import { reasonSublabel } from "../ui/StatusChip";
import { CaseResumePanel } from "./CaseResumePanel";

const state = vi.hoisted(() => ({ data: {} as Record<string, unknown> }));
vi.mock("../../hooks/useWork", () => ({
  useCaseResumeState: () => ({ data: state.data }),
  useResumeCase: () => ({ isPending: false }),
}));
vi.mock("../../hooks/useSessionActions", () => ({
  useResolveApproval: () => ({ isPending: false }),
}));

const render = () =>
  renderToStaticMarkup(
    <MemoryRouter>
      <CaseResumePanel caseId="c1" sessionId="old" />
    </MemoryRouter>,
  );

it("points the window of a replaced Manager to the new one and offers no decision there", () => {
  state.data = {
    paused: true, manager_session_id: "new", manager_session_status: "closed",
    pending_approval: { id: "a1", status: "pending" }, quota: { exhausted: false },
  };
  const html = render();
  expect(html).toContain('href="/sessions/new"');
  expect(html).not.toContain("Decline");
});

it("stays hidden for the current Manager when there is nothing to decide", () => {
  state.data = {
    paused: false, manager_session_id: "old", manager_session_status: "busy",
    pending_approval: null, quota: { exhausted: false },
  };
  expect(render()).toBe("");
});

it("tells a pause that waits for the window from one that waits for the owner", () => {
  const label = (detail: string | null) =>
    reasonSublabel({ kind: "paused_quota", confidence: "high", detail });
  expect(label(null)).toBe("paused: quota");
  expect(label("decision_needed")).toContain("needs your decision");
  expect(reasonSublabel({ kind: "manager_replaced", confidence: "high", detail: "new" })).toContain("new Manager");
});
