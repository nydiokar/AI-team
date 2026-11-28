```yaml
job_id: AGENT_120_UNIFIED_TURN_FAILURES
created_at: "2026-11-27T17:24:22.022163+00:00"        # CANONICAL — set once at dispatch, never derive again
status: done              # ready | active | blocked | done | dead
owner: Codex
depends_on: []
results_ref: .ai/dispatch/DISPATCH_LOG.md#A120             # -> DISPATCH_LOG.md section with the verdict prose
evidence: ["tests/test_codex_managed_turns.py", "tests/test_transcript_read_a81.py", "tests/test_failure_text_scope.py", "web/src/hooks/useSessionTimeline.jobs.test.tsx"]                  # artifact paths that PROVE it ran (checked to exist)
updated_at: "2026-11-28T14:37:35.156265+00:00"
```

# A120 — Unified turn failures

Owner: Codex. [Issue #313](https://github.com/nydiokar/AI-team/issues/313)

## Acceptance

- [x] Recover the archived draft in isolation and review against current main.
- [x] Carry attributed Codex failures through the worker, managed result commit, transcript API and UI.
- [x] Preserve partial replies, legacy consumer fields, Claude classification and failure provenance.
- [x] Record targeted verification and the merged PR.
- [x] Verify the merged revision on the production gateway, task server and kanebra Codex carrier. The operator took ownership of Horse separately on 2026-11-28.

## Milestone

The restored draft used base `c9d795b`. The untracked normalizer matched its manifest SHA-256. Implementation started on `fa652ce`. Main already transports and persists explicit errors, partial output and the backend class. The Codex reader now accepts only well-shaped, non-retrying error notifications, and the adapter associates them with the bound native turn. The terminal status decides success or interruption. A useful terminal error takes precedence over the notification. Neither assistant output nor stdout/stderr tails provide transcript failure evidence. The messages API exposes a reason alongside the existing result, and the web timeline renders it as its own notice.

The reader retains the existing eight-turn admission, 4 MiB frame cap and 16 MiB shared event buffer per runtime. Malformed optional notifications are ignored. At 100 simultaneous transcript requests, at most four can materialize results. Other requests receive a retryable 503. Invalid query limits receive a validation error. Transport failure and uncertain execution retain the existing stop/hold behavior. Managed result ingestion retains its authenticated claim-token and streamed byte limits. The transcript route admits four concurrent reads through JSON serialization, caps requests at 1,000 rows and uses the ten-second cooperative SQLite read budget. Each failure message is capped at 1,000 characters. Failed-row compatibility checks inspect only valid result JSON up to 9 MiB and keep raw diagnostics out of the response. The existing file fallback handles DB unavailability. Full historical reply/file bytes, native I/O and network drain are deferred as recorded in context.

## Verification

- 328 targeted offline Python tests passed. The app-server fixture exercised the real JSON-RPC reader, worker serializer, authenticated task-server result ingest, SQLite and authenticated messages API. It covered bound and foreign errors, retry then success, terminal error precedence, cancellation, missing reasons, partial replies, legacy projections, sanitization, Claude provenance and transcript read admission.
- 34 related Vitest tests and the Web UI typecheck passed. The timeline test verified a separate failure notice and the presence or absence of a real assistant reply.
- The first concurrent run hit an existing Codex deadline test under load. An isolated main comparison passed 222 tests and the full targeted candidate rerun passed with two workers. No paid or end-to-end provider runs were used.

```bash
AI_TEAM_BLOCK_LIVE_CLI=1 .venv/bin/pytest --tb=short -n 2 tests/test_codex_managed_turns.py tests/test_codex_app_server.py tests/test_codex_native.py tests/test_transcript_read_a81.py tests/test_failure_text_scope.py tests/test_turn_queue_stage6.py tests/test_codex_managed_carrier_integration.py tests/test_control_api.py tests/test_claude_driver.py tests/test_proactive_turn_delivery.py
pnpm -C web exec vitest related --run src/hooks/useSessionTimeline.ts src/components/timeline/SessionTimeline.tsx src/transport/rawApi.ts
pnpm -C web typecheck
```

## Closure

[PR #315](https://github.com/nydiokar/AI-team/pull/315) merged to `main` as `804563b` at 17:41 UTC on 2026-11-27. Both GitHub CI jobs passed. The merged source, tests and Web UI matched the tested PR head. An isolated schema-generation check against the installed Codex binary confirmed the notification fields without starting a session.

On 2026-11-28, the production gateway and task server were healthy on `4f5741d`, schema 51. The pinned production build includes `804563b`. Release verification passed 198 targeted Python tests, 8 web tests and the production UI build. The kanebra rollout service finished at 01:20:28 Europe/Vilnius. PM2 worker PID `681588` and its Codex app-server child PID `681600` were still live at closeout. The worker advertised managed Codex and a fresh heartbeat on `4f5741d` with incarnation `7d8a73fb1e4c4d249c29bc42635f5ede`.

The authenticated production messages API returned HTTP 200 for historical kanebra task `task_11695516`, with `failure.message` and `failure.has_reply=true` alongside the original 2,529-character partial reply. That turn used the fallback message and came from the previous worker incarnation. The current kanebra incarnation completed managed Codex task `task_8eb2f434`, whose reply matched the durable result in the same API. No failed turn was observed from the current incarnation at closeout. The offline integration test covers the native error notification through worker serialization, authenticated ingestion, SQLite and transcript readback. The operator took ownership of any remaining Horse verification and activation. No worker was restarted during closeout.
