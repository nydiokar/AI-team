// @vitest-environment jsdom
import { afterEach, beforeEach, expect, it, vi } from "vitest";

const KEY = "ai_team_dash_token";
const fetchMock = vi.fn();

async function load() {
  vi.resetModules();
  return (await import("./authStore")).useAuthStore;
}

beforeEach(() => {
  localStorage.clear();
  window.history.replaceState(null, "", "/");
  fetchMock.mockReset();
  fetchMock.mockImplementation(async () => Response.json({ ok: true, credential: "aitd1.new.sig" }));
  vi.stubGlobal("fetch", fetchMock);
});
afterEach(() => {
  vi.unstubAllGlobals();
  delete (window as { __DASHBOARD_TOKEN__?: string }).__DASHBOARD_TOKEN__;
});

it("exchanges a token this browser kept and never uses it for anything else", async () => {
  localStorage.setItem(KEY, "raw-token");
  let answer = (_: Response) => {};
  fetchMock.mockReturnValue(new Promise<Response>((resolve) => { answer = resolve; }));
  const store = await load();
  expect(store.getState()).toMatchObject({ token: "", hasToken: false, signingIn: true });
  answer(Response.json({ ok: true, credential: "aitd1.new.sig" }));
  await vi.waitFor(() => expect(store.getState().token).toBe("aitd1.new.sig"));
  expect(localStorage.getItem(KEY)).toBe("aitd1.new.sig");
  expect(fetchMock).toHaveBeenCalledExactlyOnceWith("/api/owner/session", expect.objectContaining({
    method: "POST", headers: { Authorization: "Bearer raw-token" },
  }));
});

it("takes a token from the link and removes it from the address bar", async () => {
  window.history.replaceState(null, "", "/sessions?x=1#token=linked");
  const store = await load();
  expect(window.location.href).not.toContain("linked");
  await vi.waitFor(() => expect(store.getState().hasToken).toBe(true));
  expect(localStorage.getItem(KEY)).toBe("aitd1.new.sig");
});

it("keeps working on a stored credential while the gateway is unreachable", async () => {
  localStorage.setItem(KEY, "aitd1.old.sig");
  fetchMock.mockRejectedValue(new TypeError("offline"));
  const store = await load();
  await vi.waitFor(() => expect(store.getState().signInError).toBe("unreachable"));
  expect(store.getState()).toMatchObject({ token: "aitd1.old.sig", hasToken: true });
});

it("forgets a credential the gateway refuses", async () => {
  localStorage.setItem(KEY, "aitd1.old.sig");
  fetchMock.mockResolvedValue(new Response("", { status: 401 }));
  const store = await load();
  await vi.waitFor(() => expect(store.getState().signInError).toBe("refused"));
  expect(store.getState()).toMatchObject({ token: "", hasToken: false });
  expect(localStorage.getItem(KEY)).toBeNull();
});
