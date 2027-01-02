/**
 * TokenGate — signs this device in with the owner token before any /api/* call.
 * A focused, centered panel with the product mark.
 */
import { useState } from "react";
import { Terminal, ArrowRight } from "lucide-react";
import { useAuthStore } from "../../stores/authStore";
import { Button } from "../ui/Button";

export function TokenGate() {
  const signIn = useAuthStore((s) => s.signIn);
  const signingIn = useAuthStore((s) => s.signingIn);
  const error = useAuthStore((s) => s.signInError);
  const [value, setValue] = useState("");
  const submit = () => void signIn(value);

  return (
    <div className="flex h-full flex-col items-center justify-center px-6">
      <div className="card-elev w-full max-w-sm rounded-xl p-6 text-center">
        <div className="mx-auto mb-4 flex size-12 items-center justify-center rounded-xl bg-accent-dim/50 text-accent">
          <Terminal className="size-6" />
        </div>
        <h1 className="text-lg font-semibold tracking-tight text-ink">AI-Team Gateway</h1>
        <p className="mt-1 text-sm text-ink-soft">
          Enter your <code className="font-mono text-accent">DASHBOARD_TOKEN</code> once to sign
          this device in.
        </p>
        <input
          type="password"
          value={value}
          autoFocus
          aria-label="Dashboard token"
          onChange={(e) => setValue(e.target.value)}
          onKeyDown={(e) => e.key === "Enter" && submit()}
          placeholder="DASHBOARD_TOKEN"
          className="mt-5 h-11 w-full rounded-full border border-hairline bg-base px-4 text-sm text-ink outline-none transition-colors placeholder:text-ink-muted focus:border-accent/50 focus:ring-2 focus:ring-accent/20"
        />
        <Button onClick={submit} disabled={signingIn || !value.trim()} className="mt-3 w-full">
          {signingIn ? "Signing in…" : "Sign in"} <ArrowRight className="size-4" />
        </Button>
        {error && (
          <p role="alert" className="mt-3 text-xs text-bad">
            {error === "refused"
              ? "The gateway did not accept this token."
              : "Could not reach the gateway. Try again."}
          </p>
        )}
      </div>
      <p className="mt-4 max-w-sm text-center text-xs text-ink-muted">
        The token is exchanged for this device&apos;s own credential and is not kept here.
      </p>
    </div>
  );
}
