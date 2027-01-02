// @vitest-environment jsdom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { useAuthStore } from "../../stores/authStore";
import { IdentityPanel, tokenStatus } from "./IdentityPanel";
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let root: Root;
let container: HTMLDivElement;
let name: string;
const fetchMock = vi.fn(async (path: string, init?: RequestInit) => {
  if (path === "/api/owner/name") {
    const asked = (JSON.parse(String(init?.body)) as { name: string }).name;
    if (asked === "amber-fox") {
      return Response.json({ detail: { ok: false, reason: "invalid_owner_name", message: "An agent already has this name." } }, { status: 422 });
    }
    name = asked;
    return Response.json({ ok: true, name });
  }
  if (path === "/api/identity/me") return Response.json({ kind: "owner", id: "", name, device: "Chrome" });
  if (path === "/api/identity/owner-token") return Response.json({ retired: false, retires_at: null, uses: [] });
  return Response.json({ entries: [{ at: "2027-01-02T00:00:00Z", component: "control_api", caller_kind: "agent", caller_id: "s1", caller_name: "brisk-otter", method: "PUT", target: "/api/flags/X", status: 200 }] });
});

beforeEach(async () => {
  name = "owner";
  vi.stubGlobal("fetch", fetchMock);
  useAuthStore.setState({ token: "aitd1.a.b", hasToken: true });
  container = document.body.appendChild(document.createElement("div"));
  root = createRoot(container);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  act(() => root.render(<QueryClientProvider client={client}><IdentityPanel /></QueryClientProvider>));
  await vi.waitFor(() => expect(container.textContent).toContain("You are owner"));
});
afterEach(() => {
  act(() => root.unmount());
  container.remove();
  vi.unstubAllGlobals();
});

async function rename(value: string) {
  act(() => [...container.querySelectorAll("button")].find((b) => b.textContent === "Change name")!.click());
  const input = container.querySelector("input")!;
  act(() => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, value);
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
  await act(async () => container.querySelector("form")!.requestSubmit());
}

it("shows who changed what, and saves the owner's name", async () => {
  await vi.waitFor(() => expect(container.textContent).toContain("brisk-otter PUT /api/flags/X (200)"));
  await rename("Nyd");
  await vi.waitFor(() => expect(container.textContent).toContain("You are Nyd"));
});

it("keeps the typed name and says why it was refused", async () => {
  await rename("amber-fox");
  await vi.waitFor(() => expect(container.querySelector('[role="alert"]')?.textContent).toMatch(/already has this name/));
  expect(container.querySelector("input")!.value).toBe("amber-fox");
});

it("says where the raw token stands", () => {
  const base = { retired: false, retires_at: null, uses: [] };
  expect(tokenStatus({ ...base, retired: true } as never)).toMatch(/only signs devices in/);
  expect(tokenStatus({ ...base, retires_at: "2027-01-09T12:00:00Z" } as never)).toContain("9");
});
