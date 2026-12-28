/**
 * Window pre-warming control for one backend, over GET/PUT /api/quota-config.
 * Writes carry the revision that was read, so a concurrent change is refused
 * by the gateway rather than overwritten.
 */
import { useState, type FormEvent } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../../transport/apiClient";
import type { RawQuotaPolicy, RawQuotaProviderStatus } from "../../transport/rawApi";
import { useAuthStore } from "../../stores/authStore";
import { cn } from "../../lib/cn";

const FIELDS = [
  { key: "max_per_day", label: "Max activations per day", min: 1, max: 24 },
  { key: "min_interval_sec", label: "Minimum seconds between activations", min: 60, max: 86400 },
  { key: "delay_after_reset_sec", label: "Seconds to wait after reset", min: 0, max: 3600 },
] as const;

const inputClass = "min-h-11 w-full min-w-0 rounded-lg border border-hairline bg-surface-2 px-3 py-2 text-base text-ink focus-visible:outline-2 focus-visible:outline-accent";

function when(value: string | number): string {
  return new Date(value).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
}

/** Account the policy would be bound to on `nodeId`; a saved binding wins on its own node. */
function accountOn(status: RawQuotaProviderStatus, nodeId: string): string {
  if (nodeId === status.policy.node_id && status.policy.principal_hash) return status.policy.principal_hash;
  return status.available_runtimes.find((r) => r.node_id === nodeId)?.principal_hash ?? "";
}

function saveError(error: Error): string {
  if (error.message === "quota_revision_conflict") return "These settings changed elsewhere. They were reloaded; try again.";
  if (error.message === "quota_attempt_unsettled") return "An activation is still being checked. Try again in a few minutes.";
  return `Could not save (${error.message}).`;
}

function Settings({ status, busy, onSave }: { status: RawQuotaProviderStatus; busy: boolean; onSave: (policy: RawQuotaPolicy) => void }) {
  const [draft, setDraft] = useState(status.policy);
  const nodes = status.available_runtimes.filter((r) => accountOn(status, r.node_id));
  const submit = (event: FormEvent) => {
    event.preventDefault();
    onSave({ ...draft, principal_hash: accountOn(status, draft.node_id) });
  };
  return <form onSubmit={submit} className="space-y-3 pt-2">
    <label className="block text-xs text-ink-muted">Runs on node
      <select value={draft.node_id} onChange={(e) => setDraft({ ...draft, node_id: e.target.value })} className={inputClass}>
        {!nodes.some((r) => r.node_id === draft.node_id) && <option value={draft.node_id}>{draft.node_id || "Choose a node"}</option>}
        {nodes.map((r) => <option key={r.node_id} value={r.node_id}>{r.node_id}</option>)}
      </select>
    </label>
    <label className="block text-xs text-ink-muted">Model (empty uses the default)
      <input value={draft.model} maxLength={80} pattern="[a-zA-Z0-9._:\-]*" onChange={(e) => setDraft({ ...draft, model: e.target.value })} className={inputClass} />
    </label>
    {FIELDS.map((f) => <label key={f.key} className="block text-xs text-ink-muted">{f.label}
      <input type="number" required step={1} min={f.min} max={f.max} value={Number.isNaN(draft[f.key]) ? "" : draft[f.key]} onChange={(e) => setDraft({ ...draft, [f.key]: e.target.valueAsNumber })} className={inputClass} />
    </label>)}
    <button type="submit" disabled={busy} className="min-h-11 w-full rounded-lg border border-hairline text-sm font-medium text-ink disabled:opacity-50">Save settings</button>
  </form>;
}

export function PrewarmSection({ backend }: { backend: string }) {
  const token = useAuthStore((s) => s.token);
  const client = useQueryClient();
  const [confirming, setConfirming] = useState(false);
  const query = useQuery({
    queryKey: ["quota-config"],
    queryFn: () => api.quotaConfig(token),
    enabled: Boolean(token),
    refetchInterval: 30_000,
  });
  const status = query.data?.providers[backend];
  const save = useMutation({
    mutationFn: (policy: RawQuotaPolicy) => api.setQuotaConfig(token, backend, { expected_revision: status!.revision, policy }),
    onSettled: () => client.invalidateQueries({ queryKey: ["quota-config"] }),
  });

  if (query.isPending) return <p className="text-xs text-ink-muted">Loading pre-warming…</p>;
  if (!status) return <p className="text-xs text-ink-muted">Pre-warming settings are unavailable.</p>;
  if (!status.capabilities.prewarm) return <p className="text-xs text-ink-muted">This backend does not support pre-warming.</p>;

  const { policy, state } = status;
  const on = policy.prewarm_enabled;
  const nodeId = accountOn(status, policy.node_id)
    ? policy.node_id
    : status.available_runtimes.find((r) => r.principal_hash)?.node_id ?? "";
  const toggle = () => {
    if (on) save.mutate({ ...policy, prewarm_enabled: false });
    else setConfirming(true);
  };
  const turnOn = () => {
    setConfirming(false);
    save.mutate({ ...policy, prewarm_enabled: true, node_id: nodeId, principal_hash: accountOn(status, nodeId) });
  };

  return <div className="space-y-3">
    <div className="flex items-center justify-between gap-3">
      <p className="text-xs text-ink-muted">Starts the next 5-hour window right after the old one resets, using one small turn.</p>
      <button type="button" role="switch" aria-checked={on} aria-label="Window pre-warming" disabled={save.isPending || (!on && !nodeId)} onClick={toggle} className="flex min-h-11 shrink-0 items-center disabled:opacity-50">
        <span className={cn("flex h-6 w-11 items-center rounded-full p-0.5", on ? "bg-accent" : "bg-surface-3")}>
          <span className={cn("size-5 rounded-full bg-white transition-transform", on && "translate-x-5")} />
        </span>
      </button>
    </div>
    {!on && !nodeId && <p className="text-xs text-warn">No online node reports an account for this backend.</p>}
    {confirming && <div className="space-y-2 rounded-lg border border-hairline p-3">
      <p className="text-xs text-ink">Turn on pre-warming on {nodeId}? Each activation uses a little of your plan quota.</p>
      <div className="grid grid-cols-2 gap-2">
        <button type="button" onClick={() => setConfirming(false)} className="min-h-11 rounded-lg border border-hairline text-sm">Cancel</button>
        <button type="button" onClick={turnOn} className="min-h-11 rounded-lg bg-accent text-sm font-medium text-[var(--color-base)]">Turn on</button>
      </div>
    </div>}
    {save.isError && <p role="alert" className="text-xs text-bad">{saveError(save.error)}</p>}
    {state.circuit_open && <p className="text-xs text-bad">Paused after repeated problems: {state.circuit_reason || "no reason recorded"}. It retries on its own after a cooldown.</p>}
    <dl className="grid grid-cols-2 gap-x-3 gap-y-1 text-xs">
      <dt className="text-ink-muted">Current window</dt>
      <dd className="text-right text-ink-soft">{state.window_open && state.reset_at ? `open until ${when(state.reset_at)}` : "none observed"}</dd>
      {on && <>
        <dt className="text-ink-muted">Next check</dt>
        <dd className="text-right text-ink-soft">{status.next_prewarm > 0 ? when(status.next_prewarm * 1000) : "due now"}</dd>
        <dt className="text-ink-muted">Activations today (UTC)</dt>
        <dd className="text-right tabular-nums text-ink-soft">{state.activations_today} of {policy.max_per_day}</dd>
      </>}
    </dl>
    {state.history.length > 0 && <ul aria-label="Recent cycles" className="space-y-1 text-xs">
      {state.history.slice(-5).reverse().map((h) => <li key={h.at} className="flex justify-between gap-3">
        <span className="text-ink-muted">{when(h.at)}</span>
        <span className={h.outcome === "opened" ? "text-ok" : "text-warn"}>{h.outcome.replace(/_/g, " ")}</span>
      </li>)}
    </ul>}
    <details className="text-xs text-ink-muted">
      <summary className="cursor-pointer py-2">Advanced settings</summary>
      <Settings key={status.revision} status={status} busy={save.isPending} onSave={(next) => save.mutate(next)} />
    </details>
  </div>;
}
