/**
 * Raw backend payload shapes — EXACTLY as `src/control/control_api.py` returns
 * them. These are the snake_case rows that must NOT leak into components
 * (spec §11.1); the adapters in this directory translate them into ../domain.
 *
 * Verified against control_api.py + core/view_models.py + control/db.py
 * (2026-06-22). If the backend shape changes, change it HERE and in the adapter,
 * never in components.
 */

// GET /api/sessions. Degraded rows remain available for recovery, but cannot
// establish the complete current inventory (including when the array is empty).
export interface RawSessionListResponse {
  sessions: RawSessionView[];
  read_state?: "fallback" | "partial";
}
/** GET /api/sessions/search — sections and order are decided by the server. */
export type SessionSection = "active" | "waiting" | "kept" | "idle" | "closed";
export interface RawSessionFacet {
  name: string;
  count: number;
}
export interface RawSessionSearchResponse {
  sessions: (RawSessionView & { section: SessionSection })[];
  /** Sessions that match the text, project, backend AND the selected filters. */
  total: number;
  /** What each filter shows on its own, whatever else is selected. */
  counts: Record<"all" | SessionSection, number>;
  section_counts: Record<SessionSection, number>;
  projects: RawSessionFacet[];
  backends: RawSessionFacet[];
  next_cursor: string | null;
  /** Above zero while the server still reads older titles; repeat the request. */
  indexing: number;
}
// Shape = core.view_models.SessionView.to_dict() (asdict of the dataclass).
export interface RawSessionView {
  session_id: string;
  backend: string;
  repo_path: string;
  /** SessionStatus value: idle|busy|awaiting_input|error|cancelled|closed. */
  status: string;
  native_status?: {
    state: "working" | "idle" | "needs_input" | "unknown";
    observed_at: string | null;
    tool: string | null;
    background_jobs: number;
    background_labels: string[];
  };
  machine_id: string;
  /** Native session id the backend returned (resume key) — "" when not captured. */
  backend_session_id: string;
  /** backend_session_id, or the last-known native id after the session is closed
   *  (survives close via previous_backend_session_ids). Optional so older cached
   *  payloads without the field still parse. */
  last_backend_session_id?: string;
  model: string | null;
  effort: string | null;
  /** The backend's default model — shown when `model` is null. */
  default_model: string | null;
  /** The model that runs instead of a stored name the catalog lacks, else null.
   *  Optional so an older cached payload still parses. */
  model_replacement?: string | null;
  last_task_id: string;
  last_summary: string;
  navigation_metadata?: { title: string | null; summary: string | null; manual: boolean; editable: boolean; kind?: "fallback" | "missing" | null };
  last_files_modified: string[];
  needs_input: boolean; //  status == awaiting_input
  is_active: boolean; //    status not in {closed,error}; cancelled remains resumable
  origin_channel: string;
  origin_kind: string;
  updated_at: string;
  /** [Session-fork] Session this one continues (fork lineage), or null. Optional so
   *  an older cached payload without the field still parses; the adapter normalizes
   *  a missing value to null. */
  continued_from?: string | null;
  /** Operator keep marker. Optional for older cached payloads. */
  keep_pinned?: boolean;
  /** Operator note explaining why the session is kept. Optional for older payloads. */
  keep_note?: string;
  /** How records name this session's agent, e.g. brisk-otter. */
  agent_name?: string;
  /** [A83] Derived, non-authoritative secondary reason refining `status`
   *  (backend core.session_reason.SessionReason.to_dict()). null/absent ⇒ no
   *  reason (BUSY, terminal, or db unavailable). Optional so older cached
   *  payloads without the field still parse. */
  reason?: RawSessionReason | null;
  /** [A82 Stage 6] Ledger-derived managed turn-queue overlay of an ENROLLED
   *  session (core.view_models.SessionTurnQueueState). null/absent ⇒ not
   *  enrolled (legacy status semantics apply). */
  turn_queue?: RawSessionTurnQueue | null;
  /** [quota-resume] Role of this session in its affiliated Case, or null for
   *  standalone sessions. Values: "manager" | "worker" | null. */
  case_role?: string | null;
  /** [quota-resume] Case ID this session is currently affiliated with, or null. */
  current_case_id?: string | null;
}

// [A82 Stage 6] Queue overlay: waiting count + the ledger's active slot holder.
// Queued work is NOT busy — only `active_status` means a turn is in flight.
export interface RawSessionTurnQueue {
  queued: number;
  active_turn_id: string | null;
  active_status: string | null;
  paused: boolean;
  hold: string | null;
}

// [A83] Shape of SessionReason.to_dict(): {kind, confidence, detail}.
export interface RawSessionReason {
  /** Vocabulary (spec §4): paused_quota | paused_retry | waiting_workers |
   *  waiting_job | open_case_idle | work_in_flight | idle | node_offline. */
  kind: string;
  /** "high" | "medium" — medium marks absence-based inferences. */
  confidence: string;
  /** Bounded presentational detail (e.g. a node id), or null. */
  detail?: string | null;
}

// GET /api/sessions/{id}/usage → per-session token totals + approx USD cost.
export interface RawSessionUsage {
  provider_cost?: { usd: number | null; priced_turns: number; turns: number; coverage: "complete" | "partial" };
  session_id: string;
  usage_state?: "pending" | "partial" | "recorded" | "unavailable";
  usage_reason?: "in_flight" | "incomplete_coverage" | "no_counters" | null;
  model: string | null;
  tokens: {
    input: number;
    output: number;
    cache_read: number;
    cache_creation: number;
    total: number;
  };
  cost: {
    known: boolean;
    model_priced: string | null;
    reason: string | null;
    currency: string;
    usd_total: number | null;
    usd_input: number | null;
    usd_output: number | null;
    usd_cache_write: number | null;
    usd_cache_read: number | null;
  };
}

export interface RawCacheHeartbeatOwner {
  id: string;
  heartbeat_id: string;
  session_id: string;
  reason: string;
  owner_type: string;
  owner_id: string;
  status: string;
  expected_runtime_sec: number | null;
  started_at: string;
  expires_at: string | null;
  stop_reason: string | null;
  created_at: string;
  updated_at: string;
}

export interface RawCacheHeartbeat {
  id: string;
  session_id: string;
  status: string;
  ttl_sec: number;
  interval_sec: number;
  next_due_at: string | null;
  expires_at: string | null;
  beat_count: number;
  max_beats: number;
  hard_max_beats: number;
  last_beat_task_id: string | null;
  last_cache_touch_at: string | null;
  last_cache_read_tokens: number | null;
  last_cache_creation_tokens: number | null;
  circuit_reason: string | null;
  created_at: string;
  updated_at: string;
  owners?: RawCacheHeartbeatOwner[];
}

// GET /api/nodes → { nodes: RawNode[] }
// db.list_nodes() rows + dashboard._annotate_node_liveness() derived fields.
// NOTE: trust `live` + `heartbeat_age_sec` (derived per-request), NOT `status`
// (a stale column another process owns) — gap-doc §2.

/** One active task as reported in a worker's live_state heartbeat payload. */
export interface RawLiveStateTask {
  task_id: string;
  backend: string;
  /** Mesh action: run_oneoff | run_session | create_session | resume_session | compact_session | cancel */
  action: string;
  /** Execution phase (optional — worker schema v2+). */
  phase?: string;
  /** ISO timestamp when the task started on this worker; null when not captured. */
  started_at: string | null;
}

/** Worker live_state snapshot — sent every ~30 s via heartbeat. */
export interface RawLiveState {
  slots_used?: number;
  slots_total?: number;
  /** Task IDs currently executing (summary list). */
  active_tasks?: string[];
  /** Rich per-task metadata (superset of active_tasks). */
  active_task_details?: RawLiveStateTask[];
  canary?: boolean;
  incarnation_id?: string;
  /** Schema version for forward-compat. */
  v?: number;
}

export interface RawNodeActivity {
  counts: Record<"running" | "queued" | "waiting" | "failed" | "idle", number>;
  sessions: { session_id: string; backend: string; state: "running" | "queued" | "waiting" | "failed" | "idle"; summary: string; repo_path: string }[];
}

export interface RawNode {
  node_id: string;
  tailscale_ip: string;
  api_port: number;
  /** JSON-encoded array string OR already-parsed — see adapter (defensive). */
  backends: string | string[];
  max_concurrent: number;
  /** stale column — DO NOT use for liveness; here only for completeness. */
  status: string;
  last_heartbeat: string;
  registered_at: string;
  updated_at: string;
  // ── derived by dashboard._annotate_node_liveness ──
  live: boolean;
  heartbeat_age_sec: number | null;
  // ── live_state: worker heartbeat snapshot (already present in API response) ──
  live_state?: RawLiveState | null;
  live_state_updated_at?: string | null;
  activity?: RawNodeActivity | null;
}

// GET /api/tasks → { tasks: RawTask[] }
// db.list_tasks() = `SELECT * FROM mesh_tasks`. PK column is `id` (the dashboard
// JS reads `task_id||id`); mesh status set: pending|claimed|completed|failed|
// failed_node_offline (NOT the 4-state TaskStatus enum).
export interface RawTask {
  id: string;
  session_id: string | null;
  machine_id: string | null;
  backend: string;
  action: string; // create_session|resume_session|run_oneoff|cancel|compact_session
  payload: string; // JSON
  status: string; // mesh status
  claimed_by: string | null;
  claimed_at: string | null;
  completed_at: string | null;
  result: string | null; // JSON ExecutionResult
  error: string | null;
  artifact_path: string | null;
  parent_task_id: string | null;
  created_at: string;
  updated_at: string;
}

// GET /api/events?since=<offset> → RawEventsResponse
// observability.read_recent_events(): events carry a snake_case `event` name and
// correlation ids; `offset` is fed back as `since` to poll (no replay).
export interface RawEvent {
  /** snake_case operational event name, e.g. "task_received","mesh_dispatch". */
  event: string;
  timestamp: string;
  session_id?: string | null;
  task_id?: string | null;
  node_id?: string | null;
  /** any other operational fields ride along untyped. */
  [k: string]: unknown;
}

export interface RawEventsResponse {
  events: RawEvent[];
  /** byte offset to pass back as ?since= on the next poll. */
  offset: number;
}

// GET /api/tasks?sectioned=true → RawTaskSectionsResponse (Move G′).
// Each task is a RawTask + the backend-derived supervised lifecycle fields
// (control_api.task_lifecycle): `ui_state` (the canonical UI TaskState) and
// `section` (which bucket it belongs to). The backend owns the overlay (a task's
// owning-session status overlaid on the mesh status), so the client trusts these.
export interface RawSectionedTask extends RawTask {
  /** Canonical UI TaskState (matches domain/status TaskState). */
  ui_state: string;
  /** attention | running | queued | failed | recent. */
  section: string;
}

export interface RawTaskSectionsResponse {
  sections: {
    attention: RawSectionedTask[];
    running: RawSectionedTask[];
    queued: RawSectionedTask[];
    failed: RawSectionedTask[];
    recent: RawSectionedTask[];
  };
}

// GET /api/artifacts → { artifacts: RawArtifactSummary[] } (UI-4).
// src.control.artifacts.list_artifacts() — newest-first shallow headers over the
// on-disk results/<task_id>.json files. Per-file detail is on the {task_id} route.
export interface RawArtifactSummary {
  task_id: string;
  artifact_path: string;
  success: boolean;
  /** Free-form artifact timestamp string (not always ISO). */
  timestamp: string;
  file_count: number;
  files_modified: string[];
  has_changes: boolean;
  session_id: string | null;
  parent_task_id: string | null;
}

// GET /api/sessions/{id}/messages → { messages: RawTranscriptTurn[] }.
// src.control.transcript.get_transcript() — one turn per session task_history
// entry (FULL user_message → result_summary), oldest→newest. `result` is "" when
// there genuinely was no output, or an honest "(no output — …)" / "(task failed
// …)" note on a failed turn (never fabricated).
export interface RawTokenUsage {
  input_tokens?: number;
  cached_input_tokens?: number;
  output_tokens?: number;
  reasoning_output_tokens?: number;
}

export interface RawTranscriptTurn {
  task_id: string;
  kind?: "system_notice";
  /** Back-compat single timestamp (completion-preferred). */
  timestamp: string;
  /** When the turn started (~when the user sent the message). Falls back to `timestamp`. */
  started_at?: string;
  /** When the reply landed (start + time spent working). Falls back to `timestamp`. */
  completed_at?: string;
  success: boolean;
  /** [A82 Stage 6] Ledger status (pending/running/completed/…). Waiting
   *  (`queued`) and `withdrawn` managed turns are never in the transcript. */
  status?: string;
  instruction: string;
  /** Stored copies of the files named in `instruction`; absent when there are none. */
  attachments?: StagedFile[];
  result: string;
  failure?: { message: string; has_reply: boolean };
  file_count: number;
  /** Token usage for the turn (codex turn.completed); null when not reported. */
  usage: RawTokenUsage | null;
}

// GET /api/artifacts/{task_id} → { artifact: RawArtifactDetail, files: RawRemoteFile[] }.
// src.control.artifacts.get_artifact() + to_remote_files(). Raw stdout/stderr are
// intentionally NOT surfaced here (UI-5 logs).
export interface RawArtifactDetail {
  task_id: string;
  success: boolean;
  timestamp: string;
  execution_time: number | null;
  errors: string[];
  files_modified: string[];
  /** Rich per-file shape when the artifact stored it; else null. */
  file_changes:
    | Array<{
        path: string;
        git_status?: string;
        change_type?: string;
        added_lines?: number | null;
        deleted_lines?: number | null;
      }>
    | null;
  session_id: string | null;
  parent_task_id: string | null;
}

// Normalized changed-file row (artifacts.to_remote_files()). `change` is already
// added|modified|deleted; line counts are null when the artifact didn't store them.
export interface RawRemoteFile {
  path: string;
  change: string; // added|modified|deleted
  added: number | null;
  deleted: number | null;
}

export interface RawArtifactDetailResponse {
  artifact: RawArtifactDetail;
  files: RawRemoteFile[];
}

// GET /api/projects?node_id=<id> → { projects: RawProject[] }
// _list_projects_for_node() in control_api.py. Local: filesystem scan. Remote: DB repos JSON.
export interface RawProject {
  name: string;
  path: string;
}

// GET /api/models?backend=<b> → { backend: string, models: RawModelOption[] }
// config/models.py BACKEND_MODELS catalog.
export interface RawModelOption {
  name: string;
  is_default: boolean;
  efforts?: string[];
}

/** A file the gateway holds until the session's worker fetches it. */
export interface StagedFile {
  file_id: string;
  filename: string;
}

// POST /api/sessions/{id}/upload (multipart) → RawUploadResult
export interface RawUploadResult {
  ok: boolean;
  filename: string;
  size: number;
  /** Relative to repo root: "uploads/<filename>" */
  path: string;
  /** local = saved only; pending_instruction = staged for next turn; attached = submitted with a turn */
  delivery?: "local" | "pending_instruction" | "attached";
  task_id?: string;
  instruction?: string;
  staged_file?: StagedFile;
}

// GET /api/jobs → { running: RawJob[], recent: RawJob[] }
// db.list_jobs() rows from mesh_jobs table.
export interface RawJob {
  id: string;
  session_id: string | null;
  node_id: string;
  label: string | null;
  status: string; // running | one of TERMINAL_JOB_STATUSES (lib/jobStatus)
  /** Set once somebody asked to stop the job; it still runs until its worker reports. */
  cancel_requested_at?: string | null;
  timeout_sec?: number | null;
  pid: number | null;
  pgid?: number | null;
  command?: string | null;
  cwd?: string | null;
  log_path?: string | null;
  tail?: string | null;
  started_at: string | null;
  started_epoch: number | null;
  finished_at: string | null;
  last_checked_at: string | null;
  last_probe_error: string | null;
  exit_code: number | null;
  notify: number | null;
  notify_agent: number | null;
  // 1 when session_id is set but matches no known session (registered against a
  // native/backend UUID instead of the gateway session id). Such a job has no
  // reachable session page, so it is surfaced in System > Jobs and labelled
  // honestly rather than silently dropped. Computed server-side (db.list_jobs).
  orphaned?: number | null;
  created_at: string;
  updated_at: string;
}

// GET /api/mesh/health -> current mesh snapshot, recent samples, reconcile spool.
export interface RawMeshHealthSample {
  id?: number;
  sampled_at: string;
  source: string;
  sessions_busy: number;
  tasks_pending: number;
  tasks_claimed: number;
  nodes_online: number;
  nodes_total: number;
  slots_used: number;
  slots_total: number;
  slots_available: number;
  active_tasks: number;
  stale_busy_sessions: number;
  nodes_with_live_state: number;
  nodes_without_live_state: number;
  stale_live_state_nodes: string[];
}

export interface RawMeshHealthCurrent {
  sessions_total?: number;
  sessions_busy?: number;
  tasks_pending?: number;
  tasks_stale_pending?: number;
  tasks_claimed?: number;
  tasks_completed?: number;
  tasks_failed?: number;
  nodes_online?: number;
  nodes_total?: number;
  schema_version?: number;
  mesh_load?: {
    slots_used?: number;
    slots_total?: number;
    slots_available?: number;
    active_tasks?: number;
    stale_busy_sessions?: number;
    nodes_with_live_state?: number;
    nodes_without_live_state?: number;
    stale_live_state_nodes?: string[];
  };
}

export interface RawMeshReconcileStatus {
  total: number;
  pending: number;
  reconciled: number;
  invalid: number;
  oldest_pending_at: string | null;
  latest_reconciled_at: string | null;
}

export interface RawMeshHealthResponse {
  current: RawMeshHealthCurrent;
  history: { recent: RawMeshHealthSample[] };
  reconcile: RawMeshReconcileStatus;
}

// GET /api/quota-windows -> observe-only provider quota status.
export interface RawQuotaAdapterStatus {
  provider: string;
  enabled: number;
  status: string;
  reason: string;
  adapter_version: string;
  schema_version: string;
  last_checked_at: string;
}

export interface RawQuotaBucket {
  provider: string;
  principal_hash: string;
  bucket_id: string;
  bucket_name: string;
  window_semantics: string;
  telemetry_quality: string;
  window_duration_seconds: number | null;
  first_seen_at: string;
  last_seen_at: string;
}

export interface RawQuotaSnapshot {
  snapshot_id: string;
  provider: string;
  principal_hash: string;
  bucket_id: string;
  observed_at: string;
  telemetry_quality: string;
  used_percent: number | null;
  reset_at: string | null;
  limit_reached: number | null;
  window_duration_seconds: number | null;
  raw_status: string;
  unavailable_reason: string;
  created_at: string;
}

export interface RawQuotaWindowState {
  provider: string;
  principal_hash: string;
  bucket_id: string;
  telemetry_state: string;
  telemetry_quality: string;
  window_semantics: string;
  classification_status: string;
  used_percent: number | null;
  observed_at: string | null;
  window_start_at: string | null;
  window_start_inferred_at: string | null;
  window_start_source: string;
  window_end_at: string | null;
  active_session_state: "true" | "false" | "unknown" | string;
  window_known: boolean;
  automation_ready: boolean;
  blockers: string[];
  observed_reset_count: number;
  current_reset_observed_since: string | null;
  last_reset_change_at: string | null;
  reset_boundary_evidence: Array<{
    reset_at: string;
    first_seen_at: string;
    last_seen_at: string;
    first_used_percent: number | null;
    last_used_percent: number | null;
  }>;
}

export interface RawCurrentCodexWindow {
  principal_hash: string;
  bucket_id: string;
  observed_at: string;
  expires_at: string;
  used_percent: number;
  window_duration_seconds: number;
  reset_at: string | null;
  limit_reached: boolean;
}

export interface RawQuotaWindowsResponse {
  codex_windows?: RawCurrentCodexWindow[];
  enabled: boolean;
  mode: "observe_only" | string;
  adapters: RawQuotaAdapterStatus[];
  buckets: RawQuotaBucket[];
  latest_snapshots: RawQuotaSnapshot[];
  window_states?: RawQuotaWindowState[];
}

// GET /api/quota-config. The policy carries more fields than listed here; they
// round-trip untouched because the PUT spreads the object that was read.
export interface RawQuotaPolicy {
  observation_enabled: boolean;
  prewarm_enabled: boolean;
  node_id: string;
  principal_hash: string;
  max_per_day: number;
  min_interval_sec: number;
  delay_after_reset_sec: number;
  model: string;
}

export interface RawQuotaProviderStatus {
  revision: number;
  policy: RawQuotaPolicy;
  capabilities: { prewarm: boolean };
  reason: string;
  next_prewarm: number;
  state: {
    window_open: boolean;
    reset_at: string;
    activations_today: number;
    circuit_open: boolean;
    circuit_reason: string;
    history: Array<{ at: string; outcome: string }>;
  };
  available_runtimes: Array<{ node_id: string; principal_hash: string }>;
}

export interface RawQuotaConfig {
  providers: Record<string, RawQuotaProviderStatus>;
}

// GET /api/approvals → { approvals: RawApproval[] } (Move H).
// Row from the `approvals` table (control_api). `reversible` is stored 0|1.
export interface RawApproval {
  id: string;
  session_id: string | null;
  task_id: string | null;
  action: string;
  risk: string; // low|medium|high
  reversible: number; // 0 | 1 (SQLite int)
  status: string; // pending|approved|rejected|expired
  requested_by: string;
  resolved_by: string | null;
  payload: string | null; // JSON
  created_at: string;
  resolved_at: string | null;
  expires_at: string | null;
}

// GET /api/turns?session_id=<id> → { turns: RawTurn[] } (LLM turn observability,
// Feature #37). One row per agent turn from the llm_turns projection
// (TelemetryStore.list_turns → _decode_turn). `metrics` is the decoded
// metrics_json — token accounting + per-turn aggregates produced by
// src/core/telemetry_projection.py. All metric fields are optional/nullable
// because coverage varies by backend; the UI degrades to "—" on absence.
export interface RawTurnMetrics {
  // Token accounting (from the merged usage block).
  input_tokens?: number | null;
  output_tokens?: number | null;
  cache_read_tokens?: number | null;
  cache_creation_tokens?: number | null;
  reasoning_tokens?: number | null;
  context_tokens?: number | null;
  uncached_input_tokens?: number | null;
  // Context-window accounting (Feature #35 — context usage). These are token
  // COUNTS, not a percentage: the backend has no per-model window size to divide
  // by, so the UI shows the count. A true % needs a model-window table later.
  peak_context_tokens?: number | null;
  turn_entry_context_tokens?: number | null;
  turn_exit_context_tokens?: number | null;
  intra_turn_context_growth?: number | null;
  context_window_tokens?: number | null;
  context_used_ratio?: number | null;
  context_remaining_tokens?: number | null;
  total_token_work?: number | null;
  aggregate_input_tokens?: number | null;
  aggregate_output_tokens?: number | null;
  aggregate_cache_read_tokens?: number | null;
  aggregate_reasoning_tokens?: number | null;
  session_cumulative_input_tokens?: number | null;
  session_cumulative_output_tokens?: number | null;
  session_cumulative_cache_read_tokens?: number | null;
  session_cumulative_reasoning_tokens?: number | null;
  session_cumulative_total_tokens?: number | null;
  rate_limit_primary_used_percent?: number | null;
  rate_limit_secondary_used_percent?: number | null;
  // Per-turn aggregates.
  tool_call_count?: number | null;
  subagent_count?: number | null;
  invocations_per_turn?: number | null;
  retry_count?: number | null;
  wall_time_ms?: number | null;
  metric_quality?: string | null; // request | aggregate_only | unavailable
  // Other keys exist; index signature keeps the type open without `any`.
  [key: string]: number | string | null | undefined;
}

export interface RawTurn {
  turn_id: string;
  session_id: string | null;
  task_id: string;
  backend: string | null;
  requested_model: string | null;
  observed_models: string[];
  started_at: string | null;
  ended_at: string | null;
  final_status: string; // running | completed | failed | ...
  timeout_status: string;
  final_exit_code: number | null;
  metrics: RawTurnMetrics;
  coverage: Record<string, unknown>;
  data_quality: unknown[];
}

// GET /api/sessions/{id}/timeline -> durable session-owned execution timeline.
// This is distinct from the live /api/events SSE/poll stream: rows here are
// backend-derived durable read-model facts with explicit confidence/staleness.
export interface RawSessionTimelineItem {
  id: string;
  kind: string;
  source: string;
  durability: string;
  timestamp: string;
  session_id: string | null;
  task_id: string | null;
  turn_id: string | null;
  job_id: string | null;
  node_id: string | null;
  backend: string | null;
  status: string | null;
  confidence: string;
  staleness: string;
  summary: string;
  detail: Record<string, unknown>;
  raw_refs: Record<string, string | number | boolean | null>;
}

// Session-level context-fill summary (Feature #41), derived from the latest
// turn's context-window metrics. Honesty-first: when the backend model has no
// known context window, context_used_ratio/context_window_tokens are null and
// context_window_source is "unknown" (never a fabricated percentage).
export interface RawContextFill {
  context_used_ratio: number | null;
  context_window_tokens: number | null;
  context_remaining_tokens: number | null;
  context_window_source: "known" | "unknown";
  reason?: string;
}

export interface RawSessionTimelineResponse {
  items: RawSessionTimelineItem[];
  next_cursor: string | null;
  generated_at: string;
  coverage: Record<string, string>;
  context_fill: RawContextFill;
  context_economics?: {
    compaction_coverage?: string;
    recovery_coverage?: string;
    recommendation: string;
    threshold: number;
    cold_write_usd: number | null;
    warm_read_usd: number | null;
    compactions: {
      task_id: string; status: string; reclaimed_tokens: number | null;
      reclaimed_ratio: number | null; avoided_read_usd_per_request: number | null;
      observed_compaction_usd: number | null; break_even_warm_requests: number | null;
    }[];
    recoveries: { task_id: string; status: string; observed_usd: number | null; cost_basis?: string;
      prior_session_id?: string | null; session_id?: string | null; estimate?: RawCaseResumeEstimate | null;
      tokens?: { input_tokens: number | null; output_tokens: number | null; cache_read_tokens: number | null;
        cache_creation_tokens: number | null; context_used_ratio: number | null };
    }[];
    proposals: { approval_id: string; status: string; estimate: RawCaseResumeEstimate | null }[];
  };
}

// ── Work / Case read model (A27) ───────────────────────────────────────────
// Shapes = src/control/work_read_model.py builders, EXACTLY as the /api/work*
// routes return them. Honesty-first: buckets/ledger/lineage come only from
// authoritative flow_runs/flow_links/flow_events — absent relationships arrive
// as empty arrays or nulls, NEVER inferred. Do not add derived fields here;
// derivation belongs in workAdapter.ts.

/** An attention bucket key (work_read_model.BUCKETS). */
export type RawWorkBucket =
  | "needs_decision"
  | "blocked"
  | "review"
  | "active"
  | "closed"
  | "unknown";

// One case summary (work_read_model._case_summary). `objective_lock` is the raw
// stored objective text/XML — the adapter derives a short display title from it.
export interface RawCaseSummary {
  flow_run_id: string;
  task_id: string | null;
  objective_lock: string | null;
  current_stage: string | null;
  status: string | null;
  created_at: string | null;
  updated_at: string | null;
  parent_flow_run_id: string | null;
  dispatched_by: string | null;
  dispatch_file: string | null;
  bucket: RawWorkBucket;
}

// GET /api/work → work_read_model.build_work_list
export interface RawWorkListResponse {
  cases: RawCaseSummary[];
  bucket_counts: Record<RawWorkBucket, number>;
  total: number;
}

// One authoritative link row (work_read_model._link_view).
export interface RawFlowLink {
  entity_type: string | null;
  entity_id: string | null;
  role: string | null;
  created_by: string | null;
  created_at: string | null;
  metadata_json: string | null;
}

// Grouped ledger sections (work_read_model.build_case_ledger). Every section is
// always present (empty array when unlinked) so the UI shows "none linked"
// explicitly rather than inferring from other signals.
export interface RawCaseLedger {
  tasks: RawFlowLink[];
  sessions: RawFlowLink[];
  approvals: RawFlowLink[];
  artifacts: RawFlowLink[];
  jobs: RawFlowLink[];
  flows: RawFlowLink[];
  other: RawFlowLink[];
}

// GET /api/work/{id} → work_read_model.build_case_detail
export interface RawCaseDetailResponse {
  next_link_cursor?: string | null;
  case: RawCaseSummary;
  record: Record<string, unknown>;
  ledger: RawCaseLedger;
  parent: RawCaseSummary | null;
  children: RawCaseSummary[];
  counts: { links: number; events: number; children: number };
  coverage: {
    has_links: boolean;
    has_events: boolean;
    has_parent: boolean;
    is_root: boolean;
  };
}

// One append-only audit event (work_read_model._event_view).
export interface RawFlowEvent {
  id: number | string | null;
  event_type: string | null;
  actor: string | null;
  from_state: string | null;
  to_state: string | null;
  entity_type: string | null;
  entity_id: string | null;
  payload_json: string | null;
  created_at: string | null;
}

// GET /api/work/{id}/timeline → work_read_model.build_case_timeline
export interface RawCaseTimelineResponse {
  total_event_count?: number;
  flow_run_id: string;
  events: RawFlowEvent[];
  evidence: RawFlowLink[];
  event_count: number;
}

// One lineage node (work_read_model.build_case_graph._node).
export interface RawGraphNode {
  flow_run_id: string | null;
  rel: "self" | "parent" | "child";
  current_stage: string | null;
  status: string | null;
  bucket: RawWorkBucket;
  objective_lock: string | null;
}

export interface RawGraphEdge {
  from: string | null;
  to: string | null;
  role: string | null;
}

// GET /api/work/{id}/graph → work_read_model.build_case_graph
export interface RawCaseGraphResponse {
  flow_run_id: string;
  nodes: RawGraphNode[];
  edges: RawGraphEdge[];
}

// One session→case affiliation (work_read_model.build_session_affiliations). A
// session appears here ONLY if the substrate authoritatively links it to a case;
// absent sessions are simply not present (⇒ the UI renders Standalone).
export interface RawSessionAffiliation {
  session_id: string;
  flow_run_id: string | null;
  role: string | null;
  /** Raw case objective_lock — the adapter derives the title with `caseTitle`
   *  (same logic as the Work list/detail) so a case never shows two titles. */
  objective_lock: string | null;
  case_status: string | null;
}

// GET /api/work/affiliations/sessions → whole-substrate session affiliation index
// (one JOIN, no per-case fanout, no cap — resolves a session linked to a case
// anywhere in the backlog, never a false Standalone).
export interface RawSessionAffiliationsResponse {
  affiliations: RawSessionAffiliation[];
  total: number;
}

/** Explicit format=compact response. Full objectives remain on case detail. */
export interface RawCompactSessionAffiliation extends Omit<RawSessionAffiliation, "objective_lock"> {
  case_title: string;
}

export interface RawCompactSessionAffiliationsResponse {
  affiliations: RawCompactSessionAffiliation[];
  total: number;
}

// POST /api/cases/orphans/sweep → bounded operator cleanup for open Cases whose
// Manager session is gone/inactive. `dry_run=true` reports candidates only;
// `dry_run=false` marks them blocked through the backend interrupt path.
export interface RawCaseOrphanCandidate {
  case_id: string;
  manager_session_id: string | null;
  manager_status: string | null;
  reason: string;
  result?: {
    ok?: boolean;
    status?: string;
    already?: boolean;
    cancelled_tasks?: string[];
    reason?: string | null;
  };
}

export interface RawCaseOrphanSweepResponse {
  ok: boolean;
  dry_run: boolean;
  scanned: number;
  skipped: number;
  candidates: RawCaseOrphanCandidate[];
  cleaned: RawCaseOrphanCandidate[];
  /** Cases that declined the close/interrupt; they stay open. */
  refused: RawCaseOrphanCandidate[];
  reason?: string;
}

// ── Case resume (quota pause → restore → resume) ───────────────────────────
// GET /api/cases/{id}/resume-state → orchestrator.case_resume_state.
// "Is this Case paused on quota, when does quota come back, what would resuming
// cost, and is a decision already pending?" Every field is honest-or-null: an
// absent quota instrument reports evidence="no_telemetry", one that cannot be read
// reports "unreadable" (exhausted=false says nothing then), and an unpriceable /
// untelemetered session reports estimate.known=false with a reason — never a
// fabricated number.
export interface RawCaseQuotaPause {
  session_id?: string | null;
  paused_task_id?: string | null;
  error_class?: string | null;
  provider?: string | null;
  reset_at?: string | null;
  quota_evidence?: string | null;
  reason?: string | null;
  paused_at?: string | null;
}

export interface RawCaseResumeQuota {
  provider: string;
  exhausted: boolean;
  reset_at: string | null;
  observed_at: string | null;
  used_percent: number | null;
  bucket_id: string | null;
  // limit_reached | reset_at_future | below_limit | reset_elapsed | no_telemetry | unreadable
  evidence: string;
}

export interface RawCaseResumeEstimate {
  known: boolean;
  reason: string;
  session_id: string | null;
  model: string | null;
  cache_creation_tokens: number | null;
  usd: number | null;
  basis: string;
  observed_at?: string | null;
  context_quality?: string;
  economics?: { context_used_ratio: number | null; warm_read_usd: number | null; cold_premium_usd: number | null };
}

export interface RawCaseResumeState {
  case_id: string;
  paused: boolean;
  pause: RawCaseQuotaPause | null;
  quota: RawCaseResumeQuota;
  manager_session_id: string | null;
  manager_session_status: string | null;
  recommended_mode: string; // in_place | fresh_manager
  estimate: RawCaseResumeEstimate | null;
  pending_approval: {
    id: string;
    status: string;
    created_at?: string | null;
    resolved_at?: string | null;
  } | null;
  auto: boolean;
  enabled: boolean;
  modes: string[];
}

// POST /api/cases/{id}/resume → orchestrator.resume_case (single-flight leased).
export interface RawCaseResumeResponse {
  ok: boolean;
  reason: string;
  case_id: string;
  mode: string;
  session_id: string | null;
}

// ── Case roster (Cockpit) — work_read_model.build_case_roster ──────────────
// The live "who is doing what right now" head of a Case: its sessions (manager +
// workers) with tokens/turns, and the watch_job scripts those sessions own.
export interface RawRosterTokens {
  input: number;
  output: number;
  cache_read: number;
  cache_creation: number;
  total: number;
}

export interface RawRosterSession {
  session_id: string | null;
  role: string | null;
  present: boolean;
  backend: string | null;
  status: string | null;
  model: string | null;
  node: string | null;
  last_activity: string | null;
  last_report: string | null;
  turn_count: number;
  tokens: RawRosterTokens;
}

export interface RawRosterJob {
  job_id: string | null;
  label: string | null;
  command_summary: string | null;
  session_id: string | null;
  node: string | null;
  status: string;
  started_at: string | null;
  started_epoch: number | null;
  finished_at: string | null;
  exit_code: number | null;
  tail: string | null;
  orphaned: boolean;
  is_agent_spawn: boolean;
}

// GET /api/work/{id}/roster → work_read_model.build_case_roster
export interface RawCaseRosterResponse {
  next_session_cursor?: string | null;
  next_job_cursor?: string | null;
  flow_run_id: string;
  sessions: RawRosterSession[];
  jobs: RawRosterJob[];
  counts: { sessions: number; jobs: number; running_jobs: number };
  token_totals: RawRosterTokens;
}

// ── A65 cost read-model — GET /api/cost/* + /api/cases/{id}/usage ──────────
// Shapes = src/control/cost_read_model.py assemblers (verified 2026-08-03).
export interface RawTokenBuckets {
  input: number;
  output: number;
  cache_read: number;
  cache_creation: number;
  total: number;
}

export interface RawCostUsd {
  known: number;
  unpriced_tokens: number;
  coverage_pct: number;
}

export interface RawDominantModel {
  model: string;
  usd_total: number | null;
  known: boolean;
  reason: string | null;
  tokens_total: number;
}

// One explorer series row: (time-bucket × dimension) + dominant models.
export interface RawCostSeries {
  bucket: string;
  dim: string;
  models: RawDominantModel[];
  tokens: RawTokenBuckets;
  usd: RawCostUsd;
}

// GET /api/cost/explorer → assemble_explorer
export interface RawCostExplorerResponse {
  ok: boolean;
  dimension: string;
  granularity: string;
  from: string | null;
  to: string | null;
  repo_path: string | null;
  series: RawCostSeries[];
  totals: { tokens: RawTokenBuckets; usd: RawCostUsd };
  unattributed: {
    tokens: RawTokenBuckets;
    usd: RawCostUsd;
    models: RawDominantModel[];
  };
}

// GET /api/cost/top → assemble_top_sessions
export interface RawCostTopRow {
  session_id: string;
  repo_path: string | null;
  backend: string | null;
  role: string | null;
  models: RawDominantModel[];
  tokens: RawTokenBuckets;
  usd: RawCostUsd;
}

export interface RawCostTopResponse {
  ok: boolean;
  by: string;
  limit: number;
  rows: RawCostTopRow[];
  totals: { tokens: RawTokenBuckets; usd: RawCostUsd };
}

// GET /api/cost/projects → assemble_projects (token rollup only — a project is
// not a model, so the dropdown lists projects + their token weight).
export interface RawCostProject {
  repo_path: string;
  tokens: RawTokenBuckets;
}

export interface RawCostProjectsResponse {
  ok: boolean;
  limit: number;
  projects: RawCostProject[];
}

// GET /api/cases/{id}/usage → assemble_case_usage (404 when the case is unknown)
export interface RawCaseUsageSession {
  session_id: string;
  role: string;
  models: RawDominantModel[];
  tokens: RawTokenBuckets;
  usd: RawCostUsd;
}

export interface RawCaseUsageResponse {
  ok: boolean;
  flow_run_id: string;
  case: {
    status: string | null;
    objective_lock: string | null;
    created_at: string | null;
  };
  sessions: RawCaseUsageSession[];
  mgr_vs_workers: {
    manager: { tokens: RawTokenBuckets; usd: RawCostUsd };
    workers: { tokens: RawTokenBuckets; usd: RawCostUsd };
    workers_share_pct: number | null;
    worker_sessions: number;
  };
  totals: { tokens: RawTokenBuckets; usd: RawCostUsd };
}

// GET /api/cost/alerts → check_cost_alerts (A65 P3)
export interface RawCostAlert {
  rule: string;
  scope: string;
  value_usd: number;
  budget_usd: number;
  pct: number;
}

export interface RawCostAlertsResponse {
  ok: boolean;
  enabled: boolean;
  budgets: {
    daily_budget_usd: number;
    session_burn_usd: number;
    case_total_usd: number;
  };
  alerts: RawCostAlert[];
}

// GET /api/system-alerts → recorded by ~/scripts/aiteam-healthcheck.sh (external
// liveness probe; the gateway only reads this table, never writes it).
export interface RawSystemAlert {
  id: number;
  source: string;
  kind: string;
  message: string;
  detail: string;
  opened_at: string;
  resolved_at: string | null;
}

export interface RawSystemAlertsResponse {
  ok: boolean;
  alerts: RawSystemAlert[];
}

// GET /api/metrics/health → the gateway's own "what is happening?" verdict, derived from
// its in-process host/request metrics (src/control/app_metrics.py). Host cause outranks app.
export interface RawHostHealth {
  status: "ok" | "warn" | "bad";
  cause: "ok" | "no_data" | "disk" | "memory" | "thermal" | "cpu" | "event_loop" | "slow_routes";
  headline: string;
  detail: string;
}

/** GET /api/identity/me */
export interface RawCaller {
  kind: "owner" | "agent" | "owner_token" | "node";
  id: string;
  name: string;
  device: string;
}

/** GET /api/identity/owner-token */
export interface RawOwnerTokenWatch {
  retired: boolean;
  retires_at: string | null;
}

/** GET /api/identity/audit */
export interface RawAuditPage {
  entries: { at: string; caller_name: string; method: string; target: string; status: number }[];
}
