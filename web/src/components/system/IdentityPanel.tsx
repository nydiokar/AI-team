/**
 * Who the gateway knows: the owner's name, whether the raw owner token is still in use,
 * and the latest changes with the caller that made each one.
 */
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { UserRound } from "lucide-react";
import { Button } from "../ui/Button";
import { api } from "../../transport/apiClient";
import type { RawOwnerTokenWatch } from "../../transport/rawApi";
import { useAuthStore } from "../../stores/authStore";

const RECENT = 8;

export function tokenStatus(watch: RawOwnerTokenWatch): string {
  if (watch.retired) return "Your raw token only signs devices in. Nothing else can use it.";
  if (!watch.retires_at) return "Checking where your raw token is still used.";
  const day = new Date(watch.retires_at).toLocaleDateString(undefined, { day: "numeric", month: "short" });
  return `If nothing uses your raw token, it is retired on ${day}.`;
}

export function IdentityPanel() {
  const token = useAuthStore((s) => s.token);
  const client = useQueryClient();
  const [draft, setDraft] = useState<string | null>(null);
  const me = useQuery({ queryKey: ["identity", "me"], queryFn: () => api.identityMe(token), enabled: Boolean(token) });
  const watch = useQuery({ queryKey: ["identity", "owner-token"], queryFn: () => api.ownerTokenWatch(token), enabled: Boolean(token) });
  const audit = useQuery({ queryKey: ["identity", "audit"], queryFn: () => api.identityAudit(token, RECENT), enabled: Boolean(token) });
  const save = useMutation({
    mutationFn: (name: string) => api.setOwnerName(token, name),
    onSuccess: () => {
      setDraft(null);
      return client.invalidateQueries({ queryKey: ["identity"] });
    },
  });

  return (
    <div className="card-elev rounded-xl px-4 py-3.5">
      <div className="flex items-center gap-3">
        <UserRound className="size-4 shrink-0 text-accent" />
        {draft === null ? (
          <>
            <p className="min-w-0 flex-1 truncate text-[13px] text-ink-soft">
              {me.data ? <>You are <strong className="text-ink">{me.data.name}</strong></> : me.isError ? "Your name is unavailable." : "Loading…"}
            </p>
            <Button size="sm" variant="ghost" disabled={!me.data} onClick={() => setDraft(me.data?.name ?? "")}>
              Change name
            </Button>
          </>
        ) : (
          <form
            className="flex min-w-0 flex-1 items-center gap-2"
            onSubmit={(event) => {
              event.preventDefault();
              if (draft.trim()) save.mutate(draft);
            }}
          >
            <input
              aria-label="Your name"
              value={draft}
              maxLength={40}
              autoFocus
              onChange={(event) => setDraft(event.target.value)}
              className="h-9 min-w-0 flex-1 rounded-full border border-hairline bg-base px-3 text-sm text-ink outline-none focus:border-accent/50"
            />
            <Button size="sm" disabled={save.isPending || !draft.trim()}>Save</Button>
          </form>
        )}
      </div>
      {save.error && <p role="alert" className="mt-1 text-[11px] text-bad">{save.error.message}</p>}
      {watch.data && <p className="mt-2 text-[11px] text-ink-muted">{tokenStatus(watch.data)}</p>}
      {audit.data && audit.data.entries.length > 0 && (
        <ul className="mt-2 space-y-1 text-[11px] text-ink-muted">
          {audit.data.entries.map((entry) => (
            <li key={`${entry.at} ${entry.target}`} className="truncate">
              <span className="text-ink-soft">{entry.caller_name}</span> {entry.method} {entry.target} ({entry.status})
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
