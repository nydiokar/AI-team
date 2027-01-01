```yaml
job_id: AGENT_129_NATIVE_SESSION_INPUT
created_at: "2026-12-29T04:22:32.261454+00:00"        # CANONICAL — set once at dispatch, never derive again
status: active              # ready | active | blocked | done | dead
owner: ""
depends_on: []
results_ref: null             # -> DISPATCH_LOG.md section with the verdict prose
evidence: []                  # artifact paths that PROVE it ran (checked to exist)
updated_at: "2026-12-29T04:23:26.791485+00:00"
```

# A129 · Reach a working agent and show native session activity

**Level** 3 (worker and gateway boundary) · **Type** code
**Authored** 2026-12-29 · **First branch** `feat/native-session-status`

[Issue #396](https://github.com/nydiokar/AI-team/issues/396) records Claude
rejecting claims while autonomous work ran and the Web UI showing the session
as idle. Keep a single durable turn ledger and preserve its recovery fencing.

## Task

1. Show native Claude status on Web, API and Telegram. Detect stream loss and
   stale reports. Route Stop to the autonomous turn even without a ledger row.
2. Allow Claude input during autonomous work. Correlate results using native
   prompt UUIDs, with echo as the fallback for older frames.
3. Add delivery modes and absorbed-request attribution for managed Claude turns.
   Preserve operator-only interruption and idempotent admission.
4. Verify Codex steer semantics and add a fenced delivery path.
5. Enable OpenCode steer only with a proven prompt-to-reply association.

Ship one PR per slice. Use fake-stream regressions before enabling a backend.
The offline tests must never invoke live inference.

## Acceptance

- Prove state reporting, stale handling and Stop through the worker and gateway.
- Prove ordering, reply identity, crash recovery and rollout compatibility.
- Prove delivery to a working agent with timestamps, attributed reply and visible
  state. Record the observed frames without prompt or credential material.

## Reserved decisions

The issue requires operator approval before live probes. Worker restarts require
separate approval and a list of the affected sessions. Enable features per backend
after its live probe passes.

## Scope out

Watched jobs (#389), OpenCode recovery repair (#386), and durable event waiting
(#362) have their own scope.

## Trail and evidence

### Slice 1 service boundaries

- Heartbeats admit eight simultaneous requests before reading the body. The
  cap is 256 KiB per body and 128 native sessions per snapshot. Admission
  holds through DB completion even when the caller disconnects.
- A heartbeat allows three seconds to read the body. The worker's caller
  timeout is ten seconds. Native writes share the managed five-second lock
  deadline and fail per request with 503 on an unavailable store.
- Pydantic rejects malformed snapshots and invalid activity identifiers.
  A superseded incarnation cannot commit native status.
- Web Stop uses existing turn-mutation admission and consumes no request
  body. The carrier shares its four cancellation slots and passes a single
  bounded activity identifier to the SDK. Interrupt waits at most five
  seconds for an SDK receipt. The actual end of the turn arrives on the
  native stream.
- Existing ASGI buffering and legacy control-queue lifecycle bounds are
  tracked in the service boundary deferrals. The new native projection
  uses the existing node table and one batched read.

### Slice 1 model and conformance

| Requirement | Lean evidence | Production check |
| --- | --- | --- |
| Stop can address the current autonomous activity | `SessionNativeStop.stopsExactActivity` | `test_native_stop_is_fenced_to_current_autonomous_activity` |
| A stale stop leaves new activity and managed turns untouched | `staleStopRefused`, `managedStopRefused`, executable stale-id counterexample without fencing | SDK submission lock, worker current-activity check; fake stream with two autonomous results |
| Repeating a stop address has no second interrupt | `consumedStopRefused` | Worker consumes the address before sending; DB coalesces repeated control requests |
| Status expires and the queue pause is independent | Read-only projection of bounded observations and existing ledger state | `test_native_stop_uses_fresh_owner_and_preserves_pending_queue` and Web adapter tests |

The model treats activity identities as fresh per native turn. It does not
model transport delivery, the SDK process, timestamps, or UI rendering.

### Slice 2 evidence

The bundled Claude CLI from Python SDK 0.2.205 ran inside a throwaway Docker
container with networking disabled and a loopback fake inference server.
It returned the initial result, reported one background job, then reported
working when that job woke it. A tagged `next` prompt sent during the
autonomous Bash call appeared in the task-notification result 5.46 seconds
after delivery to the CLI. A separate blocking hook emitted queued, started,
and completed command lifecycle frames before a task-notification result
that did not list the prompt, followed by idle. A third run answered the
next prompt in 30 ms with a 20-second background job still live. The CLI
reported a full job snapshot and a start event without a running-status
delta. The SDK reader now feeds the full snapshot into the existing
quiescence inputs. The runtime evidence covers CLI framing with fake
inference. Human-visible live gateway delivery and real-provider acceptance
remain pending.

| Requirement | Lean evidence | Production check |
| --- | --- | --- |
| An explicit result list controls attribution | `SessionNativeInput.listedMatchExact`, `emptyListOverridesEcho`, executable empty-list counterexample | SDK reader tests for unrelated, absorbed and empty-list results |
| Older sequential results can carry no list | `absentListUsesEcho` | Existing SDK echo and local command tests |
| An unrelated result preserves the outstanding slot | `unrelatedResultPreservesOwnership` | Fake stream with unrelated autonomous result before a UUID-attributed result |
| A matching result settles the outstanding request once | `matchingResultReleasesOwnership`, `repeatedResultDoesNotSettleASecondRequest` | SDK dispatch tests, existing ledger ownership and recovery tests |
| Ambiguous writes and disconnects hold the request | Transport behavior outside the model | Fake CLI disconnect tests and existing stamped managed recovery path |

No new HTTP entry point or ledger store is introduced. One SDK request
remains outstanding per session, on the same carrier slot and deadline.
Result attribution checks at most 64 UUIDs. The feature retains the existing
managed recovery and request-size limits.

### Evidence for subsequent slices

- The isolated Claude CLI put the initial request and two later `next`
  requests in one result, in send order. A human-origin `now` prompt got
  its own result after the CLI moved the current Bash tool to the background.
  The gateway still needs a durable link and atomic settlement for this case.
- Codex CLI 0.180.0 refused a wrong `expectedTurnId` and echoed the
  accepted steer request's client message ID on its user item in the original
  turn. The loopback provider saw the accepted prompt only. The gateway still
  needs to persist the attempted steer and recover an unknown RPC outcome.
- The [OpenCode V2 audit](../../docs/OPENCODE_V2_MIGRATION_AUDIT.md#24-correlation-assistant-parentid-is-gone)
  identifies the missing native association from inbox item to assistant
  result. OpenCode steering stays disabled pending attribution evidence.

- [x] Native status and independent Stop merged behind its flag in [PR #426](https://github.com/nydiokar/AI-team/pull/426)
- [x] Claude autonomous-turn input merged behind its flag in [PR #427](https://github.com/nydiokar/AI-team/pull/427)
- [ ] Claude managed-turn delivery modes
- [ ] Codex steering
- [ ] OpenCode steering proof and capability decision
- [ ] Live verification and rollout
