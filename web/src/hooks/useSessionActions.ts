/**
 * Write actions (UI-2 / Move F) — the mutation half of the live gate:
 * "send instruction → ack states; stop/retry work."
 *
 * Each mutation:
 *   • mints ONE Idempotency-Key per attempt (a TanStack retry reuses it, so a
 *     network blip never double-submits — backend dedupes on it);
 *   • exposes the command-delivery ack state (draft→sending→acknowledged|rejected,
 *     domain/status CommandDeliveryState) so the composer can show progress;
 *   • invalidates the sessions/tasks queries on settle so the polled read state
 *     reconciles with the new server truth (whole-message, no streaming).
 */
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { api, ApiError, newIdempotencyKey } from "../transport/apiClient";
import { useAuthStore } from "../stores/authStore";
import { useForkStore } from "../stores/forkStore";
import type { Session } from "../domain/models";
import type { StagedFile } from "../transport/rawApi";

/** What the UI shows about an in-flight command (spec §9.2). */
export type DeliveryState = "idle" | "sending" | "acknowledged" | "rejected";

/** Ask the worker to stop a watched job. The row changes once the job has really ended. */
export function useCancelJob() {
  const token = useAuthStore((s) => s.token);
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (jobId: string) => api.cancelJob(token, jobId),
    onSettled: () => qc.invalidateQueries({ queryKey: ["jobs"] }),
  });
}

/**
 * Send an instruction to a session (or one-off). Returns a TanStack mutation; the
 * caller reads `.status`/`.error` to drive the composer ack chip. The idempotency
 * key is bound to the variables so retries of the SAME logical send reuse it.
 */
export function useSubmitInstruction() {
  const token = useAuthStore((s) => s.token);
  const qc = useQueryClient();

  return useMutation({
    mutationFn: (vars: {
      description: string;
      sessionId?: string;
      idempotencyKey?: string;
      uploadAttachments?: { path: string; stagedFile?: StagedFile }[];
      /** [Session-fork] Carry-over attached on the forked session's FIRST turn. */
      continueInline?: string;
      caseId?: string;
    }) =>
      api.submitInstruction(
        token,
        {
          description: vars.description,
          sessionId: vars.sessionId,
          uploadAttachments: vars.uploadAttachments,
          continueInline: vars.continueInline,
          caseId: vars.caseId,
        },
        vars.idempotencyKey ?? newIdempotencyKey(),
      ),
    // Bad token / malformed request won't fix itself; only retry transient faults.
    retry: (count, err) =>
      !(err instanceof ApiError && err.status >= 400 && err.status < 500) && count < 2,
    onSettled: (_data, _err, vars) => {
      qc.invalidateQueries({ queryKey: ["sessions"] });
      qc.invalidateQueries({ queryKey: ["tasks"] });
      if (vars.sessionId) {
        qc.invalidateQueries({ queryKey: ["session", vars.sessionId] });
        qc.invalidateQueries({ queryKey: ["session-turn-queue", vars.sessionId] });
      }
    },
  });
}

/**
 * Resolve a pending approval (Move H). Idempotency-keyed so a double-tap or retry
 * can't double-resolve (the backend guard also returns 409, but the key avoids
 * even sending the second request on a flaky network). Invalidates the approvals
 * queue + sessions on settle.
 */
export function useResolveApproval() {
  const token = useAuthStore((s) => s.token);
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (vars: { approvalId: string; decision: "approved" | "rejected" }) =>
      api.resolveApproval(token, vars.approvalId, vars.decision, newIdempotencyKey()),
    retry: false,
    onSettled: () => {
      qc.invalidateQueries({ queryKey: ["approvals"] });
      qc.invalidateQueries({ queryKey: ["sessions"] });
    },
  });
}

/** Stop the in-flight task on a session (control_api.api_stop_session). */
export function useStopSession() {
  const token = useAuthStore((s) => s.token);
  const qc = useQueryClient();

  return useMutation({
    mutationFn: (sessionId: string) => api.stopSession(token, sessionId),
    retry: false, // a stop is not safe to blindly auto-retry; user re-presses.
    onSettled: (_data, _err, sessionId) => {
      qc.invalidateQueries({ queryKey: ["sessions"] });
      qc.invalidateQueries({ queryKey: ["tasks"] });
      // [A82 Stage 6] Enrolled stop = persistent queue pause + cancel the active
      // turn only: the queue cards (now "paused") must reflect it at once.
      qc.invalidateQueries({ queryKey: ["session-turn-queue", sessionId] });
      qc.invalidateQueries({ queryKey: ["session", sessionId] });
    },
  });
}

/**
 * Create a new session (control_api.api_create_session). Web-origin, unbound.
 * Idempotency-keyed so a double-tap can't create two sessions. Invalidates the
 * sessions list so the new one appears.
 */
export function useCreateSession() {
  const token = useAuthStore((s) => s.token);
  const qc = useQueryClient();

  return useMutation({
    mutationFn: (vars: {
      backend: string;
      repoPath: string;
      nodeId?: string;
      model?: string;
      roleBoot?: string;
      /** [Session-fork] Source session id when this create is a fork. */
      continuedFrom?: string;
      idempotencyKey?: string;
    }) =>
      api.createSession(
        token,
        {
          backend: vars.backend,
          repoPath: vars.repoPath,
          model: vars.model,
          nodeId: vars.nodeId,
          roleBoot: vars.roleBoot,
          continuedFrom: vars.continuedFrom,
        },
        vars.idempotencyKey ?? newIdempotencyKey(),
      ),
    retry: (count, err) =>
      !(err instanceof ApiError && err.status >= 400 && err.status < 500) && count < 2,
    onSettled: () => qc.invalidateQueries({ queryKey: ["sessions"] }),
  });
}

/**
 * Invoke the autonomous Manager loop (control_api.api_manager). Boots a Manager
 * session that self-orients from the project CLAUDE.md and drives workers to
 * satisfy `objective`. Idempotency-keyed so a double-tap can't open two Cases.
 * Invalidates the work list + sessions so the new Case/session appears.
 */
export function useInvokeManager() {
  const token = useAuthStore((s) => s.token);
  const qc = useQueryClient();

  return useMutation({
    mutationFn: (vars: {
      objective: string;
      repoPath: string;
      backend?: string;
      model?: string;
      completionCriteria?: string;
      nodeId?: string;
      /** [Manager-fork] Fork seed — orthogonal to the Manager role. Lineage +
       *  marked-message context ride into the Manager's first assignment turn. */
      continuedFrom?: string;
      continueInline?: string;
      continues?: string;
      idempotencyKey?: string;
    }) =>
      api.invokeManager(
        token,
        {
          objective: vars.objective,
          repoPath: vars.repoPath,
          backend: vars.backend,
          model: vars.model,
          completionCriteria: vars.completionCriteria,
          nodeId: vars.nodeId,
          continuedFrom: vars.continuedFrom,
          continueInline: vars.continueInline,
          continues: vars.continues,
        },
        vars.idempotencyKey ?? newIdempotencyKey(),
      ),
    retry: (count, err) =>
      !(err instanceof ApiError && err.status >= 400 && err.status < 500) && count < 2,
    onSettled: () => {
      qc.invalidateQueries({ queryKey: ["work-list"] });
      qc.invalidateQueries({ queryKey: ["sessions"] });
    },
  });
}

/** Close a session (control_api.api_close_session). */
export function useCloseSession() {
  const token = useAuthStore((s) => s.token);
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (sessionId: string) => api.closeSession(token, sessionId),
    retry: false,
    onSettled: (_data, _err, sessionId) => {
      qc.invalidateQueries({ queryKey: ["sessions"] });
      // [Session-fork] Drop any unconsumed fork carry-over for a closed session so
      // it can't leak in localStorage (a fork abandoned before its first send).
      if (sessionId) useForkStore.getState().clearCarry(sessionId);
    },
  });
}

/** Restore a closed session (control_api.api_restore_session). */
export function useRestoreSession() {
  const token = useAuthStore((s) => s.token);
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (sessionId: string) => api.restoreSession(token, sessionId),
    retry: false,
    onSettled: () => qc.invalidateQueries({ queryKey: ["sessions"] }),
  });
}

/**
 * Set or clear the operator keep marker and note.
 *
 * Optimistic: the pin is a one-tap toggle, so we patch every cached sessions
 * list immediately (both server-filtered variants — `keep_pinned=true` and
 * `keep_pinned=false` — plus any legacy "all" key) and roll back on error.
 *
 * The patch flips the flag, it does NOT move the card between sections: those
 * lists are server-filtered and disjoint, so the card settles into its new
 * section on the refetch below. Moving it client-side would need a sort-order
 * insert into the other list, and a card that vanishes mid-toggle is worse than
 * one that lands a beat late. `["sessions"]` is a query-key PREFIX, so the
 * invalidate covers every variant — the Kept count can never drift from the
 * server.
 */
export function useKeepSession() {
  const token = useAuthStore((s) => s.token);
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (vars: { sessionId: string; keepPinned: boolean; keepNote: string }) =>
      api.keepSession(token, vars.sessionId, vars.keepPinned, vars.keepNote),
    retry: false,
    onMutate: async (vars) => {
      await qc.cancelQueries({ queryKey: ["sessions"] });
      const prev = qc.getQueriesData<Session[]>({ queryKey: ["sessions"] });
      qc.setQueriesData<Session[]>({ queryKey: ["sessions"] }, (old) =>
        old?.map((s) =>
          s.id === vars.sessionId
            ? {
                ...s,
                keepPinned: vars.keepPinned,
                keepNote: vars.keepPinned ? vars.keepNote : "",
              }
            : s,
        ),
      );
      return { prev };
    },
    onError: (_err, _vars, ctx) => {
      ctx?.prev?.forEach(([key, data]) => qc.setQueryData(key, data));
    },
    onSettled: () => {
      qc.invalidateQueries({ queryKey: ["sessions"] });
    },
  });
}

/** Upload a file to the session's uploads/ directory. */
export function useUploadFile() {
  const token = useAuthStore((s) => s.token);
  return useMutation({
    mutationFn: (vars: { sessionId: string; file: File }) =>
      api.uploadFile(token, vars.sessionId, vars.file),
    retry: false,
  });
}

/** Compact the session's Claude context window (POST /api/sessions/{id}/compact). */
export function useCompactSession() {
  const token = useAuthStore((s) => s.token);
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (sessionId: string) => api.compactSession(token, sessionId),
    retry: false,
    onSettled: () => qc.invalidateQueries({ queryKey: ["sessions"] }),
  });
}

/** Set the model for a session (POST /api/sessions/{id}/model). */
export function useSetModel() {
  const token = useAuthStore((s) => s.token);
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (vars: { sessionId: string; model: string | null }) =>
      api.setModel(token, vars.sessionId, vars.model),
    retry: false,
    onSettled: () => qc.invalidateQueries({ queryKey: ["sessions"] }),
  });
}

/** Set the persistent thinking effort for a session. */
export function useSetEffort() {
  const token = useAuthStore((s) => s.token);
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (vars: { sessionId: string; effort: string | null }) =>
      api.setEffort(token, vars.sessionId, vars.effort),
    retry: false,
    onSettled: () => qc.invalidateQueries({ queryKey: ["sessions"] }),
  });
}

/** Run a repo inspection op on a session (git_status, list_dirs, commit, commit_all). */
export function useInspectSession() {
  const token = useAuthStore((s) => s.token);
  return useMutation({
    mutationFn: (vars: {
      sessionId: string;
      op: string;
      params?: Record<string, unknown>;
    }) => api.inspectSession(token, vars.sessionId, vars.op, vars.params),
    retry: false,
  });
}
