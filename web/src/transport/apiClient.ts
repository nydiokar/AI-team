/**
 * Thin fetch client for the embedded Control API (src/control/control_api.py).
 *
 * Auth: Bearer DASHBOARD_TOKEN on every /api/* call (control_api._require_auth).
 * The token is supplied by the operator and held in the auth store; this module
 * stays stateless and takes it per-call.
 *
 * UI-2: write methods added (backend Move F / U3 landed). Each mutation carries
 * an Idempotency-Key the backend dedupes (docs/backend/CONTROL_CONTRACT.md), so a retry
 * after a flaky network never double-submits. Rejections come back as
 * {ok:false, reason} with a 4xx and no prose — the client owns the wording.
 */
import type {
  RawSessionView,
  RawSessionListResponse,
  RawSessionSearchResponse,
  SessionSection,
  RawNode,
  RawTask,
  RawEventsResponse,
  RawTaskSectionsResponse,
  RawApproval,
  RawArtifactSummary,
  RawArtifactDetailResponse,
  RawTranscriptTurn,
  RawProject,
  RawModelOption,
  RawUploadResult,
  StagedFile,
  RawJob,
  RawTurn,
  RawSessionUsage,
  RawMeshHealthResponse,
  RawQuotaWindowsResponse,
  RawQuotaConfig,
  RawQuotaPolicy,
  RawSessionTimelineResponse,
  RawWorkListResponse,
  RawCaseDetailResponse,
  RawCaseTimelineResponse,
  RawCaseGraphResponse,
  RawCaseRosterResponse,
  RawCompactSessionAffiliationsResponse,
  RawCaseOrphanSweepResponse,
  RawCaseResumeResponse,
  RawCaseResumeState,
  RawWorkBucket,
  RawCostExplorerResponse,
  RawCostTopResponse,
  RawCostProjectsResponse,
  RawCaseUsageResponse,
  RawCostAlertsResponse,
  RawSystemAlertsResponse,
  RawHostHealth,
  RawCacheHeartbeat,
  RawCaller,
  RawOwnerTokenWatch,
  RawAuditPage,
} from "./rawApi";

export class ApiError extends Error {
  readonly status: number;
  constructor(status: number, message: string) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

export interface SessionSearchParams {
  q: string;
  /** Union: every selected filter adds its sessions. Empty shows all. */
  filters: SessionSection[];
  project: string;
  backend: string;
}

async function get<T>(path: string, token: string, signal?: AbortSignal): Promise<T> {
  const res = await fetch(path, {
    signal,
    headers: { Authorization: `Bearer ${token}` },
  });
  if (!res.ok) {
    throw new ApiError(res.status, `${res.status} ${res.statusText}`);
  }
  return (await res.json()) as T;
}

function readSignal(signal?: AbortSignal): AbortSignal {
  const deadline = AbortSignal.timeout(15000);
  return signal ? AbortSignal.any([signal, deadline]) : deadline;
}

/**
 * POST a write. On a non-2xx, the backend returns {ok:false, reason, ...} (or a
 * FastAPI {detail} envelope). We surface `reason` as the ApiError message so the
 * caller can map a stable machine code to UI copy — never raw prose.
 */
async function post<T>(
  path: string,
  token: string,
  body: unknown,
  idempotencyKey?: string,
  signal?: AbortSignal,
  method: "POST" | "PUT" = "POST",
): Promise<T> {
  const headers: Record<string, string> = {
    Authorization: `Bearer ${token}`,
    "Content-Type": "application/json",
  };
  if (idempotencyKey) headers["Idempotency-Key"] = idempotencyKey;
  const res = await fetch(path, {
    signal,
    method,
    headers,
    body: JSON.stringify(body ?? {}),
  });
  const data = await res.json().catch(() => ({}) as Record<string, unknown>);
  if (!res.ok) {
    // FastAPI nests the command envelope under `detail`. Our envelope carries a
    // stable machine `reason` and, when a reject has human context (e.g. a bad
    // repo_path → "Path does not exist."), a `detail` string; turn-queue refusals
    // call it `message`. Prefer that human string; fall back to the machine
    // reason, then the HTTP status line.
    const inner = (data as { detail?: unknown }).detail;
    const envelope =
      inner && typeof inner === "object"
        ? (inner as { reason?: string; detail?: string; message?: string })
        : (data as { reason?: string; detail?: string; message?: string });
    const message =
      envelope.detail ||
      envelope.message ||
      envelope.reason ||
      (typeof inner === "string" ? inner : "") ||
      `${res.status} ${res.statusText}`;
    throw new ApiError(res.status, String(message));
  }
  return data as T;
}

async function del<T>(path: string, token: string): Promise<T> {
  const res = await fetch(path, {
    method: "DELETE",
    headers: { Authorization: `Bearer ${token}` },
  });
  if (!res.ok) {
    let message = `${res.status} ${res.statusText}`;
    try {
      const data = await res.json();
      message = data?.detail?.reason || data?.reason || message;
    } catch {
      // keep status text
    }
    throw new ApiError(res.status, message);
  }
  return (await res.json()) as T;
}

/** A fresh idempotency key for one logical mutation attempt (retries reuse it). */
export function newIdempotencyKey(): string {
  return (
    (crypto as { randomUUID?: () => string }).randomUUID?.() ??
    `idem-${Date.now()}-${Math.random().toString(36).slice(2)}`
  );
}

/** Backend command envelope: {ok, reason, session} (control_api._command_envelope). */
export interface CommandEnvelope {
  ok: boolean;
  reason: string;
  session: RawSessionView | null;
}

/** POST /api/instructions response (control_api.api_instructions). */
export interface InstructionResponse {
  ok: boolean;
  task_id: string;
  session: RawSessionView | null;
}

export interface ClaudeAuthLogin {
  checked_at?: string;
  login_verified_at?: string | null;
  input_supported?: boolean;
  login_id: string;
  status: "running" | "exited";
  output?: string;
  offset?: number;
  exit_code?: number | null;
  authenticated?: boolean | null;
  ok?: boolean;
}

// [A82 Stage 6] Managed turn-request resources (design §9) — a read model of
// the session queue, distinct from the telemetry `/api/turns` DTOs.
export interface TurnRequestSummary {
  id: string;
  turn_id: string;
  session_id: string;
  status: string;
  revision: number;
  queue_sequence: number;
  /** 1-based run-order snapshot (not a start-time promise). */
  queue_position: number | null;
  turn_source: string | null;
  turn_kind: string | null;
  sender_session_id: string | null;
  blocked_reason: string | null;
  created_at: string | null;
  activated_at: string | null;
  started_at: string | null;
  /** ≤ 2 KiB preview — never the full prompt. */
  preview: string;
}

export interface TurnRequestPage {
  turns: TurnRequestSummary[];
  count: number;
  queued: number;
  active_turn_id: string | null;
  active_status: string | null;
  next_cursor: number | null;
  enrolled: boolean;
  paused: boolean;
  hold: string | null;
  /** [A82 Stage 8a] Finished turns whose post-commit effects ended `failed`. */
  effects_failed?: number;
  effects_failed_turn_id?: string | null;
  /** [A101] Read-only projection of why the head managed turn is held — a pure
   * mirror of the scheduler gates (no behaviour). Lets the session window show
   * the hold reason + the (unchanged) quota resume decision by the composer. */
  blocked?: boolean;
  /** quota | transient | retry | manager_rebound | carrier_offline | backoff |
   * legacy_draining | lineage | operator_pause | operator_hold | null. */
  pause_reason?: string | null;
  /** The Case a quota pause can be resumed on (only set for `pause_reason:"quota"`). */
  resume_case_id?: string | null;
}

export interface TurnRequestDetail extends TurnRequestSummary {
  /** Full editable intent (one-item read only). */
  body: string;
  /** Stored copies of the files named in `body`. */
  attachments?: StagedFile[];
  completed_at: string | null;
  flow_run_id: string | null;
  /** [A82 Stage 8a] A84 post-commit effects outcome (`failed` ⇒ reply may not have been delivered). */
  effects_state?: string | null;
  effects_error?: string | null;
}

export interface TurnQueueControl {
  session_id: string;
  paused: boolean;
  hold: string | null;
}

export interface RecoveryAttentionItem {
  task_id: string;
  session_id: string | null;
  backend: string | null;
  status: string;
  started_at: string;
  state: "waiting" | "observing" | "attention";
  native_state: "unknown" | "active" | "quiescent";
  reason: string;
  partial: string | null;
  observed_at: string | null;
  approved_at: string | null;
  revision: number | null;
  requested_decision: string | null;
  no_native_session: boolean;
}

export interface RecoveryAttentionPage {
  items: RecoveryAttentionItem[];
  next: string | null;
  recent: {
    task_id: string;
    session_id: string | null;
    status: string;
    reason: string;
    partial: string;
    resolved_at: string;
    resolved_by: string;
    result_preview: string | null;
    late_preview: string | null;
  }[];
}

export interface TurnRecoveryResolution {
  ok: boolean;
  task_id: string;
  status: string;
}

async function turnMutation<T>(
  path: string,
  token: string,
  method: "PATCH" | "POST",
  body: unknown,
  revision?: number,
): Promise<T> {
  const headers: Record<string, string> = {
    Authorization: `Bearer ${token}`,
    "Content-Type": "application/json",
  };
  if (revision !== undefined) headers["If-Match"] = String(revision);
  const res = await fetch(path, { method, headers, body: JSON.stringify(body ?? {}) });
  const data = await res.json().catch(() => ({}) as Record<string, unknown>);
  if (!res.ok) {
    const detail = (data as { detail?: unknown }).detail;
    const reason =
      detail && typeof detail === "object" && "reason" in detail
        ? String((detail as { reason: unknown }).reason)
        : typeof detail === "string"
          ? detail
          : `${res.status} ${res.statusText}`;
    throw new ApiError(res.status, reason);
  }
  return data as T;
}

export interface BackendAccountStatus {
  state: "signed_in" | "signed_out" | "unavailable";
  checked_at?: string;
  login_verified_at?: string | null;
}

export const api = {
  identityMe: (token: string) => get<RawCaller>("/api/identity/me", token),
  ownerTokenWatch: (token: string) => get<RawOwnerTokenWatch>("/api/identity/owner-token", token),
  identityAudit: (token: string, limit: number) =>
    get<RawAuditPage>(`/api/identity/audit?limit=${limit}`, token),
  setOwnerName: (token: string, name: string) =>
    post<{ ok: boolean; name: string }>("/api/owner/name", token, { name }, undefined, undefined, "PUT"),

  backendAuthStatus(token: string, nodeId: string, backend: string, signal?: AbortSignal, refresh = false): Promise<BackendAccountStatus> {
    const deadline = AbortSignal.timeout(12000);
    return get(`/api/nodes/${encodeURIComponent(nodeId)}/backend-auth/${backend}/status${refresh ? "?refresh=true" : ""}`, token, signal ? AbortSignal.any([signal, deadline]) : deadline);
  },

  backendAuth(token: string, nodeId: string, backend: string, action: "start" | "poll" | "input" | "cancel", body: { login_id?: string; offset?: number; input?: string } = {}, signal?: AbortSignal): Promise<ClaudeAuthLogin> {
    const deadline = AbortSignal.timeout(12000);
    return post(`/api/nodes/${encodeURIComponent(nodeId)}/backend-auth/${backend}/${action}`, token, body, undefined, signal ? AbortSignal.any([signal, deadline]) : deadline);
  },
  startClaudeAuth(token: string, nodeId: string): Promise<ClaudeAuthLogin> {
    return post<ClaudeAuthLogin>(`/api/nodes/${encodeURIComponent(nodeId)}/claude-auth/start`, token, {});
  },

  pollClaudeAuth(token: string, nodeId: string, loginId: string, offset: number): Promise<ClaudeAuthLogin> {
    return post<ClaudeAuthLogin>(`/api/nodes/${encodeURIComponent(nodeId)}/claude-auth/poll`, token, { login_id: loginId, offset });
  },

  sendClaudeAuthInput(token: string, nodeId: string, loginId: string, input: string): Promise<ClaudeAuthLogin> {
    return post<ClaudeAuthLogin>(`/api/nodes/${encodeURIComponent(nodeId)}/claude-auth/input`, token, { login_id: loginId, input });
  },

  cancelClaudeAuth(token: string, nodeId: string, loginId: string): Promise<ClaudeAuthLogin> {
    return post<ClaudeAuthLogin>(`/api/nodes/${encodeURIComponent(nodeId)}/claude-auth/cancel`, token, { login_id: loginId });
  },

  recoveryAttention(token: string, after: string, signal?: AbortSignal): Promise<RecoveryAttentionPage> {
    return get<RecoveryAttentionPage>(
      `/api/recovery-attention?${new URLSearchParams({ after })}`, token, readSignal(signal),
    );
  },

  approveNativeRecovery(token: string, turnId: string, revision: number): Promise<TurnRecoveryResolution> {
    return post<TurnRecoveryResolution>(
      `/api/turn-requests/${encodeURIComponent(turnId)}/approve-recovery`,
      token, { revision }, undefined, readSignal(),
    );
  },

  turnRequests(token: string, sessionId: string, cursor = 0, limit = 50): Promise<TurnRequestPage> {
    const qs = new URLSearchParams({ cursor: String(cursor), limit: String(limit) });
    return get<TurnRequestPage>(
      `/api/sessions/${encodeURIComponent(sessionId)}/turn-requests?${qs}`, token,
    );
  },

  turnRequest(token: string, turnId: string): Promise<TurnRequestDetail> {
    return get<TurnRequestDetail>(`/api/turn-requests/${encodeURIComponent(turnId)}`, token);
  },

  /** Edit a WAITING request; `revision` is the expected one (If-Match) — 409 on a race. */
  editTurnRequest(token: string, turnId: string, revision: number, body: string): Promise<TurnRequestDetail> {
    return turnMutation<TurnRequestDetail>(
      `/api/turn-requests/${encodeURIComponent(turnId)}`, token, "PATCH", { body }, revision,
    );
  },

  /** Withdraw ONLY this waiting request (auditable; never deletes). */
  withdrawTurnRequest(token: string, turnId: string, revision: number): Promise<TurnRequestSummary> {
    return turnMutation<TurnRequestSummary>(
      `/api/turn-requests/${encodeURIComponent(turnId)}/withdraw`, token, "POST", {}, revision,
    );
  },

  pauseTurnRequests(token: string, sessionId: string): Promise<TurnQueueControl> {
    return turnMutation<TurnQueueControl>(
      `/api/sessions/${encodeURIComponent(sessionId)}/turn-requests/pause`, token, "POST", {},
    );
  },

  resumeTurnRequests(token: string, sessionId: string): Promise<TurnQueueControl> {
    return turnMutation<TurnQueueControl>(
      `/api/sessions/${encodeURIComponent(sessionId)}/turn-requests/resume`, token, "POST", {},
    );
  },

  /**
   * Operator resolution of a held/stuck turn. A started turn is resolved
   * `failed`/`cancelled` and is never replayed; a never-started `claimed` turn
   * is `requeue`d (token-fenced release). `acknowledge` sends the
   * `acknowledge_uncertain` flag the backend requires for a started turn — it is
   * false for a safe requeue (no outcome to acknowledge).
   */
  resolveTurnRecovery(
    token: string,
    turnId: string,
    decision: "failed" | "cancelled" | "requeue",
    note = "",
    acknowledge = true,
    nativeRevision?: number,
  ): Promise<TurnRecoveryResolution> {
    return post<TurnRecoveryResolution>(
      `/api/turn-requests/${encodeURIComponent(turnId)}/resolve-recovery`, token,
      { decision, acknowledge_uncertain: acknowledge, note, native_revision: nativeRevision },
      undefined, readSignal(),
    );
  },

  async sessions(token: string, limit = 200, keepPinned?: boolean): Promise<RawSessionView[]> {
    const qs = new URLSearchParams({ limit: String(limit) });
    if (keepPinned !== undefined) qs.set("keep_pinned", String(keepPinned));
    const data = await get<RawSessionListResponse>(
      `/api/sessions?${qs.toString()}`,
      token,
    );
    if (data.read_state) throw new ApiError(503, `sessions_${data.read_state}`);
    return data.sessions ?? [];
  },

  /** One session, whatever its age (the list above is a recent window). */
  async session(token: string, sessionId: string, signal?: AbortSignal): Promise<RawSessionView> {
    const data = await get<{ session: RawSessionView }>(
      `/api/sessions/${encodeURIComponent(sessionId)}`,
      token,
      readSignal(signal),
    );
    return data.session;
  },

  /** One page of the complete session history. */
  async searchSessions(
    token: string,
    params: SessionSearchParams,
    cursor: string | null,
    signal?: AbortSignal,
  ): Promise<RawSessionSearchResponse> {
    const qs = new URLSearchParams();
    if (params.q) qs.set("q", params.q);
    for (const filter of params.filters) qs.append("status", filter);
    if (params.project) qs.set("project", params.project);
    if (params.backend) qs.set("backend", params.backend);
    if (cursor) qs.set("cursor", cursor);
    return get<RawSessionSearchResponse>(
      `/api/sessions/search?${qs.toString()}`,
      token,
      readSignal(signal),
    );
  },

  async cacheHeartbeats(
    token: string,
    sessionId?: string,
    limit = 100,
  ): Promise<RawCacheHeartbeat[]> {
    const qs = new URLSearchParams({ limit: String(limit) });
    if (sessionId) qs.set("session_id", sessionId);
    const data = await get<{ ok: boolean; heartbeats: RawCacheHeartbeat[] }>(
      `/api/cache-heartbeats?${qs.toString()}`,
      token,
    );
    return data.heartbeats ?? [];
  },

  async nodes(token: string, activity = false): Promise<RawNode[]> {
    const data = await get<{ nodes: RawNode[] }>(`/api/nodes${activity ? "?activity=true" : ""}`, token, activity ? AbortSignal.timeout(15000) : undefined);
    return data.nodes ?? [];
  },

  async tasks(token: string, limit = 50): Promise<RawTask[]> {
    const data = await get<{ tasks: RawTask[] }>(
      `/api/tasks?limit=${limit}`,
      token,
    );
    return data.tasks ?? [];
  },

  /** Sectioned tasks (Move G′): backend-bucketed supervised lifecycle. */
  async taskSections(
    token: string,
    limit = 50,
  ): Promise<RawTaskSectionsResponse> {
    return get<RawTaskSectionsResponse>(
      `/api/tasks?limit=${limit}&sectioned=true`,
      token,
    );
  },

  /** Newest-first artifact summaries (UI-4 — results/<task>.json headers). */
  async artifacts(token: string, limit = 50): Promise<RawArtifactSummary[]> {
    const data = await get<{ artifacts: RawArtifactSummary[] }>(
      `/api/artifacts?limit=${limit}`,
      token,
    );
    return data.artifacts ?? [];
  },

  /** One artifact's header + its normalized changed files (UI-4). */
  async artifact(
    token: string,
    taskId: string,
  ): Promise<RawArtifactDetailResponse> {
    return get<RawArtifactDetailResponse>(
      `/api/artifacts/${encodeURIComponent(taskId)}`,
      token,
    );
  },

  /**
   * The session's real conversation, reconstructed server-side from on-disk
   * artifacts + summary (control_api.api_session_messages). Each turn = user
   * instruction → assistant result, oldest→newest. This is the source the
   * timeline was missing — without it a Telegram-started session looked empty.
   */
  async sessionMessages(
    token: string,
    sessionId: string,
    limit = 1000,
  ): Promise<RawTranscriptTurn[]> {
    const data = await get<{ messages: RawTranscriptTurn[] }>(
      `/api/sessions/${encodeURIComponent(sessionId)}/messages?limit=${limit}`,
      token,
    );
    return data.messages ?? [];
  },

  /**
   * LLM turn observability for a session (Feature #37). One row per agent turn
   * from the llm_turns projection, newest-first. `metrics` carries the token
   * accounting that also powers the context-usage display (Feature #35).
   * Returns [] when telemetry is unavailable (no TelemetryStore / empty DB).
   */
  async turns(token: string, sessionId: string, limit = 50): Promise<RawTurn[]> {
    const data = await get<{ turns: RawTurn[] }>(
      `/api/turns?session_id=${encodeURIComponent(sessionId)}&limit=${limit}`,
      token,
    );
    return data.turns ?? [];
  },

  /** Per-session token totals + approximate USD cost (GET /api/sessions/{id}/usage). */
  async sessionUsage(token: string, sessionId: string): Promise<RawSessionUsage> {
    return get<RawSessionUsage>(
      `/api/sessions/${encodeURIComponent(sessionId)}/usage`,
      token,
    );
  },

  /** Durable session-owned execution timeline, distinct from live events. */
  async sessionTimeline(
    token: string,
    sessionId: string,
    limit = 50,
    cursor?: string | null,
  ): Promise<RawSessionTimelineResponse> {
    const qs = new URLSearchParams({ limit: String(limit) });
    if (cursor) qs.set("cursor", cursor);
    return get<RawSessionTimelineResponse>(
      `/api/sessions/${encodeURIComponent(sessionId)}/timeline?${qs.toString()}`,
      token,
    );
  },

  /** Live event tail (poll). Pass the returned offset back as `since`. */
  async events(token: string, since = 0, limit = 100): Promise<RawEventsResponse> {
    return get<RawEventsResponse>(
      `/api/events?since=${since}&limit=${limit}`,
      token,
    );
  },

  /** Unauthenticated health probe (control_api /health). */
  async health(): Promise<boolean> {
    try {
      const res = await fetch(`/health`);
      return res.ok;
    } catch {
      return false;
    }
  },

  // ── write surface (UI-2 / Move F) ────────────────────────────────────────

  /**
   * Submit an instruction. With `sessionId` it mirrors the Telegram session path
   * (session → BUSY, source=web_session); otherwise a one-off (source=web_oneoff).
   * Idempotency-keyed: a retry with the same key returns the original task_id.
   */
  async submitInstruction(
    token: string,
    args: {
      description: string;
      sessionId?: string;
      cwd?: string;
      targetFiles?: string[];
      uploadAttachments?: { path: string; stagedFile?: StagedFile }[];
      /** [Session-fork] Verbatim digest of the marked messages carried over from a
       *  forked source session — injected once as reference-only prior context on
       *  this (the new session's first) turn. Omit on every normal turn. */
      continueInline?: string;
      /** [Session-fork] Case the forked session belongs to; joins this turn to it. */
      caseId?: string;
    },
    idempotencyKey: string,
  ): Promise<InstructionResponse> {
    return post<InstructionResponse>(
      `/api/instructions`,
      token,
      {
        description: args.description,
        session_id: args.sessionId ?? null,
        cwd: args.cwd ?? null,
        target_files: args.targetFiles ?? null,
        upload_attachments:
          args.uploadAttachments?.map((a) => ({
            path: a.path,
            staged_file: a.stagedFile ?? null,
          })) ?? null,
        continue_inline: args.continueInline ?? null,
        case_id: args.caseId ?? null,
      },
      idempotencyKey,
    );
  },

  /** Stop the session's in-flight task (control_api.api_stop_session). */
  async stopSession(
    token: string,
    sessionId: string,
  ): Promise<{ ok: boolean; cancelled: boolean; task_id: string | null }> {
    return post(`/api/sessions/${encodeURIComponent(sessionId)}/stop`, token, {}, undefined, AbortSignal.timeout(15000));
  },

  /** Close a session (control_api.api_close_session). */
  async closeSession(token: string, sessionId: string): Promise<CommandEnvelope> {
    return post<CommandEnvelope>(
      `/api/sessions/${encodeURIComponent(sessionId)}/close`,
      token,
      {},
    );
  },

  /** Restore a closed session (control_api.api_restore_session). */
  async restoreSession(token: string, sessionId: string): Promise<CommandEnvelope> {
    return post<CommandEnvelope>(
      `/api/sessions/${encodeURIComponent(sessionId)}/restore`,
      token,
      {},
    );
  },

  async updateNavigationMetadata(
    token: string,
    sessionId: string,
    change: { action: "rename"; title: string | null } | { action: "regenerate" },
  ): Promise<{ ok: boolean }> {
    return post(`/api/sessions/${encodeURIComponent(sessionId)}/navigation-metadata`, token, change);
  },

  /** Mark/unmark a session as intentionally kept, with a searchable note. */
  async keepSession(
    token: string,
    sessionId: string,
    keepPinned: boolean,
    keepNote: string,
  ): Promise<CommandEnvelope> {
    return post<CommandEnvelope>(
      `/api/sessions/${encodeURIComponent(sessionId)}/keep`,
      token,
      { keep_pinned: keepPinned, keep_note: keepNote },
      newIdempotencyKey(),
    );
  },

  /** Pending approval queue (Move H). status="" lists all. */
  async approvals(token: string, status = "pending"): Promise<RawApproval[]> {
    const data = await get<{ approvals: RawApproval[] }>(
      `/api/approvals?status=${encodeURIComponent(status)}`,
      token,
    );
    return data.approvals ?? [];
  },

  /** Resolve a pending approval (control_api.api_resolve_approval). */
  async resolveApproval(
    token: string,
    approvalId: string,
    decision: "approved" | "rejected",
    idempotencyKey: string,
  ): Promise<{ ok: boolean; approval: RawApproval | null }> {
    return post(
      `/api/approvals/${encodeURIComponent(approvalId)}/resolve`,
      token,
      { decision },
      idempotencyKey,
    );
  },

  /** Create a web-origin session (control_api.api_create_session).
   *  `roleBoot: "worker"` boots the session with the canonical Worker role
   *  profile; omit it for a bare (tier-0) session. */
  async createSession(
    token: string,
    args: {
      backend: string;
      repoPath: string;
      model?: string;
      nodeId?: string;
      roleBoot?: string;
      /** [Session-fork] Source session id when this create is a fork — stamps
       *  session→session lineage. A fork is just an ordinary create with this set. */
      continuedFrom?: string;
    },
    idempotencyKey: string,
  ): Promise<CommandEnvelope> {
    return post<CommandEnvelope>(
      `/api/sessions`,
      token,
      {
        backend: args.backend,
        repo_path: args.repoPath,
        model: args.model ?? null,
        node_id: args.nodeId ?? null,
        role_boot: args.roleBoot ?? null,
        continued_from: args.continuedFrom ?? null,
      },
      idempotencyKey,
    );
  },

  /** Invoke the autonomous Manager loop (control_api.api_manager → POST /api/manager).
   *  Boots a Case-owning Manager session with the Manager role profile and delivers
   *  `objective` as its first assignment; the Manager then self-orients from the
   *  project CLAUDE.md and drives workers. Returns {ok, session_id, case_id, task_id}. */
  async invokeManager(
    token: string,
    args: {
      objective: string;
      repoPath: string;
      backend?: string;
      model?: string;
      completionCriteria?: string;
      nodeId?: string;
      /** [Manager-fork] Source session id — stamps session→session lineage on the
       *  Manager session (orthogonal to its role; no context carry by itself). */
      continuedFrom?: string;
      /** [Manager-fork] Marked-message digest injected once as a fenced,
       *  reference-only <prior_context> block on the Manager's FIRST assignment turn
       *  (delivered server-side by invoke_manager — not deferred to a Composer send). */
      continueInline?: string;
      /** [Manager-fork] Prior task_id; gateway builds the prior-context server-side. */
      continues?: string;
    },
    idempotencyKey: string,
  ): Promise<{ ok: boolean; reason?: string; session_id?: string; case_id?: string; task_id?: string }> {
    return post(
      `/api/manager`,
      token,
      {
        objective: args.objective,
        repo_path: args.repoPath,
        backend: args.backend ?? "claude",
        model: args.model ?? null,
        completion_criteria: args.completionCriteria ?? null,
        node_id: args.nodeId ?? null,
        continued_from: args.continuedFrom ?? null,
        continue_inline: args.continueInline ?? null,
        continues: args.continues ?? null,
      },
      idempotencyKey,
    );
  },

  // ── parity endpoints (Telegram feature port) ─────────────────────────────

  /** GET /api/projects — discoverable repos for a node (local filesystem scan or DB). */
  async projects(token: string, nodeId = "__local__"): Promise<RawProject[]> {
    const data = await get<{ projects: RawProject[] }>(
      `/api/projects?node_id=${encodeURIComponent(nodeId)}`,
      token,
    );
    return data.projects ?? [];
  },

  /** GET /api/models — model catalog advertised by the target node. */
  async models(token: string, backend: string, nodeId = "__local__"): Promise<RawModelOption[]> {
    const data = await get<{ backend: string; models: RawModelOption[] }>(
      `/api/models?backend=${encodeURIComponent(backend)}&node_id=${encodeURIComponent(nodeId)}`,
      token,
    );
    return data.models ?? [];
  },

  /** POST /api/sessions/{id}/upload — multipart file upload to session's uploads/ dir. */
  async uploadFile(
    token: string,
    sessionId: string,
    file: File,
    signal?: AbortSignal,
  ): Promise<RawUploadResult> {
    const fd = new FormData();
    fd.append("file", file);
    const res = await fetch(`/api/sessions/${encodeURIComponent(sessionId)}/upload`, {
      signal,
      method: "POST",
      headers: { Authorization: `Bearer ${token}` },
      body: fd,
    });
    const data = await res.json().catch(() => ({}) as Record<string, unknown>);
    if (!res.ok) {
      // Structured envelope: detail = { ok: false, reason, detail? } (legacy: bare string).
      const inner = (data as { detail?: unknown }).detail;
      const message =
        inner && typeof inner === "object"
          ? ((inner as { detail?: string; reason?: string }).detail ??
            (inner as { reason?: string }).reason)
          : inner;
      throw new ApiError(res.status, String(message ?? `${res.status} ${res.statusText}`));
    }
    return data as RawUploadResult;
  },

  /** GET /api/uploads/{file_id} — a file sent with a message, while the gateway keeps it. */
  async upload(token: string, fileId: string): Promise<Blob> {
    const res = await fetch(`/api/uploads/${encodeURIComponent(fileId)}`, {
      headers: { Authorization: `Bearer ${token}` },
    });
    if (!res.ok) throw new ApiError(res.status, `${res.status} ${res.statusText}`);
    return res.blob();
  },

  /** POST /api/sessions/{id}/compact — collapse Claude context window. */
  async compactSession(
    token: string,
    sessionId: string,
  ): Promise<{ ok: boolean; output: string; errors: string[] }> {
    return post(
      `/api/sessions/${encodeURIComponent(sessionId)}/compact`,
      token,
      {},
    );
  },

  /** POST /api/sessions/{id}/model — set model for a session. */
  async setModel(token: string, sessionId: string, model: string | null): Promise<CommandEnvelope> {
    return post<CommandEnvelope>(
      `/api/sessions/${encodeURIComponent(sessionId)}/model`,
      token,
      { model },
    );
  },

  /** POST /api/sessions/{id}/effort — set persistent thinking effort. */
  async setEffort(token: string, sessionId: string, effort: string | null): Promise<CommandEnvelope> {
    return post<CommandEnvelope>(
      `/api/sessions/${encodeURIComponent(sessionId)}/effort`,
      token,
      { effort },
      newIdempotencyKey(),
    );
  },

  /** POST /api/sessions/{id}/inspect — run a repo inspection op routed to the owning node. */
  async inspectSession(
    token: string,
    sessionId: string,
    op: string,
    params: Record<string, unknown> = {},
  ): Promise<unknown> {
    return post(
      `/api/sessions/${encodeURIComponent(sessionId)}/inspect`,
      token,
      { op, ...params },
    );
  },

  async enableCacheHeartbeat(
    token: string,
    sessionId: string,
    body: { reason: string; duration_sec?: number; max_beats?: number },
  ): Promise<{ ok: boolean; heartbeat: RawCacheHeartbeat }> {
    return post(
      `/api/sessions/${encodeURIComponent(sessionId)}/cache-heartbeat`,
      token,
      body,
    );
  },

  async stopCacheHeartbeat(
    token: string,
    sessionId: string,
  ): Promise<{ ok: boolean; stopped: number }> {
    return del(
      `/api/sessions/${encodeURIComponent(sessionId)}/cache-heartbeat`,
      token,
    );
  },

  /** GET /api/jobs — watched jobs: running + recent. */
  async jobs(
    token: string,
    limit = 20,
    sessionId?: string,
    ownership?: "all" | "unowned",
  ): Promise<{ running: RawJob[]; recent: RawJob[] }> {
    const qs = new URLSearchParams({ limit: String(limit) });
    if (sessionId) qs.set("session_id", sessionId);
    else if (ownership) qs.set("ownership", ownership);
    return get(`/api/jobs?${qs.toString()}`, token);
  },

  /** POST /api/jobs/{id}/cancel — ask the worker to stop a watched job. */
  async cancelJob(
    token: string,
    jobId: string,
  ): Promise<{ job_id: string; status: string; cancel_requested: boolean }> {
    return post(`/api/jobs/${encodeURIComponent(jobId)}/cancel`, token, {}, undefined, AbortSignal.timeout(15000));
  },

  async meshHealth(token: string, limit = 24): Promise<RawMeshHealthResponse> {
    return get(`/api/mesh/health?limit=${limit}`, token);
  },

  /** GET /api/quota-windows — observe-only provider quota windows. */
  async quotaWindows(token: string): Promise<RawQuotaWindowsResponse> {
    return get<RawQuotaWindowsResponse>(`/api/quota-windows`, token, AbortSignal.timeout(15000));
  },

  /** GET /api/quota-config — per-provider quota policy and pre-warm state. */
  async quotaConfig(token: string): Promise<RawQuotaConfig> {
    return get<RawQuotaConfig>(`/api/quota-config`, token, AbortSignal.timeout(15000));
  },

  /** PUT /api/quota-config/{provider} — refused (409) if the revision moved. */
  async setQuotaConfig(token: string, provider: string, body: { expected_revision: number; policy: RawQuotaPolicy }): Promise<unknown> {
    return post(`/api/quota-config/${encodeURIComponent(provider)}`, token, body, undefined, AbortSignal.timeout(15000), "PUT");
  },

  // ── Work / Case read model (A27) — read-only ─────────────────────────────

  /** GET /api/work — case summaries + attention bucket tallies (newest first). */
  async work(
    token: string,
    opts: { bucket?: RawWorkBucket; limit?: number } = {},
  ): Promise<RawWorkListResponse> {
    const qs = new URLSearchParams({ limit: String(opts.limit ?? 50) });
    if (opts.bucket) qs.set("bucket", opts.bucket);
    return get<RawWorkListResponse>(`/api/work?${qs.toString()}`, token);
  },

  /** GET /api/work/{id} — one case: summary + ledger + parent/children. */
  async workDetail(token: string, flowRunId: string, after = "0", signal?: AbortSignal): Promise<RawCaseDetailResponse> {
    const query = new URLSearchParams({ link_after: after });
    return get<RawCaseDetailResponse>(
      `/api/work/${encodeURIComponent(flowRunId)}?${query}`,
      token,
      readSignal(signal),
    );
  },

  /** GET /api/work/{id}/timeline — append-only audit events + evidence pointers. */
  async workTimeline(
    token: string,
    flowRunId: string,
    limit = 500,
    signal?: AbortSignal,
  ): Promise<RawCaseTimelineResponse> {
    return get<RawCaseTimelineResponse>(
      `/api/work/${encodeURIComponent(flowRunId)}/timeline?limit=${limit}`,
      token,
      readSignal(signal),
    );
  },

  /** GET /api/work/{id}/graph — compact parent/self/children lineage graph. */
  async workGraph(token: string, flowRunId: string): Promise<RawCaseGraphResponse> {
    return get<RawCaseGraphResponse>(
      `/api/work/${encodeURIComponent(flowRunId)}/graph`,
      token,
    );
  },

  /** GET /api/work/{id}/roster — the live roster: sessions (manager/workers) with
   *  tokens/turns + the watch_job scripts they own (running/orphaned/agent-spawn). */
  async workRoster(token: string, flowRunId: string, sessionAfter = "0", jobBefore?: string, signal?: AbortSignal): Promise<RawCaseRosterResponse> {
    const query = new URLSearchParams({ session_after: sessionAfter });
    if (jobBefore) query.set("job_before", jobBefore);
    return get<RawCaseRosterResponse>(
      `/api/work/${encodeURIComponent(flowRunId)}/roster?${query}`,
      token,
      readSignal(signal),
    );
  },

  /**
   * GET /api/work/affiliations/sessions — the whole-substrate session→case
   * affiliation index (one authoritative JOIN; no per-case fanout, no cap). Used
   * by the Sessions surface to label a session's case role. A session absent from
   * the response is standalone (never inferred).
   */
  async workAffiliations(token: string): Promise<RawCompactSessionAffiliationsResponse> {
    return get<RawCompactSessionAffiliationsResponse>(
      "/api/work/affiliations/sessions?format=compact",
      token,
      AbortSignal.timeout(15000),
    );
  },

  /** GET /api/cases/{id}/resume-state — is this Case quota-paused, when does the
   *  window reopen, what would resuming cost, and is a decision already pending. */
  async caseResumeState(token: string, caseId: string): Promise<RawCaseResumeState> {
    return get<RawCaseResumeState>(
      `/api/cases/${encodeURIComponent(caseId)}/resume-state`,
      token,
    );
  },

  /** POST /api/cases/{id}/resume — resume the Case NOW. A continuation, never a
   *  fork: same Case, same objective. Server-side single-flight, so this and the
   *  automatic quota-restore path can never start two Managers. */
  async resumeCase(
    token: string,
    caseId: string,
    opts: { mode?: string } = {},
  ): Promise<RawCaseResumeResponse> {
    return post<RawCaseResumeResponse>(
      `/api/cases/${encodeURIComponent(caseId)}/resume`,
      token,
      { mode: opts.mode ?? null },
    );
  },

  /** POST /api/cases/orphans/sweep — dry-run or block open Cases whose Manager
   *  session is gone/inactive. Blocking uses the backend interrupt path, not close. */
  async sweepCaseOrphans(
    token: string,
    opts: { dryRun?: boolean; limit?: number; reason?: string } = {},
  ): Promise<RawCaseOrphanSweepResponse> {
    return post<RawCaseOrphanSweepResponse>(
      "/api/cases/orphans/sweep",
      token,
      {
        dry_run: Boolean(opts.dryRun),
        limit: opts.limit ?? 200,
        reason: opts.reason ?? "manager_session_unavailable",
      },
    );
  },

  /** POST /api/cases/{id}/state — operator state control for non-terminal Cases. */
  async setCaseState(
    token: string,
    flowRunId: string,
    opts: { state: "open" | "blocked"; reason?: string },
  ): Promise<{ ok: boolean; changed?: boolean; status: string; reason?: string }> {
    return post(
      `/api/cases/${encodeURIComponent(flowRunId)}/state`,
      token,
      {
        state: opts.state,
        reason: opts.reason ?? "operator_state_change",
      },
    );
  },

  /** POST /api/cases/{id}/operator-close — explicit non-success cancellation of a stale Case. */
  async closeCaseManually(
    token: string,
    flowRunId: string,
    opts: { reason?: string } = {},
  ): Promise<{ ok: boolean; closed: boolean; reason: string | null }> {
    return post(
      `/api/cases/${encodeURIComponent(flowRunId)}/operator-close`,
      token,
      {
        reason: opts.reason ?? "operator_manual_cancel",
        waive_completion_criteria: true,
      },
    );
  },

  // ── web push (#21) ───────────────────────────────────────────────────────

  /** GET /api/push/status — is push available + the public VAPID key to subscribe. */
  async pushStatus(
    token: string,
  ): Promise<{
    available: boolean;
    reason: string | null;
    vapid_public_key: string;
    missing_env?: string[];
  }> {
    return get(`/api/push/status`, token);
  },

  /** POST /api/push/subscribe — register a browser PushSubscription (idempotent). */
  async pushSubscribe(
    token: string,
    subscription: PushSubscriptionJSON,
    label?: string,
  ): Promise<{ ok: boolean }> {
    return post(`/api/push/subscribe`, token, {
      endpoint: subscription.endpoint,
      keys: subscription.keys,
      label: label ?? null,
    });
  },

  /** POST /api/push/unsubscribe — disable a subscription by endpoint. */
  async pushUnsubscribe(token: string, endpoint: string): Promise<{ ok: boolean }> {
    return post(`/api/push/unsubscribe`, token, { endpoint });
  },

  // ── backend account + usage (#30/#33) ────────────────────────────────────

  /** GET /api/backends/usage — honest per-backend account/usage facts. */
  async backendsUsage(token: string): Promise<BackendUsageResponse> {
    return get<BackendUsageResponse>(`/api/backends/usage`, token);
  },

  // ── A65 cost monitoring ──────────────────────────────────────────────────

  /**
   * GET /api/cost/explorer — token + USD breakdown along one dimension
   * (project|backend|model|role|case|session), optionally day-bucketed, filtered
   * by time window + project. `dimension` is validated server-side (422 on an
   * unknown value). The payload's totals carry an honest coverage %.
   */
  async costExplorer(
    token: string,
    opts: {
      dimension?: string;
      granularity?: "day" | "none";
      from?: string;
      to?: string;
      repoPath?: string;
      limit?: number;
    } = {},
    signal?: AbortSignal,
  ): Promise<RawCostExplorerResponse> {
    const qs = new URLSearchParams({
      dimension: opts.dimension ?? "project",
      granularity: opts.granularity ?? "day",
      limit: String(opts.limit ?? 100),
    });
    if (opts.from) qs.set("from", opts.from);
    if (opts.to) qs.set("to", opts.to);
    if (opts.repoPath) qs.set("repo_path", opts.repoPath);
    return get<RawCostExplorerResponse>(`/api/cost/explorer?${qs.toString()}`, token, readSignal(signal));
  },

  /**
   * GET /api/cost/top — sessions ranked by USD (default) or raw tokens within the
   * window. Each row carries its dominant models + coverage so an unpriced burner
   * is visible.
   */
  async costTop(
    token: string,
    opts: {
      by?: "usd" | "tokens";
      from?: string;
      to?: string;
      repoPath?: string;
      limit?: number;
    } = {},
    signal?: AbortSignal,
  ): Promise<RawCostTopResponse> {
    const qs = new URLSearchParams({
      by: opts.by ?? "usd",
      limit: String(opts.limit ?? 10),
    });
    if (opts.from) qs.set("from", opts.from);
    if (opts.to) qs.set("to", opts.to);
    if (opts.repoPath) qs.set("repo_path", opts.repoPath);
    return get<RawCostTopResponse>(`/api/cost/top?${qs.toString()}`, token, readSignal(signal));
  },

  /** GET /api/cost/projects — distinct projects with usage, ordered by size (the
   *  Cost-tab project-filter dropdown fuel). */
  async costProjects(
    token: string,
    opts: { from?: string; to?: string; limit?: number } = {},
    signal?: AbortSignal,
  ): Promise<RawCostProjectsResponse> {
    const qs = new URLSearchParams({ limit: String(opts.limit ?? 200) });
    if (opts.from) qs.set("from", opts.from);
    if (opts.to) qs.set("to", opts.to);
    return get<RawCostProjectsResponse>(`/api/cost/projects?${qs.toString()}`, token, readSignal(signal));
  },

  /** GET /api/cases/{id}/usage — one case's manager/workers cost split (404 on an
   *  unknown case). */
  async caseUsage(token: string, flowRunId: string, signal?: AbortSignal): Promise<RawCaseUsageResponse> {
    return get<RawCaseUsageResponse>(
      `/api/cases/${encodeURIComponent(flowRunId)}/usage`,
      token,
      readSignal(signal),
    );
  },

  /** GET /api/cost/alerts — budget/burn-rate alerts (billable-USD only).
   *  Read-only; fires only when a budget knob is set. */
  async costAlerts(token: string, signal?: AbortSignal): Promise<RawCostAlertsResponse> {
    return get<RawCostAlertsResponse>(`/api/cost/alerts`, token, readSignal(signal));
  },

  /** GET /api/system-alerts — recent gateway-liveness outages recorded by the
   *  external healthcheck probe (see ~/scripts/aiteam-healthcheck.sh). */
  async systemAlerts(token: string): Promise<RawSystemAlertsResponse> {
    return get<RawSystemAlertsResponse>(`/api/system-alerts`, token);
  },

  /** GET /api/metrics/health — ok/warn/bad + cause (disk, memory, event loop, …). */
  async hostHealth(token: string): Promise<RawHostHealth> {
    return get<RawHostHealth>(`/api/metrics/health`, token);
  },
};

export interface BackendUsageRow {
  backend: string;
  configured_model: string | null;
  observed_models: string[];
  recent_usage: Record<string, number> | null;
  model_usage: {
    model: string | null;
    recent_usage: Record<string, number> | null;
    recent_turn_count: number;
    usage_aggregation: string;
  }[];
  recent_turn_count: number;
  /** How recent_usage was aggregated: "sum" (additive) or "peak" (cumulative
   *  counters, e.g. Codex context size — max observed, not a running total). */
  usage_aggregation?: string;
  account_identity: string | null;
  account_identity_reason: string | null;
  daily_limit: number | null;
  weekly_limit: number | null;
  limit_reset_at: string | null;
  limit_reason: string | null;
  usage_coverage: string;
}

export interface BackendUsageResponse {
  telemetry_available: boolean;
  backends: BackendUsageRow[];
  limits_source: string | null;
  limits_reason: string | null;
}
