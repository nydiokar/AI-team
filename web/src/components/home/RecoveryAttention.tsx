import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { api, ApiError, type RecoveryAttentionItem } from "../../transport/apiClient";
import { useAuthStore } from "../../stores/authStore";
import { relAgeFrom } from "../../lib/time";

const button = "min-h-touch rounded-lg border border-hairline px-3 text-xs font-medium text-ink";
const nativeLabel = {
  active: "Native work was active at the last check",
  quiescent: "Native quiescence verified",
  unknown: "Native activity unverified",
};

function SessionLink({ id }: { id: string | null }) {
  return id ? <Link className="text-accent underline" to={`/sessions/${encodeURIComponent(id)}`}>Open session {id}</Link> : null;
}

type Decision = "retrieve" | "failed" | "cancelled";

export function RecoveryAttention() {
  const token = useAuthStore((state) => state.token);
  const cache = useQueryClient();
  const [pages, setPages] = useState([""]);
  const [confirmation, setConfirmation] = useState<{ item: RecoveryAttentionItem; decision: "failed" | "cancelled" } | null>(null);
  const after = pages[pages.length - 1];
  const query = useQuery({
    queryKey: ["recovery-attention", after],
    queryFn: ({ signal }) => api.recoveryAttention(token, after, signal),
    enabled: Boolean(token),
    refetchInterval: 30_000,
    refetchOnReconnect: true,
  });
  const action = useMutation({
    mutationFn: ({ item, decision }: { item: RecoveryAttentionItem; decision: Decision }) => {
      if (item.revision === null) throw new Error("Missing observation revision");
      return decision === "retrieve"
        ? api.approveNativeRecovery(token, item.task_id, item.revision)
        : api.resolveTurnRecovery(token, item.task_id, decision, "", true, item.revision);
    },
    onSettled: async (_result, _error, variables) => {
      setConfirmation(null);
      if (variables.item.session_id) {
        void cache.invalidateQueries({ queryKey: ["session-turn-queue", variables.item.session_id] });
      }
      await cache.invalidateQueries({ queryKey: ["recovery-attention"] });
    },
  });
  if (!token) return null;
  const items = query.data?.items ?? [];
  const recent = query.data?.recent ?? [];
  return (
    <section aria-label="Needs attention" className="px-4 pt-4">
      <h2 className="mb-2 text-sm font-semibold text-ink">Needs attention</h2>
      {query.isLoading && <p className="text-xs text-ink-muted">Loading turn recoveries…</p>}
      {query.isError && <p role="alert" className="text-xs text-warn">
        Recovery inbox unavailable. {query.data ? "Showing the last loaded state. " : ""}
        <button className={button} onClick={() => void query.refetch()}>Refresh</button>
      </p>}
      {!query.isError && query.data && items.length === 0 && <p className="text-xs text-ink-muted">No unresolved turn recoveries on this page.</p>}
      {action.isError && <p role="alert" className="pb-2 text-xs text-warn">
        {action.error instanceof ApiError && action.error.status === 409
          ? "This recovery changed. Check its current state before acting."
          : "Could not confirm the action. Check the refreshed recovery state."}
      </p>}
      <ul className="space-y-2">
        {items.map((item) => {
          const actionable = item.state === "attention" && item.revision !== null && !query.isError && !action.isPending;
          return <li key={item.task_id} className="space-y-2 rounded-xl border border-warn/30 bg-surface-1 p-3 text-xs text-ink-soft">
            <div className="flex flex-wrap gap-x-3 gap-y-1">
              <SessionLink id={item.session_id} />
              <span className="break-all font-medium text-ink">{item.task_id}</span>
            </div>
            <p>Started {relAgeFrom(item.started_at)} · {nativeLabel[item.native_state]}
              {item.observed_at ? ` · checked ${relAgeFrom(item.observed_at)}` : ""}</p>
            <p className="break-words">{item.reason}</p>
            {item.partial
              ? <details><summary>Retained partial work excerpt</summary><p className="whitespace-pre-wrap break-words">{item.partial}</p></details>
              : <p>No attributable result available yet.</p>}
            {item.state !== "attention" && <p>{item.requested_decision
              ? `Resolution as ${item.requested_decision} is pending a fresh quiescence check.`
              : item.approved_at ? "Reconciliation approved." : "Automatic observation pending."}</p>}
            {item.state === "attention" && item.revision !== null && <>
              <p>{item.no_native_session
                ? "This attempt never recorded an OpenCode session, so checking it again cannot find a result. Resolve it to clear it from this list."
                : "Reconciliation checks the original attempt for a result or evidence that it has stopped."}</p>
              <div className="flex flex-wrap gap-2">
                {!item.no_native_session && <button className={button} disabled={!actionable} onClick={() => action.mutate({ item, decision: "retrieve" })}>
                  Approve reconciliation
                </button>}
                {(item.native_state === "quiescent" || item.no_native_session) && <>
                  <button className={button} disabled={!actionable} onClick={() => setConfirmation({ item, decision: "failed" })}>Resolve as failed</button>
                  <button className={button} disabled={!actionable} onClick={() => setConfirmation({ item, decision: "cancelled" })}>Resolve as cancelled</button>
                </>}
              </div>
            </>}
            {confirmation?.item.task_id === item.task_id && <div className="space-y-2 rounded-lg border border-warn/30 p-2" role="group" aria-label="Confirm resolution">
              <p>{item.no_native_session ? "Record" : "After a fresh quiescence check, record"} this attempt as {confirmation.decision} with an unattributed outcome and release the session for new messages. Partial evidence stays available.</p>
              <div className="flex flex-wrap gap-2">
                <button className={button} onClick={() => setConfirmation(null)}>Keep in inbox</button>
                <button className={button} disabled={!actionable || item.revision !== confirmation.item.revision}
                  onClick={() => action.mutate(confirmation)}>Confirm {confirmation.decision}</button>
              </div>
            </div>}
          </li>;
        })}
      </ul>
      {(pages.length > 1 || query.data?.next) && <div className="mt-2 flex gap-2">
        {pages.length > 1 && <button className={button} onClick={() => setPages(pages.slice(0, -1))}>Previous</button>}
        {query.data?.next && <button className={button} onClick={() => {
          const next = query.data.next;
          if (next) setPages([...pages, next]);
        }}>More recoveries</button>}
      </div>}
      {recent.length > 0 && <details className="mt-2 text-xs text-ink-soft">
        <summary>Recent recovery outcomes</summary>
        <ul className="mt-2 space-y-2">
          {recent.map((item) => <li key={item.task_id} className="rounded-lg border border-hairline p-2">
            <SessionLink id={item.session_id} />
            <p>{item.task_id} · {item.status} · {item.resolved_by === "carrier" ? "Carrier" : "Dashboard operator"} · {relAgeFrom(item.resolved_at)}</p>
            {item.resolved_by === "dashboard_operator" && <p>Outcome unattributed. {item.reason}</p>}
            {item.result_preview && <p className="whitespace-pre-wrap break-words">{item.result_preview}</p>}
            {item.partial && <details><summary>Retained partial work excerpt</summary><p className="whitespace-pre-wrap break-words">{item.partial}</p></details>}
            {item.late_preview && <details><summary>Late native result</summary><p className="whitespace-pre-wrap break-words">{item.late_preview}</p></details>}
          </li>)}
        </ul>
      </details>}
    </section>
  );
}
