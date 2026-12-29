// @vitest-environment jsdom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { MemoryRouter, useLocation } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { cachedSession } from "../lib/sessionCache";
import type { RawSessionSearchResponse, RawSessionView, SessionSection } from "../transport/rawApi";

const hooks = vi.hoisted(() => ({ affiliations: vi.fn() }));
vi.mock("../hooks/useWork", () => ({ useSessionAffiliations: hooks.affiliations }));
vi.mock("../components/sessions/NewSessionSheet", () => ({ NewSessionSheet: () => null }));
vi.mock("../stores/authStore", () => ({
  useAuthStore: (pick: (s: { token: string }) => unknown) => pick({ token: "test" }),
}));
import { SessionsScreen } from "./SessionsScreen";
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

type Hit = RawSessionSearchResponse["sessions"][number];
const STATUS: Record<SessionSection, string> = {
  active: "paused_pinned_node_offline",
  waiting: "awaiting_input",
  kept: "closed",
  idle: "idle",
  closed: "closed",
};

function hit(id: string, section: SessionSection, over: Partial<RawSessionView> = {}): Hit {
  return {
    session_id: id,
    backend: "claude",
    repo_path: "/home/me/dev/alpha",
    status: STATUS[section],
    machine_id: "node-1",
    updated_at: "2026-12-01T00:00:00Z",
    keep_pinned: section === "kept",
    navigation_metadata: { title: `Title ${id}`, summary: `Summary ${id}`, manual: false, editable: true },
    section,
    ...over,
  } as Hit;
}

function page(sessions: Hit[], over: Partial<RawSessionSearchResponse> = {}): RawSessionSearchResponse {
  const zero = { active: 0, waiting: 0, kept: 0, idle: 0, closed: 0 };
  const sections = { ...zero };
  for (const s of sessions) sections[s.section] += 1;
  return {
    sessions,
    total: sessions.length,
    counts: { all: sessions.length, ...sections },
    section_counts: sections,
    projects: [{ name: "alpha", count: 3 }],
    backends: [{ name: "claude", count: 3 }],
    next_cursor: null,
    indexing: 0,
    ...over,
  };
}

let respond: (query: URLSearchParams, signal?: AbortSignal | null) => unknown;
let requests: string[];
let posts: { path: string; body: unknown }[];
let el: HTMLDivElement;
let root: Root;
let client: QueryClient;
let location: string;

function Where() {
  const { pathname, search } = useLocation();
  location = pathname + search;
  return null;
}

const wait = (ms = 0) => act(async () => { await new Promise((r) => setTimeout(r, ms)); });

async function open(url = "/sessions") {
  client = new QueryClient({ defaultOptions: { queries: { retryDelay: 0 } } });
  el = document.body.appendChild(document.createElement("div"));
  root = createRoot(el);
  await act(async () => {
    root.render(
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={[url]}>
          <SessionsScreen />
          <Where />
        </MemoryRouter>
      </QueryClientProvider>,
    );
  });
  await wait(20);
}

const button = (name: string) =>
  [...el.querySelectorAll("button")].find(
    (b) => (b.getAttribute("aria-label") ?? b.textContent ?? "").startsWith(name),
  )!;
const click = (target: Element) => act(async () => (target as HTMLElement).click());
const titles = () => [...el.querySelectorAll("article h3")].map((h) => h.textContent);
const headings = () => [...el.querySelectorAll("h2")].map((h) => h.textContent);
async function type(value: string) {
  const input = el.querySelector("input")!;
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, value);
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
}

beforeEach(() => {
  requests = [];
  posts = [];
  respond = () => page([]);
  hooks.affiliations.mockReturnValue({ index: new Map(), isKnown: true, isLoading: false });
  vi.stubGlobal("fetch", async (path: string, init: RequestInit) => {
    if (init.method === "POST") {
      posts.push({ path, body: JSON.parse(String(init.body)) });
      return new Response(JSON.stringify({ ok: true }));
    }
    const query = path.split("?")[1] ?? "";
    requests.push(query);
    const body = await respond(new URLSearchParams(query), init.signal);
    return body instanceof Response ? body : new Response(JSON.stringify(body));
  });
});
afterEach(async () => {
  await act(async () => root.unmount());
  client.clear();
  el.remove();
  vi.unstubAllGlobals();
});

it("groups sessions in the server's sections and order", async () => {
  respond = () =>
    page([hit("a", "active"), hit("w2", "waiting"), hit("w1", "waiting"), hit("k", "kept"), hit("c", "closed")]);
  await open();
  expect(headings()).toEqual(["Active", "Needs attention", "Kept", "Closed"]);
  expect(titles()).toEqual(["Title a", "Title w2", "Title w1", "Title k", "Title c"]);
  expect(el.textContent).not.toContain("persistent context");
});

it("combines filters, keeps them in the URL and clears them with All", async () => {
  await open();
  await click(button("Waiting"));
  await wait(20);
  expect(requests.at(-1)).toBe("status=waiting");
  await click(button("Active"));
  await click(button("Kept"));
  await wait(20);
  expect(requests.at(-1)).toBe("status=active&status=waiting&status=kept");
  expect(button("Active").getAttribute("aria-pressed")).toBe("true");
  await click(button("Waiting"));
  expect(location).toBe("/sessions?status=active&status=kept");
  await click(button("All"));
  expect(location).toBe("/sessions");
  expect(button("All").getAttribute("aria-pressed")).toBe("true");
});

it("keeps both filters when they are tapped before the first one renders", async () => {
  await open();
  await act(async () => {
    button("Waiting").click();
    button("Kept").click();
  });
  expect(location).toBe("/sessions?status=waiting&status=kept");
});

it("sends one request after typing stops and keeps a filter tapped meanwhile", async () => {
  respond = (query) => (query.get("q") ? page([hit("old", "closed")], { total: 1 }) : page([]));
  await open();
  const before = requests.length;
  for (const value of ["w", "wa", "ware", "warehouse"]) await type(value);
  await click(button("Closed"));
  await wait(400);
  await wait(20);
  const typed = requests.slice(before).filter((r) => r.includes("q="));
  expect(typed).toEqual(["q=warehouse&status=closed"]);
  expect(headings()).toEqual(["Results"]);
  expect(titles()).toEqual(["Title old"]);
});

it("never shows an old response under a newer query", async () => {
  const releases: Record<string, () => void> = {};
  respond = (query, signal) => {
    const q = query.get("q");
    if (!q) return page([]);
    return new Promise((resolve, reject) => {
      signal?.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")));
      releases[q] = () => resolve(page([hit(q, "closed")]));
    });
  };
  await open("/sessions?q=slow");
  await type("fast");
  await wait(300);
  await act(async () => releases.fast());
  await wait(20);
  expect(titles()).toEqual(["Title fast"]);
  await act(async () => releases.slow());
  await wait(20);
  expect(titles()).toEqual(["Title fast"]);
});

it("loads the next page by cursor and drops a session that moved between pages", async () => {
  respond = (query) =>
    query.get("cursor") === "next"
      ? page([hit("b", "closed"), hit("c", "closed")], { total: 3 })
      : page([hit("a", "closed"), hit("b", "closed")], { total: 3, next_cursor: "next" });
  await open();
  await click(button("Show more"));
  await wait(20);
  expect(titles()).toEqual(["Title a", "Title b", "Title c"]);
  expect(button("Show more")).toBeUndefined();
});

it("separates loading, empty, no-match and error", async () => {
  await open();
  expect(el.textContent).toContain("No sessions yet");
  await click(button("Closed"));
  await wait(20);
  expect(el.textContent).toContain("No matching sessions");
  await click(button("Clear search and filters"));
  expect(location).toBe("/sessions");

  respond = () => new Response("{}", { status: 500 });
  await act(async () => { await client.invalidateQueries({ queryKey: ["sessions"] }); });
  await wait(20);
  expect(el.textContent).toContain("Live sessions are unavailable");
  expect(el.textContent).not.toContain("No sessions yet");
  respond = () => page([hit("a", "waiting")]);
  await click(button("Retry"));
  await wait(20);
  expect(titles()).toEqual(["Title a"]);
  expect(el.querySelector('[role="alert"]')).toBeNull();
});

it("discloses unknown case links and unread older titles", async () => {
  hooks.affiliations.mockReturnValue({ index: new Map(), isKnown: false, isLoading: false });
  respond = () => page([hit("a", "waiting")], { indexing: 1200 });
  await open();
  expect(el.textContent).toContain("Case links are unavailable");
  expect(el.textContent).toContain("older sessions");
});

it("asks for the note when pinning and changes nothing on dismissal", async () => {
  respond = () => page([hit("a", "waiting")]);
  await open();
  await click(button("Keep session"));
  const note = el.querySelector("textarea")!;
  expect(note).not.toBeNull();
  await click(button("Close"));
  expect(posts).toEqual([]);

  await click(button("Keep session"));
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(
      el.querySelector("textarea")!, "why it matters");
    el.querySelector("textarea")!.dispatchEvent(new Event("input", { bubbles: true }));
  });
  await click([...el.querySelectorAll("button")].filter((b) => b.textContent === "Keep session").at(-1)!);
  await wait(20);
  expect(posts).toEqual([
    { path: "/api/sessions/a/keep", body: { keep_pinned: true, keep_note: "why it matters" } },
  ]);
  expect(el.querySelector("textarea")).toBeNull();
});

it("gives the card one link, separate controls and full details on demand", async () => {
  const path = "/home/me/dev/a-very-long-project-directory-name/worktrees/feature";
  respond = () => page([hit("a", "active", { repo_path: path, model: "opus" })]);
  await open();
  const card = el.querySelector("article")!;
  expect(card.querySelector("a")!.getAttribute("href")).toBe("/sessions/a");
  expect(card.querySelector("a button")).toBeNull();
  // Nothing but the facts: no leftover zero from an absent draft or file count.
  expect(card.textContent).not.toMatch(/Summary a0/);
  const details = card.querySelector("dl")!;
  expect(details.hidden).toBe(true);
  await click(button("Session details"));
  expect(details.hidden).toBe(false);
  expect(details.textContent).toContain(path);
  expect(location).toBe("/sessions");
});

it("lets the detail screen reuse a historical session found by search", async () => {
  respond = () => page([hit("ancient", "closed")]);
  await open("/sessions?q=ancient");
  expect(cachedSession(client, "ancient")?.lifecycle).toBe("closed");
  expect(cachedSession(client, "missing")).toBeUndefined();
});
