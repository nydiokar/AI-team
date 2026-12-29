/**
 * Server-state hooks (TanStack Query) for the LIVE read API. Sessions + System
 * bind to these.
 *
 * Polling (3s, matching the dashboard) is the transport — there is no WS/SSE
 * until Move F (gap-doc §7). Raw payloads are translated through the adapters
 * here so components only ever see canonical ../domain types (spec §11.1).
 */
import { keepPreviousData, useInfiniteQuery, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, ApiError, type SessionSearchParams } from "../transport/apiClient";
import { toSession, toSessions } from "../transport/sessionAdapter";
import { cachedSession, type SessionSearchPage } from "../lib/sessionCache";
import { toTargets } from "../transport/nodeAdapter";
import { toTasks, toTaskSections } from "../transport/taskAdapter";
import { toApprovals } from "../transport/approvalAdapter";
import { toArtifacts, toArtifactDetail } from "../transport/artifactAdapter";
import { toSessionActivityTimeline } from "../transport/sessionTimelineAdapter";
import { useAuthStore } from "../stores/authStore";
import { SAFETY_NET_MS } from "../lib/refreshPolicy";
import { sessionTurnQueueKey, TURN_QUEUE_REFETCH_MS } from "../lib/turnQueue";

// A81: every POLL_MS hook here is event-covered (SSE → invalidateLiveTargets),
// so the 3 s poll is now the SAFETY NET only. Rollback = SAFETY_NET_MS in
// refreshPolicy.ts.
const POLL_MS = SAFETY_NET_MS;
// Slow tier for infra status that has NO covering event: node liveness is
// heartbeat-derived on a ~90s timeout, and mesh-health is a trend sample series.
// These keep their own gentle poll (unchanged) — 20s is still multiples finer
// than the underlying signal.
const SLOW_POLL_MS = 20000;

export function useSessions(keepPinned?: boolean, limit = 200) {
  const token = useAuthStore((s) => s.token);
  return useQuery({
    queryKey: ["sessions", keepPinned ?? "all", limit],
    queryFn: async () => toSessions(await api.sessions(token, limit, keepPinned)),
    enabled: Boolean(token),
    refetchInterval: POLL_MS,
    retry: (count, err) =>
      // Don't hammer on auth failures — a bad token won't fix itself.
      !(err instanceof ApiError && [401, 500].includes(err.status)) && count < 3,
  });
}

/**
 * One session by id. `useSessions` is a recent window, so an older session (opened
 * from search or a link) is only reachable here. A copy already on screen renders
 * first, so opening a card never waits.
 */
export function useSession(sessionId: string | undefined) {
  const token = useAuthStore((s) => s.token);
  const queryClient = useQueryClient();
  return useQuery({
    queryKey: ["sessions", "detail", sessionId],
    queryFn: async ({ signal }) => toSession(await api.session(token, sessionId!, signal)),
    enabled: Boolean(token && sessionId),
    placeholderData: () => (sessionId ? cachedSession(queryClient, sessionId) : undefined),
    refetchInterval: POLL_MS,
    retry: (count, err) =>
      !(err instanceof ApiError && [401, 404, 500].includes(err.status)) && count < 3,
  });
}

/** Repeat soon while the server still reads titles of older sessions. */
const INDEXING_POLL_MS = 1500;

/**
 * The complete session history: filtered, ranked and paged by the server. Every
 * distinct query has its own key and an aborted request never writes to the cache, so
 * a slow old response cannot replace a newer one.
 */
export function useSessionSearch(params: SessionSearchParams) {
  const token = useAuthStore((s) => s.token);
  return useInfiniteQuery({
    queryKey: ["sessions", "search", params],
    queryFn: async ({ pageParam, signal }): Promise<SessionSearchPage> => {
      const { sessions, ...page } = await api.searchSessions(token, params, pageParam, signal);
      return {
        ...page,
        query: params.q,
        hits: sessions.map((raw) => ({ session: toSession(raw), section: raw.section })),
      };
    },
    initialPageParam: null as string | null,
    getNextPageParam: (last) => last.next_cursor,
    placeholderData: keepPreviousData,
    enabled: Boolean(token),
    refetchInterval: (query) =>
      query.state.data?.pages.some((page) => page.indexing > 0) ? INDEXING_POLL_MS : POLL_MS,
    retry: (count, err) =>
      !(err instanceof ApiError && [401, 422, 500].includes(err.status)) && count < 3,
  });
}

export function useCacheHeartbeats(sessionId?: string) {
  const token = useAuthStore((s) => s.token);
  return useQuery({
    queryKey: ["cache-heartbeats", sessionId ?? "all"],
    queryFn: async () => api.cacheHeartbeats(token, sessionId, sessionId ? 20 : 100),
    enabled: Boolean(token),
    refetchInterval: SLOW_POLL_MS,
  });
}

export function useTargets(activity = false) {
  const token = useAuthStore((s) => s.token);
  return useQuery({
    queryKey: activity ? ["nodes", "activity"] : ["nodes"],
    queryFn: async () => toTargets(await api.nodes(token, activity)),
    enabled: Boolean(token),
    refetchInterval: SLOW_POLL_MS,
    retry: (count, err) =>
      !(err instanceof ApiError && [401, 500].includes(err.status)) && count < 3,
  });
}

/**
 * Live tasks. Kept for command invalidation and legacy consumers; primary
 * session progress now comes from the durable session timeline.
 */
export function useTasks(limit = 50) {
  const token = useAuthStore((s) => s.token);
  return useQuery({
    queryKey: ["tasks", limit],
    queryFn: async () => toTasks(await api.tasks(token, limit)),
    enabled: Boolean(token),
    refetchInterval: POLL_MS,
  });
}

/**
 * Sectioned task buckets bound to the backend's supervised lifecycle
 * (attention/running/queued/recent), not client-side bucketing.
 * The backend overlays each task's owning-session status, so `waiting_for_input`
 * lands in `attention` here where the flat status alone couldn't reach it.
 */
export function useTaskSections(limit = 50) {
  const token = useAuthStore((s) => s.token);
  return useQuery({
    queryKey: ["task-sections", limit],
    queryFn: async () => toTaskSections(await api.taskSections(token, limit)),
    enabled: Boolean(token),
    refetchInterval: POLL_MS,
  });
}

/**
 * Pending approval queue (Move H / UI-3). Polls /api/approvals; the queue is
 * what rebuilds the UI after a gateway restart (the pending rows are durable).
 */
export function useApprovals(status = "pending") {
  const token = useAuthStore((s) => s.token);
  return useQuery({
    queryKey: ["approvals", status],
    queryFn: async () => toApprovals(await api.approvals(token, status)),
    enabled: Boolean(token),
    refetchInterval: POLL_MS,
  });
}

/**
 * Artifacts list (UI-4) — "what did the agent change?". Newest-first headers from
 * /api/artifacts (the on-disk results/<task>.json files). Per-file detail is a
 * separate per-artifact fetch (useArtifact) so the list stays cheap.
 */
export function useArtifacts(limit = 50) {
  const token = useAuthStore((s) => s.token);
  return useQuery({
    queryKey: ["artifacts", limit],
    queryFn: async () => toArtifacts(await api.artifacts(token, limit)),
    enabled: Boolean(token),
    refetchInterval: POLL_MS,
  });
}

/**
 * The session's real conversation (instruction → result turns), reconstructed
 * server-side from on-disk artifacts. This is what makes a Telegram-started
 * session show its actual messages instead of "No activity yet". Polls so a turn
 * that completes while you watch appears.
 */
export function useSessionMessages(sessionId: string | undefined) {
  const token = useAuthStore((s) => s.token);
  return useQuery({
    queryKey: ["session-messages", sessionId],
    queryFn: async () => api.sessionMessages(token, sessionId!),
    enabled: Boolean(token) && Boolean(sessionId),
    refetchInterval: POLL_MS,
    // The poll is the freshness guarantee, but a persisted cache can paint old
    // turns on a cold/offline open — refetch the moment the network returns so
    // we never sit on stale data longer than necessary.
    refetchOnReconnect: true,
    // Keep previous data visible during refetch so the chat doesn't flash to a
    // loading spinner every 3 s poll cycle.
    placeholderData: (prev) => prev,
  });
}

/**
 * LLM turn observability for a session (Feature #37) — one row per agent turn
 * from the llm_turns telemetry projection, newest-first. Drives the Session
 * "info" tab's turn list and the context-usage display (Feature #35). Polls so a
 * turn that completes while you watch updates its metrics; keeps previous data to
 * avoid a spinner flash on each cycle. Returns [] when telemetry is unavailable.
 */
export function useSessionTurns(sessionId: string | undefined) {
  const token = useAuthStore((s) => s.token);
  return useQuery({
    queryKey: ["session-turns", sessionId],
    queryFn: async () => api.turns(token, sessionId!),
    enabled: Boolean(token) && Boolean(sessionId),
    refetchInterval: POLL_MS,
    refetchOnReconnect: true,
    placeholderData: (prev) => prev,
  });
}

/**
 * [A82 Stage 6] The session's managed turn queue (design §9) — a read model
 * SEPARATE from the telemetry `useSessionTurns` / `["session-turns", id]`.
 * Event-covered: `turn_queue_changed` (post-commit) + reconnect resync
 * invalidate `["session-turn-queue", id]`; the poll is only the shared
 * SAFETY_NET_MS. `enabled` = the session is enrolled (no read for legacy).
 */
export function useSessionTurnQueue(sessionId: string | undefined, enabled = true) {
  const token = useAuthStore((s) => s.token);
  return useQuery({
    queryKey: sessionTurnQueueKey(sessionId ?? ""),
    queryFn: async () => api.turnRequests(token, sessionId!),
    enabled: Boolean(token) && Boolean(sessionId) && enabled,
    refetchInterval: TURN_QUEUE_REFETCH_MS,
    refetchOnReconnect: true,
    // Keep the previous page only for the SAME session (never show another
    // session's queue while navigating).
    placeholderData: (prev, prevQuery) =>
      prevQuery?.queryKey[1] === sessionId ? prev : undefined,
  });
}

/**
 * Per-session token totals + approximate USD cost (Info tab cost panel). Polls
 * so an in-flight turn's spend updates while you watch; keeps previous data to
 * avoid a spinner flash. The backend returns honest zero totals + unknown cost
 * when telemetry or pricing is unavailable, so this never fabricates a number.
 */
export function useSessionUsage(sessionId: string | undefined) {
  const token = useAuthStore((s) => s.token);
  return useQuery({
    queryKey: ["session-usage", sessionId],
    queryFn: async () => api.sessionUsage(token, sessionId!),
    enabled: Boolean(token) && Boolean(sessionId),
    refetchInterval: POLL_MS,
    refetchOnReconnect: true,
    placeholderData: (prev, prevQuery) =>
      prevQuery?.queryKey[1] === sessionId ? prev : undefined,
  });
}

/**
 * One artifact's changed files (UI-4) — fetched on demand when a card expands.
 * Artifacts are immutable once written, so this does NOT poll.
 */
/**
 * Durable session execution timeline. This is the session-owned read model for
 * task/job/turn/approval facts and must not be mixed with rolling live events as
 * state authority.
 */
export function useSessionActivity(
  sessionId: string | undefined,
  limit = 50,
  cursor?: string | null,
) {
  const token = useAuthStore((s) => s.token);
  return useQuery({
    queryKey: ["session-activity", sessionId, limit, cursor ?? null],
    queryFn: async () =>
      toSessionActivityTimeline(
        await api.sessionTimeline(token, sessionId!, limit, cursor),
      ),
    enabled: Boolean(token) && Boolean(sessionId),
    refetchInterval: POLL_MS,
    refetchOnReconnect: true,
    placeholderData: (prev) => prev,
  });
}

/** Fetch one immutable artifact detail on demand. */
export function useArtifact(taskId: string | null) {
  const token = useAuthStore((s) => s.token);
  return useQuery({
    queryKey: ["artifact", taskId],
    queryFn: async () => toArtifactDetail(await api.artifact(token, taskId!)),
    enabled: Boolean(token) && Boolean(taskId),
  });
}

/**
 * Discoverable repos for a node — used by the repo picker in NewSessionSheet.
 * Stale for 30 s (repo list doesn't change often). Does NOT poll.
 */
export function useProjects(nodeId = "__local__") {
  const token = useAuthStore((s) => s.token);
  return useQuery({
    queryKey: ["projects", nodeId],
    queryFn: () => api.projects(token, nodeId),
    enabled: Boolean(token),
    staleTime: 30_000,
    retry: (count, err) =>
      !(err instanceof ApiError && [401, 500].includes(err.status)) && count < 2,
  });
}

/**
 * Model catalog advertised by the selected execution node.
 */
export function useModels(backend: string | undefined, nodeId = "__local__") {
  const token = useAuthStore((s) => s.token);
  return useQuery({
    queryKey: ["models", backend, nodeId],
    queryFn: () => api.models(token, backend!, nodeId),
    enabled: Boolean(token) && Boolean(backend),
    refetchInterval: 30_000,
  });
}

/**
 * Watched jobs — running + recently finished. Polls at the same rate as tasks.
 */
export function useJobs(
  limit = 20,
  sessionId?: string,
  ownership?: "all" | "unowned",
) {
  const token = useAuthStore((s) => s.token);
  return useQuery({
    queryKey: ["jobs", limit, sessionId ?? null, ownership ?? "all"],
    queryFn: () => api.jobs(token, limit, sessionId, ownership),
    enabled: Boolean(token),
    refetchInterval: POLL_MS,
  });
}

export function useMeshHealth(limit = 24) {
  const token = useAuthStore((s) => s.token);
  return useQuery({
    queryKey: ["mesh-health", limit],
    queryFn: () => api.meshHealth(token, limit),
    enabled: Boolean(token),
    refetchInterval: SLOW_POLL_MS,
  });
}

export function useQuotaWindows() {
  const token = useAuthStore((s) => s.token);
  return useQuery({
    queryKey: ["quota-windows"],
    queryFn: () => api.quotaWindows(token),
    enabled: Boolean(token),
    refetchInterval: SLOW_POLL_MS,
    retry: (count, err) =>
      !(err instanceof ApiError && [401, 500].includes(err.status)) && count < 3,
  });
}
