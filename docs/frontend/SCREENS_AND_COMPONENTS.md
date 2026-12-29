# Screens & Components Tour

Route-by-route and component-group map. Read [`OVERVIEW.md`](OVERVIEW.md) first
for the layer names this doc assumes (domain / transport / hooks).

## Routes → screens

| Route | Screen file | Shell? | What it is |
|---|---|---|---|
| `/sessions` | `screens/SessionsScreen.tsx` | tab | Complete session history with server-side search, filters and pages — see below. |
| `/sessions/:id` | `screens/SessionDetailScreen.tsx` | full-screen | The chat/session workspace — see below, the largest screen. |
| `/work` | `screens/WorkScreen.tsx` | tab | Read-only Case inbox, grouped by attention bucket (A28). |
| `/work/:id` | `screens/WorkDetailScreen.tsx` | full-screen | One Case: header, lineage, ledger, audit timeline. |
| `/system` | `screens/SystemScreen.tsx` | tab | Nodes/targets, jobs, backend usage, quota windows, push settings — infra-focused. |
| `/tasks` | — | redirect | → `/system`. Tasks was folded into Session Detail + System (`.ai/CONTEXT.md` #36). |
| (linked from Files tab in Session Detail) | `screens/FilesScreen.tsx` | — | Artifact/file-change browser (`useArtifacts`/`useArtifact`). |

Full-screen routes (`/sessions/:id`, `/work/:id`) sit **outside**
`MobileAppShell` — no bottom nav, back-stack navigation via a `ChevronLeft`
button, per the mobile back-stack model. Tab routes render inside
`MobileAppShell` (persistent `ConnectionBanner` + `BottomNavigation`).

### SessionsScreen — find and manage sessions

`useSessionSearch` (`GET /api/sessions/search`) owns matching, order, sections, counts
and pages. The screen renders what it returns and never filters or sorts on its own.

- **Filters** Active, Waiting, Kept, Idle and Closed are a union: each one adds its
  sessions. A chip count is what that filter shows alone. Project and backend narrow
  the result.
- **Without text**, sessions are grouped as Active, Needs attention, Kept, Idle and
  Closed, newest activity first. A kept session that runs or waits stays in its live
  section. **With text**, one ranked list shows the best match first.
- The URL holds the search and the filters, so Back returns to the same results.
- Pinning always opens `SessionKeepSheet`, which offers the note. Nothing changes until
  it is saved.

Session Detail reads its session with `useSession` (`GET /api/sessions/{id}`), because
`useSessions` holds only the 200 most recent sessions.

Pictures with synthetic data: [before](../sessions-screen/before-phone.png) ·
[after](../sessions-screen/after-phone.png) ·
[desktop before](../sessions-screen/before-desktop.png) ·
[desktop after](../sessions-screen/after-desktop.png). Layout checks run offline in a
real browser: `web/e2e/sessions.spec.ts`.

### SessionDetailScreen — the core workspace

`screens/SessionDetailScreen.tsx` has three tabs (`chat | files | info`):

- **chat** — `components/timeline/SessionTimeline.tsx` (message thread, built
  from `useSessionTimeline` — see `DATA_FLOW.md` "Two timelines") +
  `components/timeline/Composer.tsx` (input, submit/stop, file upload).
- **files** — file changes for this session's artifacts.
- **info** — `components/timeline/SessionTurns.tsx` (LLM turn/telemetry list,
  `useSessionTurns`) + `components/system/JobsPanel.tsx` scoped to the session
  + session metadata (repo, model, affiliation).

Watched-job completions render once as system notices, keyed by job ID. Reading
the result updates that notice to consumed; delivery withdrawals and internal
audit rows stay out of chat and ordinary task history. Actual continuation
replies remain agent messages. Existing records use the same read projection.
Session usage stays visible: pending counters, recorded interim totals, recorded
zero, unavailable counters, and refresh errors are distinct states. Claude SDK
message usage supplies interim totals; the final invocation aggregate replaces
them without double counting. This requires the updated worker process; a
gateway deployment alone cannot enable live worker telemetry.

Sheets opened from the top bar: `ModelPickerSheet` (parity with Telegram
`/model`), `GitPanelSheet` (parity with `/git_status`, `/commit`,
`/commit_all` — routed through `POST /api/sessions/{id}/inspect` so it runs on
the session's **owning node**, not the gateway host).

## Component groups

```
components/
  shell/     app chrome — always mounted or gate-mounted
  sessions/  session list row + the 3 action sheets (new/model/git)
  timeline/  the chat surface (composer, message thread, turn list)
  system/    infra panels (jobs, backend usage, node detail, push)
  work/      Case/Work read-only views (A28)
  ui/        primitives — Button, StatusChip, SectionHeader
```

### `shell/` — app chrome

| File | Role |
|---|---|
| `MobileAppShell.tsx` | root layout — phone-width column, banner + nav persist, content scrolls. |
| `TokenGate.tsx` | blocks all `/api/*` calls until a `DASHBOARD_TOKEN` is present. |
| `CompactTopBar.tsx` | sticky frosted header — title + optional mono subtitle + right slot. |
| `ConnectionBanner.tsx` | derives connection state from the live poll (auth failure / unreachable / offline-with-cache) — stale data must read as visibly distinct from current. |
| `BottomNavigation.tsx` | the 3 tabs: Work, Sessions, System. |
| `TargetSelector.tsx` | pill-chip row filtering Sessions by target/node; binds live to `useTargets`. |

### `sessions/`

| File | Role |
|---|---|
| `SessionRow.tsx` | one session card: the whole card opens the session; pin and details are separate controls. |
| `SessionKeepSheet.tsx` | keeps a session and asks for the note; also edits the note or removes the keep. |
| `NewSessionSheet.tsx` | guided wizard mirroring Telegram `/session_new` — backend → node (if remote workers exist) → repo (auto-discovered or free-text path). |
| `ModelPickerSheet.tsx` | parity with `/model` — model catalog for the session's backend. |
| `GitPanelSheet.tsx` | parity with `/git_status` / `/commit` / `/commit_all`. |

### `timeline/`

| File | Role |
|---|---|
| `SessionTimeline.tsx` | renders the chat thread from `useSessionTimeline` (real transcript + optimistic sends + pending approvals + one live "running" indicator). |
| `Composer.tsx` | input box — submit/stop mutation, draft persistence via `draftStore`. Attaching stays available while a turn runs; files are picked, pasted or dropped, upload at once, and go out with the next Send, with or without text. They are part of the draft (`stores/attachmentStore.ts`) and survive leaving the screen and reloading. |
| `AttachmentList.tsx` | the files waiting for the next Send, inside the input box — progress, retry and remove per file. |
| `MessageAttachments.tsx` | the files of a sent or queued message: image grid with `ImageViewer.tsx`, and a `FileCard.tsx` per document. `lib/attachments.ts` owns the `📎 File:` lines the agent reads them from. |
| `SessionTurns.tsx` | LLM turn/telemetry list (Feature #37) — token usage per turn. |
| `RichText.tsx` | shared text-rendering helper (`lib/richText.ts`) for message bodies. |

### `system/`

| File | Role |
|---|---|
| `JobsPanel.tsx` | parity with `/jobs` — running + recently-finished watched jobs. Headerless by design (parent owns the one `SectionHeader`). |
| `BackendUsagePanel.tsx` | Backend Account + Usage (#30/#33) — **provable facts only**; token usage is not treated as quota. |
| `QuotaWindowPanel.tsx` | Observe-only provider quota windows from `/api/quota-windows`; disabled/unavailable states render explicitly, with no activation controls. |
| `NodeDetailSheet.tsx` | parity with `/node <id>` — backends, repos, load, heartbeat, reusing the already-fetched `Target` (no extra call) + `useProjects`. |
| `PushSetting.tsx` | Web Push toggle (#21) — only offers a button when push is genuinely available; otherwise states the honest unavailable-reason. |

### `work/` (A28 — read-only Case surface)

| File | Role |
|---|---|
| `WorkCaseRow.tsx` | one case row in the inbox — title/bucket/stage, no actions. |
| `CaseLineage.tsx` | compact parent/self/children tree from `/api/work/{id}/graph` — navigation only, not an editable DAG. |
| `CaseLedgerView.tsx` | the authoritative case↔entity ledger grouped by type; empty sections render explicit "none linked". |
| `CaseTimelineView.tsx` | append-only audit trail (`flow_events`) — does not duplicate the ledger's evidence links. |
| `ToneBadge.tsx` / `SessionAffiliationLabel.tsx` | bucket/role chips; the latter labels a session's Case role on the Sessions screen. |

### `ui/` — primitives

`Button.tsx`, `SectionHeader.tsx` (collapsible section pattern used across
System/Work), `StatusChip.tsx` (`SessionStatusChip`, `HealthChip`, `StatusDot`
— all derive their color from `domain/status.ts` enums, never ad hoc).

## `lib/` — pure helpers (no React, no fetch)

| File | Role |
|---|---|
| `time.ts` | `relAge()` — coarsest human-readable "how long ago" (never forces the reader to do unit math). |
| `cn.ts` | `clsx` + `tailwind-merge` class combiner (shadcn convention). |
| `richText.ts` | message-body rendering helper. |
| `activityFormat.ts` | formats live SSE activity labels. |
| `sessionActivityPresentation.ts` | maps `SessionActivityItem.kind`/`status` to label + tone for the durable timeline. |
| `workPresentation.ts` | Case bucket/status → label + tone for the Work surface. |
| `jobOwnership.ts` | resolves whether a job belongs to the current session (used to scope `JobsPanel`). |

Each has a co-located `*.test.ts` — these are the highest-value unit tests in
the frontend because the logic is pure and the input/output shapes are exactly
what the domain layer already pins down.

## Related

- [`OVERVIEW.md`](OVERVIEW.md) — stack, layering rule, directory map.
- [`DATA_FLOW.md`](DATA_FLOW.md) — which hooks feed which screens, and why
  chat/activity/timeline are three distinct sources.
- [`DEV_AND_BUILD.md`](DEV_AND_BUILD.md) — running this locally, testing, PWA.

### Home — node activity and backend usage

`HomeScreen` puts `NodeActivityCards` above backend plan usage. Counts come from
`GET /api/nodes?activity=true`: all open sessions assigned to that node, using
managed turn-ledger truth (running/queued/recovery) rather than stale busy flags.
Counts are complete; the response includes only three recent previews per state.
Tap a state count to view those sessions; tap a preview to open its conversation.
Offline cards are available through the offline count and show a red status dot.

To change a node's picture, tap its avatar on Home and choose a PNG, JPG, or WebP
under 2 MB. The center is cropped to 128×128 and saved in this browser's local
storage. Each node has a deterministic default identity. **Pictures are local to
this browser/profile**, survive reloads, and do not sync to other devices. Open
the same picker and choose **Use default identity** to reset. An agent can help
prepare an image; the operator can select it through this control.

Backend meters show plan usage, not session context fill or dollar spend. Claude
and Codex both use the quota coordinator. Claude is observed in-process by the
worker's `get_usage` control request. Codex is observed on the worker that owns
the app-server via `account/rateLimits/read` (account metadata, no turn) and
ingested by the controller; the controller never spawns Codex. Coordinator
numeric windows take precedence over the legacy 15-minute turn event for the
same provider and label. A dash means unavailable, not zero; a read error leaves
the previous good snapshot in place. The Codex app-server worker code must be
deployed/restarted before it can forward these observations. OpenCode routes to
providers and has no single plan quota. Dollar amounts remain approximate
standard API equivalents; subscription plan usage is reported by the provider
and is not calculated from token prices.
