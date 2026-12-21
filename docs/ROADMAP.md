# Roadmap

For the current priority, see the [boot context](../.ai/CONTEXT.md).
Check the [dispatch log](../.ai/dispatch/DISPATCH_LOG.md) and its linked packets
for job state, gates and evidence. The [production vision](../.ai/context/production_vision.md)
defines product intent and anti-goals.

## Parked work

These are candidates and constraints carried forward from the pre-migration context.
Reconfirm the implementation and workload before opening a job.

| Area | Deferred work and reopening criteria |
|---|---|
| Web UI / Cockpit | #22 token streaming dropped in favor of per-turn summaries. #23 diff/file previews need a backend source. #24 raw terminal stream is out for security. #25 approval automation belongs to a future workflow-automation track. #35 project focus panel waits for the workflow to settle. |
| A80 cache heartbeat | The bare exception in `ensure_cache_heartbeat_owner` was accepted as fail-safe. Reopen if distinguishing storage failure from disabled configuration changes an operating decision. A104 resolved the previously deferred wait-group liveness path. [A80 packet](../.ai/dispatch/AGENT_80_SESSION_CACHE_HEARTBEAT.md) |
| Backend hooks | Session ID detection and tool/quality hooks remain parked. [Backend hooks strategy](TBD/BACKEND_HOOKS_STRATEGY.md) |
| OpenCode portability | Cross-machine sessions need a supported state-sharing mechanism. Recheck the carrier architecture before proposing one. |
| DB platform | Revisit Postgres above five nodes or with measured SQLite write contention. Keep the controller as authority. |
| Mesh and integrations | Defer distributed bus, shared state and leader election until the app is operable. ACP/A2A, supervisor workflow, registries, and native mobile await a consuming surface. |

## DB contention candidates

The 2026-09-18 incident traced acute contention to synchronous per-Case reads on
the gateway event loop. PRs #145 and #147 shipped thread offload, watermark skips
and reuse of quota/Case reads. Preserve the lessons from the remaining candidates.

1. **OPT-1, telemetry store separation.** First change the existing
   `get_session`, `get_job`, `recent_cache_write`, and `cost_case_rows`
   cross-table readers to batched application joins or move them to
   `TelemetryStore`. Split the write path to its own connection and write lock,
   then verify the one-time copy migration and reader cutover. A permanent
   `ATTACH` in the hot path would reintroduce the shared lock. Re-derive the
   reader list before implementing.
2. **OPT-2, pagination.** Verify current gaps in Sessions, Work affiliations,
   and the session timeline before reopening. The original intent was a stable
   newest-first page with server-owned limits and a load-more path. The current
   [read-path burndown](backend/READ_PATH_BURNDOWN.md) records measured limits and
   the workload gate for further pagination.
3. **OPT-3, stale Case lifecycle.** Reassess approval expiration, pending
   approval settlement after operator close/interrupt, and orphan terminal
   handling against the current Case closure path before scheduling a fix.

For completed-work history, see the [progress archive](archive/progress/_archive_PROGRESS_LOG.md)
and [frozen context](../.ai/notes/_archive/legacy/context-before-notes-2026-12-21.md).
