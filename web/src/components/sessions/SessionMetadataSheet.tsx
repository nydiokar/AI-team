import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import type { Session } from "../../domain/models";
import { useAuthStore } from "../../stores/authStore";
import { api } from "../../transport/apiClient";

export function SessionMetadataSheet({ session, onClose }: { session: Session; onClose: () => void }) {
  const [title, setTitle] = useState(session.navigation?.title ?? "");
  const token = useAuthStore((state) => state.token);
  const queryClient = useQueryClient();
  const update = useMutation({
    mutationFn: (change: { action: "rename"; title: string | null } | { action: "regenerate" }) =>
      api.updateNavigationMetadata(token, session.id, change),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["sessions"] });
      onClose();
    },
  });
  const button = "rounded-lg px-3 py-2 text-sm text-ink-soft hover:bg-surface-2 disabled:opacity-50";
  return (
    <div className="fixed inset-0 z-50 flex items-end justify-center bg-black/50" onClick={onClose}>
      <form
        role="dialog"
        aria-modal="true"
        aria-labelledby="session-metadata-heading"
        className="card-elev w-full max-w-[480px] rounded-t-2xl p-5 pb-8"
        onClick={(event) => event.stopPropagation()}
        onKeyDown={(event) => { if (event.key === "Escape") onClose(); }}
        onSubmit={(event) => {
          event.preventDefault();
          if (title.trim()) update.mutate({ action: "rename", title: title.trim() });
        }}
      >
        <h2 id="session-metadata-heading" className="font-semibold text-ink">Session title</h2>
        <input
          autoFocus
          aria-label="Session title"
          value={title}
          maxLength={60}
          onChange={(event) => setTitle(event.target.value)}
          className="my-3 w-full rounded-lg border border-hairline bg-surface-1 px-3 py-2 text-ink"
        />
        {update.isError && <p role="alert" className="text-sm text-bad">Unable to update session metadata.</p>}
        <div className="flex flex-wrap gap-1">
          <button type="submit" className={button} disabled={update.isPending || !title.trim()}>Save title</button>
          {session.navigation?.manual && (
            <button type="button" className={button} disabled={update.isPending}
              onClick={() => update.mutate({ action: "rename", title: null })}>Use automatic title</button>
          )}
          <button type="button" className={button} disabled={update.isPending}
            onClick={() => update.mutate({ action: "regenerate" })}>Regenerate metadata</button>
          <button type="button" className={button} onClick={onClose}>Cancel</button>
        </div>
      </form>
    </div>
  );
}
