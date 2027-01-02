/**
 * Auth store: this device's own owner credential (src/control/caller_identity.py).
 *
 * The owner token only signs a device in. It is exchanged for a credential that names this
 * device, and the credential is what the app keeps and sends. Local UI state (Zustand),
 * separate from server state (TanStack Query): spec §11.3.
 */
import { create } from "zustand";

const STORAGE_KEY = "ai_team_dash_token";
const DEVICE_CREDENTIAL = /^aitd1\./;

type SignInError = "refused" | "unreachable";

/**
 * Initial credential. On a trusted request (the owner's tailnet devices, Host-allowlisted
 * against DNS rebinding) the gateway injects one as `window.__DASHBOARD_TOKEN__`, and it wins
 * so that a rotated token is picked up. Otherwise a device pairs once via `/#token=<token>`
 * (the fragment is never sent to the server and is stripped from the address bar) or the
 * TokenGate.
 */
function initialToken(): string {
  const injected = (window as unknown as { __DASHBOARD_TOKEN__?: string })
    .__DASHBOARD_TOKEN__;
  if (typeof injected === "string" && injected.length > 0) {
    localStorage.setItem(STORAGE_KEY, injected);
    return injected;
  }
  const fromHash = new URLSearchParams(window.location.hash.slice(1)).get("token");
  if (fromHash) {
    window.history.replaceState(null, "", window.location.pathname + window.location.search);
    return fromHash.trim();
  }
  return localStorage.getItem(STORAGE_KEY) ?? "";
}

async function exchange(token: string): Promise<string> {
  const res = await fetch("/api/owner/session", {
    method: "POST",
    headers: { Authorization: `Bearer ${token}` },
    signal: AbortSignal.timeout(15000),
  });
  if (res.status === 401 || res.status === 403) throw new Error("refused");
  if (!res.ok) throw new Error("unreachable");
  return ((await res.json()) as { credential: string }).credential;
}

interface AuthState {
  token: string;
  hasToken: boolean;
  signingIn: boolean;
  signInError: SignInError | null;
  signIn: (token: string) => Promise<void>;
  clear: () => void;
}

const _initial = initialToken();
// A raw token is never used for anything but signing in, so it does not open the app.
const _ready = DEVICE_CREDENTIAL.test(_initial);

export const useAuthStore = create<AuthState>((set) => ({
  token: _ready ? _initial : "",
  hasToken: _ready,
  signingIn: !_ready && Boolean(_initial),
  signInError: null,
  signIn: async (raw) => {
    const held = raw.trim();
    if (!held) return;
    set({ signingIn: true, signInError: null });
    try {
      const credential = await exchange(held);
      localStorage.setItem(STORAGE_KEY, credential);
      set({ token: credential, hasToken: true, signingIn: false });
    } catch (error) {
      const refused = error instanceof Error && error.message === "refused";
      if (refused) {
        localStorage.removeItem(STORAGE_KEY);
        set({ token: "", hasToken: false });
      }
      set({ signingIn: false, signInError: refused ? "refused" : "unreachable" });
    }
  },
  clear: () => {
    localStorage.removeItem(STORAGE_KEY);
    set({ token: "", hasToken: false });
  },
}));

// Signs in with a stored or linked token, or renews a credential before it expires.
if (_initial) void useAuthStore.getState().signIn(_initial);
