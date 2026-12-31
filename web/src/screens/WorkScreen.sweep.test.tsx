// @vitest-environment jsdom
import { act, createElement } from "react";
import { createRoot, type Root } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

vi.mock("../components/shell/CompactTopBar", () => ({
  CompactTopBar: ({ right }: { right: unknown }) => right,
}));
vi.mock("../components/sessions/NewSessionSheet", () => ({ NewSessionSheet: () => null }));
vi.mock("../stores/authStore", () => ({
  useAuthStore: (select: (state: { token: string }) => unknown) => select({ token: "test" }),
}));
import { WorkScreen } from "./WorkScreen";

const candidate = (id: string) => ({
  case_id: id, manager_session_id: "m", manager_status: "closed", reason: "manager_session_closed",
});
const sweep = { ok: true, dry_run: false, scanned: 200, skipped: 0, candidates: [candidate("a")] };

let root: Root;
let container: HTMLDivElement;
let client: QueryClient;
let workReads = 0;

function serve(status: number, real: unknown) {
  vi.stubGlobal("fetch", vi.fn(async (path: string, init?: RequestInit) => {
    if (!path.startsWith("/api/cases/orphans/sweep")) {
      workReads += 1;
      return Response.json({ cases: [], total: 0, bucket_counts: {} });
    }
    const dryRun = JSON.parse(String(init?.body)).dry_run as boolean;
    return dryRun
      ? Response.json({ ...sweep, dry_run: true, cleaned: [], refused: [] })
      : Response.json(real, { status });
  }));
}

const settle = () => act(async () => { await new Promise((done) => setTimeout(done, 20)); });

async function blockStale() {
  await act(async () => {
    root.render(createElement(QueryClientProvider, { client }, createElement(WorkScreen)));
  });
  await settle();
  act(() => container.querySelector<HTMLButtonElement>("[aria-label='Stale case cleanup']")!.click());
  await settle();
  const block = [...container.querySelectorAll("button")].find((b) => b.textContent === "Block stale")!;
  workReads = 0;
  act(() => block.click());
  await settle();
}

beforeEach(() => {
  (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
  container = document.createElement("div");
  document.body.append(container);
  root = createRoot(container);
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
});

afterEach(() => {
  act(() => root.unmount());
  client.clear();
  container.remove();
  vi.unstubAllGlobals();
});

it("does not count a refused Case as blocked", async () => {
  serve(200, { ...sweep, cleaned: [candidate("a")], refused: [candidate("b")] });
  await blockStale();
  expect(container.textContent).toContain("1 blocked, 1 still open");
});

it("shows what a stopped sweep did and reloads the Case list", async () => {
  const message = "Database unavailable. 1 Case was cleaned before the sweep stopped.";
  serve(503, { detail: { ...sweep, ok: false, reason: "db_unavailable", message, cleaned: [candidate("a")] } });
  await blockStale();
  expect(container.textContent).toContain(`Failed: ${message}`);
  expect(workReads).toBeGreaterThan(0);
});
