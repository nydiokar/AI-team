"""
orchestrator.py — TaskOrchestrator
====================================
Central gateway coordinator: receives instructions from every inbound surface,
routes them to the right backend (local or remote mesh node), manages session
lifecycle, and drives the M3 Manager/Worker automation loop.

ARCHITECTURE — data flow
------------------------
  Inbound surfaces         Entry points              Execution
  ─────────────────────    ──────────────────────    ──────────────────────────
  Telegram / Web UI   ──► submit_instruction()  ──► _enqueue_task()
  .task.md file drop  ──► _handle_new_task_file()    │
  MCP manager tool    ──► invoke_manager()            ▼
                                                  _task_worker()  (pool)
                                                      │
                                              ┌───────┴────────┐
                                              ▼                ▼
                                  carrier queue admission
                                  (local backend)           (mesh node)
                                              │
                                              ▼
                                      _write_artifacts()
                                      _emit_event() / _emit_turn_telemetry()

  Autonomous (M3.4)   ──► _wake_dispatcher_loop() ──► _deliver_inbox()   (A104 agent inbox)

SECTIONS (in source order)
--------------------------
  1.  Result parsing & text extraction       (static helpers)
  2.  Backend resolution                     (_resolve_task_backend)
  3.  Startup recovery                       (restart scan, stale-session heal)
  4.  Wake dispatcher / case continuation    (M3.4)
  5.  Stale-busy reconciler + reattach       (M3 mesh, flag MESH_ENABLED)
  6.  Job completion poller                  (T3 watched-jobs, flag MESH_ENABLED)
  7.  Lifecycle — start / stop               (embedded servers, worker pool)
  8.  Task creation & enqueue                (_make_task, _enqueue_task, flow-run record)
  9.  Case management                        (open/close/arm/wait — M3/M3.4)
  10. Manager invocation                     (invoke_manager — M3.1)
  11. Flow tracking                          (flow_runs / flow_events / flow_links — M1/M2)
  12. Task submission & context injection    (submit_instruction ★, compact/restart ctx)
  13. Worker loop                            (_task_worker coroutine pool)
  14. Task execution — local path            (process_task ★)
  15. Task execution — remote path           (carrier queue admission)
  16. Artifact write                         (_write_artifacts)
  17. Error classification & retry           (_classify_error, _get_retry_strategy)
  18. Events & telemetry                     (_emit_event, _emit_turn_telemetry)
  19. Status / session recording             (get_status, _write_session_summary)
  20. Mesh routing                           (carrier assignment)
  21. Mesh DB shadow-write helpers           (_mesh_enqueue_task, reconcile)
  22. Proactive turns (reach-back)           (_handle_proactive_turn, _notify_proactive_turn)

FEATURE FLAGS (runtime-gated, all default OFF unless noted)
------------------------------------------------------------
  QUOTA_COORDINATOR_ENABLED   — observe-only quota/session-window coordinator
"""

import asyncio
import contextlib
import functools
import hashlib
import json
import logging
import os
import random
import re
import shutil
import socket
import sqlite3
import subprocess
import threading
import time
import uuid
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional
from zoneinfo import ZoneInfo

from pydantic import BaseModel

from src.core.timeutil import now_iso, parse_iso

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

from config import config
from src.backends.registry import build_backends
from src.bridges import LlamaMediator
from src.core import (
    ITaskOrchestrator,
    SessionStatus,
    Task,
    TaskPriority,
    TaskResult,
    TaskStatus,
    TaskType,
)
from src.core.access import VIOLATED_ACCESS, AccessError, parse_access
from src.core.failure_markers import (
    QUOTA_FAILURE_LABEL_MARKERS,
    RATE_LIMIT_MARKERS,
    UPSTREAM_STATUS_RE,
    USAGE_LIMIT_MARKERS,
    error_bearing_stdout_lines,
    error_bearing_values,
    error_detail_without_stdout,
    mark_reply_mirror,
    stdout_is_reply_mirror,
)
from src.core.interfaces import Session
from src.core.session_task_queue import SessionTaskQueue
from src.services import (
    AsyncFileWatcher,
    NotificationService,
    PathResolver,
    SessionService,
    SessionStore,
    TaskParser,
    WorkflowService,
)
from src.services.session_service import STORE_FAILURES
from src.services.session_store import SessionEditRefused
from src.validation.engine import ValidationEngine

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from src.control.db import CaseObligationInput, MeshDB
    from src.control.turn_queue import StagedFileRef
    from src.control.turn_scheduler import PreparedTurn


#: [quota-resume] The error classes that mean "the provider refused the turn
#: because the account's quota/rate window is spent" — a PAUSE, not a failure of
#: the agent or the harness. The single vocabulary every quota-aware branch reads
#: (session status, Case pause record, resume proposal, retry policy).
QUOTA_PAUSE_ERROR_CLASSES: tuple[str, ...] = ("usage_limit", "rate_limit")

#: [A97] Backend-provided error classes ``_classify_error`` takes as-is instead
#: of re-reading text. The Claude driver derives them from structured signals
#: (``subtype``, ``api_error_status``, a rejected ``RateLimitEvent``, the stream
#: dying before a terminal result) or from the SDK's own error string — never
#: from the agent's reply. Deliberately limited to classes this classifier
#: already returns, so no class reaches the retry policy that it has no entry
#: for; other backend classes (``session_lost``, ``permission_block``,
#: ``transient``, ...) are still re-derived from text. ``usage_limit`` is
#: preferred too, but routed through ``_usage_limit_class``.
PREFERRED_BACKEND_ERROR_CLASSES: tuple[str, ...] = (
    "max_turns",
    "upstream_error",
    "sdk_stream_closed",
    "context_overflow",
    "rate_limit",
    "auth",
)

#: [transient-resume] Error classes that mean "a transient PROVIDER-side failure,
#: not a broken session or a spent quota" — an Anthropic 5xx (``api_error_status
#: >= 500`` ⇒ ``upstream_error``, which is exactly what a 529 Overloaded lands as;
#: see ``_classify_error``). Deliberately NOT ``network``: that class mixes local
#: driver deaths (``terminated process``, ``cannot write to``) that are not a
#: provider overload and must not be auto-retried into a loop. A turn in one of
#: these classes that goes terminal (its in-process burst retries exhausted) keeps
#: the session REUSABLE and PAUSES the Case on a short escalating backoff.
TRANSIENT_PAUSE_ERROR_CLASSES: tuple[str, ...] = ("upstream_error",)

#: [transient-resume] The escalating fixed backoff (seconds) between auto-retries
#: of a transient-paused Case. A 529 carries no ``resetsAt`` — the provider gives
#: no reopen instant — so unlike the quota seam this is a timer, bounded by its own
#: length: the Nth pause in the rolling window waits ``[N-1]`` seconds, and once N
#: exceeds ``len(...)`` the retry budget is spent (``flow.transient_pause_exhausted``
#: + escalate). Four attempts spanning ~8.5 min covers a typical overload window.
TRANSIENT_PAUSE_BACKOFF_SEC: tuple[int, ...] = (30, 60, 120, 300)

#: [transient-resume] Rolling window over which consecutive transient pauses are
#: counted to pick the backoff / detect budget exhaustion. Long enough to hold the
#: whole escalating sequence, short enough that an unrelated 529 hours later starts
#: fresh at attempt 1 — so the bound self-resets without a 'retry finally
#: succeeded' hook (worker task.finished events on the same Case cannot be used as
#: that signal, they are not the Manager's own turn).
TRANSIENT_PAUSE_WINDOW_SEC: int = 900

#: [transient-resume] Cap on how much of the failed turn's instruction is stored on
#: the pause ledger so the retry can re-run the EXACT turn. A Manager continuation/
#: operator instruction is modest; anything larger falls back to a generic
#: re-derive-from-ledger retry rather than bloating flow_events.
_TRANSIENT_FAILED_PROMPT_CAP: int = 16_000

#: Approval ``action`` vocabulary for the two Case-level operator decisions.
#: Both are Case-scoped (no task_id, no session_id) — see ApprovalService.request's
#: ``case_id`` argument.
CASE_RESPAWN_APPROVAL_ACTION = "case_manager_respawn"
CASE_RESUME_APPROVAL_ACTION = "case_resume"


def _case_approval_expiry() -> str:
    """ISO deadline after which an unactioned Case-level proposal (respawn/resume)
    auto-expires instead of wedging the Case forever. Bounded by
    ``CASE_APPROVAL_TTL_SEC`` (default 7 days) — long enough for an operator who is
    away, short enough that a forgotten proposal cannot block a close indefinitely.
    Module-level (not a method) so duck-typed orchestrator fakes need not stub it."""
    ttl = 604800
    try:
        ttl = max(3600, int(os.getenv("CASE_APPROVAL_TTL_SEC", "") or ttl))
    except (TypeError, ValueError):
        pass
    return (datetime.now(UTC) + timedelta(seconds=ttl)).isoformat()


CACHE_HEARTBEAT_PROMPT = (
    "[cache-heartbeat]\n"
    "The gateway is waking this session only to keep the Claude Code prompt cache warm\n"
    "while you are waiting on durable long-running work.\n\n"
    "Do not call tools. Do not inspect files. Do not make decisions.\n"
    "Reply exactly CACHE_HEARTBEAT_OK.\n\n"
    "If you are not actually waiting on useful work, reply exactly STOP_CACHE_HEARTBEAT."
)

#: Early supervision checkpoint. Not a blind ping — a deliberate step-back that
#: tells the Manager to assess the work it is waiting on and act if warranted.
#: May use tools. The CONTINUE/CONCLUDE token drives the controller lifecycle.
CACHE_HEARTBEAT_AWARENESS_PROMPT = (
    "[supervision-checkpoint]\n"
    "This is a periodic checkpoint on the work you are currently waiting on.\n"
    "Step back and assess it honestly — use your tools if it helps (the latest\n"
    "worker activity, the case and task state, the repository, the machine):\n"
    "  - Is the work you are waiting on still genuinely in progress and on track\n"
    "    toward the goal?\n"
    "  - Is anything stuck, stalled, drifting from the goal, already finished, or\n"
    "    lost?\n"
    "  - Is the thing you are waiting for actually still coming, or are you\n"
    "    waiting on nothing?\n"
    "Then decide, and take action if action is warranted (nudge, re-scope, or\n"
    "re-dispatch). End your reply with exactly one of these tokens on its own line:\n"
    "  CONTINUE_SUPERVISION  — the work is live and worth continuing to oversee.\n"
    "  CONCLUDE_SUPERVISION  — the work is done, abandoned, or no longer worth\n"
    "                          waiting on (including once you have resolved it)."
)

#: Late decision checkpoint. Deliberately says NOTHING about caches, heartbeats,
#: timeouts, or any infrastructure — the Manager reasons only about the work's
#: stage and quality. Its CONTINUE here is the sole trigger that renews the
#: heartbeat budget; the mapping is invisible to the Manager by design.
CACHE_HEARTBEAT_DECISION_PROMPT = (
    "[supervision-checkpoint]\n"
    "This is a checkpoint on the work you are overseeing. Take stock of where it\n"
    "stands right now — its stage, what remains, and whether it is meeting the bar\n"
    "you set. Use your tools if you need to look.\n"
    "Then make a deliberate call, based only on the state of the work. End your\n"
    "reply with exactly one of these tokens on its own line:\n"
    "  CONTINUE_SUPERVISION  — this work still needs your active oversight and you\n"
    "                          intend to see it through.\n"
    "  CONCLUDE_SUPERVISION  — it is complete, blocked on something you cannot\n"
    "                          move, or should be wrapped up, escalated, or\n"
    "                          abandoned."
)


def _select_cache_heartbeat_prompt(beat_number: int, max_beats: int) -> str:
    """Pick a beat's prompt. When checkpoints are enabled, two beats become
    deliberate supervision checkpoints — an early awareness beat and a late
    decision beat (``max_beats - 1``) — and every other beat stays the blind
    keep-warm ping."""
    from src.control.db import cache_heartbeat_awareness_beat

    decision_beat = max(1, int(max_beats or 0) - 1)
    if beat_number == decision_beat:
        return CACHE_HEARTBEAT_DECISION_PROMPT
    awareness_beat = cache_heartbeat_awareness_beat()
    if awareness_beat < decision_beat and beat_number == awareness_beat:
        return CACHE_HEARTBEAT_AWARENESS_PROMPT
    return CACHE_HEARTBEAT_PROMPT


#: [A82 Stage 4d] A managed cache-heartbeat turn is optional work with a
#: deadline: if it has not STARTED within this many seconds of admission it is
#: withdrawn (at the head by the scheduler, at claim by the ledger) — never a
#: late heartbeat competing with real work.
MANAGED_HEARTBEAT_TTL_SEC = 300

#: [A84] Managed-completion effects consumer: failed passes (a raising notifier
#: or a failing idempotent effect) a row may take before it is ``failed``
#: (visible), rows per pass (ids only), and the cadence of the unconditional
#: sweep while nothing is enrolled (every Nth pass; otherwise zero reads).
MANAGED_EFFECTS_MAX_ATTEMPTS = 5
MANAGED_EFFECTS_BATCH = 25
MANAGED_EFFECTS_IDLE_SWEEP_EVERY = 20
#: [A84] A notification that has not returned by then has an UNKNOWN delivery
#: outcome: it is closed (never re-sent) instead of stalling the consumer.
MANAGED_EFFECTS_NOTIFY_TIMEOUT_SEC = 60.0
#: [A84 review F2/N1] On a gateway stop, a fenced send in flight gets this long
#: to finish and be marked (the fence is already committed before the send).
#: Kept well inside the container stop budget (compose ``stop_grace_period``).
MANAGED_EFFECTS_SHUTDOWN_GRACE_SEC = 4.0
#: [A84 review F3] A ``notifying`` fence older than the notify timeout plus
#: this slack is abandoned (its holder died); a younger one may be in flight.
MANAGED_EFFECTS_FENCE_SLACK_SEC = 30.0


def _transient_db_error(err: BaseException) -> bool:
    """[A84 review N2] A DB backing failure (write-lock / busy deadline,
    ``database is locked``) is transient contention, not a defect of the row:
    it is retried on the next pass and never counts toward the attempt limit."""
    import sqlite3

    from src.control.turn_queue import BackingStoreError

    return isinstance(err, (BackingStoreError, sqlite3.OperationalError))


def _effect_error(label: str, err: BaseException) -> str:
    """An effect failure line; transient DB failures are tagged so they do not
    count toward ``MANAGED_EFFECTS_MAX_ATTEMPTS``."""
    return f"{'transient ' if _transient_db_error(err) else ''}{label}: {err}"


def _managed_fence_abandoned(fence: str) -> bool:
    """[A84 review F3] True when the notify fence ``"<epoch>:<nonce>"`` has
    outlived any live holder's bounded send + mark (an unreadable fence is
    treated as abandoned)."""
    try:
        taken = float(str(fence).split(":", 1)[0])
    except (TypeError, ValueError):
        return True
    return (
        time.time() - taken > MANAGED_EFFECTS_NOTIFY_TIMEOUT_SEC + MANAGED_EFFECTS_FENCE_SLACK_SEC
    )


def _edit_session_if(
    store: Any,
    session_id: str,
    still: Callable[[Session], bool],
    edit: Callable[[Session], None],
    *,
    touch: bool = True,
) -> Session | None:
    """Apply ``edit`` in one transaction, only while ``still`` holds for the stored
    session. None, and nothing written, when it moved on or could not be stored."""
    from src.control.turn_queue import BackingStoreError

    def checked(current: Session) -> None:
        if not still(current):
            raise SessionEditRefused("session_moved", current)
        edit(current)

    try:
        return store.mutate(session_id, checked, touch=touch)
    except SessionEditRefused:
        return None
    except BackingStoreError as e:
        logger.warning("event=session_repair_deferred session_id=%s err=%s", session_id, e)
        return None


def _busy_with_same_turn(seen: Session) -> Callable[[Session], bool]:
    """Still BUSY with the turn it was judged on, and not written since."""
    task_id, updated_at = seen.last_task_id, seen.updated_at
    return lambda current: (
        current.status == SessionStatus.BUSY
        and current.last_task_id == task_id
        and current.updated_at == updated_at
    )


async def _reconcile_heartbeat_leases(db: Any) -> None:
    """[A82 Stage 4d] Run the durable heartbeat finalizer (bounded) off the
    event loop. No read at all while no session is enrolled; errors are logged
    and retried on the next tick (leases stay linked)."""
    if await asyncio.to_thread(db.any_session_enrolled) is False:
        return
    try:
        await asyncio.to_thread(db.reconcile_heartbeat_finalizers)
    except Exception as e:  # noqa: BLE001
        logger.warning("event=heartbeat_finalizer_failed err=%s", e)


def _cache_heartbeat_evidence_sufficient(db: Any, session_id: str) -> bool:
    """Recent cache-token evidence clears the heartbeat threshold (the cache is
    worth keeping warm). Shared by admission-time eligibility and the A82
    Stage 4d activation-time revalidation."""
    evidence = db.recent_cache_evidence(session_id)
    min_tokens = 0
    try:
        from src.control.db import cache_heartbeat_min_cache_tokens

        min_tokens = cache_heartbeat_min_cache_tokens()
    except Exception:
        min_tokens = 100_000
    token_sum = int((evidence or {}).get("cache_read_tokens") or 0) + int(
        (evidence or {}).get("cache_creation_tokens") or 0
    )
    return token_sum >= min_tokens


#: [quota-resume] How a paused Case comes back.
#:   ``in_place``      — one turn into the SAME (still alive, AWAITING_INPUT)
#:                       Manager session. Keeps the full conversation; the
#:                       provider re-writes the whole prompt cache because the
#:                       cache TTL expired hours ago, which is the expensive part.
#:   ``fresh_manager`` — a NEW role-full Manager session on the SAME Case,
#:                       reconstructed from the Case ledger (get_case_brief). The
#:                       cheap path: it carries the objective, criteria, worker
#:                       verdicts and open waits, not the transcript. This is the
#:                       ONLY correct choice when the old session is dead.
#: Neither is a fork: both stay on the same ``flow_run_id`` and never re-open or
#: re-scope the objective.
CASE_RESUME_MODES: tuple[str, ...] = ("in_place", "fresh_manager")

#: Prefer retaining a small conversation. No observed cache-expiry evidence is
#: available here, so pause age must not imply a free/warm resume.
RESUME_IN_PLACE_MAX_CACHE_TOKENS: int = 100_000


#: [quota-resume] The wall-clock reset instant the provider states IN WORDS on its
#: own refusal: "You've hit your session limit · resets 8:20pm (Europe/Kiev)".
#: Requires an explicit IANA zone in parentheses ON PURPOSE — a bare "resets
#: 4:30pm" is printed in the timezone of whatever machine ran the CLI (often a
#: remote node, not this gateway), so interpreting it here would silently invent a
#: boundary hours off. Unqualified wording stays unparsed, exactly as before.
_LIMIT_RESET_CLOCK_RE = re.compile(
    r"resets?\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*([ap])\.?m\.?\s*\(([A-Za-z]+/[A-Za-z_\-+]+)\)",
    re.IGNORECASE,
)

#: A five-hour window can never reopen more than ~5h out, and no quota refusal
#: names a boundary a day away. Anything beyond this is a misparse, not a reset.
_LIMIT_RESET_MAX_AHEAD = timedelta(hours=25)

#: [quota-resume] How long a pause with NO recorded reset instant may wait for a
#: telemetry reading younger than itself before it gives up and asks anyway.
#: Longer than the five-hour window, short of the weekly one: past this, quota is
#: either back or the instrument is dead, and both mean "ask the operator".
_QUOTA_BLIND_WAIT_MAX = timedelta(hours=5, minutes=30)

#: Tolerance for the ordinary race where the observer polls in the same moment
#: the provider refuses the turn — such a reading is contemporaneous, not stale.
_QUOTA_RESTORE_READING_GRACE = timedelta(seconds=60)

#: A respawn the database keeps refusing looks like an outage at first. This many
#: attempts in a row are no longer one, and the operator is told.
_RESPAWN_ESCALATE_AFTER = 3
_RESPAWN_RETRIES_MAX = 256


class _RespawnRetry(BaseModel):
    """How often replacing one dead Manager failed, and when to try again
    (``time.monotonic``)."""

    failures: int = 0
    not_before: float = 0.0
    escalated: bool = False


def _reset_at_from_limit_text(text: str, *, now: datetime | None = None) -> str | None:
    """[quota-resume] The provider's own reset instant, recovered from the WORDS of
    its refusal, as a UTC ISO string — or ``None``.

    This exists because the structured ``rate_limit_event.resetsAt`` is NOT
    present on every path (notably a turn executed on a remote mesh node), while
    the human-readable phrase is. Live on 2026-08-19 the harness held
    "resets 8:20pm (Europe/Kiev)" — i.e. 17:20Z, the correct answer to the second
    — and used it only to render a label, so the Case recorded ``reset_at: null``
    and proposed a resume an hour before quota actually returned.

    The named zone is authoritative; the DATE is not stated, so the next
    occurrence of that wall-clock time is taken (a small grace window means a
    boundary that just passed reads as "now", not "tomorrow").
    """
    if not isinstance(text, str) or not text.strip():
        return None
    match = _LIMIT_RESET_CLOCK_RE.search(text)
    if match is None:
        return None
    hour_s, minute_s, meridiem, zone_name = match.groups()
    try:
        zone = ZoneInfo(zone_name)
    except Exception:
        return None
    try:
        hour = int(hour_s)
        minute = int(minute_s or 0)
    except (TypeError, ValueError):
        return None
    if not (1 <= hour <= 12) or not (0 <= minute <= 59):
        return None
    if meridiem.lower() == "p":
        hour = hour if hour == 12 else hour + 12
    elif hour == 12:
        hour = 0
    current = (now or datetime.now(UTC)).astimezone(zone)
    candidate = current.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate < current - timedelta(minutes=5):
        candidate += timedelta(days=1)
    if candidate - current > _LIMIT_RESET_MAX_AHEAD:
        return None
    return candidate.astimezone(UTC).isoformat()


def _parse_iso_utc(value: Any) -> datetime | None:
    """[quota-resume] Tolerant ISO → tz-aware UTC datetime, ``None`` on anything
    unparseable. Quota telemetry is an EXTERNAL reading: a missing/garbage
    timestamp must degrade the decision, never raise into a dispatcher tick."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return parse_iso(value.strip().replace("Z", "+00:00")).astimezone(UTC)
    except Exception:
        return None


def is_quota_pause_result(result: TaskResult) -> bool:
    """[quota-resume] True when a turn ended because the quota window is spent.

    Keyed ONLY on the structured ``error_class`` that ``_classify_error`` /
    ``classify_error_text`` already derive from the SDK's ``api_error_status``
    (429) and the provider's limit wording. Deliberately NOT a second free-text
    scan of ``output``: the agent's own reply legitimately contains phrases like
    "rate limit" when it is *writing code about* rate limiting, and a text gate
    there would silently convert a genuine hard failure into a "paused" Case.
    One classifier, one vocabulary.
    """
    if result.success:
        return False
    return str(getattr(result, "error_class", "") or "").lower() in QUOTA_PAUSE_ERROR_CLASSES


def is_transient_provider_pause_result(result: TaskResult) -> bool:
    """[transient-resume] True when a turn ended on a terminal transient
    provider-side failure (an Anthropic 5xx / 529 Overloaded ⇒ ``upstream_error``).

    Keyed ONLY on the structured ``error_class`` the classifier already derived
    from the SDK's ``api_error_status`` — never a second free-text scan (same
    discipline as :func:`is_quota_pause_result`: the agent's own reply can contain
    the words "server error" while writing code, and a text gate there would
    silently pause a genuine hard failure). By the time this is read the in-process
    burst retries have already been spent, so reaching here means the overload
    outlived the quick-retry budget and the Case should pause on the longer
    backoff.
    """
    if result.success:
        return False
    return str(getattr(result, "error_class", "") or "").lower() in TRANSIENT_PAUSE_ERROR_CLASSES


def _is_salvaged_backend_finalization_error(result: TaskResult) -> bool:
    """True when a backend failed its terminal wrap-up after producing useful work.

    The task still failed for audit/review purposes. The distinction is only for
    the reusable session status: do not leave the session in ERROR when the
    operator has a salvaged reply/file evidence to inspect and can continue.

    Gates (all must hold):
      - the terminal result is a backend ``error_during_execution`` — the SDK
        ends the turn normally after the agent's work, so this is NOT a hard
        execution failure. The marker lives in the raw transcript (raw_stdout),
        or in the diagnostic tail (raw_stderr / error_detail) for older rows
        where the gateway mirrored raw_stdout=output;
      - ``output`` is the driver's honest salvaged reply, i.e. it starts with the
        salvage banner AND carries agent content beyond that banner (a bare
        error string like "backend failed" is not salvage).

    A quota pause is NOT salvage and is deliberately not handled here: it keeps
    the session alive via :func:`is_quota_pause_result` in
    :func:`_session_status_after_result`, but it must keep reporting the turn as
    failed (no work was produced) — see :func:`_reclassify_salvaged_turn_success`.

    Deliberately does NOT depend on ``error_class == "backend_error"``: every
    call site reclassifies via ``_classify_error`` (which never returns that
    value) — the original gate could never fire. And it does NOT require
    ``files_modified``: work that is already committed leaves it empty while the
    agent still produced a real reply.
    """
    if result.success:
        return False
    from src.services.result_text import has_salvaged_progress

    return has_salvaged_progress(
        result.output,
        result.raw_stdout,
        result.raw_stderr,
        getattr(result, "error_detail", ""),
    )


def _reclassify_salvaged_turn_success(result: TaskResult) -> TaskResult:
    """Flip a salvaged-but-terminally-errored turn to success.

    ``_is_salvaged_backend_finalization_error`` already tells the session layer
    to resume (``AWAITING_INPUT``) for these turns: the SDK's terminal wrap-up
    failed *after* the agent finished real, deliverable work, OR the failure is
    a quota/rate limit (not a real execution failure). Task status, turn
    telemetry, session history, and the ``mesh_tasks`` row all key off
    ``result.success`` independently of that session-status check, so without
    this fixup they keep surfacing the turn as failed to the operator even
    though nothing about the agent's or harness's actual outcome failed.
    ``errors``/``raw_stdout``/``raw_stderr``/``error_class`` are left untouched
    so the original signal is still there for anyone who inspects the turn —
    only the terminal success flag changes.
    """
    if _is_salvaged_backend_finalization_error(result):
        result.success = True
    return result


async def _run_whole_step[T](step: Callable[[], T]) -> T:
    """Run one consistent group of blocking calls in a thread. A cancelled caller sees
    the cancellation only after the step has ended, so what it cleans up is settled."""
    return await _await_to_end(asyncio.ensure_future(asyncio.to_thread(step)))


def _runs_to_end[**P, T](
    operation: Callable[P, Coroutine[Any, Any, T]],
) -> Callable[P, Coroutine[Any, Any, T]]:
    """For an operation of several committed steps: a cancelled caller sees the
    cancellation only after the last one, so none is left without the next."""

    @functools.wraps(operation)
    async def run(*args: P.args, **kwargs: P.kwargs) -> T:
        return await _await_to_end(asyncio.ensure_future(operation(*args, **kwargs)))

    return run


async def _await_to_end[T](work: asyncio.Future[T]) -> T:
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        while not work.done():
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait({work})
        if not work.cancelled():
            work.exception()  # the cancellation outranks the step's own failure
        raise


def _one_resume_per_case(
    resume: Callable[..., Coroutine[Any, Any, dict[str, Any]]],
) -> Callable[..., Coroutine[Any, Any, dict[str, Any]]]:
    """One resume per Case at a time in this process. Because of that, a claim this
    host still holds on the Case's resume lease belongs to no running resume and may
    be given back."""

    @functools.wraps(resume)
    async def run(self: Any, case_id: str, **kwargs: Any) -> dict[str, Any]:
        if case_id in self._resumes_running:
            return {
                "ok": False,
                "reason": "resume_in_flight",
                "case_id": case_id,
                "mode": kwargs.get("mode") or "",
                "session_id": None,
            }
        self._resumes_running.add(case_id)
        try:
            return await resume(self, case_id, **kwargs)
        finally:
            self._resumes_running.discard(case_id)

    return run


def _token_json(raw: Any) -> dict[str, Any]:
    """[A82 Stage 4e] A stored JSON column as a dict ({} when absent/garbled)."""
    if isinstance(raw, dict):
        return raw
    try:
        out = json.loads(raw) if raw else {}
    except (TypeError, ValueError, RecursionError):
        return {}
    return out if isinstance(out, dict) else {}


def _seat_alive(session: Any) -> bool:
    """A Manager session that can still take a turn: not closed, cancelled, or lost."""
    return (
        session is not None
        and session.status not in (SessionStatus.CLOSED, SessionStatus.CANCELLED)
        and not TaskOrchestrator._is_restart_dead_session(session)
    )


def _respawn_round(db: Any, case_id: str, session_id: str) -> tuple[int, bool]:
    """The wake round about to run (completed rounds + 1, [A104]) and whether its
    automatic respawn was already spent on an earlier dead session."""
    from src.control.db import respawn_task_id

    generation = int(db.inbox_rounds_used(case_id)) + 1
    previous = db.get_task(respawn_task_id(case_id, generation))
    payload = _token_json(previous["payload"]) if previous else {}
    spent = (
        previous is not None
        and bool(previous.get("status") == "completed" or payload.get("new_session_id"))
        and payload.get("dead_session_id") != session_id
    )
    return generation, spent


def _operator_stop_held(db: Any, session_id: Any) -> bool:
    """[A82 Stage 4b rework 2] True iff ``session_id`` carries the durable
    operator-stop hold (managed stop). Case automation (wake dispatcher, crash
    respawn, transient / quota resume) must neither wake nor replace such a
    session — only an operator action releases it. No read at all while no
    session is enrolled (legacy byte-identical); an unreadable record is
    treated as HELD (automation skips this tick, fail closed). ``session_id``
    may be a zero-arg callable, resolved only after the enrollment
    short-circuit (no lookup at all while nothing is enrolled)."""
    if db is None:  # guard-unknown-ok: file-only mode has no operator-stop ledger
        from src.control.db import db_open_failed

        return db_open_failed()
    try:
        if db.any_session_enrolled() is False:
            return False
        sid = str((session_id() if callable(session_id) else session_id) or "").strip()
        if not sid:
            return False
        return bool(db.operator_stop_hold(sid))
    except Exception:
        logger.warning("event=operator_stop_hold_unreadable", exc_info=True)
        return True


def _session_status_after_result(
    result: TaskResult, *, cancel_requested: bool = False
) -> SessionStatus:
    # [quota-resume] A quota pause keeps the session REUSABLE: nothing about the
    # session broke, the provider simply refused the turn until the window
    # resets, so ERROR would be a lie that also makes the Case unresumable
    # (the Wake-Dispatcher only ever wakes an AWAITING_INPUT Manager). The turn
    # itself still reports failed — see is_quota_pause_result.
    if (
        result.success
        or _is_salvaged_backend_finalization_error(result)
        or is_quota_pause_result(result)
    ):
        return SessionStatus.AWAITING_INPUT
    # [transient-resume] A terminal transient provider 5xx (529 Overloaded) did not
    # break the session — the provider refused the turn while overloaded — so ERROR
    # would be a lie that also strands the Case (the Wake-Dispatcher only ever wakes
    # an AWAITING_INPUT Manager). The turn itself still reports failed — see is_transient_provider_pause_result.
    if is_transient_provider_pause_result(result):
        return SessionStatus.AWAITING_INPUT
    if cancel_requested or any(
        "cancelled" in str(error).lower() for error in (result.errors or [])
    ):
        return SessionStatus.CANCELLED
    return SessionStatus.ERROR


def _session_dispatch_payload(session: Any) -> dict[str, Any]:
    """Serialize a Session into the ``payload["session"]`` dict a worker node
    reconstructs via ``_make_session_from_payload``.

    ``case_role`` MUST travel here: the node's driver applies the Manager
    role boot (``_role_boot`` — role prompt + scoped manager tools) off
    ``session.case_role``. Omitting it made a Manager pinned to a node boot as
    a bare, role-less session (the A43 finding) — the whole point of this fix.

    ``role_boot`` MUST travel for the identical reason: it is the Worker-role
    tier opt-in the driver's ``_role_boot`` reads to apply the Worker role prompt
    + tools. Dropping it makes a node-pinned role-ful worker boot role-less
    (same carrier-coupling class as ``case_role``).

    ``model`` MUST be resolved here (gateway-side), not sent as the raw
    ``session.model`` field. A remote node has no visibility into the
    gateway's ``CLAUDE_DEFAULT_MODEL`` — an unresolved/empty model let the
    node's own local Claude CLI installation pick its own default, which can
    silently diverge from the gateway's configured default.
    """
    from config.models import resolve_model

    return {
        "session_id": session.session_id,
        "backend": session.backend,
        "repo_path": session.repo_path,
        "backend_session_id": session.backend_session_id,
        "model": resolve_model(session),
        "effort": getattr(session, "effort", None),
        "machine_id": session.machine_id,
        "telegram_chat_id": session.telegram_chat_id,
        "telegram_thread_id": session.telegram_thread_id,
        "owner_user_id": session.owner_user_id,
        "last_user_message": session.last_user_message,
        "driver_type": session.driver_type,
        "driver_status": session.driver_status,
        "cache_health": session.cache_health,
        "cache_unhealthy_count": session.cache_unhealthy_count,
        "previous_backend_session_ids": session.previous_backend_session_ids or [],
        "case_role": getattr(session, "case_role", None) or None,
        "current_case_id": getattr(session, "current_case_id", None) or None,
        "role_boot": getattr(session, "role_boot", None) or None,
        # [#475] Raw on purpose: the claim compares these with the session row.
        "access": getattr(session, "access", None),
        "access_read_root": getattr(session, "access_read_root", None),
    }


def archive_task_file(
    source_path_str: str,
    task_id: str,
    status_value: str,
    processed_dir: Path,
) -> Path | None:
    """Move one completed task file into the archive directory.

    Synchronous on purpose: callers run it via ``asyncio.to_thread`` so the
    filesystem work (mkdir/exists/replace) never blocks the event loop. Return
    the target path only when a file was actually moved, so the caller emits
    ``task_archived`` for real moves alone.
    """
    source_path = Path(source_path_str)
    processed_dir.mkdir(parents=True, exist_ok=True)
    if source_path.exists() and source_path.parent != processed_dir:
        target_path = processed_dir / f"{task_id}.{status_value}.task.md"
        source_path.replace(target_path)
        return target_path
    return None


def resolve_control_api_hosts(
    control_api_host: str,
    tailscale_ip: str,
    control_api_bind_host: str = "",
) -> list[str]:
    """Bind hosts for the embedded Control API (UI + read/control surface).

    Fail-closed, and NEVER the LAN/public interface by default — the UI serves the
    dashboard token in-page (``control_api._mount_web_ui``), so any bound-but-
    untrusted interface hands that token to whoever can reach it.

      - An explicit ``CONTROL_API_BIND_HOST`` is honored verbatim (single bind).
        It exists for bridged containers, where the process cannot bind the host's
        Tailscale address. Docker controls external exposure with port publishing.
      - Otherwise an explicit ``CONTROL_API_HOST`` is honored verbatim (single bind). This is
        the operator override; ``0.0.0.0`` here is a deliberate LAN-exposure choice.
      - Otherwise bind BOTH ``127.0.0.1`` (local clients — the in-gateway Manager
        MCP, health probes, an SSH tunnel) AND this node's Tailscale IP (a remote
        mesh Manager, reachable only by tailnet peers). The LAN interface stays
        unbound, keeping the in-page token inside the two trusted zones.

    Returns the ordered, de-duplicated list of hosts to bind.
    """
    explicit_bind: str = (control_api_bind_host or "").strip()
    if explicit_bind:
        return [explicit_bind]
    explicit: str = (control_api_host or "").strip()
    if explicit:
        return [explicit]
    hosts: list[str] = ["127.0.0.1"]
    ts: str = (tailscale_ip or "").strip()
    if ts and ts not in hosts:
        hosts.append(ts)
    return hosts


class HarnessAdmissionBlocked(Exception):
    """Raised by `_enqueue_task` when admission refuses a task at the queue
    choke point (e.g. ``local_execution_disabled`` on a controller-only host).

    Raised — not returned — so no caller can mistake a blocked task for an
    accepted one (there is no `task_id` to hand back). Callers that face an
    operator (Telegram, control API) catch this and surface a clear
    refusal result instead of a generic error.
    """

    def __init__(self, task_id: str, reason: str):
        self.task_id = task_id
        self.reason = reason
        super().__init__(f"task {task_id} blocked at admission: {reason}")


class TaskOrchestrator(ITaskOrchestrator):
    """Central gateway coordinator (see module docstring for the full nav map).

    Responsibilities (current, post-M3):
    - Receive instructions from Telegram, Web UI, .task.md files, and the MCP
      manager tool surface; enqueue them through a single admission gate.
    - Route session tasks to the right backend (local pool or mesh-remote node)
      while enforcing hard session-affinity (pinned sessions NEVER relocate).
    - Drive the M3 Manager/Worker automation loop: role-boot a Manager session,
      dispatch workers, gate on review.* verdicts, close on criteria met.
    - Run the M3.4 Wake-Dispatcher: autonomous case continuation without operator
      pokes.
    - Persist artifacts (mesh_tasks DB canonical; results/*.json fallback),
      maintain artifact index, emit structured events and LLM-turn telemetry.
    - Own the embedded task server (mesh) and embedded control API (Web UI).

    Threading / async model:
    - File-system events arrive from a watchdog thread → marshalled onto the
      asyncio event loop via asyncio.Queue.
    - Worker coroutines (_task_worker) run as asyncio.Tasks against the loop.
    - Background loops (wake-dispatcher, stale-busy reconciler, job poller) are
      also asyncio.Tasks on the same loop — NEVER spawn threads for these.
    - The mesh task server runs embedded on this same event loop (MESH_ENABLED).

    Key seams / do-not-cross rules:
    - session.machine_id is a HARD correctness boundary: a pinned session's turn
      runs on that machine or waits — never silently relocates.
    - DB (mesh.db) is canonical. state/sessions/<id>.json is the fallback/audit
      trail — it is NEVER deleted and NEVER the sole source of truth.
    - All new feature behavior is flag-gated (default OFF ⇒ byte-identical legacy).
      See FEATURE FLAGS in the module docstring.
    """

    def __init__(self):
        # Initialize core components
        self.task_parser = TaskParser()
        self.file_watcher = AsyncFileWatcher(config.system.tasks_dir)
        self.llama_mediator = LlamaMediator()
        self.session_store = SessionStore()
        # Lazily constructed on first use (mirrors self.quota_coordinator) — DB
        # readiness at __init__ time is not guaranteed. See _ensure_approval_service.
        self.approval_service = None
        self.session_service = SessionService(
            self.session_store,
            remote_close_dispatcher=self._dispatch_remote_close,
            managed_close=self._close_managed_session,
        )
        self.workflow_service = WorkflowService()
        self._backends = build_backends()
        from src.control.telemetry_sink import build_runtime_telemetry_sink

        self._telemetry_sink = build_runtime_telemetry_sink(
            node_id=socket.gethostname(),
            logs_dir=config.system.logs_dir,
            is_gateway=True,
        )
        with contextlib.suppress(Exception):
            replay = getattr(self._telemetry_sink, "replay_spool", None)
            if callable(replay):
                replay()

        # Task management
        self.task_queue = SessionTaskQueue(config.system.max_queue_size, self._codex_queue_key)
        self._codex_task_locks: dict[str, asyncio.Lock] = {}
        self.active_tasks: dict[str, Task] = {}
        self._resumes_running: set[str] = set()  # Case ids; see resume_case
        self.task_results: dict[str, TaskResult] = {}

        # System state
        self.running = False
        self.worker_tasks: list[asyncio.Task] = []
        # Embedded mesh task server (started only when MESH_ENABLED) — shares the
        # gateway event loop so get_registry() is the same singleton dispatch uses.
        self._embedded_task_server = None
        # Embedded control API (read surface for the Web UI) — shares the gateway
        # event loop so it reads the live SessionService / NodeRegistry. U1.
        # A list: the API may bind more than one interface (loopback + Tailscale IP)
        # so local clients and a remote mesh Manager reach it without exposing the LAN.
        self._embedded_control_apis: list = []

        # Component status
        self.component_status = {
            "claude_available": False,
            "llama_available": False,
            "file_watcher_running": False,
        }
        # In-memory lock to prevent duplicate processing of the same task file
        self._inflight_paths: set[str] = set()

        logger.info("TaskOrchestrator initialized")

        # ------------------------------------------------------------------
        # Remaining init: queue state, reconcile handles, background-task
        # handles, and optional interfaces. All flag-gated subsystems are
        # built ONLY when their flag is ON so a disabled path has zero
        # side-effects (no DB file, no background coroutine, no import cost).
        # ------------------------------------------------------------------
        self.validation_engine = ValidationEngine()
        # Ensure logs directory exists for event emission
        try:
            Path(config.system.logs_dir).mkdir(parents=True, exist_ok=True)
        except Exception:
            pass
        # Queue persistence
        self._state_path = Path(config.system.logs_dir) / "state.json"
        self._pending_files: set[str] = set()
        self._load_state()
        # Artifact index path (task_id -> latest artifact path)
        self._artifact_index_path = Path(config.system.results_dir) / "index.json"
        # Lazy-initialized context loader (simple functional helper encapsulated here)
        self._context_loader = None
        # Task ids that have already had compact prior-context injected into their
        # prompt (opt-in `continues:` continuation). Instance-local so the guard
        # never leaks into task.metadata / the remote payload / persisted artifacts.
        self._compact_injected_ids: set[str] = set()
        # Job completion polling (T3)
        self._remote_job_completion_cursor = ""
        self._watched_jobs_cache_lock = threading.Lock()
        self._watched_jobs_remote_cache: dict[
            tuple[str | None, str | None, int],
            tuple[float, dict[str, list[dict[str, Any]]]],
        ] = {}
        self._watched_jobs_remote_cache_ttl_sec = 2.0
        # Cancellation and runtime tracking
        self._task_cancel_events: dict[str, asyncio.Event] = {}
        self._running_exec_tasks: dict[str, asyncio.Task] = {}
        self._shutdown_interrupted_tasks: set[str] = set()
        self._stale_busy_reconcile_task: asyncio.Task | None = None
        self._mesh_reconcile_in_progress: bool = False
        # [M3.4] Wake-Dispatcher loop handle (autonomous Case continuation).
        self._wake_dispatcher_task: asyncio.Task | None = None
        # [A82 Stage 4a] Managed turn-queue scheduler loop handle.
        self._turn_scheduler: Any = None
        self._turn_scheduler_task: asyncio.Task | None = None
        # [A84] Managed-completion effects consumer loop handle.
        self._managed_effects_task: asyncio.Task | None = None
        # [A82 Stage 8a] carrier-coverage monitor (see check_managed_carrier_coverage)
        self._carrier_coverage_task: asyncio.Task | None = None
        self._owner_token_watch_task: asyncio.Task | None = None
        self._session_metadata_task: asyncio.Task[None] | None = None
        self._managed_carrier_missing: list[dict[str, Any]] | None = None
        self._retired_backend_sessions: int | None = None

        # Initialize Telegram interface if configured
        self.telegram_interface = None
        if config.telegram.bot_token:
            try:
                from src.telegram.interface import TelegramInterface

                self.telegram_interface = TelegramInterface(
                    bot_token=config.telegram.bot_token,
                    orchestrator=self,
                    allowed_users=config.telegram.allowed_users,
                )
                logger.info("Telegram interface initialized")
            except Exception as e:
                logger.warning(f"Failed to initialize Telegram interface: {e}")
                self.telegram_interface = None
        else:
            logger.info("Telegram interface not configured (no bot token)")

        # Notification dispatcher — single call site for all outbound
        # notifications (Telegram today, Web UI tomorrow).  Passes self
        # so the notifer reads ``self.telegram_interface`` dynamically.
        self.notifier = NotificationService(orchestrator=self)
        self._build_quota_coordinator()

    def _build_quota_coordinator(self) -> None:
        """Initialize the quota-window coordinator (QUOTA_COORDINATOR_ENABLED flag).

        Built ONLY when the flag is ON — the coordinator's store eagerly creates
        state/quota_windows.db in its constructor, so gating construction here keeps
        the disabled path a genuine zero-side-effect no-op (no DB file, no background
        task, no import cost) — byte-identical when off.

        Sets self.quota_coordinator.
        """
        self.quota_coordinator = None
        self.quota_scheduler = None
        try:
            from src.control.db import runtime_flag_enabled

            quota_enabled = runtime_flag_enabled("QUOTA_COORDINATOR_ENABLED")
        except Exception:
            quota_enabled = bool(getattr(getattr(config, "quota", None), "enabled", False))
        if not quota_enabled:
            return
        try:
            from src.services.quota_window_coordinator import build_quota_coordinator_from_config

            event_handlers = []
            # Observe locally ONLY when this host also executes locally (i.e. the
            # Claude harness is present). On a controller-only host
            # (GATEWAY_LOCAL_EXECUTION_ENABLED=false, the Docker controller) the
            # coordinator is ingest-only: it never spawns Claude, and quota is
            # observed harness-side by a worker POSTing /telemetry/quota-observation
            # into the same store this coordinator reads.
            observe_locally = bool(getattr(config.system, "local_execution_enabled", True))
            self.quota_coordinator = build_quota_coordinator_from_config(
                enabled=True,
                event_handlers=event_handlers,
                observe_locally=False,
            )
            logger.info(
                "event=quota_coordinator_built local_runtime_enabled=%s",
                observe_locally,
            )
        except Exception as e:
            logger.warning(f"Failed to initialize quota coordinator: {e}")
            self.quota_coordinator = None
        from src.control.db import get_db
        from src.services.quota_scheduler import QuotaScheduler

        if self.quota_coordinator is not None:
            self.quota_scheduler = QuotaScheduler(
                self.quota_coordinator,
                get_db(),
                self._backends,
                local_execution=observe_locally,
                notifier=self.notifier,
            )

    # ===========================================================================
    # RESULT PARSING & TEXT EXTRACTION
    # Static helpers that extract or format user-visible text from TaskResult /
    # raw backend payloads. No I/O, no side-effects — safe to call anywhere.
    # ===========================================================================

    @staticmethod
    def _extract_text_from_payload(payload: Any) -> str:
        """Best-effort extraction of a user-visible answer from structured payloads."""
        if isinstance(payload, str):
            text = payload.strip()
            if not text:
                return ""
            if text.startswith("{") or text.startswith("["):
                try:
                    return TaskOrchestrator._extract_text_from_payload(json.loads(text))
                except Exception:
                    return text
            return text

        if isinstance(payload, list):
            for item in reversed(payload):
                text = TaskOrchestrator._extract_text_from_payload(item)
                if text:
                    return text
            return ""

        if not isinstance(payload, dict):
            return ""

        for key in ("result", "content", "output", "message", "text"):
            value = payload.get(key)
            text = TaskOrchestrator._extract_text_from_payload(value)
            if text:
                return text

        for key in ("messages", "items"):
            value = payload.get(key)
            if isinstance(value, list):
                text = TaskOrchestrator._extract_text_from_payload(value)
                if text:
                    return text

        return ""

    @classmethod
    def _extract_rate_limit_info(cls, result: TaskResult) -> dict[str, Any] | None:
        """Parse the first rejected rate_limit_event from raw_stdout NDJSON, or None.
        A raw_stdout that only mirrors the reply holds no stream events (A97)."""
        if stdout_is_reply_mirror(result):
            return None
        stdout = getattr(result, "raw_stdout", "") or ""
        for line in stdout.splitlines():
            line = line.strip()
            if not line or "rate_limit_event" not in line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            if obj.get("type") != "rate_limit_event":
                continue
            info = obj.get("rate_limit_info", {})
            if info.get("status") == "rejected":
                return info
        return None

    @classmethod
    def _extract_result_terminal_signal(cls, result: TaskResult) -> tuple[str, int | None]:
        """Parse the terminal ``{"type": "result", ...}`` NDJSON line for the
        SDK's own structured ``subtype``/``api_error_status`` fields (mirrored
        into ``raw_stdout`` by ``claude_driver._outcome_from_result``). These
        are a precise signal straight from the SDK — prefer them in
        ``_classify_error`` over guessing the failure reason from free text.
        Checks ``raw_stderr``/``error_detail`` too (older worker rows mirror
        the marker there instead of ``raw_stdout``). Returns ("", None) when
        no structured signal is present.
        """
        sources = (
            "" if stdout_is_reply_mirror(result) else (getattr(result, "raw_stdout", "") or ""),
            getattr(result, "raw_stderr", "") or "",
            getattr(result, "error_detail", "") or "",
        )
        for source in sources:
            for line in source.splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if not isinstance(obj, dict) or obj.get("type") != "result":
                    continue
                subtype = str(obj.get("subtype") or "")
                status = obj.get("api_error_status")
                status = status if isinstance(status, int) else None
                if subtype or status is not None:
                    return subtype, status
        return "", None

    @classmethod
    def _session_reply_text(cls, result: TaskResult) -> str:
        """User-facing text for Telegram session completions."""
        for candidate in (
            result.output,
            cls._extract_text_from_payload(result.parsed_output),
            result.raw_stdout,
        ):
            text = cls._extract_text_from_payload(candidate)
            if text:
                return text

        return (
            "Claude completed the run but returned no final reply text.\n\n"
            "Check the artifact JSON for raw stdout/stderr and backend metadata."
        )

    @classmethod
    def _failure_text(cls, result: TaskResult) -> str:
        """Aggregate the error-bearing text of a failed result (A97).

        Only fields that carry the failure itself are read (``errors``,
        ``raw_stderr``, error events in ``raw_stdout``, a terminal error
        ``parsed_output``): text in which the agent merely *wrote about* a
        timeout or a usage limit must never change the class. The agent's reply
        is consulted only when no error-bearing text exists, so a result that
        carries its error nowhere else keeps today's reading.
        """
        parts: list[str] = []

        def _append(value: Any) -> None:
            if value is None:
                return
            text = cls._extract_text_from_payload(value)
            if text:
                parts.append(text)
            elif isinstance(value, str) and value.strip():
                parts.append(value.strip())

        for value in error_bearing_values(result):
            _append(value)
        parts.extend(error_bearing_stdout_lines(result))
        if parts:
            return "\n".join(parts)
        _append(getattr(result, "raw_stdout", ""))
        _append(getattr(result, "parsed_output", None))
        _append(getattr(result, "output", ""))
        return "\n".join(parts)

    @classmethod
    def _short_failure_reason(cls, result: TaskResult) -> str:
        """Return a concise, user-facing failure reason."""
        if result.success:
            return ""

        texts: list[str] = [str(err).strip() for err in (result.errors or []) if str(err).strip()]
        haystack = cls._failure_text(result)
        haystack_lower = haystack.lower()

        if "cancelled" in haystack_lower:
            return "Task cancelled"
        if cls._is_missing_backend_conversation(result):
            return "Claude session expired"
        if any(s in haystack_lower for s in QUOTA_FAILURE_LABEL_MARKERS):
            info = cls._extract_rate_limit_info(result)
            if info:
                limit_type = info.get("rateLimitType", "")
                resets_at = info.get("resetsAt")
                type_label = {"five_hour": "5-hour", "hourly": "hourly", "daily": "daily"}.get(
                    limit_type, limit_type.replace("_", "-") if limit_type else ""
                )
                prefix = (
                    f"Claude {type_label} usage limit reached"
                    if type_label
                    else "Claude usage limit reached"
                )
                if resets_at:
                    try:
                        reset_dt = datetime.fromtimestamp(int(resets_at), UTC).astimezone()
                        reset_str = reset_dt.strftime("%H:%M")
                        return f"{prefix} — resets at {reset_str}"
                    except Exception:
                        pass
                reset_match = re.search(
                    r"resets?\s+([^\n\"\}·]{1,50})", haystack, flags=re.IGNORECASE
                )
                if reset_match:
                    return f"{prefix} — resets {reset_match.group(1).strip()}"
                return prefix
            reset_match = re.search(r"resets?\s+([^\n\"\}·]{1,50})", haystack, flags=re.IGNORECASE)
            if reset_match:
                return f"Claude usage limit reached — resets {reset_match.group(1).strip()}"
            return "Claude usage limit reached"
        if any(
            s in haystack_lower
            for s in ("prompt is too long", "blocking_limit", "context_window", "context window")
        ):
            return "Session context full — use /compact or start a new session"
        if any(
            s in haystack_lower
            for s in ("not logged in", "authentication", "unauthorized", "forbidden")
        ):
            return "Claude authentication error"
        if any(s in haystack_lower for s in ("timeout", "timed out", "inactivity")):
            # Pass through the richer error text when it's already actionable
            for t in texts:
                tl = t.lower()
                if "timed out" in tl or "timeout" in tl or "inactivity" in tl:
                    compact = " ".join(t.split())
                    if len(compact) > 20:
                        return compact[:300]
            return "Backend timeout"
        if any(
            s in haystack_lower
            for s in (
                "connection reset",
                "connection aborted",
                "network error",
                "temporarily unavailable",
                "service unavailable",
            )
        ):
            return "Claude network error"
        if any(
            isinstance(e, str) and "interactive_prompt_detected" in e for e in (result.errors or [])
        ):
            return "Claude needs interactive approval"

        exit_code_text: str | None = None
        for text in texts:
            low = text.lower()
            if low.startswith("claude exited with code "):
                exit_code_text = text  # defer — prefer any richer error first
                continue
            compact = " ".join(text.split())
            if compact:
                return compact[:120]

        # Surface raw_stderr before giving up — it often holds the real reason
        raw_stderr = (getattr(result, "raw_stderr", "") or "").strip()
        if raw_stderr:
            first_line = next((ln.strip() for ln in raw_stderr.splitlines() if ln.strip()), "")
            if first_line:
                suffix = f" ({exit_code_text})" if exit_code_text else ""
                return f"{first_line[:200]}{suffix}"

        # At minimum, be honest about the exit code instead of "Claude failed"
        if exit_code_text:
            return exit_code_text[:120]

        return "Claude failed"

    # ===========================================================================
    # BACKEND RESOLUTION
    # Thin helpers to map a task/session to the backend name string used by the
    # rest of the routing layer.
    # ===========================================================================

    def _resolve_task_backend(self, task: Task) -> str:
        """Resolve the backend associated with a task before it finishes."""
        session_id = (task.metadata or {}).get("session_id", "").strip()
        if session_id:
            session = self.session_store.get(session_id)
            if session and session.backend:
                return str(session.backend).strip().lower()
        backend_name = str((task.metadata or {}).get("backend") or "claude").strip().lower()
        return backend_name or "claude"

    @staticmethod
    def _backend_event_name(backend_name: str, phase: str) -> str:
        backend = (backend_name or "claude").strip().lower() or "claude"
        return f"{backend}_{phase}"

    # ===========================================================================
    # STARTUP RECOVERY
    # Called once during start() to heal sessions and tasks that were in-flight
    # when the gateway last exited. Two passes:
    #   1. Mark SDK-driver sessions on THIS host as driver_lost (they cannot be
    #      resumed — the driver process is gone).
    #   2. Scan BUSY sessions that have a completed mesh_tasks row and deliver
    #      the result as if the task just finished (_recover_completed_session).
    # ===========================================================================

    def _mark_local_claude_driver_sessions_lost_after_restart(self, host: str) -> int:
        """A gateway restart orphaned live SDK clients owned by this process."""

        def orphaned(session: Session) -> bool:
            return (
                session.backend == "claude"
                and session.driver_type == "sdk"
                and session.driver_status == "live"
                and session.machine_id in ("", host)
                and session.status in (SessionStatus.IDLE, SessionStatus.AWAITING_INPUT)
            )

        def mark(session: Session) -> None:
            session.driver_status = "lost"

        marked = 0
        for session in self.session_store.list_all():
            if not orphaned(session):
                continue
            seen_at = session.updated_at
            # touch=False: marking a pooled SDK client lost after a restart is
            # internal plumbing, NOT operator activity — it must not rewrite
            # updated_at (that's what floated every open conversation to "now"
            # on restart). A session written since the listing is left alone.
            if _edit_session_if(
                self.session_store,
                session.session_id,
                lambda current: orphaned(current) and current.updated_at == seen_at,
                mark,
                touch=False,
            ):
                marked += 1
        if marked:
            logger.warning("event=local_driver_sessions_marked_lost host=%s count=%d", host, marked)
        return marked

    async def _store_pending_session_changes(self) -> None:
        """Store what the database refused earlier. A failure must not stop the caller:
        the start and the stale-busy repair matter more, and the next pass tries again."""
        try:
            await asyncio.to_thread(self.session_store.reconcile_pending)
        except Exception as e:
            logger.error("event=session_reconcile_failed err=%s", e, exc_info=True)

    async def _recover_stale_busy_sessions(self) -> None:
        """Recover BUSY sessions after a gateway restart.

        Uses the DB to distinguish three cases instead of blindly marking ERROR:
        1. Task completed in DB → restore session to AWAITING_INPUT, propagate result.
        2. Task still pending/claimed in DB → skip (worker will finish it).
        3. No DB record or DB unavailable → mark ERROR (legacy fallback).

        When DB is unavailable, falls back to the original behaviour: mark all
        stale BUSY sessions as ERROR.
        """
        # Changes the database refused before the restart. Decide on the full record.
        await self._store_pending_session_changes()
        host = socket.gethostname()
        # Before the first await: the driver's own session map is loop state.
        marker = getattr(self._backends.get("claude"), "mark_sessions_lost", None)
        if callable(marker):
            with contextlib.suppress(Exception):
                marker()
        await asyncio.to_thread(self._mark_local_claude_driver_sessions_lost_after_restart, host)

        db = None
        try:
            from src.control.db import db_open_failed, get_db

            db = get_db()
            if db is None and db_open_failed():
                # An outage is not file-only mode: the turns may still be running.
                logger.error("event=stale_busy_recovery_skipped reason=db_unavailable")
                return
        except Exception:
            pass

        def end_hold(session: Session) -> None:
            session.status = SessionStatus.PINNED_NODE_OFFLINE
            session.last_result_summary = (
                "Pinned node was offline and the gateway restarted during the "
                "affinity hold; retry when the node is back, or re-pin."
            )

        def interrupt(session: Session) -> None:
            session.status = SessionStatus.ERROR
            session.last_result_summary = (
                "Interrupted by gateway restart; partial changes may exist."
            )

        for session in await asyncio.to_thread(self.session_store.list_all):
            # A18: a session caught mid-hold (PAUSED_PINNED_NODE_OFFLINE) by a
            # gateway restart has lost its in-memory liveness poll. It was never
            # dispatched off-host (the hold polls *before* dispatch), so there is
            # nothing to reattach — surface the honest, resumable terminal state
            # so the operator can retry / re-pin, instead of wedging it in a
            # transient PAUSED state forever. (Never occurs while the feature is
            # disabled, i.e. MESH_AFFINITY_OFFLINE_GRACE_SEC=0.)
            if session.status == SessionStatus.PAUSED_PINNED_NODE_OFFLINE:
                seen_at = session.updated_at
                if not await _run_whole_step(
                    lambda: _edit_session_if(
                        self.session_store,
                        session.session_id,
                        lambda current: (
                            current.status == SessionStatus.PAUSED_PINNED_NODE_OFFLINE
                            and current.updated_at == seen_at
                        ),
                        end_hold,
                    )
                ):
                    continue
                self._emit_event(
                    "affinity_hold_interrupted_by_restart",
                    None,
                    {
                        "session_id": session.session_id,
                        "machine_id": session.machine_id,
                    },
                )
                continue
            if session.status != SessionStatus.BUSY:
                continue
            is_remote = bool(session.machine_id and session.machine_id != host)
            task_id = session.last_task_id
            row = None
            if db is not None and task_id:
                row = await asyncio.to_thread(db.get_task, task_id)
            # Read right before acting: a turn may have started meanwhile.
            if task_id and task_id in self.active_tasks:
                continue
            if db is not None and task_id:
                if row and int(row.get("queue_protocol") or 0) == 1:
                    # [A82 Stage 6] A managed turn's truth is the ledger (its
                    # own startup reattach / recovery machinery owns it): never
                    # ERROR the session or replay a legacy completion over it.
                    await _run_whole_step(lambda: self._repair_managed_stale_busy(session, row))
                    continue
                if row:
                    status = row.get("status")
                    if status == "completed":
                        # Task completed successfully while gateway was down.
                        # Restore session and propagate the result.
                        await self._recover_completed_session(session, row)
                        continue
                    elif status in ("pending", "claimed"):
                        # Worker is still working on it. For a remote (mesh)
                        # session the worker lives on another node and keeps
                        # running across our restart, so reattach a poll loop
                        # that will deliver its real result. For a local session
                        # the in-process worker is gone, so just defer.
                        if is_remote:
                            logger.info(
                                "event=session_recovery_reattach session_id=%s task_id=%s status=%s node=%s",
                                session.session_id,
                                task_id,
                                status,
                                session.machine_id,
                            )
                            asyncio.create_task(self._reattach_remote_task(session, row))
                        else:
                            logger.info(
                                "event=session_recovery_deferred session_id=%s task_id=%s status=%s",
                                session.session_id,
                                task_id,
                                status,
                            )
                        continue
                    # Other terminal status (failed, failed_node_offline) — fall
                    # through to ERROR marking below.

            # A remote session with no usable DB row falls through to ERROR like
            # any other: we genuinely don't know the task's state.

            # No DB record available (or DB unavailable), or task failed.
            interrupted = await _run_whole_step(
                lambda: _edit_session_if(
                    self.session_store,
                    session.session_id,
                    _busy_with_same_turn(session),
                    interrupt,
                )
            )
            if interrupted is not None:
                result = TaskResult(
                    task_id=task_id or f"session_{interrupted.session_id}",
                    success=False,
                    output="",
                    errors=["interrupted by gateway restart"],
                    files_modified=[],
                    execution_time=0.0,
                    timestamp=now_iso(),
                )
                setattr(result, "backend_name", interrupted.backend or "claude")
                self._write_session_summary(interrupted, result)
                self._append_session_event(interrupted.session_id, task_id or "", result)
                self._emit_event(
                    "session_interrupted_recovered",
                    None,
                    {
                        "session_id": interrupted.session_id,
                        "task_id": task_id,
                        "backend": interrupted.backend,
                    },
                )
                await self.notifier.notify_error(
                    "Task interrupted by gateway restart",
                    task_id=task_id or interrupted.session_id,
                    chat_id=interrupted.telegram_chat_id,
                )
            # [recovery-wait-resolution] A wait member we could only mark ERROR
            # (failed / unknown after restart) must still resolve its Manager's
            # wait-group — otherwise the Manager hangs on a worker that will never
            # report. Emit the terminal fact as a failure (idempotent) so the
            # Manager is woken to react rather than waiting forever. It is the
            # task's outcome, so it does not depend on the session write.
            if task_id:
                await asyncio.to_thread(
                    self._emit_task_finished,
                    task_id,
                    success=False,
                    error_class="restart_interrupted",
                    once=True,
                )

    async def _recover_completed_session(self, session: Any, task_row: dict[str, Any]) -> None:
        """Restore a session whose task completed in DB while the gateway was down."""
        result_raw = task_row.get("result")
        result_dict: dict[str, Any] = {}
        if result_raw:
            try:
                result_dict = json.loads(result_raw) if isinstance(result_raw, str) else result_raw
            except Exception:
                pass

        if not result_dict:
            logger.warning(
                "event=recovery_missing_result session_id=%s task_id=%s",
                session.session_id,
                task_row.get("id"),
            )

        exec_time = result_dict.get("execution_time", 0.0)
        if not isinstance(exec_time, (int, float)):
            exec_time = 0.0

        full_out = (result_dict.get("output", "") or "").strip() or "Task completed (recovered)"
        task_id = task_row["id"]
        recorded = False  # this call is the first to record the task's outcome
        current_turn = False  # the session still waits for exactly this task

        def record(current: Session) -> None:
            nonlocal recorded, current_turn
            recorded = all(h.get("task_id") != task_id for h in current.task_history)
            current_turn = (
                current.status == SessionStatus.BUSY
                and current.last_task_id == session.last_task_id
            )
            if current_turn:
                current.status = SessionStatus.AWAITING_INPUT
                current.last_result_summary = full_out[-400:]
                current.last_files_modified = result_dict.get("files_modified") or []
                # Propagate the backend_session_id the worker established, exactly as
                # the managed effects consumer does. Without this the recovered
                # session has no backend_session_id and the next turn can't resume
                # the remote Claude session — it would silently start a fresh one.
                recovered_bsid = result_dict.get("backend_session_id", "")
                if recovered_bsid:
                    current.backend_session_id = recovered_bsid
                artifact_path = task_row.get("artifact_path") or ""
                if artifact_path:
                    current.last_artifact_path = artifact_path
            if not recorded:
                return
            # A session that moved on keeps its state; the finished turn is still
            # added to its history.
            current.task_history.append(
                {
                    "task_id": task_id,
                    "timestamp": result_dict.get("timestamp", now_iso()),
                    "success": True,
                    "execution_time": round(exec_time, 2),
                    "user_message": session.last_user_message,
                    "result_summary": full_out,
                    "files_modified": (result_dict.get("files_modified") or [])[:20],
                }
            )
            current.task_history = current.task_history[-20:]

        stored = await _run_whole_step(
            lambda: _edit_session_if(
                self.session_store, session.session_id, lambda _current: True, record
            )
        )
        if stored is None:
            return  # not stored: the session stays BUSY and a later pass retries

        result = TaskResult(
            task_id=task_id,
            success=True,
            output=result_dict.get("output", ""),
            errors=[],
            files_modified=result_dict.get("files_modified") or [],
            execution_time=exec_time,
            timestamp=now_iso(),
        )
        setattr(result, "backend_name", stored.backend or "claude")
        if current_turn:
            self._write_session_summary(stored, result)
            self._append_session_event(stored.session_id, task_id, result)
            self._emit_event(
                "session_recovered_completed",
                None,
                {
                    "session_id": stored.session_id,
                    "task_id": task_id,
                    "backend": stored.backend,
                },
            )
        # [recovery-wait-resolution] This path finalises a task that completed
        # across a gateway restart, but a Manager's wait-group resolves ONLY from
        # the durable `task.finished` ledger fact — which the live result path
        # emits and this path historically did NOT. Emit it (idempotent) so a
        # Manager waiting on this worker is actually woken; without it the wait
        # dangles forever while the UI (session row, updated above) correctly
        # shows the worker done — the exact divergence that strands the Manager.
        await asyncio.to_thread(self._emit_task_finished, task_id, success=True, once=True)

        if recorded or current_turn:
            await self.notifier.notify_task_outcome(
                task_id,
                result,
                session=stored,
                chat_id=stored.telegram_chat_id,
                prefix="_(recovered after a gateway restart)_\n\n",
            )

    # ===========================================================================
    # WAKE DISPATCHER — AUTONOMOUS CASE CONTINUATION  (M3.4 → A104 agent inbox)
    # A finished child's completion is a message in the REQUESTER's agent inbox
    # (written in the child's terminal txn). Each tick delivers every recipient's
    # ready messages as ONE coalesced wake turn (claimed pending → delivered in the
    # admission txn); the wake's own terminal txn acks them, a withdrawal returns
    # them (bounded: 5 attempts, backoff, then dead + operator alert). The producer
    # and the activation check read the SAME function, ``pending_for``.
    # Bounded by round_cap; on exhaustion → flow.interrupted.
    #
    # Entry: _start_wake_dispatcher() (called from start())
    # Tick:  _wake_dispatcher_tick_once() → pause pass per open Case
    #        → _deliver_inbox() per ready (recipient, Case) → _admit_inbox_wake()
    # Kill:  interrupt_case() → sets case status=blocked, skipped next tick
    # ===========================================================================

    _CONTINUATION_TERMINAL_STATUSES = ("completed", "failed", "failed_node_offline")

    def _start_wake_dispatcher(self) -> None:
        """Start the periodic Wake-Dispatcher loop (mirrors the stale-busy
        reconciler). No-op unless mesh routing is active."""
        interval = int(getattr(config.mesh, "case_continuation_tick_interval_sec", 30) or 0)
        if not config.mesh.enabled or interval <= 0:
            return
        if self._wake_dispatcher_task and not self._wake_dispatcher_task.done():
            return
        self._wake_dispatcher_task = asyncio.create_task(self._wake_dispatcher_loop(interval))

    async def _wake_dispatcher_loop(self, interval_sec: int) -> None:
        from src.control.turn_scheduler import subscribe_turn_changes

        logger.info("event=wake_dispatcher_started interval=%ds", interval_sec)
        with subscribe_turn_changes() as changes:
            try:
                while self.running:
                    changes.clear()
                    try:
                        await self._wake_dispatcher_tick_once()
                    except Exception as e:
                        logger.debug("event=wake_dispatcher_tick_failed err=%s", e)
                    await changes.wait(interval_sec)
            except asyncio.CancelledError:
                logger.info("event=wake_dispatcher_stopped")
                raise

    async def _wake_dispatcher_tick_once(self) -> int:
        """One Wake-Dispatcher pass over every open Case. Returns the number of
        proactive wake turns delivered this tick."""
        from src.control.db import cache_heartbeat_active_enabled, get_db
        from src.control.turn_queue import BackingStoreError

        heartbeat_active = await asyncio.to_thread(cache_heartbeat_active_enabled)
        try:
            db = get_db()
        except Exception:
            db = None
        if db is None:
            return 0
        delivered = 0
        if await asyncio.to_thread(db.any_session_enrolled) is not False:
            # Accepted managed rows must finish their continuation / retry /
            # respawn tokens and provider-pause marks even when new Case
            # continuation is disabled (§3.16: a gate never abandons accepted
            # work). Continuation tokens finalize FIRST: a failed wake's pause
            # mark waits for its own linked token, so finalizing only while the
            # flag is ON would wedge the Manager (4e review F1). Bounded by the
            # producer-link / pause-mark indexes, not an all-Case scan.
            # [A82 Stage 4c] Also runs BEFORE Cases are evaluated, so this tick
            # sees the counted round / re-armed token.
            try:
                await self._reconcile_managed_recovery(db)
            except Exception as e:
                logger.warning("event=managed_recovery_reconcile_failed err=%s", e)
            # [A115] Decided agent capacity requests: allocate or tell the requester.
            try:
                from src.services.capacity_allocation import carry_out_decisions

                delivered += await carry_out_decisions(self, db)
            except Exception as e:
                logger.warning("event=capacity_sweep_failed err=%s", e, exc_info=True)
            # [A104 I4/I5] Crash backstop for wake settlement (normally done in
            # the wake's own terminal/withdraw txn) + one alert per dead message.
            try:
                await asyncio.to_thread(db.inbox_sweep_settled)
                await self._alert_dead_messages(db)
            except Exception as e:
                logger.warning("event=inbox_settle_or_alert_failed err=%s", e)
        # [A104] Driven by the agent inbox: the work list is the (recipient,
        # Case) pairs holding a deliverable message — an index-served read,
        # not a scan of every open Case's event log. Quota state is computed
        # at most once per provider per tick (read by the pause handlers).
        self._quota_tick_cache = {}
        # The pause handlers are TIME-based (a quota window reopening, a
        # transient backoff elapsing) and drive resume/proposal by themselves,
        # so they still run for every open, non-blocked Case each tick —
        # whether or not its inbox holds anything (pre-A104 order: blocked →
        # quota → transient). A paused Case is not delivered to this tick.
        paused: set = set()
        for case in await asyncio.to_thread(db.list_open_cases):
            cid = str(case.get("flow_run_id") or "")
            if not cid or str(case.get("status") or "").strip().lower() == "blocked":
                continue
            # Until the check says otherwise: a failed one is not "not paused".
            paused.add(cid)
            try:
                if not (
                    await self._handle_quota_paused_case(db, cid)
                    or await self._handle_transient_paused_case(db, cid)
                ):
                    paused.discard(cid)
                    # D4: a wake stranded on a replaced seat is withdrawn and
                    # the messages follow the rebind (read-only when idle).
                    await asyncio.to_thread(db.inbox_follow_case_rebind, cid)
            except (BackingStoreError, sqlite3.Error) as e:
                logger.warning("event=case_pause_check_failed case=%s err=%s", cid, e)
            except Exception as e:
                logger.debug("event=case_pause_check_failed case=%s err=%s", cid, e)
        pairs = await asyncio.to_thread(db.inbox_ready_recipients)
        for recipient, case_id in pairs:
            if case_id and case_id in paused:
                continue
            try:
                delivered += await self._deliver_inbox(
                    db,
                    recipient,
                    case_id,
                    pauses_checked=True,
                )
            except Exception as e:
                logger.warning(
                    "event=inbox_delivery_failed recipient=%s case=%s err=%s",
                    recipient,
                    case_id,
                    e,
                )
        if heartbeat_active:
            try:
                delivered += await self._process_due_cache_heartbeats(db)
            except Exception as e:
                logger.debug("event=cache_heartbeat_tick_failed err=%s", e)
        else:
            # [A82 Stage 4d rework] Heartbeats off: still finalize linked leases.
            await _reconcile_heartbeat_leases(db)
        return delivered

    def _cache_heartbeat_owner_live(self, db, owner: dict[str, Any]) -> bool:
        reason = str(owner.get("reason") or "")
        owner_id = str(owner.get("owner_id") or "")
        if reason == "manual" or reason == "agent_requested":
            return True
        if reason == "watched_job":
            job = db.get_job(owner_id)
            return bool(job and str(job.get("status") or "") == "running")
        if reason == "case_wait_group":
            case_id, _, wait_group_id = owner_id.partition(":")
            if not case_id or not wait_group_id:
                return False
            row = db.get_flow_run(case_id)
            if row is not None and str(row.get("status") or "").strip().lower() in {
                "closed",
                "completed",
                "cancelled",
                "blocked",
            }:
                return False
            # [A104] Live while the group's delivery filter still holds (some
            # member not yet terminal) — read from the inbox, not a ledger fold.
            return any(
                g.get("wait_group_id") == wait_group_id and not g.get("satisfied")
                for g in db.inbox_list_filters(case_id)
            )
        return False

    def _sync_cache_heartbeat_state(self, db) -> None:
        db.expire_cache_heartbeat_state()
        for hb in db.list_cache_heartbeats(limit=50):
            if str(hb.get("status") or "") not in {"observe_only", "active"}:
                continue
            for owner in hb.get("owners") or []:
                if str(owner.get("status") or "") != "active":
                    continue
                if self._cache_heartbeat_owner_live(db, owner):
                    continue
                db.stop_cache_heartbeat_owner(
                    str(owner.get("session_id") or ""),
                    reason=str(owner.get("reason") or ""),
                    owner_type=str(owner.get("owner_type") or ""),
                    owner_id=str(owner.get("owner_id") or ""),
                    stop_reason="owner_no_longer_live",
                )

    def _cache_heartbeat_session_has_inflight_work(
        self, session_id: str, session: Any, active_tasks: dict[str, Any] | None = None
    ) -> bool:
        sid = str(session_id or "").strip()
        if not sid:
            return False
        active = self.active_tasks if active_tasks is None else active_tasks
        last_task_id = str(getattr(session, "last_task_id", "") or "").strip()
        if last_task_id and last_task_id in active:
            return True
        for task in active.values():
            metadata = getattr(task, "metadata", None) or {}
            if str(metadata.get("session_id") or "").strip() == sid:
                return True
        return False

    def _cache_heartbeat_blocked_by_case_pause(self, db, hb: dict[str, Any]) -> bool:
        """A Case pause owns the Manager; heartbeat must not race that machinery."""
        for owner in hb.get("owners") or []:
            if str(owner.get("status") or "") != "active":
                continue
            if str(owner.get("reason") or "") != "case_wait_group":
                continue
            case_id, _, _wait_group_id = str(owner.get("owner_id") or "").partition(":")
            if not case_id:
                continue
            try:
                if db.case_quota_pause(case_id) is not None:
                    return True
            except Exception:
                return True
            try:
                if db.transient_pause(case_id) is not None:
                    return True
            except Exception:
                return True
        return False

    def _cache_heartbeat_quota_available(self) -> bool:
        """A heartbeat is an optional paid turn: an unreadable quota state skips it."""
        state = self.quota_window_state("claude")
        return not state.get("exhausted") and state.get("evidence") != "unreadable"

    def _cache_heartbeat_session_eligible(
        self,
        db,
        hb: dict[str, Any],
        *,
        managed: bool = False,
        active_tasks: dict[str, Any] | None = None,
    ) -> tuple[bool, str, Any]:
        """[A82 Stage 4d] ``managed`` (ENROLLED session): idleness comes from the
        ledger (``heartbeat_eligible``; re-checked inside the admission txn),
        never from in-memory active tasks or the BUSY/IDLE display status.
        ``active_tasks`` is the loop's snapshot when this runs in a thread."""
        from src.control.turn_queue import BackingStoreError

        session_id = str(hb.get("session_id") or "")
        heartbeat_id = str(hb.get("id") or "")
        try:
            session = self.session_store.get(session_id, strict=True)
        except BackingStoreError as e:
            logger.warning("event=cache_heartbeat_session_unreadable id=%s err=%s", session_id, e)
            return False, "session_unreadable", None  # skipped this tick, not stopped
        if session is None:
            return False, "session_missing", None
        if session.backend != "claude":
            return False, "backend_not_claude", session
        if session.driver_type != "sdk":
            return False, "driver_not_sdk", session
        if not session.backend_session_id:
            return False, "missing_backend_session_id", session
        if session.driver_status and session.driver_status != "live":
            return False, "driver_not_live", session
        if managed:
            if not db.heartbeat_eligible(session_id):
                return False, "session_not_idle", session
        elif self._cache_heartbeat_session_has_inflight_work(session_id, session, active_tasks):
            return False, "session_work_in_flight", session
        if not self._cache_heartbeat_quota_available():
            return False, "quota_exhausted", session
        db.refresh_cache_heartbeat_from_recent_evidence(session_id)
        if heartbeat_id:
            refreshed = db.get_cache_heartbeat(heartbeat_id)
            if refreshed and self._cache_heartbeat_blocked_by_case_pause(db, refreshed):
                return False, "case_pause_active", session
            next_due_at = str((refreshed or {}).get("next_due_at") or "")
            try:
                if next_due_at and parse_iso(next_due_at) > datetime.now(UTC):
                    return False, "cache_fresh", session
            except (TypeError, ValueError):
                return False, "due_time_unreadable", session
        if not managed and session.status != SessionStatus.AWAITING_INPUT:
            return False, "session_not_idle", session
        machine_id = str(getattr(session, "machine_id", "") or "")
        if machine_id:
            try:
                nodes = {str(n.get("node_id") or ""): n for n in db.list_nodes()}
                node = nodes.get(machine_id)
                if node is None or str(node.get("status") or "") != "online":
                    return False, "pinned_node_unavailable", session
            except Exception:
                return False, "pinned_node_unverified", session
        if not _cache_heartbeat_evidence_sufficient(db, session_id):
            return False, "cache_below_threshold", session
        return True, "", session

    async def _process_due_cache_heartbeats(self, db) -> int:
        from src.control.db import (
            CACHE_HEARTBEAT_ACTION,
            CACHE_HEARTBEAT_MACHINE_SENTINEL,
            cache_heartbeat_active_enabled,
            cache_heartbeat_task_id,
        )
        from src.control.turn_queue import BackingStoreError, TurnQueueError

        # [A82 Stage 4d] Durable finalization of managed heartbeat turns (no
        # in-memory finalizer) — BEFORE the flag gate, so linked leases finalize
        # even while active heartbeats are switched off. No read at all while
        # no session is enrolled.
        await _reconcile_heartbeat_leases(db)
        if not await asyncio.to_thread(cache_heartbeat_active_enabled):
            return 0

        def read_due() -> tuple[bool, list[dict[str, Any]]]:
            any_enrolled = db.any_session_enrolled() is not False
            db.refresh_cache_heartbeats_from_recent_evidence(limit=100)
            self._sync_cache_heartbeat_state(db)
            return any_enrolled, db.due_cache_heartbeats(limit=20)

        any_enrolled, due = await _run_whole_step(read_due)
        delivered = 0
        host = socket.gethostname()
        for hb in due:
            heartbeat_id = str(hb.get("id") or "")
            session_id = str(hb.get("session_id") or "")
            managed = False
            if any_enrolled:
                from src.control.turn_admission import session_enrollment

                try:
                    managed = await session_enrollment(db, session_id)
                except Exception as e:  # unreadable marker ⇒ fail closed: no heartbeat
                    logger.warning(
                        "event=cache_heartbeat_enrollment_unreadable session=%s err=%s",
                        session_id,
                        e,
                    )
                    continue
            active = dict(self.active_tasks)

            def judge() -> tuple[bool, Any]:
                ok, reason, session = self._cache_heartbeat_session_eligible(
                    db, hb, managed=managed, active_tasks=active
                )
                if not ok and reason in {
                    "session_missing",
                    "backend_not_claude",
                    "driver_not_sdk",
                    "missing_backend_session_id",
                    "driver_not_live",
                }:
                    db.stop_cache_heartbeat(heartbeat_id, reason)
                return ok, session

            ok, session = await _run_whole_step(judge)
            if not ok:
                continue
            interval = max(60, int(hb.get("interval_sec") or 2700))
            slot_epoch = int(time.time() // interval) * interval
            lease_id = cache_heartbeat_task_id(session_id, slot_epoch)
            if managed:
                try:
                    delivered += await self._admit_managed_cache_heartbeat(
                        db,
                        hb,
                        session,
                        lease_id,
                        slot_epoch,
                    )
                except Exception as e:  # noqa: BLE001 — one failing enrolled
                    # session must not starve the rest of the due list.
                    logger.warning(
                        "event=managed_heartbeat_failed heartbeat=%s err=%s", heartbeat_id, e
                    )
                continue

            def lease() -> bool:
                db.enqueue_task(
                    lease_id,
                    session_id=None,
                    machine_id=CACHE_HEARTBEAT_MACHINE_SENTINEL,
                    backend="claude",
                    action=CACHE_HEARTBEAT_ACTION,
                    payload={
                        "heartbeat_id": heartbeat_id,
                        "session_id": session_id,
                        "slot_epoch": slot_epoch,
                    },
                )
                return db.claim_task(lease_id, host)

            try:
                if not await _run_whole_step(lease):
                    continue
            except BackingStoreError as e:
                logger.warning(
                    "event=cache_heartbeat_lease_failed heartbeat=%s err=%s", heartbeat_id, e
                )
                continue
            wake_task_id = None
            try:
                # A turn may have started while the lease was written.
                if self._cache_heartbeat_session_has_inflight_work(session_id, session):
                    continue
                beat_number = int(hb.get("beat_count") or 0) + 1
                try:
                    wake_task_id = await self.submit_instruction(
                        _select_cache_heartbeat_prompt(beat_number, int(hb.get("max_beats") or 0)),
                        session_id=session_id,
                        cwd=getattr(session, "repo_path", None),
                        source="cache_heartbeat",
                        extra_metadata={
                            "heartbeat_id": heartbeat_id,
                            "beat_number": beat_number,
                            "source": "cache_heartbeat",
                        },
                    )
                except (
                    TurnQueueError,
                    HarnessAdmissionBlocked,
                    sqlite3.Error,
                    OSError,
                    RuntimeError,
                    ValueError,
                ) as e:
                    logger.warning(
                        "event=cache_heartbeat_deliver_failed heartbeat=%s err=%s",
                        heartbeat_id,
                        e,
                    )
                    continue
            finally:
                if wake_task_id is None:  # no beat: give the slot's lease back
                    await _run_whole_step(lambda: db.release_task(lease_id, host))
            await _run_whole_step(
                lambda: db.record_cache_heartbeat_sent(heartbeat_id, wake_task_id)
            )
            asyncio.create_task(
                self._finalize_cache_heartbeat(heartbeat_id, lease_id, wake_task_id, session_id)
            )
            self._emit_event(
                "cache_heartbeat_delivered",
                None,
                {"heartbeat_id": heartbeat_id, "session_id": session_id, "task_id": wake_task_id},
            )
            delivered += 1
        return delivered

    async def _admit_managed_cache_heartbeat(
        self,
        db,
        hb: dict[str, Any],
        session: Any,
        lease_id: str,
        slot_epoch: int,
    ) -> int:
        """[A82 Stage 4d] Producer 6 for an ENROLLED session: ONE idle-only
        managed heartbeat turn per heartbeat window. The window lease row
        (``cachehb:{sid}:{slot}``, protocol 0, sentinel) is the durable trigger
        identity; it is linked to the deterministic turn inside the admission
        transaction, which also re-checks idleness (``idle_only``) and stamps a
        deadline (``expires_at``). Automation principal (``system``): it never
        releases an operator-stop hold and is not operator activity. Completion
        is recorded by ``MeshDB.reconcile_heartbeat_finalizers``. Returns 1 iff
        THIS call admitted a new turn."""
        from src.control.db import (
            CACHE_HEARTBEAT_ACTION,
            CACHE_HEARTBEAT_MACHINE_SENTINEL,
            producer_turn_id,
        )
        from src.control.turn_queue import TurnQueueError

        heartbeat_id = str(hb.get("id") or "")
        session_id = str(session.session_id)
        lease = await asyncio.to_thread(db.get_task, lease_id)
        if lease is not None and (
            lease.get("producer_turn_id") or str(lease.get("status") or "") != "pending"
        ):
            return 0  # this window's heartbeat is already linked / finalized
        if lease is None:
            await asyncio.to_thread(
                lambda: db.enqueue_task(
                    lease_id,
                    session_id=None,
                    machine_id=CACHE_HEARTBEAT_MACHINE_SENTINEL,
                    backend="claude",
                    action=CACHE_HEARTBEAT_ACTION,
                    payload={
                        "heartbeat_id": heartbeat_id,
                        "session_id": session_id,
                        "slot_epoch": slot_epoch,
                    },
                )
            )
        beat_number = int(hb.get("beat_count") or 0) + 1
        expires_at = (datetime.now(UTC) + timedelta(seconds=MANAGED_HEARTBEAT_TTL_SEC)).isoformat()
        try:
            admission = await self.submit_instruction(
                _select_cache_heartbeat_prompt(beat_number, int(hb.get("max_beats") or 0)),
                session_id=session_id,
                cwd=getattr(session, "repo_path", None),
                source="cache_heartbeat",
                extra_metadata={
                    "heartbeat_id": heartbeat_id,
                    "beat_number": beat_number,
                    "source": "cache_heartbeat",
                    self._TURN_PRODUCER_META_KEY: {
                        "turn_kind": "heartbeat",
                        "trigger": lease_id,
                        "turn_id": producer_turn_id(lease_id, session_id, 1, prefix="hturn"),
                        "token_id": lease_id,
                        "producer_meta": {
                            "heartbeat_id": heartbeat_id,
                            "session_id": session_id,
                            "slot_epoch": slot_epoch,
                        },
                        "expires_at": expires_at,
                        "idle_only": True,
                    },
                },
                turn_queue_enrolled=True,
            )
        except (TurnQueueError, HarnessAdmissionBlocked) as e:
            # Nothing linked (the link is in the admission txn): not idle, held,
            # no carrier, … ⇒ no heartbeat this tick.
            logger.info("event=managed_heartbeat_skipped heartbeat=%s err=%s", heartbeat_id, e)
            return 0
        if (
            getattr(admission, "idempotent_replay", False)
            or getattr(admission, "status", "") == "withdrawn"
        ):
            return 0
        await _run_whole_step(lambda: db.record_cache_heartbeat_sent(heartbeat_id, str(admission)))
        self._emit_event(
            "cache_heartbeat_delivered",
            None,
            {
                "heartbeat_id": heartbeat_id,
                "session_id": session_id,
                "task_id": str(admission),
                "managed": True,
            },
        )
        return 1

    async def _finalize_cache_heartbeat(
        self,
        heartbeat_id: str,
        lease_id: str,
        wake_task_id: str,
        session_id: str,
    ) -> None:
        from src.control.db import get_db

        try:
            db = get_db()
        except Exception:
            db = None
        if db is None:
            return
        deadline = time.time() + 180.0
        row: dict[str, Any] | None = None
        timed_out = True
        while self.running and time.time() < deadline:
            await asyncio.sleep(2)
            row = await asyncio.to_thread(db.get_task, wake_task_id)
            if row is not None and row.get("status") in self._CONTINUATION_TERMINAL_STATUSES:
                timed_out = False
                break
            if (
                row is None
                and wake_task_id not in self.active_tasks
                and wake_task_id in self.task_results
            ):
                timed_out = False
                break
        if timed_out:
            # Still in flight past the poll window — this is not a failure, the
            # turn may land seconds later. Close out this lease without touching
            # heartbeat controller state so it isn't marked "failed" and stopped;
            # the deterministic slot_epoch lease bounds how often we retry.
            await asyncio.to_thread(
                db.complete_task,
                lease_id,
                {"heartbeat_id": heartbeat_id, "wake_task_id": wake_task_id, "timed_out": True},
            )
            self._emit_event(
                "cache_heartbeat_poll_timeout",
                None,
                {"heartbeat_id": heartbeat_id, "session_id": session_id, "task_id": wake_task_id},
            )
            return
        result_dict: dict[str, Any] = {}
        if row and row.get("result"):
            try:
                result_dict = json.loads(row.get("result") or "{}")
            except Exception:
                result_dict = {}
        result_obj = self.task_results.get(wake_task_id)
        usage = result_dict.get("usage") if isinstance(result_dict.get("usage"), dict) else {}
        if (
            not usage
            and result_obj is not None
            and isinstance(getattr(result_obj, "usage", None), dict)
        ):
            usage = getattr(result_obj, "usage")
        success = (
            bool(result_dict.get("success"))
            if result_dict
            else bool(getattr(result_obj, "success", False))
        )
        output = str(result_dict.get("output") or getattr(result_obj, "output", "") or "")
        error_class = str(
            result_dict.get("error_class") or getattr(result_obj, "error_class", "") or ""
        )
        cache_read = int(
            (usage or {}).get("cache_read_input_tokens") or (usage or {}).get("cache_read") or 0
        )
        cache_creation = int(
            (usage or {}).get("cache_creation_input_tokens")
            or (usage or {}).get("cache_creation")
            or 0
        )
        if cache_read <= 0 and cache_creation <= 0:
            try:
                evidence = await asyncio.to_thread(
                    db.cache_evidence_for_task, session_id, wake_task_id
                )
            except Exception:
                evidence = None
            if evidence:
                cache_read = int(evidence.get("cache_read_tokens") or 0)
                cache_creation = int(evidence.get("cache_creation_tokens") or 0)

        def record() -> None:
            db.record_cache_heartbeat_result(
                heartbeat_id,
                wake_task_id,
                success=success,
                output=output,
                cache_read_tokens=cache_read,
                cache_creation_tokens=cache_creation,
                error_class=error_class,
            )
            db.complete_task(
                lease_id,
                {
                    "heartbeat_id": heartbeat_id,
                    "wake_task_id": wake_task_id,
                    "success": success,
                    "cache_read_tokens": cache_read,
                    "cache_creation_tokens": cache_creation,
                },
            )

        await _run_whole_step(record)
        self._emit_event(
            "cache_heartbeat_recorded",
            None,
            {
                "heartbeat_id": heartbeat_id,
                "session_id": session_id,
                "task_id": wake_task_id,
                "success": success,
            },
        )

    async def _continue_case_once(
        self,
        db,
        case_id: str,
        *,
        case_row: dict[str, Any] | None = None,
        cur_max_event_id: int | None = None,
    ) -> int:
        """[A104] Deliver every ready inbox message of ``case_id`` (one wake per
        recipient). Kept as the per-Case seam for direct callers; the
        Wake-Dispatcher iterates the inbox's ready (recipient, Case) pairs."""
        delivered = 0
        await asyncio.to_thread(db.inbox_follow_case_rebind, case_id)
        for recipient, cid in await asyncio.to_thread(db.inbox_ready_recipients):
            if cid == case_id:
                delivered += await self._deliver_inbox(db, recipient, case_id, case_row=case_row)
        return delivered

    async def _deliver_inbox(
        self,
        db,
        recipient: str,
        case_id: str | None,
        *,
        case_row: dict[str, Any] | None = None,
        pauses_checked: bool = False,
    ) -> int:
        """[A104 I3/I4] Deliver ``recipient``'s ready messages (of ``case_id``, the
        provenance) as ONE coalesced wake turn. What is pending comes from
        ``pending_for`` — the same read the activation check uses, so the
        producer and the activation cannot disagree. The recipient is the
        message's addressee (whoever requested the work), never a role.

        Gates (unchanged semantics): a closed Case kills its messages; a
        blocked / quota- / transient-paused Case waits; the round cap escalates
        once; a dead recipient that holds the Case's Manager seat goes through
        crash-respawn (A55) and its messages wait for the replacement; any other dead
        recipient follows its recorded replacement (D4), else its messages of this
        Case die (``recipient_gone``) with an alert; an operator-stopped
        recipient waits; at most ONE wake per (recipient, Case) is in flight.
        Returns 1 iff a wake turn was admitted by this call."""
        from src.control import agent_inbox as ib
        from src.control.turn_admission import session_enrollment

        if case_id:
            row = (
                case_row
                if case_row is not None
                else await asyncio.to_thread(db.get_flow_run, case_id)
            )
            status = str((row or {}).get("status") or "").strip().lower()
            if row is None or status in db._CLOSED_STATUSES:
                await asyncio.to_thread(db.inbox_kill_case, case_id, "case_closed")
                return 0
            if status == "blocked":
                return 0
            if not pauses_checked and (
                await self._handle_quota_paused_case(db, case_id)
                or await self._handle_transient_paused_case(db, case_id)
            ):
                return 0
            # D4 (rebind record): a wake stranded on a replaced seat is withdrawn
            # and the replaced holder's pending messages follow the seat — the
            # new holder is delivered to in THIS tick.
            if await asyncio.to_thread(db.inbox_follow_case_rebind, case_id):
                holder = str(await asyncio.to_thread(db.case_manager_session_id, case_id) or "")
                if holder and holder != recipient:
                    return await self._deliver_inbox(
                        db,
                        holder,
                        case_id,
                        case_row=row,
                        pauses_checked=True,
                    )
                return 0
        view = await asyncio.to_thread(db.pending_for, recipient, case_id=case_id, exact_case=True)
        if any(m.state == "delivered" for m in view.messages):
            return 0  # one wake in flight per (recipient, Case): coalesce (T1)
        ready = view.deliverable(ib.now_iso())
        if not ready:
            return 0
        generation = 1
        if case_id:
            generation, cap = await asyncio.to_thread(
                lambda: (db.inbox_rounds_used(case_id) + 1, db.case_round_cap(case_id))
            )
            if generation > cap:
                await self._escalate_round_cap_once(db, case_id, cap, generation)
                return 0

        def read_recipient() -> tuple[Any, bool]:
            # Strict: a failed read must not discard the messages or replace the
            # Manager. The hold is read AFTER the session, so a stop that lands
            # between the two reads is still seen.
            session = self.session_store.get(recipient, strict=True)
            return session, session is not None and _operator_stop_held(db, recipient)

        session, held = await asyncio.to_thread(read_recipient)
        if held:
            # Operator-stopped (not dead — a stop leaves the session CANCELLED with
            # an operator hold): no wake, no respawn, no escalation; the messages
            # stay pending and the operator's release resumes delivery.
            logger.debug(
                "event=wake_skipped_operator_stop case=%s session_id=%s", case_id, recipient
            )
            return 0
        restart_errored = TaskOrchestrator._is_restart_dead_session(session)
        if (
            session is None
            or session.status
            in (
                SessionStatus.CLOSED,
                SessionStatus.CANCELLED,
            )
            or restart_errored
        ):
            from src.control.delegated_assignment import CONTINUE

            if any(message.kind == CONTINUE for message in ready):
                await asyncio.to_thread(
                    db.inbox_end_unavailable_assignment_checkpoints, recipient, case_id
                )
            if case_id and (
                str(await asyncio.to_thread(db.case_manager_session_id, case_id) or "") == recipient
            ):
                # Respawn eligibility (A55) — the Case's bound seat died. The new
                # session records continued_from + the rebind, so the messages
                # follow it; not an addressing decision. Asked per Case, and before
                # any successor: a replacement took over ONE Case's seat, never the
                # other seats of the same dead session.
                await TaskOrchestrator._respawn_dead_seat(self, db, case_id, generation, recipient)
                return 0
            successor = await asyncio.to_thread(db.inbox_successor, recipient)
            if successor:
                await asyncio.to_thread(db.inbox_readdress, recipient, successor, case_id)
                return 0
            if not case_id and await asyncio.to_thread(db.inbox_awaits_seat_respawn, recipient):
                return 0  # follows the replacement once a Case of this Manager has one
            killed = await asyncio.to_thread(
                db.inbox_kill_recipient, recipient, case_id, "recipient_gone"
            )
            logger.warning(
                "event=inbox_recipient_gone recipient=%s case=%s killed=%d",
                recipient,
                case_id,
                len(killed),
            )
            return 0
        if not await session_enrollment(db, recipient):
            # Unreachable by a wake (only the operator exit unenrolls since A82
            # 8a): bounded — the messages die with an alert, never pend forever.
            killed = await asyncio.to_thread(
                db.inbox_kill_recipient, recipient, case_id, "recipient_not_enrolled"
            )
            logger.warning(
                "event=inbox_recipient_not_enrolled recipient=%s killed=%d", recipient, len(killed)
            )
            return 0
        return await self._admit_inbox_wake(db, recipient, case_id, session, ready, generation)

    async def _admit_inbox_wake(
        self,
        db,
        recipient: str,
        case_id: str | None,
        session: Any,
        messages: list[Any],
        generation: int,
    ) -> int:
        """Admit ONE managed wake turn carrying ``messages`` (claimed pending →
        delivered inside the admission txn). Deterministic id per attempt: a
        racing producer collapses onto it; a lost claim admits nothing."""
        from src.control import agent_inbox as ib
        from src.control import delegated_assignment as assignment
        from src.control.turn_queue import TurnQueueError

        # A worker checkpoint must carry exactly one assignment, even on a
        # warm session with several ready assignments or ordinary messages.
        batch = list(messages)[: ib.PENDING_LIMIT]
        if batch[0].kind == assignment.CONTINUE:
            batch = batch[:1]
        else:
            batch = [m for m in batch if m.kind != assignment.CONTINUE][:32]
        presented = [
            str(m.about_task_id or m.message_id) for m in batch if m.kind == ib.KIND_COMPLETION
        ]
        job_messages = [m for m in batch if m.kind == ib.KIND_WATCHED_JOB]
        sections: list[str] = []
        reports = [m for m in batch if m.kind == assignment.REPORT]
        if reports:
            facts = await asyncio.to_thread(
                db.assignment_reports, [m.about_task_id for m in reports]
            )
            for fact in facts:
                report = json.loads(fact["report"])
                sections.append(
                    f"Assignment report for {fact['assignment_id']} ({fact['state']})\n"
                    f"Expected deliverable: {fact['expected_deliverable']}\n"
                    f"Worker findings: {report['summary']}\n"
                    f"Evidence: {json.dumps(report['evidence'], ensure_ascii=False)}\n"
                    f"Limitations: {report['limitations'] or '(none recorded)'}\n"
                    + (f"Next action: {report['next_action']}\n" if report["next_action"] else "")
                    + f"Verify this report using record_review(case_id='{case_id}', "
                    f"task_id='{fact['assignment_id']}')."
                )
        for message in batch:
            if message.kind == assignment.PROGRESS:
                detail = (
                    message.message_id.partition(":")[2] if message.outcome == "launched" else ""
                )
                sections.append(
                    f"Assignment progress for {message.about_task_id}: {message.outcome} {detail}. "
                    "The worker owns follow-up. Inspect get_case_brief for the assignment state."
                    + (
                        " Use resume_assignment if recovery has stopped."
                        if message.outcome != "launched"
                        else ""
                    )
                )
            if message.kind == assignment.CONTINUE:
                sections.append(f"Continue delegated assignment {message.about_task_id}.")
        if presented:
            sections.append(self._render_wake_turn(case_id, presented))
            if case_id is None:
                replies = await asyncio.to_thread(db.mesh_reply_previews, recipient, presented)
                sections.extend(
                    f"Peer reply for {tid} ({status})\n{text}"
                    for tid, status, text in replies
                    if text
                )
        if job_messages:
            job_outcomes = ", ".join(f"{m.about_job_id} ({m.outcome})" for m in job_messages)
            sections.append(
                f"[continuation] Watched job completion(s) for Case {case_id}: "
                f"{job_outcomes}. Inspect System > Jobs and the run's artifacts "
                "to verify the outcome before deciding how to continue the Case."
            )
        refused = [m.message_id for m in batch if m.kind == ib.KIND_CAPACITY]
        if refused:
            sections.extend(await asyncio.to_thread(db.capacity_notices, refused))
        turn_id = ib.wake_turn_id(recipient, batch)
        task = self._make_task(
            description="\n\n".join(sections),
            session_id=recipient,
            cwd=getattr(session, "repo_path", None),
            source="manager_continuation",
        )
        self._stash_task_meta(task, self._TURN_ENROLLED_META_KEY, True)
        self._stash_task_meta(
            task,
            self._TURN_PRODUCER_META_KEY,
            {
                "turn_kind": "continuation",
                "turn_id": turn_id,
                "inbox_message_ids": [m.message_id for m in batch],
                "case_id": case_id,
                "generation": generation,
            },
        )
        try:
            admission = await self._enqueue_task(task)
        except (TurnQueueError, HarnessAdmissionBlocked) as e:
            # Nothing claimed (the claim is in the admission txn): the messages
            # stay pending and the next tick retries.
            logger.warning(
                "event=inbox_wake_refused recipient=%s case=%s err=%s", recipient, case_id, e
            )
            return 0
        if getattr(admission, "idempotent_replay", False):
            return 0
        self._emit_event(
            "case_continuation_delivered",
            None,
            {
                "case_id": case_id,
                "generation": generation,
                "managed": True,
                "presented_task_ids": presented,
                "turn_id": str(admission),
                **(
                    {"presented_job_ids": [m.about_job_id for m in job_messages]}
                    if job_messages
                    else {}
                ),
                "recipient_session_id": recipient,
            },
        )
        return 1

    async def _escalate_round_cap_once(self, db, case_id: str, cap: int, generation: int) -> None:
        """Round cap exhausted — interrupt + escalate ONCE (idempotent on the
        Case's own ``flow.interrupted{round_cap_exhausted}`` fact, read by a
        targeted query, never an oldest-N window)."""

        def decide() -> tuple[str, dict[str, Any]] | None:
            if db.has_flow_event(case_id, "flow.interrupted", "round_cap_exhausted"):
                return None
            return "flow.interrupted", {
                "reason": "round_cap_exhausted",
                "round_cap": cap,
                "generation": generation,
            }

        def escalate() -> str | None:
            # A capped Case comes back every tick: no write lock once it is recorded.
            if db.has_flow_event(case_id, "flow.interrupted", "round_cap_exhausted"):
                return None
            return db.append_flow_event_if(case_id, decide)

        if not await _run_whole_step(escalate):
            return
        self._emit_event(
            "case_continuation_interrupted",
            None,
            {"case_id": case_id, "round_cap": cap, "generation": generation},
        )
        await self._escalate_case_continuation_cap(case_id, cap, generation)

    async def _alert_dead_messages(self, db) -> int:
        """[A104 I5] One operator-visible alert per message that went dead
        (attempts exhausted / recipient gone), through the existing push seam."""
        dead = await asyncio.to_thread(db.inbox_unalerted_dead)
        if not dead:
            return 0
        notifier = getattr(self, "notifier", None)
        for m in dead:
            logger.warning(
                "event=inbox_dead_letter message_id=%s recipient=%s case=%s reason=%s attempts=%d",
                m.message_id,
                m.recipient_session_id,
                m.case_id,
                m.last_error,
                m.attempts,
            )
            self._emit_event(
                "inbox_dead_letter",
                None,
                {
                    "message_id": m.message_id,
                    "recipient_session_id": m.recipient_session_id,
                    "case_id": m.case_id,
                    "reason": m.last_error,
                    "attempts": m.attempts,
                },
            )
            if notifier is not None and hasattr(notifier, "notify_inbox_dead_letter"):
                try:
                    await notifier.notify_inbox_dead_letter(
                        message_id=m.message_id,
                        recipient_session_id=m.recipient_session_id,
                        about_task_id=m.about_task_id,
                        case_id=m.case_id,
                        reason=str(m.last_error or "dead"),
                        attempts=m.attempts,
                    )
                except Exception as e:  # noqa: BLE001 — marked alerted anyway (once)
                    logger.warning(
                        "event=inbox_dead_letter_notify_failed msg=%s err=%s", m.message_id, e
                    )
        await asyncio.to_thread(db.inbox_mark_alerted, [m.message_id for m in dead])
        return len(dead)

    async def _reconcile_managed_recovery(self, db) -> int:
        """[A82 Stage 4e] Durable, restart-safe producer 5/7 bookkeeping, run at
        the top of every Wake-Dispatcher tick BEFORE Cases are evaluated:

          1. finalize retry / respawn tokens whose linked turn is terminal
             (``reconcile_recovery_finalizers`` — a retry closes its pause at
             R's terminal commit, never at enqueue);
          2. record the Case pause of each FAILED managed Manager turn marked in
             its completion txn (the managed twin of the legacy result-path
             ``_record_quota_pause`` / ``_record_transient_pause`` — same
             recorders, raising), then CAS the mark done. A crash between the
             two re-runs the recorder, which is idempotent (one open pause per
             Case). A mark whose own retry token is still linked waits one
             step so its predecessor pause is closed first, then replaced.

        Per-item error containment (one bad row never starves the others). No
        read at all while nothing is enrolled. Returns the pauses processed."""
        if await asyncio.to_thread(db.any_session_enrolled) is False:
            return 0
        try:
            items = await asyncio.to_thread(db.reconcile_recovery_finalizers)
        except Exception as e:  # noqa: BLE001 — tokens stay linked; next tick
            logger.warning("event=recovery_finalizer_failed err=%s", e)
            items = []
        for item in items:
            self._emit_event("case_recovery_finalized", None, dict(item))
        marks = await asyncio.to_thread(db.pending_retry_pauses)
        done = 0
        for row in marks:
            tid = str(row.get("id") or "")
            try:
                if await asyncio.to_thread(db.continuation_token_for_turn, tid) is not None:
                    continue
                task = self._task_from_managed_row(row)
                task.metadata[self._FLOW_RUN_META_KEY] = str(row.get("flow_run_id") or "")
                # The exact failed instruction (the winning revision's intent).
                setattr(task, "description", task.prompt)
                res = _token_json(row.get("result"))
                result = TaskResult(
                    task_id=tid,
                    success=False,
                    output=str(res.get("output") or ""),
                    errors=[str(e) for e in (res.get("errors") or [])]
                    or [str(row.get("error") or "")],
                    files_modified=[],
                    execution_time=0.0,
                    timestamp=str(row.get("completed_at") or ""),
                    error_class=str(row.get("error_class") or ""),
                )
                setattr(result, "backend", str(row.get("backend") or "claude"))

                def record() -> None:
                    self._record_quota_pause(task, result, strict=True)
                    self._record_transient_pause(task, result, strict=True)
                    db.mark_retry_pause_done(tid)

                await _run_whole_step(record)
                done += 1
            except Exception as e:  # noqa: BLE001 — mark stays pending; next tick
                logger.warning("event=managed_pause_record_failed task_id=%s err=%s", tid, e)
        # [A84 TASK 6] Bounded lost-carrier backstop, folded into this SAME per-tick
        # reconcile — no new timer, no unbounded event-loop scan. Error-contained so
        # a scan/synth fault never starves the recovery bookkeeping above.
        try:
            await self._reap_lost_carriers(db)
        except Exception as e:  # noqa: BLE001 — next tick retries
            logger.warning("event=lost_carrier_reap_failed err=%s", e)
        return done

    async def _reap_lost_carriers(self, db) -> int:
        """[A84 TASK 6 — lost-carrier reaper] Detect managed (protocol-1) Case
        worker children of an open outbox-mode Case whose carrier is provably
        gone/stale (the existing claim-lease / node-truth predicate), and
        synthesize their terminal outcome through the SAME atomic outbox seam
        (``complete_turn``'s ``_record_case_child_outbox``), so a LOST carrier
        still wakes its Case Manager exactly once instead of stranding it forever.

        [A104] Scoped to REQUESTED children (an agent's inbox waits on them), any
        Case mode — no flag. Bounded: one page of
        candidates per tick, each synthesis idempotent and
        fenced against a late real result (PK + terminal-status guard). Per-item
        error containment — one bad row never starves the batch. Returns the count
        of carriers reaped THIS tick. A failed scan raises, so 0 always means
        "nothing reaped"; the caller logs it and the next tick retries."""
        from src.core.turn_liveness import turn_limits

        # Never reap a child its LIVE carrier still reports active before the
        # shared turn hard cap: the carrier owns the no-progress decision.
        max_runtime_sec = int(turn_limits().hard_cap_sec)
        stale = await asyncio.to_thread(
            db.list_stale_managed_children,
            active_task_max_runtime_sec=max_runtime_sec,
        )
        reaped = 0
        for row in stale:
            tid = str(row.get("id") or "")
            if not tid:
                continue
            reason = str(row.get("_stale_reason") or "stale")
            try:
                outcome = await asyncio.to_thread(
                    db.synthesize_managed_terminal,
                    tid,
                    reason=reason,
                )
            except Exception as e:  # noqa: BLE001 — row stays live; next tick retries
                logger.warning("event=lost_carrier_synth_failed task_id=%s err=%s", tid, e)
                continue
            if outcome == "held":
                from src.control.turn_queue import emit_turn_queue_changed

                emit_turn_queue_changed(
                    row.get("session_id"),
                    "recovery_required",
                    turn_id=tid,
                    status="recovery_required",
                )
                reaped += 1
                continue
            if outcome == "synthesized":
                reaped += 1
                logger.info(
                    "event=lost_carrier_reaped task_id=%s case_id=%s reason=%s",
                    tid,
                    row.get("flow_run_id"),
                    reason,
                )
                self._emit_event(
                    "case_worker_carrier_reaped",
                    None,
                    {"task_id": tid, "case_id": row.get("flow_run_id"), "reason": reason},
                )
        return reaped

    def _render_wake_turn(self, case_id: str | None, presented: list[str]) -> str:
        """Compose the ONE coalesced Case-level wake message. Presents ALL
        newly-finished-unconsumed workers as a single turn (not one per worker)."""
        ids = ", ".join(presented) if presented else "(none)"
        if case_id is None:
            return (
                f"[continuation] Mesh instruction outcomes are available for task(s): {ids}. "
                "Review the results for the requests you made. Report any failures or limitations."
            )
        return (
            "[continuation] Worker completion(s) are ready for your review on this "
            f"Case ({case_id}). Finished since your last turn: {ids}.\n"
            "Run your review gate IN ORDER — do not accept-and-relay. This first return "
            "is a DRAFT to challenge, not a result to forward. FIRST apply Gate 0 "
            "(relevance before rigor): does this delivery actually move THIS Case's "
            "objective, and can its output do what it claims? A rigorous answer to the "
            "wrong question is rework, not accept — a Gate 0 failure regardless of how "
            "diligent the work is. If it conflicts with the objective, redirect the "
            "worker with the corrected framing and report the redirect rather than asking "
            "permission for the obvious. THEN, only for work that passes Gate 0, verify "
            "the committed diff in git, score the six dimensions, record_review, and "
            "dispatch the next task / wait on remaining workers / close the Case if its "
            "completion_criteria are met. This turn was delivered autonomously by the "
            "harness — treat it exactly like an operator poke to continue the Case."
        )

    def _ensure_approval_service(self, db) -> None:
        """Lazily construct self.approval_service (DB readiness at __init__ time
        is not guaranteed — mirrors the quota_coordinator lazy-init pattern)."""
        if self.approval_service is not None:
            return
        from src.services.approval_service import ApprovalService

        self.approval_service = ApprovalService(
            db,
            on_approve=self._on_case_approval_resolved,
        )

    async def _on_case_approval_resolved(self, row: dict[str, Any]) -> None:
        """ApprovalService on_approve callback: the operator's decision is what
        RUNS the gated Case action (the service is a durable queue, not a blocked
        coroutine). Routes by ``action``; anything else on the shared approval
        service is not ours — ignore it."""
        action = str(row.get("action") or "")
        if action not in (CASE_RESPAWN_APPROVAL_ACTION, CASE_RESUME_APPROVAL_ACTION):
            return
        try:
            payload = json.loads(row.get("payload") or "{}")
        except Exception:
            payload = {}
        case_id = str(payload.get("case_id") or "")
        if not case_id:
            logger.warning(
                "event=case_approval_payload_invalid action=%s approval_id=%s",
                action,
                row.get("id"),
            )
            return
        if action == CASE_RESUME_APPROVAL_ACTION:
            await self.resume_case(
                case_id,
                mode=str(payload.get("mode") or "") or None,
                actor="operator_approval",
                paused_task_id=str(payload.get("paused_task_id") or "") or None,
            )
            return
        generation = payload.get("generation")
        if generation is None:
            logger.warning(
                "event=respawn_approval_payload_invalid approval_id=%s",
                row.get("id"),
            )
            return
        from src.control.db import get_db
        from src.control.turn_queue import BackingStoreError

        db = get_db()
        try:
            await self._do_respawn_manager_for_case(
                db,
                case_id,
                int(generation),
                payload.get("dead_session_id"),
            )
            self.__dict__.setdefault("_respawn_retries", {}).pop(
                (case_id, str(payload.get("dead_session_id") or "")), None
            )
        except BackingStoreError as e:
            # The decision is stored: the next tick finds it approved and respawns.
            logger.warning("event=approved_respawn_deferred case=%s err=%s", case_id, e)

    def _find_case_generation_approval(
        self,
        action: str,
        case_id: str,
        generation: int,
    ) -> dict[str, Any] | None:
        """Find any prior approval (pending OR resolved) for this exact
        (case_id, generation) — dedup key. Checking only 'pending' would let a
        REJECTED approval get silently re-requested on the very next tick, since
        nothing advances `generation` while the Manager stays dead."""
        if self.approval_service is None:
            return None
        for row in self.approval_service.for_case(case_id, action):
            if _token_json(row.get("payload")).get("generation") == generation:
                return row
        return None

    def quota_window_state(self, provider: str = "claude") -> dict[str, Any]:
        """[quota-resume] The harness's honest answer to "is this provider's quota
        window spent, and when does it reopen?".

        Reads the quota coordinator's LATEST SNAPSHOTS (not ``window_states``):
        the snapshot row is the only place ``limit_reached`` — the provider's own
        "you are cut off" bit — survives, and it also carries ``reset_at``.
        ``window_states`` derives a stricter ``telemetry_state`` used for
        AUTOMATION READINESS; using it here would call quota "restored" merely
        because the observer is between polls.

        Uses the store's bounded ``latest_snapshots()`` (one indexed row per
        bucket) rather than ``status()``, which additionally builds per-bucket
        reset HISTORY — fine for the diagnostics endpoint, far too heavy for a
        path that runs on every Wake-Dispatcher tick.

        Returns ``{exhausted, reset_at, observed_at, used_percent, bucket_id,
        evidence}``. ``evidence`` names WHY, and is what the UI shows the
        operator:
          * ``limit_reached``     — provider says the window is spent (authoritative)
          * ``reset_at_future``   — spent, and the recorded reset is still ahead
          * ``below_limit``       — observed under the limit ⇒ usable
          * ``reset_elapsed``     — the last spent reading's reset time has passed
          * ``no_telemetry``      — coordinator off, nothing observed: NOT exhausted
          * ``unreadable``        — the stored readings could not be read: UNKNOWN.
            ``exhausted`` stays False; a caller that would spend on it must check this
        A missing instrument returns ``exhausted=False``: waiting forever on an
        instrument that may never report again is worse than proposing a resume
        the operator can decline.
        """
        out: dict[str, Any] = {
            "provider": provider,
            "exhausted": False,
            "reset_at": None,
            "observed_at": None,
            "used_percent": None,
            "bucket_id": None,
            "evidence": "no_telemetry",
        }
        # Codex Case refusals carry no verified account/window binding. Their own
        # reset is stored on the Case; another account's poll cannot release it.
        if provider == "codex":
            return out
        coord = getattr(self, "quota_coordinator", None)
        store = getattr(coord, "store", None) if coord is not None else None
        if store is None:
            return out
        try:
            reader = getattr(store, "latest_snapshots", None)
            snapshots = (
                reader() if callable(reader) else (store.status().get("latest_snapshots") or [])
            )
        except (sqlite3.Error, OSError, ValueError, TypeError) as e:
            logger.warning("event=quota_window_state_unreadable provider=%s err=%s", provider, e)
            out["evidence"] = "unreadable"
            return out
        now = datetime.now(UTC)
        best: dict[str, Any] | None = None
        for s in snapshots:
            if s.get("provider") != provider:
                continue
            spent = bool(s.get("limit_reached")) or (
                isinstance(s.get("used_percent"), (int, float)) and s["used_percent"] >= 100
            )
            if not spent:
                if best is None:
                    best = {**s, "_spent": False}
                continue
            # A spent bucket always wins: ANY exhausted window blocks the account.
            if best is None or not best.get("_spent"):
                best = {**s, "_spent": True}
        if best is None:
            return out
        reset_at = _parse_iso_utc(best.get("reset_at"))
        out.update(
            {
                "reset_at": best.get("reset_at"),
                "observed_at": best.get("observed_at"),
                "used_percent": best.get("used_percent"),
                "bucket_id": best.get("bucket_id"),
            }
        )
        if not best.get("_spent"):
            out["evidence"] = "below_limit"
            return out
        if reset_at is not None and reset_at <= now:
            # The spent reading is older than its own reset time — the window has
            # rolled over even if the observer has not polled since.
            out["evidence"] = "reset_elapsed"
            return out
        out["exhausted"] = True
        out["evidence"] = "limit_reached" if best.get("limit_reached") else "reset_at_future"
        return out

    def _quota_still_exhausted_for_claude(self) -> bool:
        """True ONLY when telemetry positively says a Claude window is still spent.
        Absence/staleness of that evidence returns False — fail OPEN to asking the
        operator rather than waiting forever on a silent instrument."""
        return bool(self.quota_window_state("claude").get("exhausted"))

    # =======================================================================
    # [quota-resume] QUOTA PAUSE → RESTORE → RESUME
    #
    # A Manager turn that dies on `usage_limit` is not a failure of anything:
    # the provider refused the turn until the account's window reopens. Before
    # this seam the harness had exactly ONE resume trigger — a satisfied
    # wait-group — so a quota-killed Case either stalled silently forever (no
    # workers in flight) or came back at an unrelated random moment (whenever
    # some worker happened to finish). Neither is a decision anyone made.
    #
    # The seam splits that into three honest parts:
    #   1. PAUSE     — durable, on the Case ledger (`flow.quota_paused`), so it
    #                  survives a gateway restart and is visible in the UI.
    #   2. RESTORE   — a telemetry fact (quota_window_state), not a timer.
    #   3. RESUME    — an ECONOMIC decision, because resuming a fat Manager
    #                  session re-writes its whole prompt cache (observed
    #                  200-300k tokens ≈ real money) and may buy nothing but the
    #                  words "case is closed". So restore does not resume: it
    #                  PROPOSES, with a cost estimate, and the operator decides
    #                  (or CASE_QUOTA_RESUME_AUTO decides, under a USD ceiling).
    #
    # Every entry point — auto-restore, approval, the operator's Resume button —
    # funnels into ONE leased `resume_case`, which is what structurally prevents
    # the observed "operator started a session, then the engine started another".
    # =======================================================================

    def _rate_limit_reset_iso(self, result: TaskResult) -> str | None:
        """The reset instant the PROVIDER attached to its own refusal
        (``rate_limit_event.rate_limit_info.resetsAt``, epoch seconds), as UTC
        ISO — or None. This is ground truth about one account's window and needs
        no observer running."""
        info = self._extract_rate_limit_info(result) or {}
        raw = info.get("resetsAt")
        try:
            return datetime.fromtimestamp(int(raw), tz=UTC).isoformat()
        except (TypeError, ValueError, OSError, OverflowError):
            return None

    def _usage_limit_class(self, result: TaskResult) -> str:
        """Classify as ``usage_limit`` AND teach the quota store the boundary the
        provider attached to its own refusal (A78 §3). A 429 is the most exact
        quota signal that exists — it used to be thrown away, leaving the store
        to infer boundaries from polls. Best-effort/isolated: a telemetry write
        must never alter error classification or task execution. Idempotent per
        boundary inside the store."""
        provider = str(getattr(result, "backend", "") or "claude").lower()
        if provider == "codex":
            return "usage_limit"
        try:
            from src.services.quota_window_coordinator import normalize_utc

            reset_iso = self._rate_limit_reset_iso(result)
            if reset_iso:
                coord = getattr(self, "quota_coordinator", None)
                store = getattr(coord, "store", None) if coord is not None else None
                if store is not None and hasattr(store, "record_refusal_snapshot"):
                    stored = store.record_refusal_snapshot(
                        provider=provider,
                        reset_at=normalize_utc(reset_iso),
                    )
                    if stored:
                        logger.info(
                            "event=quota_refusal_recorded backend=%s reset_at=%s",
                            getattr(result, "backend", "") or "claude",
                            reset_iso,
                        )
        except Exception as e:
            logger.warning("event=quota_refusal_record_failed err=%s", e)
        return "usage_limit"

    def _record_quota_pause(
        self, task: "Task", result: TaskResult, *, strict: bool = False
    ) -> None:
        """Record a Manager turn's quota death as a durable Case pause.

        Best-effort/isolated exactly like ``_flow_terminal_outcome`` (whose call
        site this mirrors): a ledger write can NEVER raise into task execution.
        No-op unless the flag is ON, the turn is a real quota pause, the task
        belongs to a Case, and the session that ran it IS that Case's Manager —
        a worker hitting quota is the worker's own retry problem, not a reason to
        propose bringing a Manager back.
        """
        try:
            from src.control.db import get_db

            if not is_quota_pause_result(result):
                return
            meta = getattr(task, "metadata", None) or {}
            case_id = meta.get(self._FLOW_RUN_META_KEY) or meta.get(self._CASE_ID_META_KEY)
            session_id = str(meta.get("session_id") or "").strip()
            if not case_id or not session_id:
                return
            db = get_db()
            if db is None:
                return
            # Read-only early exits (no write lock); re-checked in the transaction.
            if db.case_manager_session_id(case_id) != session_id:
                return
            if db.case_quota_pause(case_id) is not None:
                return
            quota = self.quota_window_state(str(getattr(result, "backend", "") or "claude"))
            reason = self._short_failure_reason(result)[:256]
            # THREE INDEPENDENT SOURCES NAME THE SAME INSTANT. Take whichever is
            # present, in descending order of directness — on 2026-08-19 all
            # three said 17:20:00Z and the Case still recorded `reset_at: null`,
            # which is what proposed a resume an hour early:
            #   1. the structured refusal (`rate_limit_event.resetsAt`) — exact,
            #      needs no observer, but ABSENT on the mesh/remote-node path;
            #   2. the refusal's own words ("resets 8:20pm (Europe/Kiev)") — the
            #      same fact, and the only one available when 1 is missing;
            #   3. the observer's five-hour `reset_at`.
            #
            # Source 3 used to be gated on `quota["exhausted"]`, on the theory
            # that a healthy reading's reset_at would "park the Case until a
            # boundary that never blocked anything". That was the live defect: an
            # ANCHORED window's boundary does not move when utilisation changes,
            # so the healthy 15:39 reading (68% used) and the exhausted 17:05 one
            # named the SAME 17:20:00Z. What makes a boundary blocking is the
            # provider refusing this turn — which just happened — not whether our
            # last poll happened to catch 100%. A future reset instant is
            # therefore taken as-is; a past one is discarded (it belongs to a
            # window that has already rolled over).
            telemetry_parsed = _parse_iso_utc(quota.get("reset_at"))
            telemetry_reset = (
                quota.get("reset_at")
                if telemetry_parsed is not None and telemetry_parsed > datetime.now(UTC)
                else None
            )
            reset_at = (
                self._rate_limit_reset_iso(result)
                or _reset_at_from_limit_text(reason)
                or telemetry_reset
            )
            payload = {
                "session_id": session_id,
                "paused_task_id": getattr(task, "id", None),
                "error_class": str(getattr(result, "error_class", "") or ""),
                "provider": quota.get("provider") or "claude",
                "reset_at": reset_at,
                "quota_evidence": quota.get("evidence"),
                "reason": reason,
            }

            def decide() -> tuple[str, dict[str, Any]] | None:
                if db.case_manager_session_id(case_id) != session_id:
                    return None
                if db.case_quota_pause(case_id) is not None:
                    # Already paused (a second turn can fail the same way before
                    # the window reopens) — one open pause per Case, keyed on the
                    # FIRST paused task so the resume lease stays deterministic.
                    return None
                return "flow.quota_paused", payload

            if not db.append_flow_event_if(
                case_id, decide, entity_type="task", entity_id=getattr(task, "id", None)
            ):
                return
            self._emit_event(
                "case_quota_paused",
                task,
                {"case_id": case_id, "session_id": session_id, "reset_at": reset_at},
            )
            logger.info(
                "event=case_quota_paused case=%s session=%s task=%s reset_at=%s",
                case_id,
                session_id,
                getattr(task, "id", "?"),
                reset_at,
            )
        except Exception as e:
            if strict:  # [A82 Stage 4e] the durable recorder retries its mark
                raise
            logger.warning(
                "event=case_quota_pause_record_failed task_id=%s err=%s",
                getattr(task, "id", "?"),
                e,
            )

    def _record_transient_pause(
        self, task: "Task", result: TaskResult, *, strict: bool = False
    ) -> None:
        """[transient-resume] Record a Manager turn's terminal transient-5xx death
        as a durable, bounded, self-healing Case pause.

        Mirrors ``_record_quota_pause`` (same call site, same Manager-only scope,
        same best-effort/isolated contract — a ledger write can NEVER raise into
        task execution). Differences, all because a 529 is an ephemeral overload
        rather than a spent window:

          * restore is a short escalating FIXED backoff (no ``resetsAt`` exists),
            and the retry is automatic + free (no cache-rewrite cost, no approval);
          * the retry is BOUNDED — the attempt number is counted over a rolling
            window; once it exceeds the backoff schedule the budget is spent, so a
            provider that is down for real escalates instead of looping forever.

        The failed turn's own instruction is captured (capped) so the retry
        re-runs the EXACT turn — a fresh operator instruction that 529'd must not
        be silently replaced by a generic 'continue from the ledger' turn.
        """
        try:
            from src.control.db import get_db

            if not is_transient_provider_pause_result(result):
                return
            meta = getattr(task, "metadata", None) or {}
            case_id = meta.get(self._FLOW_RUN_META_KEY) or meta.get(self._CASE_ID_META_KEY)
            session_id = str(meta.get("session_id") or "").strip()
            if not case_id or not session_id:
                return
            db = get_db()
            if db is None:
                return
            # Read-only early exit (no write lock); re-checked in the transaction.
            if db.case_manager_session_id(case_id) != session_id:
                return
            now = datetime.now(UTC)
            since_iso = (now - timedelta(seconds=TRANSIENT_PAUSE_WINDOW_SEC)).isoformat()
            ceiling = len(TRANSIENT_PAUSE_BACKOFF_SEC)
            task_id = getattr(task, "id", None)
            error_class = str(getattr(result, "error_class", "") or "")
            prior = attempt = backoff = 0
            retry_at = ""

            def decide() -> tuple[str, dict[str, Any]] | None:
                nonlocal prior, attempt, backoff, retry_at
                if db.case_manager_session_id(case_id) != session_id:
                    # A worker (not this Case's Manager) hitting a 5xx is the
                    # worker's own retry problem, not a reason to pause a Manager Case.
                    return None
                if db.transient_pause(case_id) is not None:
                    # One open pause per Case: a second turn can fail the same way
                    # before the backoff fires — the first pause already owns the retry.
                    return None
                prior = db.recent_transient_pause_count(case_id, since_iso)
                attempt = prior + 1
                if attempt > ceiling:
                    # Retry budget spent for this window — the overload is not
                    # transient. Stop auto-retrying, escalate ONCE, and leave the
                    # session AWAITING_INPUT so the operator can still poke it manually.
                    return "flow.transient_pause_exhausted", {
                        "session_id": session_id,
                        "attempts": prior,
                        "error_class": error_class,
                        "reason": self._short_failure_reason(result)[:256],
                    }
                backoff = TRANSIENT_PAUSE_BACKOFF_SEC[min(attempt - 1, ceiling - 1)]
                retry_at = (now + timedelta(seconds=backoff)).isoformat()
                failed_prompt = str(getattr(task, "description", "") or "")
                return "flow.transient_paused", {
                    "session_id": session_id,
                    "paused_task_id": task_id,
                    "error_class": error_class,
                    "attempt": attempt,
                    "backoff_sec": backoff,
                    "retry_at": retry_at,
                    "failed_prompt": failed_prompt[:_TRANSIENT_FAILED_PROMPT_CAP],
                    "failed_prompt_truncated": len(failed_prompt) > _TRANSIENT_FAILED_PROMPT_CAP,
                    "reason": self._short_failure_reason(result)[:256],
                }

            written = db.append_flow_event_if(
                case_id, decide, entity_type="task", entity_id=task_id
            )
            if written is None:
                return
            if written == "flow.transient_pause_exhausted":
                self._emit_event(
                    "case_transient_pause_exhausted",
                    task,
                    {"case_id": case_id, "session_id": session_id, "attempts": prior},
                )
                logger.warning(
                    "event=case_transient_pause_exhausted case=%s session=%s attempts=%s",
                    case_id,
                    session_id,
                    prior,
                )
                return
            self._emit_event(
                "case_transient_paused",
                task,
                {
                    "case_id": case_id,
                    "session_id": session_id,
                    "attempt": attempt,
                    "retry_at": retry_at,
                    "backoff_sec": backoff,
                },
            )
            logger.info(
                "event=case_transient_paused case=%s session=%s task=%s attempt=%s retry_at=%s",
                case_id,
                session_id,
                task_id,
                attempt,
                retry_at,
            )
        except Exception as e:
            if strict:  # [A82 Stage 4e] the durable recorder retries its mark
                raise
            logger.warning(
                "event=case_transient_pause_record_failed task_id=%s err=%s",
                getattr(task, "id", "?"),
                e,
            )

    def estimate_case_resume_cost(self, session_id: str | None) -> dict[str, Any]:
        """Cold in-place cache-write scenario, excluding new prompt and output.

        Prefer the latest measured request context and its observed model/time.
        Legacy invocation aggregates cannot recover context; the largest past
        cache write remains a labelled proxy that may be stale after compaction.
        This is not the price of a fresh Manager or a full future turn.
        """
        out: dict[str, Any] = {
            "known": False,
            "reason": "no_telemetry",
            "session_id": session_id,
            "model": None,
            "cache_creation_tokens": None,
            "usd": None,
            "basis": "max_session_turn_cache_creation",
        }
        if not session_id:
            out["reason"] = "no_session"
            return out
        try:
            from src.control.db import get_db
            from src.services.pricing import TokenTotals, estimate_cost

            db = get_db()
            if db is None:
                out["reason"] = "db_unavailable"
                return out
            row = db.recent_cache_write(session_id)
            if row is None:
                out["reason"] = "no_recorded_turn"
                return out
            observation = db.latest_context_observation(session_id)
            observed_context = (observation or {}).get("context_tokens")
            basis_row = observation if isinstance(observed_context, int) else row
            model = basis_row.get("model")
            out["model"] = model
            tokens = (
                int(observed_context)
                if isinstance(observed_context, int)
                else int(row.get("cache_creation") or 0)
            )
            out["basis"] = (
                "latest_request_context"
                if isinstance(observed_context, int)
                else "max_session_turn_cache_creation"
            )
            out["context_quality"] = (
                "observed_request"
                if isinstance(observed_context, int)
                else "historical_proxy_may_be_stale"
            )
            from src.services.context_economics import context_economics

            out["economics"] = context_economics(
                tokens,
                (observation or {}).get("context_window_tokens"),
                model,
            ).model_dump()
            out["cache_creation_tokens"] = tokens
            out["observed_at"] = basis_row.get("observed_at")
            if out["economics"]["cold_write_usd"] is None:
                out["reason"] = "unsupported_cold_cache_policy_or_pricing"
                return out
            cost = estimate_cost(model, TokenTotals(cache_creation=tokens))
            if not getattr(cost, "known", False):
                out["reason"] = getattr(cost, "reason", "model_not_priced") or "model_not_priced"
                return out
            out["known"] = True
            out["reason"] = ""
            out["usd"] = getattr(cost, "usd_cache_write", None)
            return out
        except Exception as e:
            logger.debug("event=resume_estimate_failed session=%s err=%s", session_id, e)
            out["reason"] = "estimate_failed"
            return out

    def _recommended_resume_mode(
        self,
        session_id: str | None,
        *,
        paused_at: str | None = None,
        case_id: str | None = None,
    ) -> str:
        """Which resume mode the harness would pick.

        ``fresh_manager`` whenever the old session cannot carry the work (gone,
        closed, cancelled, errored) — a dead session must be reconstructed from
        the ledger, there is nothing to decide.

        For a live session use measured size (or a labelled legacy proxy).
        Pause age does not prove a cache hit: provider caches can have 5-minute
        or 1-hour TTLs and may be invalidated. Fresh reconstruction also has a
        boot cost, so this is a size policy, not proof of net monetary savings.

        With ``case_id``, a live Manager that already is this round's replacement
        is continued in place whatever its size: a second respawn is refused.
        """
        session = self.session_store.get(session_id, strict=True) if session_id else None
        if not session_id or session is None or not _seat_alive(session):
            return "fresh_manager"
        if session.status != SessionStatus.ERROR:
            tokens = self.estimate_case_resume_cost(session_id).get("cache_creation_tokens")
            # Cold + fat is the expensive case, and an unmeasured session is assumed
            # to be it. Fresh boot cost remains unmeasured until execution.
            if isinstance(tokens, int) and tokens <= RESUME_IN_PLACE_MAX_CACHE_TOKENS:
                return "in_place"
        if case_id:
            from src.control.db import get_db

            db = get_db()
            if db is not None and _respawn_round(db, case_id, session_id)[1]:
                return "in_place"
        return "fresh_manager"

    def _find_case_pause_approval(
        self,
        case_id: str,
        paused_task_id: str,
    ) -> dict[str, Any] | None:
        """Any prior resume approval (pending OR resolved) for this exact pause.
        Keyed on the paused task: checking only 'pending' would let a REJECTED
        proposal be re-raised on the very next tick."""
        if self.approval_service is None:
            return None
        for row in self.approval_service.for_case(case_id, CASE_RESUME_APPROVAL_ACTION):
            if str(_token_json(row.get("payload")).get("paused_task_id") or "") == paused_task_id:
                return row
        return None

    def case_resume_state(self, case_id: str) -> dict[str, Any]:
        """[quota-resume] Everything the operator needs to decide about ONE Case:
        is it paused, why, when does quota come back, what would a resume cost,
        which mode is recommended, and is a decision already pending. Read-only —
        the UI panel and the ``/api/cases/{id}/resume-state`` endpoint.
        """
        from src.control.db import (
            case_quota_resume_auto,
            get_db,
        )

        state: dict[str, Any] = {
            "case_id": case_id,
            "paused": False,
            "pause": None,
            "quota": self.quota_window_state("claude"),
            "manager_session_id": None,
            "manager_session_status": None,
            "recommended_mode": "fresh_manager",
            "estimate": None,
            "pending_approval": None,
            "auto": case_quota_resume_auto(),
            "enabled": True,
            "modes": list(CASE_RESUME_MODES),
        }
        db = get_db()
        if db is None:
            return state
        session_id = db.case_manager_session_id(case_id)
        session = self.session_store.get(session_id) if session_id else None
        state["manager_session_id"] = session_id
        state["manager_session_status"] = session.status.value if session is not None else None
        pause = db.case_quota_pause(case_id)
        state["recommended_mode"] = self._recommended_resume_mode(
            session_id,
            paused_at=(pause or {}).get("paused_at"),
            case_id=case_id,
        )
        state["estimate"] = self.estimate_case_resume_cost(session_id)
        if pause is None:
            return state
        state["paused"] = True
        state["pause"] = pause
        if pause.get("provider") == "codex":
            reset_at = _parse_iso_utc(pause.get("reset_at"))
            spent = reset_at is not None and reset_at > datetime.now(UTC)
            state["quota"] = {
                "provider": "codex",
                "exhausted": spent,
                "reset_at": pause.get("reset_at"),
                "observed_at": pause.get("paused_at"),
                "used_percent": None,
                "bucket_id": None,
                "evidence": "limit_reached" if spent else "no_telemetry",
            }
        try:
            self._ensure_approval_service(db)
            existing = self._find_case_pause_approval(
                case_id,
                str(pause.get("paused_task_id") or ""),
            )
        except Exception:
            existing = None
        if existing is not None:
            state["pending_approval"] = {
                "id": existing.get("id"),
                "status": existing.get("status"),
                "created_at": existing.get("created_at"),
                "resolved_at": existing.get("resolved_at"),
            }
        return state

    async def _handle_quota_paused_case(self, db, case_id: str) -> bool:
        """One Wake-Dispatcher pass over a Case's quota pause.

        Returns True iff the pause OWNS this Case this tick — the caller must
        then skip the normal wake path: while the window is spent, delivering a
        wake turn only burns another refused turn, and once it is restored the
        resume (not a wake) is the thing that continues the Case.

        Branches, in order:
          * flag OFF / no open pause      → False (pre-feature behaviour)
          * quota still spent             → True, silent (nothing to decide yet)
          * restored + decision pending   → True, silent (already asked)
          * restored + decision rejected  → close the pause, return False (the
            Case goes back to ordinary behaviour; the operator can still press
            Resume, or Block the Case if they want it to stop)
          * restored + approved           → resume (safety net if the on-approve
            dispatch was lost mid-crash; the lease makes it idempotent)
          * restored, auto ON, under the
            USD ceiling                   → resume
          * otherwise                     → propose (approval + event) → True
        """
        from src.control.db import (
            case_quota_resume_auto,
            case_quota_resume_auto_max_usd,
        )
        from src.control.turn_queue import BackingStoreError

        def read_pause() -> tuple[dict[str, Any] | None, bool]:
            """The open pause, and True when it holds the Case with nothing to decide."""
            pause = db.case_quota_pause(case_id)
            if pause is None:
                return None, False
            if _operator_stop_held(
                db,
                lambda: str(pause.get("session_id") or "") or db.case_manager_session_id(case_id),
            ):
                # [A82 Stage 4b rework 2] Operator-stopped Manager: no automatic
                # resume/respawn; the pause keeps holding the Case.
                return pause, True
            if db.any_session_enrolled() is False:
                return pause, False
            # [A82 Stage 4e] A managed in-place resume R of THIS pause is linked
            # (queued / running): the pause keeps owning the Case until the
            # durable finalizer closes it at R's terminal commit — no re-resume,
            # no re-proposal, no repeated auto notification meanwhile.
            from src.control.db import quota_resume_task_id

            paused = str(pause.get("paused_task_id") or "")
            tok = db.get_task(quota_resume_task_id(case_id, paused))
            linked = (
                tok is not None
                and bool(tok.get("producer_turn_id"))
                and str(tok.get("status") or "") == "claimed"
            )
            return pause, linked

        pause, held = await asyncio.to_thread(read_pause)
        if pause is None:
            return False
        if held:
            return True
        paused_task_id = str(pause.get("paused_task_id") or "")
        # Quota state is provider-global — identical for every Case in a given tick.
        # Reuse a per-tick cache so N paused Cases trigger at most ONE snapshot read
        # per provider instead of N (latest_snapshots() is a real DB scan).
        provider = str(pause.get("provider") or "claude")
        quota_state_cache = getattr(self, "_quota_tick_cache", None)
        if quota_state_cache is not None and provider in quota_state_cache:
            quota = quota_state_cache[provider]
        else:
            quota = await asyncio.to_thread(self.quota_window_state, provider)
            if quota_state_cache is not None:
                quota_state_cache[provider] = quota
        if quota.get("exhausted"):
            return True
        # THE RESET INSTANT ON THE REFUSAL IS THE SCHEDULE. The provider told us,
        # at the moment it refused, exactly when this account's window reopens.
        # Nothing that arrives later is more accurate about that boundary, so it
        # gates the proposal — and only telemetry OBSERVED AFTER THE PAUSE may
        # overrule it (the window can genuinely reopen early if Anthropic resets
        # or re-anchors limits; a reading from before the pause obviously cannot
        # know the pause happened).
        #
        # This is the fix for the real hole: the observer's last poll can be
        # hours old and say `below_limit`, which is neither `exhausted` nor
        # `no_telemetry` — so a paused Case used to be proposed for resume on the
        # very next 30s tick, hours before quota actually returned, and approving
        # it bought another refused turn.
        recorded_reset = _parse_iso_utc(pause.get("reset_at"))
        if recorded_reset is not None and recorded_reset > datetime.now(UTC):
            observed_at = _parse_iso_utc(quota.get("observed_at"))
            paused_at = _parse_iso_utc(pause.get("paused_at"))
            reopened_early = (
                quota.get("evidence") == "below_limit"
                and observed_at is not None
                and paused_at is not None
                and observed_at > paused_at
            )
            if not reopened_early:
                return True
        elif recorded_reset is None and not self._restore_reading_is_usable(quota, pause):
            # NO instant on record (a refusal that named none, with the observer
            # off or hours behind). The only thing left that could release the
            # pause is a telemetry reading — and a reading taken BEFORE the
            # provider refused cannot possibly know the window is spent. Waiting
            # is bounded below, not indefinite: past the longest window a Claude
            # account has, the pause fails OPEN and asks (see the helper).
            return True

        try:
            self._ensure_approval_service(db)
            existing = await asyncio.to_thread(
                self._find_case_pause_approval, case_id, paused_task_id
            )
            if existing is not None:
                status = str(existing.get("status") or "")
                if status == "pending":
                    return True
                if status == "approved":
                    await self.resume_case(
                        case_id,
                        actor="approval_recovery",
                        paused_task_id=paused_task_id,
                    )
                    return True
                # rejected/expired — the operator said no to THIS pause. Close it
                # so the pause does not silently disable the Case forever.
                approval_id = existing.get("id")

                def decline() -> tuple[str, dict[str, Any]] | None:
                    current = db.case_quota_pause(case_id)
                    if current is None or current.get("event_id") != pause.get("event_id"):
                        return None  # closed or replaced since it was read
                    return "flow.quota_pause_declined", {
                        "approval_id": approval_id,
                        "status": status,
                    }

                declined = await _run_whole_step(
                    lambda: db.append_flow_event_if(
                        case_id,
                        decline,
                        actor="operator",
                        entity_type="task",
                        entity_id=paused_task_id or None,
                    )
                )
                if not declined:
                    return True  # closed or replaced meanwhile: the next tick reads it
                self._emit_event(
                    "case_quota_resume_declined",
                    None,
                    {"case_id": case_id, "approval_id": approval_id},
                )
                return False

            estimate = await asyncio.to_thread(
                self.estimate_case_resume_cost, pause.get("session_id")
            )
            mode = await asyncio.to_thread(
                self._recommended_resume_mode,
                pause.get("session_id"),
                paused_at=pause.get("paused_at"),
                case_id=case_id,
            )
            auto, ceiling = await asyncio.to_thread(
                lambda: (case_quota_resume_auto(), case_quota_resume_auto_max_usd())
            )
            usd = estimate.get("usd")
            under_ceiling = ceiling <= 0 or (
                mode == "in_place"
                and estimate.get("basis") == "latest_request_context"
                and isinstance(usd, (int, float))
                and usd <= ceiling
            )
            if auto and under_ceiling:
                await self.resume_case(
                    case_id,
                    mode=mode,
                    actor="quota_restore_auto",
                    paused_task_id=paused_task_id,
                )
                # Auto spends without asking, so the operator must LEARN of it as
                # it happens — same two channels, framed as a fait accompli.
                try:
                    if self.notifier is not None:
                        brief = await asyncio.to_thread(db.get_case_brief, case_id) or {}
                        await self.notifier.notify_case_resume_proposal(
                            case_id=case_id,
                            mode=mode,
                            estimate_usd=usd,
                            estimate_known=bool(estimate.get("known")),
                            reset_at=pause.get("reset_at"),
                            objective=str(brief.get("objective") or ""),
                            auto=True,
                            session_id=pause.get("session_id"),
                        )
                # guard-unknown-ok: the decision is stored; only its notification failed
                except Exception as e:
                    logger.warning("event=case_resume_notify_failed case=%s err=%s", case_id, e)
                return True

            brief = await asyncio.to_thread(db.get_case_brief, case_id) or {}
            result = await asyncio.to_thread(
                self.approval_service.request,
                action=CASE_RESUME_APPROVAL_ACTION,
                risk="medium",
                reversible=True,
                requested_by="system",
                case_id=case_id,
                expires_at=_case_approval_expiry(),
                session_id=pause.get("session_id"),
                payload={
                    "estimate": estimate,
                    "cost_scope": "old_context_cold_resume_alternative_fresh_boot_cost_unknown",
                    "case_id": case_id,
                    "paused_task_id": paused_task_id,
                    "session_id": pause.get("session_id"),
                    "mode": mode,
                    "cause": "quota_restored",
                    "paused_at": pause.get("paused_at"),
                    "reset_at": pause.get("reset_at"),
                    "quota_evidence": quota.get("evidence"),
                    "estimate_usd": usd,
                    "estimate_known": bool(estimate.get("known")),
                    "objective_excerpt": str(brief.get("objective") or "")[:400],
                },
            )
            if not getattr(result, "ok", False):
                raise RuntimeError(f"approval_request_failed:{getattr(result, 'reason', '')}")
            self._emit_event(
                "case_resume_proposed",
                None,
                {
                    "case_id": case_id,
                    "mode": mode,
                    "estimate_usd": usd,
                    "paused_task_id": paused_task_id,
                },
            )
            # The proposal is worthless if nobody sees it: quota returns hours
            # later, typically when the operator is not on the dashboard. Push +
            # Telegram, best-effort and isolated — a notification failure must
            # never undo a proposal that is already on the ledger.
            try:
                if self.notifier is not None:
                    await self.notifier.notify_case_resume_proposal(
                        case_id=case_id,
                        mode=mode,
                        estimate_usd=usd,
                        estimate_known=bool(estimate.get("known")),
                        reset_at=pause.get("reset_at"),
                        objective=str(brief.get("objective") or ""),
                        session_id=pause.get("session_id"),
                    )
            # guard-unknown-ok: the decision is stored; only its notification failed
            except Exception as e:
                logger.warning("event=case_resume_notify_failed case=%s err=%s", case_id, e)
            logger.info(
                "event=case_resume_proposed case=%s mode=%s estimate_usd=%s",
                case_id,
                mode,
                usd,
            )
            return True
        except (BackingStoreError, sqlite3.Error) as e:
            # The pause is still open and nobody decided to end it: it keeps the
            # Case, and the next tick asks again. The ordinary tick would wake or
            # respawn the Manager without the decision this pause exists for.
            logger.warning("event=quota_resume_gate_failed case=%s err=%s", case_id, e)
            return True

    def _restore_reading_is_usable(self, quota: dict[str, Any], pause: dict[str, Any]) -> bool:
        """[quota-resume] May THIS telemetry reading release a pause that carries no
        recorded reset instant?

        Only when the reading is not meaningfully older than the refusal it is
        supposed to overrule. The live shape (2026-08-19): the observer's last
        poll was 35 minutes stale and said "68% used, below_limit", so the pause
        was proposed for resume on the next 30s tick — an hour before quota came
        back. A reading from before the pause has no information about it.

        A small grace absorbs the ordinary race where the observer polls in the
        same moment the turn is refused. Past ``_QUOTA_BLIND_WAIT_MAX`` — longer
        than any window this provider runs — the answer is True regardless: a
        silent instrument must never park a Case forever (the same fail-open
        posture ``quota_window_state`` takes for a missing instrument).
        """
        paused_at = _parse_iso_utc(pause.get("paused_at"))
        if paused_at is None:
            return True
        if datetime.now(UTC) - paused_at >= _QUOTA_BLIND_WAIT_MAX:
            return True
        observed_at = _parse_iso_utc(quota.get("observed_at"))
        if observed_at is None:
            return False
        return observed_at >= paused_at - _QUOTA_RESTORE_READING_GRACE

    async def _handle_transient_paused_case(self, db, case_id: str) -> bool:
        """[transient-resume] One Wake-Dispatcher pass over a Case's transient-5xx
        pause. Returns True iff the pause OWNS this Case this tick (caller then
        skips the normal wake path).

        Branches, in order:
          * flag OFF / no open pause         → False (pre-feature behaviour)
          * backoff not yet elapsed          → True, silent (still overloaded)
          * bound session dead/closed        → close the pause, False (let the
            dead-manager/respawn path handle it, don't retry into a corpse)
          * bound session BUSY / not waiting → True (a turn is already running —
            an operator poke or the prior retry; not stuck, don't double-drive)
          * elapsed + session AWAITING_INPUT → deliver ONE retry of the exact
            failed turn under a single-flight lease, close the pause, return True

        The retry is automatic and free — a 529 does not re-write the prompt cache
        the way a multi-hour quota pause does — so there is no cost estimate and no
        approval, unlike ``_handle_quota_paused_case``.
        """
        from src.control.db import (
            CONTINUATION_MACHINE_SENTINEL,
            TRANSIENT_RESUME_ACTION,
            transient_resume_task_id,
        )

        def close_pause(pause: dict[str, Any], outcome: str, session_id: str | None) -> bool:
            """Close THIS pause; False, and nothing written, if it was closed or
            replaced meanwhile."""

            def decide() -> tuple[str, dict[str, Any]] | None:
                current = db.transient_pause(case_id)
                if current is None or current.get("event_id") != pause.get("event_id"):
                    return None
                return "flow.transient_resumed", {
                    "paused_task_id": str(pause.get("paused_task_id") or ""),
                    "attempt": pause.get("attempt"),
                    "outcome": outcome,
                }

            written = db.append_flow_event_if(
                case_id, decide, entity_type="session", entity_id=session_id or None
            )
            return written is not None

        def read_pause() -> tuple[bool | None, dict[str, Any], str, Any]:
            """``(owns, pause, session id, session)``; ``owns`` None means retry now."""
            pause = db.transient_pause(case_id)
            if pause is None:
                return False, {}, "", None
            retry_at = _parse_iso_utc(pause.get("retry_at"))
            if retry_at is not None and retry_at > datetime.now(UTC):
                return True, pause, "", None  # backoff still running — holding
            session_id = str(pause.get("session_id") or "") or db.case_manager_session_id(case_id)
            session = self.session_store.get(session_id, strict=True) if session_id else None
            # The hold is read AFTER the session: a stop that lands between the two
            # reads is still seen.
            if session is not None and _operator_stop_held(db, session_id):
                # [A82 Stage 4b rework 2] Operator-stopped: hold the pause (it keeps
                # owning the Case); never retry into, or hand off to respawn of, a
                # session the operator stopped.
                return True, pause, session_id, session
            if session is None or session.status in (
                SessionStatus.CLOSED,
                SessionStatus.CANCELLED,
            ):
                # The session that hit the 529 is gone. Close the pause so it stops
                # owning the Case, and hand back to the ordinary tick — the
                # dead-manager branch (crash-respawn) is the right owner of a dead
                # session, not a blind retry into it.
                closed = close_pause(pause, "session_unavailable", session_id)
                # Not closed: the pause read is stale, hold until the next tick.
                return not closed, pause, session_id, session
            return None, pause, session_id, session

        owns, pause, session_id, session = await _run_whole_step(read_pause)
        if owns is not None:
            return owns
        paused_task_id = str(pause.get("paused_task_id") or "")
        # [A82 Stage 4e] ENROLLED: the retry is ONE durable managed turn under
        # the exact A/B/R rule (the queue serializes it — no BUSY gate). No
        # marker read while nothing is enrolled; unreadable ⇒ raises (the Case
        # is skipped this tick, never a legacy retry).
        from src.control.turn_admission import session_enrollment

        if await session_enrollment(db, session_id):
            return await self._transient_retry_managed(db, case_id, pause, session)
        if session.status != SessionStatus.AWAITING_INPUT:
            # BUSY (a turn — operator poke or the prior retry — is in flight) or a
            # transient IDLE/just-restored state: not stuck, resolves on its own.
            return True

        # SINGLE-FLIGHT: the same reserved sentinel + atomic claim the continuation/
        # respawn/quota-resume leases use (no new lock model). Keyed on attempt so a
        # later retry never collides with this one's completed row.
        attempt = int(pause.get("attempt") or 1)
        retry_id = transient_resume_task_id(case_id, paused_task_id, attempt)
        host = socket.gethostname()

        def release() -> None:
            db.release_task(retry_id, host)

        def lease() -> bool:
            db.enqueue_task(
                retry_id,
                session_id=None,
                machine_id=CONTINUATION_MACHINE_SENTINEL,
                backend=(getattr(session, "backend", None) or "claude"),
                action=TRANSIENT_RESUME_ACTION,
                payload={
                    "case_id": case_id,
                    "paused_task_id": paused_task_id,
                    "attempt": attempt,
                    "session_id": session_id,
                },
            )
            return db.claim_task(retry_id, host)

        if not await _run_whole_step(lease):
            return True  # a concurrent tick owns this retry — done for this Case

        try:
            description = await asyncio.to_thread(
                self._render_transient_retry_turn, db, case_id, pause
            )
            await self.submit_instruction(
                description=description,
                session_id=session_id,
                cwd=getattr(session, "repo_path", None),
                source="manager_transient_resume",
            )
        except Exception as e:
            logger.warning("event=transient_resume_deliver_failed case=%s err=%s", case_id, e)
            await _run_whole_step(release)
            raise

        def record() -> None:
            close_pause(pause, "retried", session_id)
            db.complete_task(retry_id, result={"attempt": attempt, "session_id": session_id})

        await _run_whole_step(record)
        self._emit_event(
            "case_transient_resumed",
            None,
            {"case_id": case_id, "session_id": session_id, "attempt": attempt},
        )
        logger.info(
            "event=case_transient_resumed case=%s session=%s attempt=%s",
            case_id,
            session_id,
            attempt,
        )
        return True

    async def _admit_managed_recovery_turn(
        self,
        db,
        *,
        session_id: str,
        cwd: str | None,
        backend: str,
        token_id: str,
        token_action: str,
        token_payload: dict[str, Any],
        turn_kind: str,
        prefix: str,
        description: str,
        source: str,
        case_id: str,
        coalesce_key: str,
        parent_task_id: str | None = None,
    ) -> str:
        """[A82 Stage 4e] Admit a producer 5/7 turn as ONE managed turn whose
        durable trigger is the existing single-flight row (``token_id``, written
        idempotently here if absent). The token is linked to the deterministic
        turn ``<prefix>_…(token, session, 1)`` INSIDE the admission txn, under
        the automation principal (never releases an operator-stop hold), with
        Case lineage pinned to ``case_id``. A crash anywhere replays to the SAME
        id; a refusal (typed / harness) raises and leaves the token pending."""
        from src.control.db import CONTINUATION_MACHINE_SENTINEL, producer_turn_id

        token = await asyncio.to_thread(db.get_task, token_id)
        if token is None:
            if token_action in ("manager_respawn", "manager_quota_resume"):
                token_payload = dict(
                    token_payload,
                    estimate=await asyncio.to_thread(
                        TaskOrchestrator.estimate_case_resume_cost,
                        self,
                        token_payload.get("dead_session_id") or session_id,
                    ),
                )
            await asyncio.to_thread(
                lambda: db.enqueue_task(
                    token_id,
                    session_id=None,
                    machine_id=CONTINUATION_MACHINE_SENTINEL,
                    backend=backend,
                    action=token_action,
                    payload=dict(token_payload),
                )
            )
        task = self._make_task(
            description=description,
            session_id=session_id,
            cwd=cwd,
            source=source,
        )
        self._stash_task_meta(task, self._TURN_ENROLLED_META_KEY, True)
        self._stash_task_meta(task, self._ATTACH_CASE_META_KEY, case_id)
        self._stash_task_meta(
            task,
            self._TURN_PRODUCER_META_KEY,
            {
                "turn_kind": turn_kind,
                "trigger": token_id,
                "turn_id": producer_turn_id(token_id, session_id, 1, prefix=prefix),
                "token_id": token_id,
                "producer_meta": dict(token_payload),
                "coalesce_key": coalesce_key,
                "parent_task_id": parent_task_id,
            },
        )
        return await self._enqueue_task(task)

    async def _transient_retry_managed(
        self,
        db,
        case_id: str,
        pause: dict[str, Any],
        session: Any,
    ) -> bool:
        """[A82 Stage 4e] Producer 5 (transient) for an ENROLLED Manager, once
        the pause's backoff elapsed. Trigger = the pause's resume token
        ``tresume:{case}:{A}:{attempt}``. The A/B/R rule decides:

          * ``supersede`` (a real instruction B was accepted after A) / ``drop``
            (A is not retryable — cancelled, withdrawn, node-offline, …): the
            token is consumed and ONLY this pause is closed, in one txn; B
            stays head. Returns False (the pause no longer owns the Case);
          * ``retry``: admit R (A's exact instruction) as ONE linked managed
            turn. The pause stays open — it keeps owning the Case (no wake over
            it) — and is closed by the durable finalizer at R's terminal commit.

        Returns True while the pause owns the Case (R queued / in flight / a
        refused admission, retried next tick with the same id)."""
        from src.control.db import (
            CONTINUATION_MACHINE_SENTINEL,
            TRANSIENT_RESUME_ACTION,
            transient_resume_task_id,
        )
        from src.control.turn_queue import TurnQueueError

        paused_task_id = str(pause.get("paused_task_id") or "")
        attempt = int(pause.get("attempt") or 1)
        sid = str(session.session_id)
        token_id = transient_resume_task_id(case_id, paused_task_id, attempt)
        token = await asyncio.to_thread(db.get_task, token_id)
        if token is not None and (
            token.get("producer_turn_id") or str(token.get("status") or "") != "pending"
        ):
            return True  # R linked (the pause closes at its terminal) / decided
        token_payload = {
            "case_id": case_id,
            "paused_task_id": paused_task_id,
            "attempt": attempt,
            "session_id": sid,
            "pause_event_id": pause.get("event_id"),
        }
        decision = await asyncio.to_thread(
            lambda: db.retry_decision(sid, paused_task_id, pause_eligible=True)
        )
        if decision.action in ("supersede", "drop"):
            if token is None:
                await asyncio.to_thread(
                    lambda: db.enqueue_task(
                        token_id,
                        session_id=None,
                        machine_id=CONTINUATION_MACHINE_SENTINEL,
                        backend=(getattr(session, "backend", None) or "claude"),
                        action=TRANSIENT_RESUME_ACTION,
                        payload=dict(token_payload),
                    )
                )
            won = await asyncio.to_thread(
                lambda: db.supersede_retry_obligation(
                    token_id,
                    case_id=case_id,
                    pause_type="transient",
                    pause_event_id=pause.get("event_id"),
                    outcome="superseded" if decision.action == "supersede" else "not_retryable",
                    payload=dict(
                        token_payload, superseded_by=decision.head, reason=decision.reason
                    ),
                )
            )
            if won:
                self._emit_event(
                    "case_transient_retry_superseded",
                    None,
                    {
                        "case_id": case_id,
                        "session_id": sid,
                        "reason": decision.reason,
                        "superseded_by": decision.head,
                    },
                )
            return not won
        if decision.action != "retry":
            return True
        try:
            admission = await self._admit_managed_recovery_turn(
                db,
                session_id=sid,
                cwd=getattr(session, "repo_path", None),
                backend=(getattr(session, "backend", None) or "claude"),
                token_id=token_id,
                token_action=TRANSIENT_RESUME_ACTION,
                token_payload=token_payload,
                turn_kind="retry",
                prefix="rturn",
                description=self._render_transient_retry_turn(db, case_id, pause),
                source="manager_transient_resume",
                case_id=case_id,
                coalesce_key=f"retry:{case_id}:{paused_task_id}",
                parent_task_id=paused_task_id or None,
            )
        except (TurnQueueError, HarnessAdmissionBlocked) as e:
            logger.warning("event=managed_transient_retry_refused case=%s err=%s", case_id, e)
            return True
        self._emit_event(
            "case_transient_retry_queued",
            None,
            {"case_id": case_id, "session_id": sid, "attempt": attempt, "turn_id": str(admission)},
        )
        return True

    def _render_transient_retry_turn(
        self,
        db,
        case_id: str,
        pause: dict[str, Any],
    ) -> str:
        """The auto-retry turn for a transient-paused Case.

        Prefers re-running the EXACT instruction that was refused (captured on the
        pause), so a fresh operator turn that 529'd is retried faithfully rather
        than silently replaced. Falls back to a generic re-derive-from-ledger turn
        only when the original was too large to store — mirroring the quota
        in-place resume's 'trust the ledger' framing.
        """
        attempt = int(pause.get("attempt") or 1)
        failed_prompt = str(pause.get("failed_prompt") or "")
        truncated = bool(pause.get("failed_prompt_truncated"))
        if failed_prompt and not truncated:
            return (
                "[transient-retry] The previous attempt at this turn was refused by a "
                "transient provider error (5xx / 529 Overloaded) and is being retried "
                f"automatically (attempt {attempt}). No state changed. The original "
                "instruction follows verbatim — carry it out now:\n\n"
                f"{failed_prompt}"
            )
        objective = str((db.get_case_brief(case_id) or {}).get("objective") or "").strip()
        return (
            "[transient-retry] The previous turn on this Case was refused by a transient "
            f"provider error (5xx / 529 Overloaded) and is being retried automatically "
            f"(attempt {attempt}). Case: {case_id}. Objective (unchanged — do NOT re-open "
            f"or re-scope it): {objective}\n"
            "FIRST call get_case_brief / get_case to re-derive the CURRENT state from the "
            "ledger (dispatched workers, verdicts recorded, open waits), THEN do the single "
            "next thing that advances the objective. This turn was delivered autonomously "
            "by the harness — treat it exactly like an operator poke to continue the Case."
        )

    def _give_back_abandoned_lease(self, db: Any, lease_id: str, host: str) -> None:
        """Return a resume lease whose release failed (an outage). A token linked to
        a queued turn is not a lease and stays as it is."""
        token = db.get_task(lease_id)
        if token and token.get("status") == "claimed" and not token.get("producer_turn_id"):
            db.release_task(lease_id, host)

    @_one_resume_per_case
    async def resume_case(
        self,
        case_id: str,
        *,
        mode: str | None = None,
        actor: str = "operator",
        paused_task_id: str | None = None,
    ) -> dict[str, Any]:
        """[quota-resume] THE resume path. One function, one lease, three callers
        (operator button, approved proposal, auto-restore).

        This is a genuine CONTINUATION, never a fork: both modes stay on the same
        ``flow_run_id``, keep the objective locked, and re-arm the existing waits.

        ``mode`` defaults to :meth:`_recommended_resume_mode`. ``in_place`` is
        refused (and downgraded to ``fresh_manager``) when the bound session
        cannot take a turn, because silently doing nothing is the failure this
        whole seam exists to remove.

        Returns ``{ok, reason, mode, case_id, session_id}``. ``reason`` codes:
        ``case_not_found`` / ``case_terminal`` /
        ``manager_busy`` / ``resume_in_flight`` / ``no_manager_link`` /
        ``respawn_failed`` / ``deliver_failed`` / ``db_unavailable`` /
        ``pause_not_bound`` (an enrolled in-place resume naming a task other than
        the open pause's).
        """
        from src.control.db import (
            CONTINUATION_MACHINE_SENTINEL,
            QUOTA_RESUME_ACTION,
            get_db,
            quota_resume_task_id,
        )

        out: dict[str, Any] = {
            "ok": False,
            "reason": "",
            "case_id": case_id,
            "mode": mode or "",
            "session_id": None,
        }
        db = get_db()
        if db is None:
            out["reason"] = "db_unavailable"
            return out
        from src.control.turn_queue import BackingStoreError

        # The store work runs off the event loop, in whole steps: what has to be
        # read or written together is one function in one thread. Other coroutines
        # run between steps, so the lease below is what makes a resume single-flight.
        row: dict[str, Any] | None = None
        pause: dict[str, Any] | None = None
        session_id: str = ""
        session: Any = None

        def read() -> str:
            """The Case, its pause and its Manager; a refusal reason or ""."""
            nonlocal row, pause, paused_task_id, session_id, session
            row = db.get_flow_run(case_id)
            if row is None:
                return "case_not_found"
            if str(row.get("status") or "").strip().lower() in ("closed", "cancelled"):
                return "case_terminal"
            # LEASE KEY. A resume of a PAUSE is keyed on the paused task — one pause,
            # one resume, whichever entry point gets there first. A manual resume with
            # no open pause is an ordinary operator poke and must stay repeatable
            # later, so it is keyed on how many resumes this Case has already
            # recorded: two rapid clicks compute the same key (one wins), while a
            # deliberate poke after the previous resume landed gets a fresh one.
            pause = db.case_quota_pause(case_id)
            if not paused_task_id:
                paused_task_id = str((pause or {}).get("paused_task_id") or "")
            if not paused_task_id:
                resumes = db.count_flow_events(case_id, "flow.quota_resumed")
                paused_task_id = f"manual:{resumes}"
            session_id = db.case_manager_session_id(case_id) or ""
            if not session_id:
                return "no_manager_link"
            try:
                session = self.session_store.get(session_id, strict=True)
            except BackingStoreError as e:
                logger.warning("event=quota_resume_session_unreadable case=%s err=%s", case_id, e)
                return "db_unavailable"
            return ""

        refusal: str = await _run_whole_step(read)
        if refusal:
            out["reason"] = refusal
            return out
        assert row is not None  # read() refuses a missing Case
        case_row: dict[str, Any] = row
        pause_key: str = str(paused_task_id)
        # [A82 Stage 4e] An ENROLLED Manager's in-place resume is a managed turn
        # queued behind any active one (no BUSY gate). No read while nothing is
        # enrolled; an unreadable marker refuses (never a legacy resume).
        from src.control.turn_admission import session_enrollment

        try:
            enrolled = bool(session is not None and await session_enrollment(db, session_id))
        except Exception as e:  # noqa: BLE001 — typed 503: fail closed
            logger.warning("event=quota_resume_enrollment_unreadable case=%s err=%s", case_id, e)
            out["reason"] = "turn_queue_unavailable"
            return out
        if not enrolled and session is not None and session.status == SessionStatus.BUSY:
            # A turn is already running on this Manager — the Case is not stuck.
            out["reason"] = "manager_busy"
            return out

        def choose() -> str:
            paused_at = (pause or {}).get("paused_at")
            requested = (mode or "").strip().lower()
            picked = (
                requested
                if requested in CASE_RESUME_MODES
                else self._recommended_resume_mode(session_id, paused_at=paused_at, case_id=case_id)
            )
            if picked == "in_place" and (
                session is None or session.status in (SessionStatus.CLOSED, SessionStatus.CANCELLED)
            ):
                picked = "fresh_manager"
            return picked

        chosen: str = await _run_whole_step(choose)
        out["mode"] = chosen
        if enrolled and chosen == "in_place":
            return await self._quota_resume_managed(
                db,
                case_id,
                case_row,
                pause,
                pause_key,
                session,
                actor,
                out,
            )

        # SINGLE-FLIGHT: the same atomic claim the continuation/respawn leases
        # use. This is what makes "operator pressed Resume" and "quota came back"
        # unable to start two Managers on one Case — whoever claims first owns it.
        resume_id = quota_resume_task_id(case_id, pause_key)
        host = socket.gethostname()
        held = False
        recorded = False

        def claim() -> bool:
            nonlocal held
            db.enqueue_task(
                resume_id,
                session_id=None,
                machine_id=CONTINUATION_MACHINE_SENTINEL,
                backend=(getattr(session, "backend", None) or "claude"),
                action=QUOTA_RESUME_ACTION,
                payload={
                    "case_id": case_id,
                    "paused_task_id": paused_task_id,
                    "mode": chosen,
                    "actor": actor,
                },
            )
            self._give_back_abandoned_lease(db, resume_id, host)
            held = db.claim_task(resume_id, host)
            return held

        def release() -> None:
            with contextlib.suppress(BackingStoreError, sqlite3.Error):
                db.release_task(resume_id, host)

        def record() -> None:
            nonlocal recorded
            db.append_flow_event(
                case_id,
                "flow.quota_resumed",
                actor,
                entity_type="session",
                entity_id=out["session_id"],
                payload={
                    "mode": chosen,
                    "paused_task_id": paused_task_id,
                    "actor": actor,
                    "resumed_session_id": out["session_id"],
                },
            )
            db.complete_task(resume_id, result={"mode": chosen, "session_id": out["session_id"]})
            recorded = True

        def respawn_generation() -> int | None:
            """None = the operator's Manager is alive and this round is spent."""
            generation, spent = _respawn_round(db, case_id, session_id)
            # An explicit request, from the owner or from an agent, may try again.
            explicit = actor == "operator" or actor.startswith(("agent:", "unidentified:"))
            if not explicit or not spent:
                return generation
            if _seat_alive(session):
                return None
            # The automatic attempt for this wake round is spent. The
            # dead seat's link gives explicit retries a stable identity.
            (seat,) = db.list_flow_links(case_id, "session", session_id, "manager", limit=1)
            return -int(seat["id"])

        try:
            try:
                claimed = await _run_whole_step(claim)
            except BackingStoreError:
                out["reason"] = "db_unavailable"
                return out
            if not claimed:
                out["reason"] = "resume_in_flight"
                return out

            if chosen == "fresh_manager":
                generation = await _run_whole_step(respawn_generation)
                if generation is None:
                    out["reason"] = "manager_busy"
                    return out
                spawned = await self._do_respawn_manager_for_case(
                    db,
                    case_id,
                    generation,
                    session_id,
                )
                replacement = (
                    await _run_whole_step(lambda: db.case_manager_session_id(case_id))
                    if spawned
                    else None
                )
                if not replacement or replacement == session_id:
                    out["reason"] = "respawn_failed"
                    return out
                out["session_id"] = replacement
            else:
                # In place: the session is alive and idle. A resume turn is an
                # ordinary instruction — the SAME conversation, not a fork.
                if session is not None and session.status == SessionStatus.ERROR:
                    session.status = SessionStatus.AWAITING_INPUT
                    await _run_whole_step(lambda: self.session_store.save(session))
                try:
                    await self.submit_instruction(
                        description=self._render_quota_resume_turn(case_id, case_row),
                        session_id=session_id,
                        cwd=getattr(session, "repo_path", None),
                        source="manager_quota_resume",
                    )
                except Exception as e:
                    logger.warning(
                        "event=quota_resume_deliver_failed case=%s err=%s",
                        case_id,
                        e,
                        exc_info=True,
                    )
                    out["reason"] = "deliver_failed"
                    return out
                out["session_id"] = session_id

            await _run_whole_step(record)
            self._emit_event(
                "case_resumed",
                None,
                {
                    "case_id": case_id,
                    "mode": chosen,
                    "actor": actor,
                    "session_id": out["session_id"],
                },
            )
            logger.info(
                "event=case_resumed case=%s mode=%s actor=%s session=%s",
                case_id,
                chosen,
                actor,
                out["session_id"],
            )
            out["ok"] = True
            return out
        except BackingStoreError as e:
            logger.warning("event=case_resume_not_stored case=%s err=%s", case_id, e)
            out["reason"] = "db_unavailable"
            return out
        except Exception as e:
            logger.warning("event=case_resume_failed case=%s err=%s", case_id, e, exc_info=True)
            out["reason"] = "resume_failed"
            return out
        finally:
            # Every way out that did not record the resume gives the lease back,
            # cancellation included.
            if held and not recorded:
                await _run_whole_step(release)

    async def _quota_resume_managed(
        self,
        db,
        case_id: str,
        case_row: dict[str, Any],
        pause: dict[str, Any] | None,
        paused_task_id: str,
        session: Any,
        actor: str,
        out: dict[str, Any],
    ) -> dict[str, Any]:
        """[A82 Stage 4e] Producer 5 (quota, in place) for an ENROLLED Manager.
        Trigger = the pause's resume token ``qresume:{case}:{A}`` (a manual poke
        with no pause keys ``manual:{n}`` as before). For a pause-bound resume
        the A/B/R rule applies: a real instruction B accepted after A
        supersedes it (token consumed + ONLY this pause closed, one txn; B stays
        head); a non-retryable A drops it; otherwise R is admitted as ONE linked
        managed turn and ``flow.quota_resumed`` is written by the durable
        finalizer at R's terminal commit (never at enqueue). Only reached once
        the pause is eligible (restored + approved / auto) — approval and a
        future reset deadline are never cleared here."""
        from src.control.db import (
            CONTINUATION_MACHINE_SENTINEL,
            QUOTA_RESUME_ACTION,
            quota_resume_task_id,
        )
        from src.control.turn_queue import TurnQueueError

        sid = str(session.session_id)
        token_id = quota_resume_task_id(case_id, paused_task_id)
        host = socket.gethostname()
        await _run_whole_step(lambda: self._give_back_abandoned_lease(db, token_id, host))
        token = await asyncio.to_thread(db.get_task, token_id)
        if token is not None and (
            token.get("producer_turn_id") or str(token.get("status") or "") != "pending"
        ):
            out["reason"] = "resume_in_flight"
            return out
        bound = pause is not None and str(pause.get("paused_task_id") or "") == paused_task_id
        if pause is not None and not bound:
            # [A82 Stage 4e review F5] An unbound R would be held behind this
            # very pause (the gate admits only R linked to it) while reporting
            # success: refuse visibly instead — resume the CURRENT pause.
            out["reason"] = "pause_not_bound"
            out["session_id"] = sid
            return out
        pause_event_id = pause.get("event_id") if bound else None
        token_payload = {
            "case_id": case_id,
            "paused_task_id": paused_task_id,
            "mode": "in_place",
            "actor": actor,
            "session_id": sid,
            "pause_event_id": pause_event_id,
        }
        if bound:
            decision = await asyncio.to_thread(
                lambda: db.retry_decision(sid, paused_task_id, pause_eligible=True)
            )
            if decision.action in ("supersede", "drop"):
                if token is None:
                    await asyncio.to_thread(
                        lambda: db.enqueue_task(
                            token_id,
                            session_id=None,
                            machine_id=CONTINUATION_MACHINE_SENTINEL,
                            backend=(getattr(session, "backend", None) or "claude"),
                            action=QUOTA_RESUME_ACTION,
                            payload=dict(token_payload),
                        )
                    )
                won = await asyncio.to_thread(
                    lambda: db.supersede_retry_obligation(
                        token_id,
                        case_id=case_id,
                        pause_type="quota",
                        pause_event_id=pause_event_id,
                        outcome="superseded" if decision.action == "supersede" else "not_retryable",
                        payload=dict(
                            token_payload, superseded_by=decision.head, reason=decision.reason
                        ),
                    )
                )
                out["reason"] = (
                    ("superseded" if decision.action == "supersede" else "not_retryable")
                    if won
                    else "resume_in_flight"
                )
                out["session_id"] = sid
                return out
        try:
            admission = await self._admit_managed_recovery_turn(
                db,
                session_id=sid,
                cwd=getattr(session, "repo_path", None),
                backend=(getattr(session, "backend", None) or "claude"),
                token_id=token_id,
                token_action=QUOTA_RESUME_ACTION,
                token_payload=token_payload,
                turn_kind="retry",
                prefix="rturn",
                description=self._render_quota_resume_turn(case_id, case_row),
                source="manager_quota_resume",
                case_id=case_id,
                coalesce_key=f"retry:{case_id}:{paused_task_id}",
                parent_task_id=paused_task_id if bound else None,
            )
        except (TurnQueueError, HarnessAdmissionBlocked) as e:
            logger.warning("event=managed_quota_resume_refused case=%s err=%s", case_id, e)
            out["reason"] = "deliver_failed"
            return out
        self._emit_event(
            "case_resumed",
            None,
            {
                "case_id": case_id,
                "mode": "in_place",
                "actor": actor,
                "session_id": sid,
                "managed": True,
                "turn_id": str(admission),
            },
        )
        out.update(ok=True, session_id=sid, turn_id=str(admission))
        return out

    def _render_quota_resume_turn(self, case_id: str, case_row: dict[str, Any]) -> str:
        """The in-place resume turn. Deliberately points the Manager at the LEDGER
        first: after a multi-hour pause its in-context picture of the Case is the
        stalest thing in the room, and re-deriving state from get_case_brief is
        cheaper than re-reasoning from the transcript."""
        objective = str(case_row.get("objective") or "").strip()
        return (
            "[quota-resume] The quota window that interrupted this Case has reopened, "
            f"and the operator authorised continuing it. Case: {case_id}. Objective "
            f"(unchanged — do NOT re-open or re-scope it): {objective}\n"
            "FIRST call get_case_brief / get_case to re-derive the CURRENT state from the "
            "ledger (dispatched workers, verdicts already recorded, open waits, rounds "
            "used) — hours may have passed since your last turn, so trust the ledger over "
            "your recollection. THEN do the single next thing that advances the objective: "
            "review a finished worker's committed diff, dispatch the next task, wait on "
            "outstanding workers, or close the Case if its completion_criteria are met. "
            "Do NOT restate the plan or summarise history back to the operator — this turn "
            "is expensive; spend it on work, not narration."
        )

    async def _respawn_dead_seat(
        self, db, case_id: str, generation: int, dead_session_id: str
    ) -> None:
        """One tick's attempt to replace the dead Manager of ``case_id``. The Case's
        messages stay pending whatever happens; only closing the Case ends them.

        An attempt that is refused, or keeps failing, escalates once per dead Manager
        and is then repeated ever less often, so that a cause that goes away (a
        carrier back online, a repaired database) needs no operator. The schedule is
        in memory: a restart begins it again, the recorded escalation is not repeated."""
        from src.control.turn_queue import BackingStoreError

        retries: dict[tuple[str, str], _RespawnRetry]
        retries = self.__dict__.setdefault("_respawn_retries", {})
        key = (case_id, dead_session_id)
        retry = retries.get(key) or _RespawnRetry()
        if time.monotonic() < retry.not_before:
            return
        failures = retry.failures + 1
        refused = False
        try:
            if await self._handle_dead_manager_session(db, case_id, generation, dead_session_id):
                retries.pop(key, None)
                return
        except Exception as e:
            logger.warning(
                "event=manager_respawn_failed case=%s session=%s attempt=%d cause=%s: %s",
                case_id,
                dead_session_id,
                failures,
                type(e).__name__,
                e,
                exc_info=not isinstance(e, (BackingStoreError, sqlite3.Error, OSError, ValueError)),
            )
        else:
            refused = True
            logger.warning(
                "event=manager_respawn_failed case=%s session=%s attempt=%d cause=not_viable",
                case_id,
                dead_session_id,
                failures,
            )
        escalated = retry.escalated
        if not escalated and (refused or failures >= _RESPAWN_ESCALATE_AFTER):
            escalated = await self._escalate_headless_case(db, case_id, dead_session_id)
        # Every tick until the escalation is due (a recovery may still be finishing the
        # last attempt), then a doubling pause.
        late = failures - _RESPAWN_ESCALATE_AFTER
        pause = 0.0 if late < 0 else min(60.0 * 2 ** min(late, 10), 1800.0)
        retries.pop(key, None)
        while len(retries) >= _RESPAWN_RETRIES_MAX:
            retries.pop(next(iter(retries)))
        retries[key] = _RespawnRetry(
            failures=failures, not_before=time.monotonic() + pause, escalated=escalated
        )

    async def _handle_dead_manager_session(
        self,
        db,
        case_id: str,
        generation: int,
        dead_session_id: str | None,
    ) -> bool:
        """[Case-respawn approval gate] Decide whether to respawn now, wait, or
        ask the operator first. Same return contract as the respawn it wraps:
        True = a respawn is owned/being handled this tick (don't escalate a
        strand); False = the respawn is not viable.

        CASE_RESPAWN_REQUIRES_APPROVAL OFF ⇒ byte-identical to pre-gate M3.4 Job 3
        (respawns immediately). ON: a quota-caused death (error_class rate_limit/
        usage_limit on the dead session's last task) waits — silently, no
        approval request yet — until telemetry confirms the quota window is no
        longer exhausted, THEN asks. A non-quota death (or no task to classify)
        asks immediately. A gate that cannot tell raises: an unreadable or unstored
        decision is not an approval. The caller keeps the messages and tries again."""
        from src.control.db import case_respawn_requires_approval
        from src.control.turn_queue import BackingStoreError

        if not await asyncio.to_thread(case_respawn_requires_approval):
            return await self._do_respawn_manager_for_case(db, case_id, generation, dead_session_id)
        action = CASE_RESPAWN_APPROVAL_ACTION
        self._ensure_approval_service(db)

        def gate() -> tuple[bool | None, str]:
            """``(answer, cause)``: answer None means respawn now; a cause means an
            approval was just requested."""
            existing = self._find_case_generation_approval(action, case_id, generation)
            if existing is not None:
                status = str(existing.get("status") or "")
                if status == "approved":
                    # Safety net: approved but the on_approve callback never
                    # fired/completed (e.g. a crash between commit and dispatch).
                    return None, ""
                # 'pending' → already asked, don't spam. 'rejected' → operator
                # declined, stand down for this generation (no re-ask, no
                # escalation — the case just stays open until manual action).
                # 'expired' leaves the seat stranded; report it without re-asking.
                return status != "expired", ""

            error_class = ""
            if dead_session_id:
                last = db.list_tasks(session_id=dead_session_id, limit=1)
                if last:
                    error_class = str(last[0].get("error_class") or "")
            cause = "crash"
            if error_class in ("rate_limit", "usage_limit"):
                if self._quota_still_exhausted_for_claude():
                    # Confirmed still down — wait for a future tick, don't nag
                    # with an approval the operator can't usefully act on yet.
                    return True, ""
                cause = "quota_restored"

            brief = db.get_case_brief(case_id) or {}
            result = self.approval_service.request(
                action=action,
                risk="medium",
                reversible=True,
                requested_by="system",
                case_id=case_id,
                session_id=dead_session_id,
                expires_at=_case_approval_expiry(),
                payload={
                    "estimate": self.estimate_case_resume_cost(dead_session_id),
                    "mode": "fresh_manager",
                    "cost_scope": "old_context_cold_resume_alternative_fresh_boot_cost_unknown",
                    "case_id": case_id,
                    "generation": generation,
                    "dead_session_id": dead_session_id,
                    "cause": cause,
                    "error_class": error_class,
                    "objective_excerpt": str(brief.get("objective") or "")[:400],
                },
            )
            if not getattr(result, "ok", False):
                raise BackingStoreError(
                    f"approval_request_failed:{getattr(result, 'reason', '')}", case_id=case_id
                )
            return True, cause

        answer, cause = await _run_whole_step(gate)
        if answer is None:
            return await self._do_respawn_manager_for_case(db, case_id, generation, dead_session_id)
        if cause:
            self._emit_event(
                "case_respawn_approval_requested",
                None,
                {"case_id": case_id, "generation": generation, "cause": cause},
            )
        return answer

    async def _do_respawn_manager_for_case(
        self,
        db,
        case_id: str,
        generation: int,
        dead_session_id: str | None,
    ) -> bool:
        """[A55 / M3.4 Job 3] Bring a role-full Manager back on a SATISFIED Case whose
        bound Manager session is dead — on the SAME Case, exactly once, never new work.

        Unconditional — actually performs the respawn. Callers that want the
        approval gate (CASE_RESPAWN_REQUIRES_APPROVAL) go through
        ``_handle_dead_manager_session`` instead, which calls this only once an
        operator has approved (or the flag is OFF). This method is also the
        ``on_approve`` target invoked from the approval-resolution path.

        Returns True iff a respawn is owned for this Case this tick (this tick won the
        single-flight and (re)spawned, OR a concurrent tick won and this one lost the
        atomic claim — either way a Manager is being brought back, so the caller must
        NOT escalate a strand). Returns False only when a respawn is genuinely not
        viable (continuation off, no placement node, reconstruction/spawn failed) — the
        caller then falls through to the visible-strand escalation as before A55.

        SINGLE-FLIGHT: delegated to ``_respawn_manager_managed`` (producer 7),
        which converges every racing tick / process on the durable respawn token
        ``respawn:{case}:{gen}`` so exactly one new session and one first turn are
        produced. (The legacy in-memory single-flight lease branch that used to
        live here was deleted at the A82 Stage-8b convergence cutoff.)

        ANTI-GOAL: this NEVER calls ``open_case`` and NEVER mints a new ``flow_run_id`` — it
        binds the fresh session to the passed ``case_id`` via a manager ``flow_link`` and
        reconstructs the objective/waits from the DB (``get_case_brief``). The objective-lock is preserved end to end.
        """
        # Reconstruct the Case from the DB ALONE (A54). A None brief means the Case is
        # unknown/unreadable — not respawnable; let the caller escalate.
        brief = await asyncio.to_thread(db.get_case_brief, case_id)
        if brief is None:
            return False
        objective = str(brief.get("objective") or "").strip()
        if not objective:
            return False
        # [A82 Stage 4e → 8b] A dead Manager is replaced on the managed path
        # (producer 7). The legacy single-flight respawn branch that used to
        # follow was deleted at the A82 Stage-8b convergence cutoff: every caller
        # passes a bound dead_session_id, so a born-managed replacement always
        # routes to the managed respawn. With no dead session id there is nothing
        # to respawn — let the caller escalate a visible strand.
        if not dead_session_id:
            return False
        return await self._respawn_manager_managed(
            db,
            case_id,
            generation,
            dead_session_id,
            objective,
        )

    async def _respawn_manager_managed(
        self,
        db,
        case_id: str,
        generation: int,
        dead_session_id: str,
        objective: str,
    ) -> bool:
        """[A82 Stage 4e] Producer 7: respawn an ENROLLED dead Manager on the
        SAME Case (same approval gate / Case lease / role boot / reconstruction
        as legacy — this is only the execution + linkage half).

        ONE convergent procedure keyed on the durable respawn token
        ``respawn:{case}:{gen}`` — every step is get-or-create and a re-run
        after a crash anywhere converges, so concurrent ticks / processes
        produce ONE new session and ONE first turn (no double respawn):

          1. token (idempotent) — ``completed`` ⇒ done; a LEGACY claim ⇒ owned;
          2. the new session under a DETERMINISTIC id derived from the token
             (created once; a racing creator writes the same row), pinned to
             the dead Manager's node / repo / backend;
          3. enrollment: the new session INHERITS the dead Manager's enrollment
             (the Case's Manager seat never silently downgrades to protocol 0 —
             A87 ruling 1 / Stage 8 cutover enrolls every session anyway);
          4. the first (respawn) turn: ONE managed turn linked to the token in
             the admission txn (``sturn_…``), Case lineage pinned; it cannot
             ACTIVATE until step 5 bound the session (revalidation), so the
             role boot always sees case_role=manager;
          5. the durable new-session link, one txn (``record_respawn_link``):
             manager flow link + affiliation + ``case.manager_respawned`` once
             (closes any quota / transient pause, as legacy) + token payload;
          6. the old session's QUEUED Case automation (wakes / retries) is
             withdrawn (4c rebound rule; humans untouched) — the finalizers
             re-arm the wake for the new Manager.

        An operator-stopped (held) Manager is never replaced. Returns True iff
        a respawn is owned (done / in progress); False when not viable (the
        caller escalates the strand; a later tick re-runs and converges).
        Raises ``BackingStoreError`` when the DB could not store it: that says
        nothing about viability. The caller keeps the Case's messages either way.
        One replacement per generation: when that one died too, before it finished
        a round, another would only repeat the crash, so it is not viable."""
        from src.control.db import RESPAWN_ACTION, respawn_task_id
        from src.control.turn_queue import BackingStoreError, TurnQueueError
        from src.core.interfaces import SessionOrigin

        if await asyncio.to_thread(_operator_stop_held, db, dead_session_id):
            logger.info(
                "event=managed_respawn_skipped_held case=%s session=%s", case_id, dead_session_id
            )
            return False
        token_id = respawn_task_id(case_id, generation)
        new_sid = hashlib.sha256(f"{token_id}\0respawn".encode()).hexdigest()[:12]
        if new_sid == dead_session_id:
            logger.warning("event=managed_respawn_died case=%s session=%s", case_id, new_sid)
            return False
        try:
            token = await asyncio.to_thread(db.get_task, token_id)
            if token is not None:
                status = str(token.get("status") or "")
                if status == "completed":
                    return (
                        _token_json(token.get("payload")).get("dead_session_id") == dead_session_id
                    )
                if status == "claimed" and not token.get("producer_turn_id"):
                    return True  # a legacy single-flight claim owns it
            node_id, repo_path, backend = "__local__", os.getcwd(), "claude"
            dead_row = await asyncio.to_thread(db.get_session, dead_session_id)
            if dead_row is not None:
                node_id = str(dead_row.get("machine_id") or "") or "__local__"
                repo_path = str(dead_row.get("repo_path") or "") or repo_path
                backend = str(dead_row.get("backend") or "") or backend
            new_session = (
                await asyncio.to_thread(self.session_store.get, new_sid, strict=True)
                if await asyncio.to_thread(db.get_session, new_sid)
                else None
            )
            if new_session is None:
                result = await asyncio.to_thread(
                    self.session_service.create_session,
                    backend=backend,
                    repo_path=repo_path,
                    node_id=node_id,
                    origin=SessionOrigin(channel="web", kind="user"),
                    bind_chat=False,
                    session_id=new_sid,
                )
                if getattr(result, "reason", "") in STORE_FAILURES:
                    raise BackingStoreError("replacement session not stored", session_id=new_sid)
                if not getattr(result, "ok", False) or getattr(result, "session", None) is None:
                    logger.warning(
                        "event=managed_respawn_create_failed case=%s reason=%s",
                        case_id,
                        getattr(result, "reason", ""),
                    )
                    return False
                new_session = result.session
            await asyncio.to_thread(db.enroll_session, new_sid)
            payload = {
                "case_id": case_id,
                "generation": int(generation),
                "dead_session_id": dead_session_id,
                "new_session_id": new_sid,
            }
            try:
                admission = await self._admit_managed_recovery_turn(
                    db,
                    session_id=new_sid,
                    cwd=getattr(new_session, "repo_path", None),
                    backend=backend,
                    token_id=token_id,
                    token_action=RESPAWN_ACTION,
                    token_payload=payload,
                    turn_kind="respawn",
                    prefix="sturn",
                    description=self._render_respawn_turn(case_id, objective, dead_session_id),
                    source="manager_respawn",
                    case_id=case_id,
                    coalesce_key=f"respawn:{case_id}:{int(generation)}",
                )
            except BackingStoreError:
                raise
            except (TurnQueueError, HarnessAdmissionBlocked) as e:
                logger.warning("event=managed_respawn_refused case=%s err=%s", case_id, e)
                return False
            bound = await asyncio.to_thread(
                lambda: db.record_respawn_link(
                    token_id,
                    case_id=case_id,
                    new_session_id=new_sid,
                    dead_session_id=dead_session_id,
                    generation=generation,
                    node_id=node_id,
                )
            )
            if bound is None:  # the Case closed and the unused replacement was closed with it
                return False
            withdrawn = await asyncio.to_thread(
                lambda: db.withdraw_rebound_automation(
                    dead_session_id,
                    case_id,
                    actor="respawn:manager_rebound",
                )
            )
        except (BackingStoreError, sqlite3.OperationalError) as e:
            raise BackingStoreError(f"respawn not stored: {e}", case_id=case_id) from e
        except Exception as e:  # noqa: BLE001 — every step converges on re-run
            logger.warning("event=managed_respawn_failed case=%s err=%s", case_id, e)
            return False
        from src.control.turn_scheduler import notify_turn_queue_changed

        notify_turn_queue_changed()  # the bound respawn turn may now activate
        self._emit_event(
            "case_manager_respawned",
            None,
            {
                "case_id": case_id,
                "new_session_id": new_sid,
                "dead_session_id": dead_session_id,
                "generation": generation,
                "managed": True,
                "turn_id": str(admission),
                "withdrawn": withdrawn,
            },
        )
        logger.info(
            "event=case_manager_respawned case=%s new_session=%s dead_session=%s managed=1",
            case_id,
            new_sid,
            dead_session_id,
        )
        return True

    def _render_respawn_turn(
        self,
        case_id: str,
        objective: str,
        dead_session_id: str | None = None,
    ) -> str:
        """[A55] The role-full resume turn for a respawned Manager. Points it at the
        SAME Case to reconstruct (get_case_brief) and reconcile (reconcile_waits) — it
        RESUMES a bounded Case, it does NOT open a new one.

        This is a NEW session with an empty prompt cache, so it deliberately does
        NOT re-pay the dead session's context (that is why fresh_manager is the
        cheap mode). But the ledger records verdicts and dispatches, not the prior
        Manager's own reasoning — so when the dead session is known, the new
        Manager is told to read it via ``read_session_history`` if the brief
        leaves a gap, catching up on what was actually done/attempted without
        inheriting the whole fat context."""
        history_hint = ""
        if dead_session_id:
            history_hint = (
                "If the Case brief leaves the prior Manager's intent or in-flight "
                f'reasoning unclear, call read_session_history(session_id="{dead_session_id}") '
                "to read the previous Manager's own conversation (what it decided, "
                "dispatched, and had not yet finished) — a bounded, read-only catch-up "
                "that does NOT re-load that session's context into yours. "
            )
        return (
            "[respawn] You are resuming an EXISTING Case whose prior Manager session "
            f"crashed/was lost. Case: {case_id}. Objective (unchanged, do NOT re-open "
            f"or re-scope it): {objective}\n"
            "FIRST call get_case(case_id) / read your Case brief to reconstruct the full "
            "working state (dispatched workers, latest verdicts, what your inbox holds — "
            "running vs. ready-to-review workers — rounds used) from the durable record; your "
            "in-process memory is empty. Completions of workers still running reach your inbox "
            "and wake you; nothing needs re-arming. "
            f"{history_hint}"
            "Review any finished-but-unreviewed worker deliveries IN ORDER (relevance gate "
            "before rigor gate), then dispatch the next task / wait on remaining workers / "
            "close the Case if its completion_criteria are met. Do NOT open_case a new "
            "objective — this is a continuation of the SAME bounded Case. This turn was "
            "delivered autonomously by the harness after a crash-respawn."
        )

    async def _escalate_case_continuation_cap(
        self,
        case_id: str,
        cap: int,
        generation: int,
    ) -> None:
        """Best-effort operator escalation when a Case exhausts its round cap.
        Isolated: a notify failure must never crash the tick."""
        try:
            await self.notifier.notify_error(
                f"[continuation] Case {case_id} hit its continuation round cap "
                f"({cap}); a further satisfied wait (round {generation}) was NOT "
                "scheduled. Re-enter the Case manually to continue or close it.",
            )
        except Exception as e:
            logger.debug("event=case_continuation_escalate_failed case=%s err=%s", case_id, e)

    async def _escalate_headless_case(
        self,
        db,
        case_id: str,
        session_id: str | None,
    ) -> bool:
        """[M3.4] A satisfied Case whose Manager session is missing/closed can never
        self-continue — its finished workers are stranded. Record an idempotent
        ``case.manager_unavailable`` marker and notify the operator ONCE per dead
        Manager, so the strand is VISIBLE instead of a silent no-op: a Case that
        recovered and lost its next Manager is a new strand. True once it is recorded;
        False means the caller must try again. The notification is best-effort."""
        from src.control.turn_queue import BackingStoreError

        recorded = False
        try:
            if not await asyncio.to_thread(db.record_manager_unavailable, case_id, session_id):
                return True
            recorded = True
            self._emit_event(
                "case_manager_unavailable",
                None,
                {"case_id": case_id, "manager_session_id": session_id},
            )
            await self.notifier.notify_error(
                f"[continuation] Case {case_id} has finished worker(s) awaiting "
                f"review but its Manager session ({session_id or 'none'}) is "
                "closed/unavailable and could not be replaced. The messages are kept. "
                "Re-enter the Case with a live Manager (or close it).",
            )
        except (BackingStoreError, sqlite3.Error) as e:
            logger.warning("event=headless_case_escalate_failed case=%s err=%s", case_id, e)
        except Exception as e:
            logger.debug("event=headless_case_escalate_failed case=%s err=%s", case_id, e)
        return recorded

    @_runs_to_end
    async def interrupt_case(
        self,
        case_id: str,
        *,
        actor: str = "operator",
        reason: str = "operator_kill",
    ) -> dict[str, Any]:
        """[A53] Programmatic/operator KILL path for a Case.

        Cancels the Case's in-flight worker task(s) (reusing the cooperative
        ``cancel_task`` plumbing — no second cancel mechanism), records a
        ``flow.interrupted`` event, and marks the Case ``status='blocked'`` — a
        RESUMABLE state (per A37, 'blocked' is still OPEN), NEVER a force-close
        (closure stays the authoritative, criteria-gated ``close_case`` op).
        Escalates to the operator exactly once. Idempotent: a second call on an
        already-interrupted Case cancels nothing new, writes no duplicate event,
        and re-escalates nothing — it just reports the prior interruption.

        Returns ``{ok, reason?, cancelled_tasks, already, status}``.
        """
        from src.control.db import get_db
        from src.control.turn_queue import BackingStoreError

        db = get_db()
        if db is None:
            return {"ok": False, "reason": "db_unavailable"}

        def refusal() -> dict[str, Any] | None:
            row = db.get_flow_run(case_id)
            if row is None:
                return {"ok": False, "reason": "case_not_found"}
            status = str(row.get("status") or "").strip().lower()
            if status in ("closed", "cancelled"):
                # A terminal Case cannot be interrupted — it is already done.
                return {"ok": False, "reason": "case_closed", "status": status}
            if reason != "manager_session_unavailable":
                return None
            manager_session_id = db.case_manager_session_id(case_id)
            if not manager_session_id:
                return None
            try:
                manager = self.session_store.get(manager_session_id, strict=True)
            except BackingStoreError as e:
                logger.warning("event=interrupt_case_session_unreadable case=%s err=%s", case_id, e)
                return {"ok": False, "reason": "db_unavailable"}
            if manager is None:
                return None
            raw_status = getattr(manager, "status", "")
            manager_status = (
                raw_status.value if isinstance(raw_status, SessionStatus) else str(raw_status)
            )
            terminal_manager_statuses = {
                SessionStatus.CLOSED.value,
                SessionStatus.CANCELLED.value,
                SessionStatus.PINNED_NODE_OFFLINE.value,
            }
            if manager_status in terminal_manager_statuses:
                return None
            return {
                "ok": False,
                "reason": "manager_session_active",
                "status": status or "open",
                "manager_session_id": manager_session_id,
                "manager_status": manager_status,
            }

        # One at a time, so the recorded kill lists every task it cancelled.
        async with self.__dict__.setdefault("_case_interrupt_lock", asyncio.Lock()):
            refused = await asyncio.to_thread(refusal)
            if refused is not None:
                return refused

            # Cancel the in-flight WORKER tasks joined to this Case. Best-effort; an
            # already-cancelled/absent task returns False ⇒ idempotent.
            cancelled: list[str] = []
            try:
                await self._cancel_case_workers(db, case_id, cancelled)
            except Exception as e:
                logger.warning("event=interrupt_case_cancel_failed case=%s err=%s", case_id, e)

            # A killed Case must not keep a dangling proposal that would later block a
            # close ("unresolved required approval"). Cancel any pending approvals now;
            # idempotent (no-op when there are none).
            try:
                await asyncio.to_thread(
                    db.cancel_case_pending_approvals, case_id, resolved_by=actor
                )
            except Exception as e:
                logger.warning(
                    "event=interrupt_case_approval_cancel_failed case=%s err=%s", case_id, e
                )

            # Mark blocked (resumable) — a follow-up turn can re-enter the Case — and
            # record the kill. Any prior operator kill counts as ``already``: a second
            # one, even with a different reason label, must not double-write / escalate.
            try:
                status, already = await asyncio.to_thread(
                    db.block_interrupted_case,
                    case_id,
                    actor=actor,
                    reason=reason,
                    cancelled_tasks=cancelled,
                )
            except (sqlite3.Error, BackingStoreError) as e:
                logger.warning("event=interrupt_case_block_failed case=%s err=%s", case_id, e)
                return {"ok": False, "reason": "db_unavailable", "cancelled_tasks": cancelled}
            if status in ("closed", "cancelled"):
                return {"ok": False, "reason": "case_closed", "status": status}

            # A worker dispatched while the steps above ran is cancelled too.
            try:
                await self._cancel_case_workers(db, case_id, cancelled)
            except (sqlite3.Error, BackingStoreError) as e:
                logger.warning("event=interrupt_case_cancel_failed case=%s err=%s", case_id, e)

        if not already:
            self._emit_event(
                "case_interrupted",
                None,
                {"case_id": case_id, "reason": reason, "cancelled": len(cancelled)},
            )
            try:
                await self.notifier.notify_error(
                    f"[kill] Case {case_id} was interrupted ({reason}); "
                    f"{len(cancelled)} in-flight worker task(s) cancelled. The Case is "
                    "BLOCKED (resumable) — re-enter it to continue or close it."
                )
            except Exception as e:
                logger.debug("event=interrupt_case_escalate_failed case=%s err=%s", case_id, e)

        return {"ok": True, "cancelled_tasks": cancelled, "already": already, "status": "blocked"}

    async def _cancel_case_workers(self, db: Any, case_id: str, cancelled: list[str]) -> None:
        """Cancel the Case's worker tasks that ``cancelled`` does not hold yet. A
        dispatched worker task is linked entity_type='task', role='task',
        created_by='manager' (the Manager's own-turn attach is created_by='system';
        the root task is role='root_task')."""
        links = await asyncio.to_thread(
            db.list_flow_links,
            flow_run_id=case_id,
            entity_type="task",
            role="task",
            created_by="manager",
            limit=1000,
        )
        for link in links:
            tid = str(link.get("entity_id") or "").strip()
            if tid and tid not in cancelled and await self._cancel_task_off_loop(tid):
                cancelled.append(tid)

    async def set_case_state(
        self,
        case_id: str,
        *,
        state: str,
        actor: str = "operator",
        reason: str = "operator_state_change",
    ) -> dict[str, Any]:
        """Operator state control for a Case.

        This is deliberately narrower than ``update_flow_run``: operators can
        move a non-terminal Case between ``open`` and ``blocked``. ``closed`` and
        ``cancelled`` remain governed by the existing close/interrupt semantics.
        """
        from src.control.db import get_db

        db = get_db()
        if db is None:
            return {"ok": False, "reason": "db_unavailable"}

        target = (state or "").strip().lower()
        note = (reason or "operator_state_change").strip()[:256] or "operator_state_change"

        if target in ("open", "active", ""):
            # One transaction: a Case closed in the meantime is not reopened.
            before = await asyncio.to_thread(
                db.update_flow_run, case_id, reopen_by=actor, reopen_reason=note
            )
            if before is None:
                return {"ok": False, "reason": "case_not_found"}
            if before in ("closed", "cancelled"):
                return {"ok": False, "reason": "case_terminal", "status": before}
            changed = before != ""
            if changed:
                self._emit_event(
                    "case_state_changed",
                    None,
                    {"case_id": case_id, "from": before, "to": "open"},
                )
            return {"ok": True, "changed": changed, "status": "open"}

        row = await asyncio.to_thread(db.get_flow_run, case_id)
        if row is None:
            return {"ok": False, "reason": "case_not_found"}
        current = str(row.get("status") or "").strip().lower()
        if current in ("closed", "cancelled"):
            return {"ok": False, "reason": "case_terminal", "status": current}
        if target == "blocked":
            return await self.interrupt_case(case_id, actor=actor, reason=note[:64])
        return {"ok": False, "reason": "invalid_state", "status": current or "open"}

    async def sweep_orphaned_cases(
        self,
        *,
        limit: int = 200,
        dry_run: bool = False,
        reason: str = "manager_session_unavailable",
        close_terminal_orphans: bool = True,
        protected_operator: str | None = None,
    ) -> dict[str, Any]:
        """Operator cleanup for open Cases that have no active Manager session.

        Two dispositions, decided by whether the Manager can still come back:
          * **Terminal orphan** — the Manager session is CLOSED/CANCELLED or its
            link/session is gone. There is no agent left to meet the completion
            criteria or act on a proposal, so leaving it 'open' is a permanent lie
            and it just piles up in the Wake-Dispatcher's scan. When
            ``close_terminal_orphans`` (default True) it is **force-closed**
            (outcome 'cancelled'): pending approvals cancelled, criteria/rework
            waived, in-flight worker tasks cancelled.
          * **Resumable** — the Manager is PINNED_NODE_OFFLINE (the node may
            return). Kept on the honest interrupt path: marked ``blocked``
            (resumable), workers cancelled, audit event.

        Also enforces the approval TTL (``expire_stale_approvals``) so an ignored
        proposal cannot keep wedging closes. Read/scan bounded by ``limit``; writes
        only happen when ``dry_run`` is false.

        ``cleaned`` holds only Cases whose close/interrupt happened; a Case that
        declined it is in ``refused`` and does not stop the sweep. A database failure
        does: every later Case would wait for the same outage. The result is then
        ``ok: false`` with ``stopped_at`` and everything done so far, because those
        changes are committed and a retry will no longer list them. ``cancelled_tasks``
        then holds the worker tasks already cancelled for the ``stopped_at`` Case. A
        Case that someone else closed during the sweep counts as skipped.
        """
        from src.control.db import get_db
        from src.control.turn_queue import BackingStoreError

        db = get_db()
        if db is None:
            return {"ok": False, "reason": "db_unavailable", "dry_run": dry_run}

        scan_limit: int = max(1, min(int(limit or 200), 500))
        cleanup_reason: str = (reason or "manager_session_unavailable").strip()[:64]
        if not cleanup_reason:
            cleanup_reason = "manager_session_unavailable"

        expired_approvals = 0
        if not dry_run:
            try:
                expired_approvals = await asyncio.to_thread(db.expire_stale_approvals)
            except Exception as e:
                logger.warning("event=sweep_expire_approvals_failed err=%s", e)

        candidates: list[dict[str, Any]] = []
        cleaned: list[dict[str, Any]] = []
        refused: list[dict[str, Any]] = []
        stopped_at: str | None = None
        cancelled_tasks: list[str] = []
        skipped: int = 0
        # A Manager in one of these is GONE for good ⇒ the Case is a terminal orphan.
        # PINNED_NODE_OFFLINE is deliberately NOT here: that node may return, so the
        # Case stays resumable (interrupt→blocked), never force-closed.
        terminal_statuses = {
            SessionStatus.CLOSED.value,
            SessionStatus.CANCELLED.value,
        }
        # PINNED_NODE_OFFLINE is inactive-but-resumable (the node may return), so it
        # is an orphan candidate but is interrupted→blocked, never force-closed.
        inactive_statuses = terminal_statuses | {SessionStatus.PINNED_NODE_OFFLINE.value}

        def read_manager(case_id: str) -> tuple[str | None, Session | None]:
            sid = db.case_manager_session_id(case_id)
            return sid, self.session_store.get(sid, strict=True) if sid else None

        try:
            for row in await asyncio.to_thread(
                db.list_open_cases,
                limit=scan_limit,
                include_protected=protected_operator is not None,
            ):
                case_id = str(row.get("flow_run_id") or "").strip()
                if not case_id:
                    skipped += 1
                    continue
                stopped_at = case_id
                cancelled_tasks = []
                status = str(row.get("status") or "").strip().lower()

                manager_session_id, session = await asyncio.to_thread(read_manager, case_id)
                orphan_reason: str | None = None
                manager_status: str | None = None
                if not manager_session_id:
                    orphan_reason = "missing_manager_link"
                else:
                    if session is None:
                        orphan_reason = "manager_session_missing"
                    else:
                        raw_status = getattr(session, "status", "")
                        manager_status = (
                            raw_status.value
                            if isinstance(raw_status, SessionStatus)
                            else str(raw_status)
                        )
                        if manager_status in inactive_statuses:
                            orphan_reason = f"manager_session_{manager_status}"

                if orphan_reason is None:
                    skipped += 1
                    continue

                # Terminal = the Manager session EXISTS and is CLOSED/CANCELLED — gone
                # for good. A missing link/session is left on the conservative interrupt
                # path (could be a transient/malformed link); pinned-offline is resumable.
                is_terminal_orphan = manager_status in terminal_statuses
                disposition = (
                    "force_close"
                    if (is_terminal_orphan and close_terminal_orphans)
                    else "interrupt"
                )
                # A resumable Case already 'blocked' needs no further action this sweep.
                if disposition == "interrupt" and status == "blocked":
                    skipped += 1
                    continue

                candidate = {
                    "case_id": case_id,
                    "manager_session_id": manager_session_id,
                    "manager_status": manager_status,
                    "reason": orphan_reason,
                    "disposition": disposition,
                }
                candidates.append(candidate)
                if dry_run:
                    continue

                actor: str = (
                    (protected_operator or "operator") if row["protected_case"] else "operator"
                )
                if disposition == "force_close":
                    # Cancel any in-flight worker tasks first (best-effort), then force
                    # the criteria-gated close: no agent remains to satisfy the gates.
                    try:
                        await self._cancel_case_workers(db, case_id, cancelled_tasks)
                    except Exception as e:
                        logger.warning(
                            "event=sweep_worker_cancel_failed case=%s err=%s", case_id, e
                        )
                    # The close re-checks, in its own transaction, that this
                    # Manager is still the Case's and still gone.
                    result = await _run_whole_step(
                        functools.partial(
                            self.close_case,
                            case_id,
                            outcome="cancelled",
                            actor=actor,
                            force=True,
                            require_dead_manager=manager_session_id,
                        )
                    )
                    if not result.get("ok"):
                        # The Case stays, but these workers are already cancelled.
                        result = {**result, "cancelled_tasks": list(cancelled_tasks)}
                else:
                    result = await self.interrupt_case(
                        case_id,
                        actor=actor,
                        reason=cleanup_reason,
                    )
                    cancelled_tasks = list(result.get("cancelled_tasks") or [])
                if result.get("reason") == "db_unavailable":
                    raise BackingStoreError("Case store unavailable during the orphan sweep")
                already_closed = result.get("ok") and result.get("closed") is False
                if already_closed or result.get("reason") == "case_closed":
                    skipped += 1
                    continue
                (cleaned if result.get("ok") else refused).append({**candidate, "result": result})
        except (sqlite3.Error, TimeoutError, BackingStoreError) as e:
            logger.warning(
                "event=orphan_sweep_stopped case=%s cleaned=%d err=%s", stopped_at, len(cleaned), e
            )
            done = "1 Case was" if len(cleaned) == 1 else f"{len(cleaned)} Cases were"
            message = f"Database unavailable. {done} cleaned before the sweep stopped."
            if cancelled_tasks:
                count = len(cancelled_tasks)
                tasks = "1 worker task" if count == 1 else f"{count} worker tasks"
                verb = "was" if count == 1 else "were"
                message += f" {tasks} of the next Case {verb} already cancelled."
            return {
                "ok": False,
                "reason": "db_unavailable",
                "message": message,
                "dry_run": dry_run,
                "scanned": scan_limit,
                "candidates": candidates,
                "cleaned": cleaned,
                "refused": refused,
                "skipped": skipped,
                "expired_approvals": expired_approvals,
                "stopped_at": stopped_at,
                "cancelled_tasks": cancelled_tasks,
            }

        return {
            "ok": True,
            "dry_run": dry_run,
            "scanned": scan_limit,
            "candidates": candidates,
            "cleaned": cleaned,
            "refused": refused,
            "skipped": skipped,
            "expired_approvals": expired_approvals,
        }

    # ===========================================================================
    # STALE-BUSY RECONCILER & REMOTE TASK REATTACH  (M3 mesh)
    # Flag: MESH_ENABLED (without it the loop never starts).
    #
    # Periodic scan for sessions stuck in BUSY state whose remote mesh_tasks row
    # is actually terminal.  On hit: _recover_completed_session() delivers the
    # result and transitions the session.  _reattach_remote_task() handles the
    # case where the result row exists but was never surfaced to the operator.
    #
    # FUTURE EXTRACTION → MeshReconciler (low priority, small surface ~3 methods).
    #   Only worth it if the reconciler grows (e.g. per-backend policies, metrics).
    #   Defer until post-M4 when the mesh protocol is stable.
    # ===========================================================================

    def _start_stale_busy_reconciler(self) -> None:
        """Start the periodic M3 reconciliation loop when mesh routing is active."""
        interval = int(getattr(config.mesh, "session_reconcile_interval_sec", 60) or 0)
        if not config.mesh.enabled or interval <= 0:
            return
        if self._stale_busy_reconcile_task and not self._stale_busy_reconcile_task.done():
            return
        self._stale_busy_reconcile_task = asyncio.create_task(
            self._stale_busy_reconciliation_loop(interval)
        )

    async def _stale_busy_reconciliation_loop(self, interval_sec: int) -> None:
        logger.info("event=stale_busy_reconciler_started interval=%ds", interval_sec)
        try:
            while self.running:
                # Before the scan: it must see what the database missed.
                await self._store_pending_session_changes()
                try:
                    await self._reconcile_stale_busy_sessions_once()
                except Exception as e:
                    logger.debug("event=stale_busy_reconcile_failed err=%s", e)
                try:
                    await self._detect_node_restarts_once()
                except Exception as e:
                    logger.debug("event=detect_node_restarts_failed err=%s", e)
                try:
                    await self._reap_idle_warm_workers_once()
                except Exception as e:
                    logger.debug("event=idle_warm_worker_reap_failed err=%s", e)
                await asyncio.sleep(interval_sec)
        except asyncio.CancelledError:
            logger.info("event=stale_busy_reconciler_stopped")
            raise

    async def _detect_node_restarts_once(self) -> None:
        """[A98 O5] Observe node incarnation flips and notify the operator ONCE per
        restart. The session mark-lost + claim release already happen in
        NodeRegistry.register (O3); O1/O2 then re-establish each session. This adds
        the coherent operator-facing signal that was MISSING in the 2026-10-07
        incident — the operator got no Telegram/push when Horse restarted.

        First observation of a node seeds the baseline (no notify); only a changed
        incarnation on an already-seen node fires. Best-effort; never raises.
        """
        from src.control.db import get_db

        db = get_db()
        if db is None:
            return
        # A flip seen now happened after the previous scan began, so that start
        # bounds which sessions this restart lost.
        scan_started = now_iso()
        since = getattr(self, "_last_restart_scan_at", scan_started)
        rows = await asyncio.to_thread(db.list_nodes)
        self._last_restart_scan_at = scan_started
        seen = getattr(self, "_seen_incarnations", None)
        if seen is None:
            seen = {}
            self._seen_incarnations = seen
        for row in rows or []:
            node_id = row.get("node_id")
            inc = row.get("incarnation_id")
            if not node_id or not inc:
                continue
            prev = seen.get(node_id)
            seen[node_id] = inc
            if prev is None or prev == inc:
                continue  # first sighting (baseline) or unchanged
            # Incarnation flipped since we last looked ⇒ the worker/node restarted.
            try:
                lost = await asyncio.to_thread(db.count_sessions_lost_since, node_id, since)
            except Exception:
                lost = 0
            logger.warning(
                "event=node_restart_detected node_id=%s old_incarnation=%s "
                "new_incarnation=%s lost_sessions=%d",
                node_id,
                prev,
                inc,
                lost,
            )
            notifier = getattr(self, "notifier", None)
            if notifier is not None:
                with contextlib.suppress(Exception):
                    await notifier.notify_restart(
                        node_id=node_id,
                        lost_sessions=lost,
                        old_incarnation=prev,
                        new_incarnation=inc,
                    )

    def _repair_managed_stale_busy(self, session: Any, row: dict[str, Any]) -> bool:
        """[A82 Stage 6] A BUSY session whose last turn is MANAGED: an open
        ledger row (queued / slot holder incl. ``running`` and
        ``recovery_required``) is never an orphan — leave it. A terminal one
        means nothing is in flight: the stale BUSY becomes IDLE (the outcome
        is already the ledger's truth; no ERROR, no legacy result replay)."""
        from src.control.turn_queue import TERMINAL_STATUSES

        if str(row.get("status") or "") not in TERMINAL_STATUSES:
            return False

        def idle(current: Session) -> None:
            current.status = SessionStatus.IDLE

        if not _edit_session_if(
            self.session_store, session.session_id, _busy_with_same_turn(session), idle
        ):
            return False
        logger.info(
            "event=managed_stale_busy_repaired session_id=%s task_id=%s status=%s",
            session.session_id,
            row.get("id"),
            row.get("status"),
        )
        return True

    async def _reconcile_stale_busy_sessions_once(self) -> int:
        """Mark BUSY sessions with no active task row as ERROR."""
        try:
            from src.control.db import get_db

            db = get_db()
        except Exception:
            db = None
        if db is None:
            return 0

        rows = await asyncio.to_thread(db.list_stale_busy_sessions)
        reconciled = 0
        for row in rows:
            session_id = row.get("session_id", "")
            task_id = row.get("last_task_id", "") or ""
            if task_id and task_id in self.active_tasks:
                continue

            session = await asyncio.to_thread(self.session_store.get, session_id)
            if session is None or session.status != SessionStatus.BUSY:
                continue

            summary = ""  # replaces the session's summary when set
            task_row = None
            if task_id:
                task_row = await asyncio.to_thread(db.get_task, task_id)
                # Read right before acting: the turn may be running here by now.
                if task_id in self.active_tasks:
                    continue
                status = task_row.get("status") if task_row else None
                if task_row and int(task_row.get("queue_protocol") or 0) == 1:
                    # [A82 Stage 6] managed: the ledger + recovery machinery own
                    # it (never legacy fail_task / ERROR over a managed turn).
                    reconciled += int(
                        await _run_whole_step(
                            lambda: self._repair_managed_stale_busy(session, task_row)
                        )
                    )
                    continue
                if status == "completed":
                    await self._recover_completed_session(session, task_row)
                    reconciled += 1
                    continue
                if status == "pending":
                    continue
                if status == "claimed":
                    # Claimed tasks are normally skipped — the worker is still
                    # running. But if the worker's live_state is fresh and doesn't
                    # list this task, the worker dropped it without reporting a
                    # result (detached). Fail the task row so recovery proceeds.
                    node_id = task_row.get("claimed_by") if task_row else None
                    if node_id:

                        def fail_if_detached() -> bool | None:
                            """None = still running; else whether the failure committed."""
                            from src.core.task_state_truth import derive_task_execution_state

                            current = db.get_task(task_id)
                            node_row = db.get_node(node_id)
                            if current is None or node_row is None:
                                return None
                            if current.get("status") != "claimed":
                                return None
                            derived = derive_task_execution_state(current, node_row=node_row)
                            if derived.state != "detached":
                                return None
                            return db.fail_task(
                                task_id,
                                "task detached: worker dropped it without reporting a result",
                                only_if_claimed_by=node_id,
                            )

                        try:
                            committed = await _run_whole_step(fail_if_detached)
                        except Exception:
                            continue
                        if committed is None:
                            continue
                        if not committed:
                            # fail_task swallows a backing write error for
                            # legacy callers; do NOT claim recovery here.
                            # Leave the session BUSY so the next tick retries.
                            logger.warning(
                                "event=detached_recovery_deferred session_id=%s "
                                "task_id=%s node=%s reason=fail_task_write_failed",
                                session_id,
                                task_id,
                                node_id,
                            )
                            continue
                        summary = (
                            "Task detached: worker completed or crashed without "
                            "posting a result. Retry the session."
                        )
                        logger.warning(
                            "event=detached_task_recovered session_id=%s task_id=%s node=%s",
                            session_id,
                            task_id,
                            node_id,
                        )
                        # Fall through to ERROR-marking below.
                    else:
                        continue
                if status in ("failed", "failed_node_offline"):
                    error_msg = (task_row.get("error") if task_row else "") or f"Task {status}"
                    summary = error_msg[-400:]

            def mark_error(current: Session) -> None:
                current.status = SessionStatus.ERROR
                if summary:
                    current.last_result_summary = summary
                if not current.last_result_summary:
                    current.last_result_summary = (
                        "Marked error by mesh reconciliation: session was busy with no active task."
                    )

            marked = await _run_whole_step(
                lambda: _edit_session_if(
                    self.session_store, session_id, _busy_with_same_turn(session), mark_error
                )
            )
            if marked is None:
                continue  # it finished or started another turn meanwhile

            result = TaskResult(
                task_id=task_id or f"session_{session_id}",
                success=False,
                output="",
                errors=[
                    marked.last_result_summary
                    or "stale busy session: no pending or claimed mesh task"
                ],
                files_modified=[],
                execution_time=0.0,
                timestamp=now_iso(),
            )
            setattr(result, "backend_name", marked.backend or "claude")
            self._append_session_event(session_id, task_id, result)
            self._emit_event(
                "stale_busy_session_reconciled",
                None,
                {
                    "session_id": session_id,
                    "task_id": task_id,
                    "machine_id": marked.machine_id,
                    "backend": marked.backend,
                },
            )
            logger.warning(
                "event=stale_busy_session_reconciled session_id=%s task_id=%s node=%s",
                session_id,
                task_id,
                marked.machine_id,
            )
            reconciled += 1

        return reconciled

    async def _reap_idle_warm_workers_once(self) -> int:
        """[A60] Close warm WORKER sessions idle beyond the configured TTL.

        A48/PR#26 deliberately keeps a joined worker session warm after its Case
        closes (held backend slot, for cheap re-dialogue) — closed only by an
        explicit Manager ``release_worker``, with no idle bound. That is a written
        §7 resource leak once a worker session sits idle indefinitely (observed
        directly: SDK ``claude`` child processes pooled for days with no owning
        Case and no activity). This sweep reclaims them the same way Case-close
        already does — ``session_service.close_session`` — after TTL, never before.

        ``warm_worker_idle_ttl_sec <= 0`` disables the reaper entirely (default
        3600s / 1h, sized so it never fights normal re-dialogue latency). Reuses
        ``_stale_busy_reconciliation_loop``'s cadence — no second scheduler.
        """
        ttl = int(getattr(config.mesh, "warm_worker_idle_ttl_sec", 0) or 0)
        if ttl <= 0:
            return 0
        try:
            from src.control.db import get_db

            db = get_db()
        except Exception:
            db = None
        if db is None:
            return 0

        cutoff = (datetime.now(UTC) - timedelta(seconds=ttl)).isoformat()
        rows = await asyncio.to_thread(db.list_idle_warm_workers, cutoff)
        reaped = 0
        for row in rows:
            session_id = row.get("session_id", "")
            backends = getattr(self, "_backends", {})

            def close_if_idle() -> Any:
                """The close result, or None when it is not (or no longer) eligible."""
                # Re-check the stored session, not just the listing's snapshot.
                session = self.session_store.get(session_id)
                if session is None:
                    return None
                if session.status not in (SessionStatus.IDLE, SessionStatus.AWAITING_INPUT):
                    return None
                if getattr(session, "case_role", None) != "worker":
                    return None
                case_id = getattr(session, "current_case_id", None)
                if case_id:
                    flow_run = db.get_flow_run(case_id) if hasattr(db, "get_flow_run") else None
                    if flow_run and (flow_run.get("status") or "") not in db._CLOSED_STATUSES:
                        return None  # joined to an OPEN Case — never reap
                # The close re-checks all of this, and open work, in its own
                # transaction.
                result = self.session_service.close_session(
                    session_id,
                    backends=backends,
                    idle_worker_before=cutoff,
                )
                if result.ok and case_id:
                    self._clear_session_case_affiliation(session_id, case_id)
                return result

            try:
                result = await _run_whole_step(close_if_idle)
            except Exception as e:
                logger.warning(
                    "event=idle_warm_worker_reap_close_failed session_id=%s err=%s",
                    session_id,
                    e,
                )
                continue
            if result is None:
                continue
            if not result.ok:
                # Still open: it keeps its role and Case, so the next sweep finds it.
                logger.warning(
                    "event=idle_warm_worker_reap_refused session_id=%s reason=%s",
                    session_id,
                    result.reason,
                )
                continue
            self._emit_event(
                "idle_warm_worker_reaped",
                None,
                {
                    "session_id": session_id,
                    "machine_id": row.get("machine_id", ""),
                    "backend": row.get("backend", ""),
                    "idle_ttl_sec": ttl,
                },
            )
            logger.warning(
                "event=idle_warm_worker_reaped session_id=%s node=%s ttl=%ds ok=%s",
                session_id,
                row.get("machine_id", ""),
                ttl,
                getattr(result, "success", None),
            )
            reaped += 1

        return reaped

    async def _reattach_remote_task(self, session: Any, task_row: dict[str, Any]) -> None:
        """Reattach to a remote task still in-flight after a gateway restart.

        The worker on `session.machine_id` kept running across our restart and
        owns the task's terminal state in the DB. We poll the row until it
        reaches a terminal status, then report the worker's *real* result to
        Telegram — never a fabricated one. This is the startup half of the
        detach/reattach handoff for durable turn ownership.

        Pending pickup is bounded by the same oneoff_queue_timeout. Once the
        worker has claimed the row, that queue timeout no longer applies.
        """
        import asyncio as _aio

        from src.control.db import get_db

        task_id = task_row.get("id") or ""
        db = get_db()
        if db is None or not task_id:
            return

        pickup_timeout_sec = getattr(config.mesh, "oneoff_queue_timeout_sec", 600)
        pickup_deadline = time.time() + pickup_timeout_sec
        poll_interval = 3.0

        while True:
            if not self.running:
                # Gateway is shutting down again; detach quietly. The next
                # startup will reattach from the still-claimed DB row.
                return
            row = await asyncio.to_thread(db.get_task, task_id)
            status = row.get("status") if row else None
            if status == "completed":
                await self._recover_completed_session(session, row)
                return
            if status in ("failed", "failed_node_offline"):
                result_raw = row.get("result") if row else None
                try:
                    result_dict = (
                        json.loads(result_raw)
                        if isinstance(result_raw, str)
                        else (result_raw or {})
                    )
                except Exception:
                    result_dict = {}
                error_msg = (row.get("error") if row else "") or f"Task {status}"

                def fail(current: Session) -> None:
                    current.status = SessionStatus.ERROR
                    current.last_result_summary = error_msg[-400:]

                failed = await _run_whole_step(
                    lambda: _edit_session_if(
                        self.session_store,
                        session.session_id,
                        lambda current: (
                            current.status == SessionStatus.BUSY
                            and current.last_task_id == session.last_task_id
                        ),
                        fail,
                    )
                )
                result = TaskResult(
                    task_id=task_id,
                    success=False,
                    output=result_dict.get("output", "") if result_dict else "",
                    errors=result_dict.get("errors") or [error_msg],
                    files_modified=result_dict.get("files_modified") or [],
                    execution_time=result_dict.get("execution_time", 0.0),
                    timestamp=result_dict.get("timestamp", now_iso()) if result_dict else now_iso(),
                    return_code=result_dict.get("return_code", 1) if result_dict else 1,
                    raw_stdout=result_dict.get("output", "") if result_dict else "",
                    raw_stderr=error_detail_without_stdout(
                        result_dict.get("error_detail", "") if result_dict else ""
                    ),
                    error_class=str(
                        (result_dict.get("error_class") if result_dict else "")
                        or (row.get("error_class") if row else "")
                        or ""
                    ),
                )
                mark_reply_mirror(result)
                setattr(
                    result,
                    "error_detail",
                    result_dict.get("error_detail", "") if result_dict else "",
                )
                setattr(result, "usage", result_dict.get("usage") if result_dict else None)
                setattr(result, "backend_name", session.backend or "claude")
                if failed is not None:  # a session that moved on keeps its state
                    self._write_session_summary(failed, result)
                    self._append_session_event(failed.session_id, task_id, result)
                    self._emit_event(
                        "session_recovered_failed",
                        None,
                        {
                            "session_id": failed.session_id,
                            "task_id": task_id,
                            "backend": failed.backend,
                        },
                    )
                await self.notifier.notify_error(
                    f"Task failed on remote node while gateway was restarting: {error_msg}",
                    task_id=task_id,
                    chat_id=session.telegram_chat_id,
                )
                return
            if status != "claimed" and time.time() >= pickup_deadline:
                break
            # still pending/claimed before pickup timeout, or claimed execution
            # after pickup — keep waiting for the worker's terminal state.
            await _aio.sleep(poll_interval)

        # Timed out waiting for a terminal state. Don't fabricate a result —
        # surface the uncertainty and unblock the session.
        logger.warning(
            "event=reattach_timeout session_id=%s task_id=%s node=%s",
            session.session_id,
            task_id,
            session.machine_id,
        )

        def lose_contact(current: Session) -> None:
            current.status = SessionStatus.ERROR
            current.last_result_summary = (
                "Lost contact with the remote node after a gateway restart; "
                "the task's outcome is unknown."
            )

        await _run_whole_step(
            lambda: _edit_session_if(
                self.session_store,
                session.session_id,
                lambda current: (
                    current.status == SessionStatus.BUSY
                    and current.last_task_id == session.last_task_id
                ),
                lose_contact,
            )
        )
        await self.notifier.notify_error(
            "Lost contact with the remote node after a restart; task outcome unknown.",
            task_id=task_id,
            chat_id=session.telegram_chat_id,
        )

    # ===========================================================================
    # JOB COMPLETION POLLER  (T3 watched-jobs)
    # Flag: MESH_ENABLED (poller only runs when mesh is on).
    #
    # Background coroutine that polls for watched jobs reaching terminal state
    # and fans out notifications. SQLite receipts fence concurrent consumers;
    # uncertain external sends may repeat, managed admissions retain one identity.
    #
    # FUTURE EXTRACTION → JobCompletionPoller (very low priority, ~11 methods).
    #   Self-contained enough but too small to justify now.  Revisit if T3 grows
    #   (e.g. Web Push per-job, per-node polling policies, or a jobs feed API).
    # ===========================================================================

    async def _job_completion_poller(self, interval_sec: float = 30) -> None:
        """Deliver terminal watched jobs: on a turn change, else every ``interval_sec``.

        [A127] A turn change only shortens the wait for a completion that was
        never attempted. Retries and the remote scan keep their own deadline,
        which frequent changes can neither postpone nor bring forward.
        """
        from src.control.turn_scheduler import subscribe_turn_changes

        with subscribe_turn_changes() as changes:
            next_full = 0.0
            while self.running:
                changes.clear()
                full = time.monotonic() >= next_full
                try:
                    await self._poll_job_completions_once(signaled=not full)
                    self._job_completion_poll_failed = False
                except Exception as e:
                    if not getattr(self, "_job_completion_poll_failed", False):
                        logger.warning(
                            "event=job_completion_poll_unavailable error_class=%s", type(e).__name__
                        )
                    self._job_completion_poll_failed = True
                if full:
                    next_full = time.monotonic() + interval_sec
                await changes.wait(max(0.0, next_full - time.monotonic()))

    async def _poll_job_completions_once(self, *, signaled: bool = False) -> int:
        """Durable discovery and independent effects; no wall-clock watermark.

        Federation scans at most four compact pages/pass and resumes its cursor
        next pass; EOF resets it so late terminal transitions are revisited.
        A ``signaled`` pass reads local state only and skips attempted effects,
        so a burst of turn changes cannot spend the bounded retry budget.
        """
        from src.control.db import get_db
        from src.control.job_completion import JOB_COMPLETION_PASS_BUDGET_SEC

        db = await asyncio.to_thread(get_db)
        if db is None:
            raise RuntimeError("job completion receipt database unavailable")
        await asyncio.to_thread(db.stage_local_job_completions)
        remote = config.mesh.jobs_read_mode == "federated"
        if remote and not signaled:
            try:
                for _ in range(4):
                    cursor = getattr(self, "_remote_job_completion_cursor", "")
                    page = await asyncio.to_thread(self._remote_job_completion_page, cursor)
                    await asyncio.to_thread(db.stage_job_completions, page["jobs"], "remote")
                    self._remote_job_completion_cursor = page["next_cursor"] or ""
                    if not page["next_cursor"]:
                        break
                self._job_remote_protocol_failed = False
            except Exception as e:
                if not getattr(self, "_job_remote_protocol_failed", False):
                    logger.warning(
                        "event=job_completion_remote_unavailable error_class=%s", type(e).__name__
                    )
                self._job_remote_protocol_failed = True
        ids = await asyncio.to_thread(
            db.pending_job_completions, include_remote=remote, unattempted_only=signaled
        )
        started, attempted = time.monotonic(), 0
        for job_id in ids:
            if attempted and time.monotonic() - started >= JOB_COMPLETION_PASS_BUDGET_SEC:
                break  # do not let a batch of slow sends monopolize every pass
            try:
                await self._deliver_job_completion(db, job_id)
            except Exception as e:
                logger.warning("event=job_completion_retry job_id=%s err=%s", job_id, e)
            attempted += 1
        return attempted

    def _remote_job_completion_page(self, after_id: str) -> dict[str, object]:
        client = self._remote_jobs_client()
        if client is None:
            raise RuntimeError("federated job completion client unavailable")
        return client.list_job_completions(after_id)

    def _remote_jobs_client(self):
        """Return a task-server client for CONTROLLER_URL, if this gateway has one."""
        controller_url = os.environ.get("CONTROLLER_URL", "").strip().rstrip("/")
        token = config.mesh.worker_token
        if not controller_url or not token:
            return None
        try:
            from src.control.task_server_client import TaskServerClient

            return TaskServerClient(controller_url, token, timeout=2)
        except Exception as e:
            logger.debug("event=remote_jobs_client_unavailable err=%s", e)
            return None

    def list_watched_jobs(
        self,
        limit: int = 20,
        session_id: str | None = None,
        ownership: str | None = None,
    ) -> dict[str, list[dict[str, Any]]]:
        """Read controller authority, or the explicitly selected legacy union.

        The local Web UI can run on a machine whose MCP/worker points at a
        remote task server via CONTROLLER_URL. In that topology, local SQLite is
        empty but the real watched jobs live on the controller. Merge both views
        by job id so System > Jobs reflects the actual registration target.
        When session_id is supplied, return only jobs owned by that session so
        Session/Project surfaces do not have to filter a global operator list.
        """
        from src.control.db import get_db
        from src.control.jobs_read_model import JobsUnavailableError, list_controller_jobs

        if config.mesh.jobs_read_mode == "controller":
            return list_controller_jobs(
                get_db(),
                limit=limit,
                session_id=session_id,
                ownership=ownership,
            )

        running: list[dict[str, Any]] = []
        recent: list[dict[str, Any]] = []
        local_ownership = ownership
        remote_ownership = None if ownership == "unowned" else ownership
        remote_limit = max(limit, 50) if ownership == "unowned" else limit
        try:
            local_db = get_db()
            if local_db is None:
                from src.control import controller_state

                if config.mesh.shadow_write and controller_state.active() is None:
                    # get_db also returns None after failed initialization. Only
                    # explicit remote-only configuration establishes no local source.
                    raise JobsUnavailableError("jobs_unavailable")
            if local_db is not None:
                local = list_controller_jobs(
                    local_db,
                    limit=limit,
                    session_id=session_id,
                    ownership=local_ownership,
                )
                running.extend(local["running"])
                recent.extend(local["recent"])
        except Exception as exc:
            raise JobsUnavailableError("jobs_unavailable") from exc

        remote = self._cached_remote_watched_jobs(
            limit=remote_limit,
            session_id=session_id,
            ownership=remote_ownership,
        )
        running.extend(remote["running"])
        recent.extend(remote["recent"])
        running = self._normalize_job_ownership(running)
        recent = self._normalize_job_ownership(recent)
        if ownership == "unowned":
            running = [j for j in running if not j.get("session_id") or bool(j.get("orphaned"))]
            recent = [j for j in recent if not j.get("session_id") or bool(j.get("orphaned"))]

        return {
            "running": self._dedupe_jobs(running, limit),
            "recent": self._dedupe_jobs(recent, limit),
        }

    def _normalize_job_ownership(self, jobs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Recompute UI reachability for watched-job session links.

        A remote task server can only compare a job's ``session_id`` against its
        own SQLite ``sessions`` table. The web gateway is the place that knows
        whether that session is reachable in this UI, so remote ``orphaned``
        flags are advisory until reconciled here.
        """
        out: list[dict[str, Any]] = []
        for job in jobs:
            item = dict(job)
            session_id = str(item.get("session_id") or "").strip()
            if not session_id:
                item["orphaned"] = 0
            elif self._job_session_reachable(session_id):
                item["orphaned"] = 0
            else:
                item["orphaned"] = 1
            out.append(item)
        return out

    def _job_session_reachable(self, session_id: str) -> bool:
        store = getattr(self, "session_store", None)
        if store is not None:
            try:
                if store.get(session_id) is not None:
                    return True
            except Exception:
                pass
        try:
            from src.control.db import get_db

            db = get_db()
            if db is not None and db.get_session(session_id):
                return True
        except Exception:
            pass
        return False

    def _cached_remote_watched_jobs(
        self,
        *,
        limit: int,
        session_id: str | None,
        ownership: str | None,
    ) -> dict[str, list[dict[str, Any]]]:
        from src.control.jobs_read_model import JobsUnavailableError

        if not hasattr(self, "_watched_jobs_cache_lock"):
            self._watched_jobs_cache_lock = threading.Lock()
        if not hasattr(self, "_watched_jobs_remote_cache"):
            self._watched_jobs_remote_cache = {}
        if not hasattr(self, "_watched_jobs_remote_cache_ttl_sec"):
            self._watched_jobs_remote_cache_ttl_sec = 2.0

        cache_key = (session_id, ownership, limit)
        now = time.monotonic()
        cached = self._watched_jobs_remote_cache.get(cache_key)
        if cached and now - cached[0] <= self._watched_jobs_remote_cache_ttl_sec:
            return cached[1]

        if not self._watched_jobs_cache_lock.acquire(blocking=False):
            raise JobsUnavailableError("jobs_unavailable")

        try:
            cached = self._watched_jobs_remote_cache.get(cache_key)
            now = time.monotonic()
            if cached and now - cached[0] <= self._watched_jobs_remote_cache_ttl_sec:
                return cached[1]

            client = self._remote_jobs_client()
            if client is None:
                raise JobsUnavailableError("jobs_unavailable")

            result = {
                "running": client.list_jobs(
                    status="running",
                    session_id=session_id,
                    ownership=ownership,
                    limit=limit,
                    reliable=True,
                ),
                "recent": client.list_jobs(
                    session_id=session_id,
                    ownership=ownership,
                    limit=limit,
                    reliable=True,
                ),
            }
            self._watched_jobs_remote_cache[cache_key] = (now, result)
            return result
        except Exception as exc:
            raise JobsUnavailableError("jobs_unavailable") from exc
        finally:
            self._watched_jobs_cache_lock.release()

    def _dedupe_jobs(self, jobs: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
        seen: set[str] = set()
        out: list[dict[str, Any]] = []
        for job in jobs:
            job_id = str(job.get("id") or "")
            if not job_id or job_id in seen:
                continue
            seen.add(job_id)
            out.append(job)
            if len(out) >= limit:
                break
        return out

    def _job_notification_payload(self, job: dict[str, Any]) -> dict[str, Any]:
        job_id = str(job.get("id") or "")
        label = str(job.get("label") or job_id or "unknown")
        status = str(job.get("status") or "done")
        exit_code = job.get("exit_code")
        tail = str(job.get("tail") or "")
        success = status == "done"

        prompt = f"Watched job finished: {label}"
        lines = [f"Watched job `{label}` {status.replace('_', ' ')}."]
        if exit_code is not None:
            lines.append(f"Exit code: `{exit_code}`")
        if job.get("notify_agent"):
            lines.append("Agent continuation requested.")
        if tail:
            lines.append(f"\nLast log lines:\n```\n{tail[-1500:]}\n```")

        return {
            "job_id": job_id,
            "label": label,
            "status": status,
            "success": success,
            "prompt": prompt,
            "reply": "\n".join(lines),
        }

    def _record_managed_job_audit(
        self,
        job: dict[str, Any],
        session: Any,
        payload: dict[str, Any],
    ) -> None:
        """Idempotent, already-terminal audit; failures remain retryable receipts."""
        from src.control.db import get_db

        db = get_db()
        if db is None:
            raise RuntimeError("job audit database unavailable")
        job_id, reply, prompt = (
            str(payload["job_id"]),
            str(payload["reply"]),
            str(payload["prompt"]),
        )
        success = bool(payload["success"])
        db.record_audit_turn(
            job_id,
            session.session_id,
            getattr(session, "machine_id", None),
            getattr(session, "backend", None) or "unknown",
            "watched_job",
            {
                "task": {"id": job_id, "title": prompt, "prompt": prompt},
                "job": {"id": job_id, "label": payload["label"], "status": payload["status"]},
            },
            prompt,
            {
                "success": success,
                "output": reply,
                "errors": [] if success else [reply],
                "files_modified": [],
                "execution_time": 0.0,
                "timestamp": now_iso(),
                "return_code": job.get("exit_code"),
            },
            success=success,
            error=reply,
            strict=True,
        )

    async def _admit_managed_watched_job(
        self,
        session: Any,
        payload: dict[str, Any],
        description: str,
    ) -> None:
        """[A82 Stage 4d] Producer 4 for an ENROLLED session: the job completion
        becomes ONE managed turn. Durable trigger identity = the job id
        (``watched:{job_id}``) under the automation principal — the permanent
        idempotency key collapses a double poll, a gateway restart or a
        re-reported terminal status to the SAME deterministic turn, even after
        it ran. Case attachment is the existing watched-job rule (the shared
        convergent lineage procedure: attach to the session's open Case, never
        relabel a Manager). ``system`` source: it honours and never releases an
        operator-stop hold. Uncommitted failures propagate to the durable retry
        receipt; permanent/exhausted failures are audited by its consumer."""
        from src.control.db import producer_turn_id

        job_id = str(payload["job_id"])
        trigger = f"watched:{job_id}"
        turn_id = producer_turn_id(trigger, session.session_id, 1, prefix="jturn")
        from src.control.db import get_db

        db = await asyncio.to_thread(get_db)
        receipt = await asyncio.to_thread(db.get_job_completion, job_id) if db is not None else None
        if receipt and receipt.get("consumed_at"):
            return
        assignment = (
            await asyncio.to_thread(db.watched_assignment, job_id) if db is not None else None
        )
        extra = {self._ATTACH_CASE_META_KEY: assignment["case_id"]} if assignment else {}
        try:
            await self.submit_instruction(
                description,
                session_id=session.session_id,
                cwd=getattr(session, "repo_path", None),
                source="watched_job",
                extra_metadata={
                    **extra,
                    "job_id": job_id,
                    "source": "watched_job",
                    self._TURN_PRODUCER_META_KEY: {
                        "turn_kind": "watched_job",
                        "trigger": trigger,
                        "turn_id": turn_id,
                        "coalesce_key": trigger,
                    },
                },
                dispatched_by=f"watched_job:{job_id}",
                turn_queue_enrolled=True,
            )
        except Exception:
            # A post-commit event can fail after admission succeeded. Probe
            # its permanent identity; unreadable/absent evidence must retry.
            from src.control.db import get_db

            db = await asyncio.to_thread(get_db)
            receipt = (
                await asyncio.to_thread(db.get_job_completion, job_id) if db is not None else None
            )
            if receipt and receipt.get("consumed_at"):
                return
            if db is not None and await asyncio.to_thread(db.get_task, turn_id) is not None:
                return
            raise

    async def _process_terminal_job(self, job: dict[str, Any]) -> None:
        """Persist first observation, then attempt its independent effects.

        The durable receipt replaces the process-local processed set. External
        notices may repeat after an uncertain send; admission retains its existing
        permanent producer identity. No receipt DB means no untracked effects.
        """
        from src.control.db import get_db

        db = await asyncio.to_thread(get_db)
        if db is None:
            raise RuntimeError("job completion receipt database unavailable")
        await asyncio.to_thread(db.stage_job_completion, job)
        try:
            await self._deliver_job_completion(db, str(job.get("id") or ""))
        except Exception as e:
            logger.warning("event=job_completion_retry job_id=%s err=%s", job.get("id"), e)

    async def _deliver_job_completion(self, db: "MeshDB", job_id: str) -> None:
        from src.control.job_completion import (
            JOB_ACTION_TIMEOUT_SEC,
            JOB_EFFECT_ATTEMPTS,
            JOB_NOTICE_TIMEOUT_SEC,
            JobCompletion,
        )
        from src.control.turn_admission import session_enrollment
        from src.control.turn_queue import TurnQueueError

        receipt = await asyncio.to_thread(db.claim_job_completion, job_id)
        if receipt is None:
            return
        token = str(receipt["lease_token"])
        job = JobCompletion.model_validate_json(receipt["payload"]).model_dump(mode="json")
        session_id = str(job.get("session_id") or "")
        # Every SQLite connection is obtained in its executing thread. Session
        # reads may also parse a JSON fallback, so keep them off the loop.
        session = (
            await asyncio.to_thread(self.session_store.get, session_id) if session_id else None
        )
        payload = self._job_notification_payload(job)
        assignment = await asyncio.to_thread(db.watched_assignment, job_id)
        for effect in ("notification", "action"):
            if receipt[f"{effect}_state"] != "pending":
                continue
            if effect == "action" and receipt["action_state"] == "pending":
                from src.control.db import producer_turn_id

                audit_or_turn = (
                    producer_turn_id(f"watched:{job_id}", session_id, 1, prefix="jturn")
                    if job.get("notify_agent")
                    else job_id
                )
                existing = await asyncio.to_thread(db.get_task, audit_or_turn)
                if existing is not None:
                    # The last allowed attempt may have committed before a
                    # crash. Reconcile its durable identity before exhausting
                    # the budget, never call that accepted work a refusal.
                    valid = existing.get("session_id") == session_id and (
                        existing.get("queue_protocol") == 1
                        and existing.get("idempotency_key") == f"watched:{job_id}"
                        if job.get("notify_agent")
                        else existing.get("action") == "watched_job"
                        and existing.get("status") in ("completed", "failed")
                    )
                    if assignment:
                        valid = valid and (
                            existing.get("assignment_id") == assignment["assignment_id"]
                            and existing.get("flow_run_id") == assignment["case_id"]
                            and existing.get("sender_session_id")
                            == assignment["requester_session_id"]
                        )
                    await asyncio.to_thread(
                        db.finish_job_effect,
                        job_id,
                        token,
                        effect,
                        "done" if valid else "dead",
                        "" if valid else "job effect identity collision",
                    )
                    if not valid:
                        logger.warning(
                            "event=job_completion_failed job_id=%s effect=action reason=identity_collision",
                            job_id,
                        )
                    continue
                if assignment:
                    if (
                        assignment["case_status"] in db._CLOSED_STATUSES
                        or assignment["state"] == "cancelled"
                    ):
                        await asyncio.to_thread(
                            db.finish_job_effect, job_id, token, effect, "done", ""
                        )
                        continue
                    if (
                        assignment["state"] != "waiting"
                        or assignment["job_id"] != job_id
                        or assignment["turn_status"] != "completed"
                    ):
                        # A short-lived process can exit before the launch
                        # turn checkpoints and settles. Keep the receipt live.
                        continue
            if not await asyncio.to_thread(db.begin_job_effect, job_id, token, effect):
                latest = await asyncio.to_thread(db.get_job_completion, job_id)
                if latest[f"{effect}_state"] == "dead" and receipt[f"{effect}_state"] == "pending":
                    logger.warning(
                        "event=job_completion_failed job_id=%s effect=%s reason=attempts_exhausted_or_unknown",
                        job_id,
                        effect,
                    )
                continue
            state, error = "done", ""
            try:
                if session is None:
                    raise ValueError("job owner session unavailable")
                if effect == "notification":
                    result = TaskResult(
                        task_id=job_id,
                        success=bool(payload["success"]),
                        output=str(payload["reply"]),
                        errors=[] if payload["success"] else [str(payload["reply"])],
                        files_modified=[],
                        execution_time=0.0,
                        timestamp=now_iso(),
                        return_code=job.get("exit_code") or 0,
                    )
                    await asyncio.wait_for(
                        self.notifier.notify_task_outcome(
                            job_id,
                            result,
                            session=session,
                            chat_id=getattr(session, "telegram_chat_id", None),
                            reliable=True,
                        ),
                        timeout=JOB_NOTICE_TIMEOUT_SEC,
                    )
                else:

                    async def action() -> None:
                        managed = await session_enrollment(db, session_id)
                        if not managed and job.get("notify_agent"):
                            # A82 retired un-enrolled session execution. Never
                            # replay a non-idempotent legacy submission on retry.
                            raise ValueError("unmanaged job continuation refused")
                        if job.get("notify_agent"):
                            description = (
                                f"The watched job {job_id} (`{payload['label']}`) finished with status "
                                f"`{payload['status']}`.\n\n{payload['reply']}"
                            )
                            await self._admit_managed_watched_job(
                                session,
                                payload,
                                description,
                            )
                        else:
                            await asyncio.to_thread(
                                self._record_managed_job_audit,
                                job,
                                session,
                                payload,
                            )

                    await asyncio.wait_for(action(), timeout=JOB_ACTION_TIMEOUT_SEC)
            except Exception as e:
                # Storage errors preserve the attempt budget (including an
                # enrollment/admission read); no external send was certified.
                error = f"{type(e).__name__}: {e}"[:500]
                latest = await asyncio.to_thread(db.get_job_completion, job_id)
                attempts = int(latest[f"{effect}_attempts"])
                permanent = (
                    isinstance(e, ValueError)
                    or (
                        isinstance(e, TurnQueueError)
                        and e.status_code < 500
                        and e.status_code != 429
                    )
                    or isinstance(e, HarnessAdmissionBlocked)
                )
                state = "dead" if permanent or attempts >= JOB_EFFECT_ATTEMPTS else "pending"
                if _transient_db_error(e):
                    await asyncio.to_thread(db.refund_job_effect, job_id, token, effect)
                    state = "pending"
                if state == "dead":
                    logger.warning(
                        "event=job_completion_failed job_id=%s effect=%s err=%s",
                        job_id,
                        effect,
                        error,
                    )
                    if effect == "action" and session is not None:
                        try:
                            await asyncio.to_thread(
                                self._record_managed_job_audit,
                                job,
                                session,
                                {
                                    **payload,
                                    "success": False,
                                    "reply": f"{payload['reply']}\n\nJob completion action failed: {error}",
                                },
                            )
                        except ValueError as audit_error:
                            error = f"{error}; {audit_error}"[:500]
            # Failures here leave the lease: after expiry, success-before-ack is
            # unknown for notices and idempotently replayed for continuations.
            if not await asyncio.to_thread(
                db.finish_job_effect, job_id, token, effect, state, error
            ):
                return
        await asyncio.to_thread(db.release_job_completion, job_id, token)

    @staticmethod
    def _format_file_change_lines(result: TaskResult, limit: int = 20) -> list[str]:
        changes = list(getattr(result, "file_changes", None) or [])
        if changes:
            lines: list[str] = []
            for item in changes[:limit]:
                path = item.get("path", "")
                change_type = str(item.get("change_type", "modified")).capitalize()
                added = item.get("added_lines")
                deleted = item.get("deleted_lines")
                stats = ""
                if added is not None or deleted is not None:
                    stats = f" (+{added if added is not None else '?'}/-{deleted if deleted is not None else '?'})"
                lines.append(f"  `{path}` [{change_type}{stats}]")
            if len(changes) > limit:
                lines.append(f"  _...and {len(changes) - limit} more_")
            return lines

        files = result.files_modified or []
        lines = [f"  `{f}`" for f in files[:limit]]
        if len(files) > limit:
            lines.append(f"  _...and {len(files) - limit} more_")
        return lines

    @staticmethod
    def _is_missing_backend_conversation(result: TaskResult) -> bool:
        texts = list(result.errors or [])
        po = getattr(result, "parsed_output", None)
        if isinstance(po, dict):
            maybe_errors = po.get("errors")
            if isinstance(maybe_errors, list):
                texts.extend(str(item) for item in maybe_errors)
        haystack = "\n".join(str(item) for item in texts).lower()
        return "no conversation found with session id" in haystack

    # ===========================================================================
    # LIFECYCLE — START / STOP
    # start() boots the worker pool, embedded servers, file watcher, and all
    # background loops (stale-busy reconciler, job poller, wake dispatcher).
    # stop() drains the queue, cancels workers, and shuts down servers cleanly.
    # reload_worker_pool() adjusts the pool size at runtime without a restart.
    # ===========================================================================

    async def start(self):
        """Start all system components.

        Actions:
        - Check component availability (Claude CLI, LLAMA)
        - Spawn worker coroutines up to `config.system.max_concurrent_tasks`
        - Resume any pending files captured in persisted state
        - Start the file watcher to ingest newly created task files
        """
        if self.running:
            logger.warning("Orchestrator is already running")
            return

        logger.info("Starting Telegram Coding Gateway...")

        # Mark running BEFORE starting workers so they don't immediately exit
        self.running = True

        # Start task processing workers
        for i in range(config.system.max_concurrent_tasks):
            worker = asyncio.create_task(self._task_worker(f"worker-{i}"))
            self.worker_tasks.append(worker)

        # Start the embedded mesh task server (no-op unless MESH_ENABLED)
        await self._start_embedded_task_server()
        # Start the embedded control API (read surface for the Web UI)
        await self._start_embedded_control_api()

        # Resume pending before starting watcher to avoid duplicate/racy processing
        try:
            for file_path in list(self._pending_files):
                p = Path(file_path)
                processed_dir = Path(config.system.tasks_dir) / "processed"
                if p.exists() and p.parent != processed_dir:
                    await self._handle_new_task_file(file_path)
                else:
                    self._pending_files.discard(file_path)
            self._save_state()
        except Exception as e:
            logger.warning(f"event=state_resume_failed error={e}")

        # Start file watcher after resuming pending
        await self.file_watcher.start_async(self._handle_new_task_file)
        self.component_status["file_watcher_running"] = True

        # Check component availability now that all components are up
        await self._check_component_status()
        self.reconcile_spooled_mesh_completions(limit=100)
        asyncio.create_task(self._warm_llama_helpers())

        # Start Telegram interface if available
        if self.telegram_interface:
            try:
                await self.telegram_interface.start()
                logger.info("Telegram interface started")
            except Exception as e:
                logger.error(f"Failed to start Telegram interface: {e}")
                await self.stop()
                raise
        if self.quota_scheduler is not None:
            await self.quota_scheduler.start()

        await self._recover_stale_busy_sessions()
        self._start_stale_busy_reconciler()
        self._start_wake_dispatcher()
        self._start_turn_scheduler()
        self._start_managed_effects_consumer()
        self._start_carrier_coverage_monitor()
        self._start_owner_token_watch()
        if os.getenv("SESSION_METADATA_ENABLED") == "1":
            from src.control.db import get_db
            from src.services.session_metadata import MetadataRuntime, run_metadata_worker

            metadata_db = get_db()
            if metadata_db is not None:
                self.session_metadata_runtime = MetadataRuntime()
                self._session_metadata_task = asyncio.create_task(
                    run_metadata_worker(metadata_db, self.session_metadata_runtime),
                )

        # Start the job completion poller (T3 — Watched Jobs)
        asyncio.create_task(self._job_completion_poller())

        # Log startup status
        self._log_startup_status()

        logger.info("Telegram Coding Gateway started successfully!")

    async def stop(self):
        """Stop orchestrator and all workers.

        Ensures graceful cancellation of workers and stops the file watcher.
        """
        if not self.running:
            return

        logger.info("Stopping Telegram Coding Gateway...")

        self.running = False

        if self._session_metadata_task is not None:
            self._session_metadata_task.cancel()
            await asyncio.gather(self._session_metadata_task, return_exceptions=True)
            self._session_metadata_task = None

        interrupted_ids = list(self.active_tasks.keys())
        for task_id in interrupted_ids:
            self._shutdown_interrupted_tasks.add(task_id)
            ev = self._task_cancel_events.get(task_id)
            if ev is None:
                ev = asyncio.Event()
                self._task_cancel_events[task_id] = ev
            ev.set()
            exec_task = self._running_exec_tasks.get(task_id)
            if exec_task is not None and not exec_task.done():
                exec_task.cancel()

        if interrupted_ids:
            deadline = time.time() + 5.0
            while time.time() < deadline:
                if not any(task_id in self.active_tasks for task_id in interrupted_ids):
                    break
                await asyncio.sleep(0.1)

        if self.quota_scheduler is not None:
            await self.quota_scheduler.stop()

        # Terminate any live backend child processes before worker cancellation.
        for backend in self._backends.values():
            terminate = getattr(backend, "terminate_active_processes", None)
            if callable(terminate):
                try:
                    terminate()
                except Exception as e:
                    logger.warning(f"Failed to terminate backend processes: {e}")

        # Stop Telegram interface if available
        if self.telegram_interface:
            try:
                await self.telegram_interface.stop()
                logger.info("Telegram interface stopped")
            except Exception as e:
                logger.error(f"Failed to stop Telegram interface: {e}")

        # Stop file watcher
        await self.file_watcher.stop_async()
        self.component_status["file_watcher_running"] = False

        # Stop the embedded mesh task server (no-op if it was never started)
        await self._stop_embedded_task_server()

        # Stop the embedded control API (no-op if it was never started)
        await self._stop_embedded_control_api()

        if self._stale_busy_reconcile_task and not self._stale_busy_reconcile_task.done():
            self._stale_busy_reconcile_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._stale_busy_reconcile_task
        self._stale_busy_reconcile_task = None

        if self._wake_dispatcher_task and not self._wake_dispatcher_task.done():
            self._wake_dispatcher_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._wake_dispatcher_task
        self._wake_dispatcher_task = None

        if self._turn_scheduler is not None:
            self._turn_scheduler.stop()
        if self._turn_scheduler_task and not self._turn_scheduler_task.done():
            self._turn_scheduler_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._turn_scheduler_task
        self._turn_scheduler_task = None
        self._turn_scheduler = None
        effects_task = getattr(self, "_managed_effects_task", None)
        if effects_task and not effects_task.done():
            effects_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await effects_task
        self._managed_effects_task = None
        coverage_task = getattr(self, "_carrier_coverage_task", None)
        if coverage_task and not coverage_task.done():
            coverage_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await coverage_task
        self._carrier_coverage_task = None
        watch_task = getattr(self, "_owner_token_watch_task", None)
        if watch_task and not watch_task.done():
            watch_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watch_task
        self._owner_token_watch_task = None

        # Cancel worker tasks
        for worker in self.worker_tasks:
            worker.cancel()

        # Wait for workers to finish
        await asyncio.gather(*self.worker_tasks, return_exceptions=True)
        self.worker_tasks.clear()

        logger.info("Telegram Coding Gateway stopped")

    async def _start_embedded_task_server(self) -> None:
        """Start the in-process mesh task server in single-process / fallback mode.

        State Separation Phase 2: by default the task server now runs as its own
        process (server_main.py / ai-team-server) and this is a no-op. It only
        starts embedded when `MESH_EMBEDDED_SERVER=true` — the single-process or
        mesh-broken fallback mode. Running it on the gateway's event loop makes
        the HTTP handlers and the orchestrator share one get_registry() singleton.

        When embedded is off, node discovery in the remote path falls through to
        the shared DB for carrier admission, so dispatch still works.
        """
        if not config.mesh.enabled:
            return
        if not config.mesh.embedded_server:
            logger.info(
                "event=embedded_task_server_skipped reason=standalone_mode "
                "(set MESH_EMBEDDED_SERVER=true to embed; otherwise run ai-team-server)"
            )
            return
        if self._embedded_task_server is not None:
            return
        host = config.mesh.bind_host or config.mesh.tailscale_ip or "127.0.0.1"
        port = config.mesh.task_server_port
        try:
            from src.control.embedded_server import EmbeddedTaskServer

            server = EmbeddedTaskServer(host=host, port=port)
            await server.start()
            self._embedded_task_server = server
            # Bind the proactive-turn hook so autonomous (background-job) turns a
            # worker reports get delivered through the gateway's notification
            # fan-out. Capture the running loop here (we ARE on it) so the hook,
            # invoked from the server's threadpool, can marshal the async notify
            # back onto it.
            try:
                self._loop = asyncio.get_running_loop()
                from src.control import task_server as _task_server

                _task_server.bind_proactive_hook(self._handle_proactive_turn)
            except Exception as e:
                logger.warning(f"event=proactive_hook_bind_failed err={e}")
            logger.info(f"event=embedded_task_server_up host={host} port={port}")
        except Exception as e:
            # Don't take the whole gateway down if the task server fails to bind;
            # log loudly so the operator notices mesh routing is degraded.
            logger.error(f"event=embedded_task_server_start_failed err={e}")
            self._embedded_task_server = None

    async def _stop_embedded_task_server(self) -> None:
        if self._embedded_task_server is None:
            return
        try:
            await self._embedded_task_server.stop()
        except Exception as e:
            logger.warning(f"event=embedded_task_server_stop_failed err={e}")
        finally:
            self._embedded_task_server = None

    async def _start_embedded_control_api(self) -> None:
        """Start the in-process Control API (read surface for the Web UI). U1.

        Serves /api/sessions|tasks|nodes|events on dashboard_port from inside the
        gateway, sharing this process's SessionService and NodeRegistry — the
        replacement for the standalone dashboard_main.py process. Disabled by
        CONTROL_API_ENABLED=false. A bind failure logs loudly but never takes the
        gateway down (same posture as the embedded task server).
        """
        if not config.mesh.control_api_enabled:
            logger.info("event=control_api_skipped reason=disabled (CONTROL_API_ENABLED=false)")
            return
        if self._embedded_control_apis:
            return
        hosts: list[str] = resolve_control_api_hosts(
            config.mesh.control_api_host,
            config.mesh.tailscale_ip,
            config.mesh.control_api_bind_host,
        )
        port = config.mesh.dashboard_port
        from src.control.embedded_server import EmbeddedControlServer

        started: list = []
        for host in hosts:
            try:
                server = EmbeddedControlServer(orchestrator=self, host=host, port=port)
                await server.start()
                started.append(server)
                logger.info(f"event=control_api_up host={host} port={port}")
            except Exception as e:
                # One interface failing (e.g. Tailscale not up yet) must not deny
                # the others — bind what we can, log the rest.
                logger.error(f"event=control_api_start_failed host={host} err={e}")
        self._embedded_control_apis = started
        if started:
            from src.control import app_metrics

            app_metrics.start(config.system.logs_dir)

    async def _stop_embedded_control_api(self) -> None:
        from src.control import app_metrics

        await app_metrics.stop()
        if not self._embedded_control_apis:
            return
        for server in self._embedded_control_apis:
            try:
                await server.stop()
            except Exception as e:
                logger.warning(f"event=control_api_stop_failed host={server.host} err={e}")
        self._embedded_control_apis = []

    async def reload_worker_pool(self):
        """Reload worker pool size from environment configuration at runtime"""
        try:
            # Reload config from environment
            config.reload_from_env()
            target_workers = config.system.max_concurrent_tasks
            current_workers = len(self.worker_tasks)

            if target_workers == current_workers:
                logger.info(f"Worker pool unchanged: {current_workers} workers")
                return

            logger.info(f"Adjusting worker pool: {current_workers} -> {target_workers}")

            if target_workers > current_workers:
                # Add more workers
                for i in range(current_workers, target_workers):
                    worker = asyncio.create_task(self._task_worker(f"worker-{i}"))
                    self.worker_tasks.append(worker)
                logger.info(f"Added {target_workers - current_workers} workers")
                self._emit_event(
                    "worker_pool_scaled", None, {"from": current_workers, "to": target_workers}
                )

            elif target_workers < current_workers:
                # Remove excess workers
                workers_to_remove = current_workers - target_workers
                for i in range(workers_to_remove):
                    worker = self.worker_tasks.pop()
                    worker.cancel()
                logger.info(f"Removed {workers_to_remove} workers")
                self._emit_event(
                    "worker_pool_scaled", None, {"from": current_workers, "to": target_workers}
                )

        except Exception as e:
            logger.error(f"Failed to reload worker pool: {e}")
            self._emit_event("worker_pool_reload_failed", None, {"error": str(e)})

    async def _check_component_status(self):
        """Check availability of core components and cache status.

        Populates `self.component_status` with:
        - claude_available: Claude CLI detected and responsive
        - llama_available: optional Ollama helper path is fully usable
        - file_watcher_running: based on watcher state
        """

        # Harness availability. When this host executes locally the Claude CLI is
        # expected to be present, so probe it. On a controller-only host (the
        # Docker controller, GATEWAY_LOCAL_EXECUTION_ENABLED=false) the harness
        # lives on the WORKERS, not here — probing a local CLI that is absent by
        # design would falsely report the controller "degraded", so derive
        # availability from online mesh workers instead.
        if bool(getattr(config.system, "local_execution_enabled", True)):
            self.component_status["claude_available"] = self._check_claude_cli_available()
        else:
            self.component_status["claude_available"] = self._any_worker_backend_available("claude")

        # Check LLAMA availability
        llama_status = self.llama_mediator.get_status(probe=False)
        self.component_status["llama_available"] = bool(llama_status.get("helpers_enabled"))

        logger.info(f"Component status: {self.component_status}")

    async def _warm_llama_helpers(self) -> None:
        """Initialize optional Ollama helpers off the startup hot path."""
        try:
            llama_status = await asyncio.to_thread(self.llama_mediator.get_status, True)
            self.component_status["llama_available"] = bool(llama_status.get("helpers_enabled"))
            logger.info(
                "LLAMA helper warm-up finished: "
                f"helpers_enabled={self.component_status['llama_available']} "
                f"probe_attempted={llama_status.get('probe_attempted')}"
            )
        except Exception as e:
            logger.warning(f"LLAMA helper warm-up failed: {e}")

    def _log_startup_status(self):
        """Log detailed startup status"""
        status_lines = [
            "=== Telegram Coding Gateway Status ===",
            f"Claude Code CLI: {'[OK] Available' if self.component_status['claude_available'] else '[--] Not found'}",
            f"Ollama helpers: {'[OK] Available' if self.component_status['llama_available'] else '[--] Optional helper disabled'}",
            f"External task watcher: {'[OK] Running' if self.component_status['file_watcher_running'] else '[--] Stopped'}",
            f"Task Workers: {len(self.worker_tasks)} active",
            f"Watch Directory: {Path(config.system.tasks_dir).resolve()}",
            "====================================",
        ]

        for line in status_lines:
            logger.info(line)

    def _load_state(self) -> None:
        """Load pending state from logs/state.json"""
        try:
            if self._state_path.exists():
                import json

                data = json.loads(self._state_path.read_text(encoding="utf-8"))
                pending = data.get("pending_files", [])
                if isinstance(pending, list):
                    self._pending_files = set(map(str, pending))
        except Exception as e:
            logger.warning(f"event=state_load_failed error={e}")

    def _save_state(self) -> None:
        """Persist minimal pending state to logs/state.json"""
        try:
            import json

            payload = {
                "pending_files": sorted(self._pending_files),
                "updated": now_iso(),
            }
            self._state_path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except Exception as e:
            logger.warning(f"event=state_save_failed error={e}")

    def _update_artifact_index(self, task_id: str, artifact_path: Path) -> None:
        """Persist minimal index mapping task_id to latest artifact path."""
        try:
            import json

            idx = {}
            if self._artifact_index_path.exists():
                try:
                    idx = json.loads(self._artifact_index_path.read_text(encoding="utf-8"))
                except Exception:
                    idx = {}
            idx[str(task_id)] = str(artifact_path)
            self._artifact_index_path.parent.mkdir(parents=True, exist_ok=True)
            self._artifact_index_path.write_text(
                json.dumps(idx, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except Exception as e:
            logger.warning(f"event=artifact_index_save_failed task_id={task_id} error={e}")

    def _any_worker_backend_available(self, backend: str) -> bool:
        """True when at least one ONLINE mesh worker advertises ``backend``.

        Under the controller/worker split, harness availability is a WORKER
        property — the controller must not report itself degraded merely because
        it has no local CLI (it has none by design). Best-effort: on any read
        error, assume delegated-and-available rather than falsely degraded; a
        successful read that finds no such worker honestly reports unavailable.
        """
        try:
            from src.control.db import get_db

            db = get_db()
            if db is None:
                return True
            for row in db.list_nodes(status="online"):
                raw = row.get("backends")
                if isinstance(raw, str):
                    try:
                        names = json.loads(raw or "[]")
                    except Exception:
                        names = []
                elif isinstance(raw, (list, tuple)):
                    names = list(raw)
                else:
                    names = []
                if backend in names:
                    return True
            return False
        except Exception:
            return True

    def _check_claude_cli_available(self) -> bool:
        """Best-effort check that Claude CLI exists and is authenticated."""
        exe = shutil.which("claude") or "claude"
        try:
            result = subprocess.run(
                [exe, "auth", "status"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                creationflags=_NO_WINDOW,
            )
            return result.returncode == 0
        except Exception:
            return False

    # ===========================================================================
    # TASK CREATION & ENQUEUE
    # _make_task()    — build an in-memory Task object (does NOT enqueue).
    # _enqueue_task() — admission gate + queue push; raises HarnessAdmissionBlocked
    #                   when admission refuses the task. Also records the
    #                   flow_run row (M1) and stamps dispatch lineage (M2).
    # ===========================================================================

    def _make_task(
        self,
        description: str,
        task_type: str | None = None,
        target_files: list[str] | None = None,
        session_id: str | None = None,
        cwd: str | None = None,
        source: str = "runtime",
        extra_metadata: dict | None = None,
    ) -> Task:
        """Create an in-memory task object for direct queueing."""
        task_id = f"task_{uuid.uuid4().hex[:8]}"
        parsed = self._parse_description_simple(description)

        if task_type:
            parsed["type"] = task_type
        if target_files:
            parsed["target_files"] = target_files

        explicit_cwd = (cwd or "").strip()
        resolved_cwd = ""
        if explicit_cwd:
            resolved = PathResolver.from_config().resolve_execution_path(explicit_cwd)
            resolved_cwd = resolved or ""

        task_type_enum = TaskType.ANALYZE
        raw_type = str(parsed.get("type", "analyze")).strip().lower()
        for candidate in TaskType:
            if candidate.value == raw_type:
                task_type_enum = candidate
                break

        metadata: dict = {
            "session_id": session_id or "",
            "cwd": resolved_cwd,
            "source": source,
            "task_origin": "runtime",
        }
        if extra_metadata:
            metadata.update(extra_metadata)
        task = Task(
            id=task_id,
            type=task_type_enum,
            priority=TaskPriority.MEDIUM,
            status=TaskStatus.PENDING,
            created=now_iso(),
            title=parsed.get("title", "Runtime task"),
            target_files=list(parsed.get("target_files", []) or []),
            prompt=parsed.get("prompt", description),
            success_criteria=["Task completed successfully", "Results validated"],
            context=f"Generated from {source}: {description}",
            metadata=metadata,
        )
        return task

    async def _enqueue_task(self, task: Task) -> str:
        """Queue a task object directly without writing a task file.

        This is the choke point every ingestion lane passes through
        (`submit_instruction` from Telegram/Web, the `.task.md` auto-pickup path,
        and internal runtime tasks). Admission refusals run HERE — before any
        queue/telemetry side-effect — so a refused task is refused on every lane.
        """
        _sid = str((task.metadata or {}).get("session_id") or "").strip()
        _known = (task.metadata or {}).pop(self._TURN_ENROLLED_META_KEY, None)
        if _sid:
            # [A82 Stage 8a] No managed carrier in this deployment ⇒ a session
            # turn is refused (typed) before any side effect, enrolled or not.
            self._require_session_carrier_mode(_sid)
            if _known is None:
                _known = await self._session_turn_queue_enrolled(_sid)
            # [review F2] Defence in depth: a non-enrolled session turn has no
            # pathway after the cutover — refused before any side effect.
            self.refuse_unenrolled_session_turn(_sid, enrolled=bool(_known))
        # A controller-only deployment still needs this gateway queue to dispatch
        # remote-pinned tasks. Reject local work *before* queueing it, otherwise a
        # controller image without agent CLIs would leave an unpinned turn stuck.
        # [A82 pre-cutover] An ENROLLED session's turn never executes in this
        # gateway: it is routed to its managed carrier (pin, else
        # MESH_LOCAL_CARRIER_NODE_ID) below — the refusal stays for one-offs and
        # legacy sessions. The marker is read only here, and only when needed.
        # A session turn past the refusal above is enrolled, so it never executes
        # here: only a one-off needs the check (which reads no session).
        if (
            not config.system.local_execution_enabled
            and not _sid
            and self._task_requires_local_execution(task)
        ):
            logger.warning(
                "event=task_blocked reason=local_execution_disabled task_id=%s source=%s",
                task.id,
                (task.metadata or {}).get("source", "runtime"),
            )
            self._emit_event(
                "task_blocked",
                task,
                {"task_id": task.id, "reason": "local_execution_disabled"},
            )
            raise HarnessAdmissionBlocked(task.id, "local_execution_disabled")

        # [A82 Stage 4a] A session carrying the DURABLE enrollment marker takes the
        # managed admission path (commit-before-ack; no BUSY/last_task_id write,
        # no in-memory queue). Unenrolled / mesh-off ⇒ the legacy path below,
        # unchanged. The marker is read from the canonical DB, never a flag.
        if _sid and (
            _known if _known is not None else await self._session_turn_queue_enrolled(_sid)
        ):
            admitted = await self._admit_managed_session_turn(task)
            if getattr(self, "running", False):
                self._start_wake_dispatcher()
            return admitted
        # [A82 Stage 7] Admission exclusion (design §10 step 6): a legacy arrival
        # for a session being / just enrolled in THIS gateway is refused before
        # any side effect (no await between here and the legacy put).
        if task.metadata:
            task.metadata.pop(self._TURN_OPERATION_META_KEY, None)

        logger.info(
            f"event=task_created task_id={task.id} source={(task.metadata or {}).get('source', 'runtime')}"
        )
        self._emit_event(
            "task_created", task, {"source": (task.metadata or {}).get("source", "runtime")}
        )
        self._emit_event("parsed", task)

        # [FlowRun A19] Best-effort dispatch-start record. This is a RECORD only —
        # nothing reads current_stage to drive behavior. Wrapped so a DB write
        # failure can NEVER fail or delay the real task (best-effort telemetry).
        flow_run_id = self._record_flow_run_start(task)
        self._emit_turn_telemetry(
            "turn.accepted",
            task,
            {
                "task_id": task.id,
                "source": (task.metadata or {}).get("source", "runtime"),
            },
        )

        try:
            self.task_queue.put_nowait(task)
            self.active_tasks[task.id] = task
            self._emit_turn_telemetry(
                "turn.queued",
                task,
                {"priority": getattr(task.priority, "value", str(task.priority))},
            )
            logger.info(
                f"Queued runtime task: {task.id} ({task.type.value}, {task.priority.value})"
            )
            # [FlowRun A19/A22] Best-effort stage transition: the task is now
            # admitted/queued ⇒ the objective is locked in: write the §11
            # `objective_lock` stage (SHADOW record; nothing reads it).
            self._record_flow_stage(flow_run_id, "objective_lock")
        except asyncio.QueueFull:
            priority_val = getattr(task.priority, "value", str(task.priority))
            if priority_val == "low":
                logger.warning(f"event=dropped_low_priority task_id={task.id} reason=queue_full")
                self._emit_event("dropped_low_priority", task, {"reason": "queue_full"})
                raise RuntimeError("Task queue is full")
            logger.warning(
                f"event=throttled task_id={task.id} reason=queue_full priority={priority_val}"
            )
            self._emit_event("throttled", task, {"reason": "queue_full", "priority": priority_val})
            try:
                await asyncio.wait_for(self.task_queue.put(task), timeout=5.0)
                self.active_tasks[task.id] = task
                self._emit_turn_telemetry(
                    "turn.queued",
                    task,
                    {"priority": priority_val},
                )
                logger.info(
                    f"Queued throttled runtime task: {task.id} ({task.type.value}, {priority_val})"
                )
            except TimeoutError as exc:
                logger.error(f"event=dropped_after_throttle task_id={task.id}")
                self._emit_event("dropped_after_throttle", task, {"timeout": 5.0})
                raise RuntimeError("Task queue is full") from exc
        return task.id

    def _task_requires_local_execution(self, task: Task) -> bool:
        """Whether this gateway would execute ``task`` rather than mesh-dispatch it."""
        session_id = str((task.metadata or {}).get("session_id") or "").strip()
        session = self.session_store.get(session_id) if session_id else None
        host = socket.gethostname()
        return not bool(
            config.mesh.enabled
            and session is not None
            and session.machine_id
            and session.machine_id != host
        )

    def _record_flow_run_start(self, task: Task) -> str | None:
        """Best-effort FlowRun dispatch-start record (A19, v0.4 §13 item 1).

        Writes one flow_runs row at dispatch-start. This is a RECORD only — no
        code reads current_stage to drive behavior. Any failure is swallowed and
        logged: a telemetry write must never fail or delay a real task. Returns
        the flow_run_id on success, or None if the write was skipped/failed.

        The initial stage is `intent` (the first §11 stage). The generated flow_run_id is stashed on
        ``task.metadata[_FLOW_RUN_META_KEY]`` so later transition points on the
        worker loop can resolve it without new plumbing.
        """
        try:
            from src.control.db import get_db

            db = get_db()
            if db is None:
                return None

            # ---- A36 Case-admission policy ----------------------------------
            # The retired per-turn mint is replaced. A turn now: (A) BIRTHS a Case
            # iff it is a dispatched child (M2 lineage) or an explicit managed
            # root; (B) ATTACHES to the session's open Case; or (C) runs Case-less
            # (Pattern A: standalone session, many Tasks, no Case). Only (A)
            # creates a flow_run — so a reused session no longer shatters into one
            # fake Case per turn.
            # [M2] Dispatch lineage — RECORD only. A stamped child carries
            # parent_flow_run_id / dispatched_by / dispatch_file (see
            # _stamp_child_dispatch_lineage); persisted onto the child's row so
            # child→parent is recoverable via db.list_child_flow_runs.
            lineage = self._dispatch_lineage_fields(task)
            parent_fid = lineage.get("parent_flow_run_id")
            session_id = str((task.metadata or {}).get("session_id") or "").strip()
            managed = bool((task.metadata or {}).get(self._MANAGED_CASE_META_KEY))
            join_case_id = str((task.metadata or {}).get(self._JOIN_CASE_META_KEY) or "").strip()

            # (J) JOIN — [A38] explicit Manager→worker membership. The worker task
            # ATTACHES to the named Case (a `task` link + `task.attached` event),
            # NOT a child Case. Verified open first: a closed/absent target falls
            # through to normal admission (never silently attach to a dead Case).
            # Stashed under `_CASE_ID_META_KEY` (not `_FLOW_RUN_META_KEY`) so the
            # per-turn terminal/stage helpers never fire on the shared Case ⇒ worker
            # completion leaves the Manager's Case OPEN.
            if join_case_id:
                row = db.get_flow_run(join_case_id)
                if row is not None and (row.get("status") or "") not in db._CLOSED_STATUSES:
                    self._stash_task_meta(task, self._CASE_ID_META_KEY, join_case_id)
                    # [A47] Mark the worker's task link `created_by="manager"` so the
                    # Case graph tells a dispatched WORKER's task apart from the
                    # Manager's own-turn attach (branch B, created_by="system") — the
                    # two were previously indistinguishable role="task" links. Role
                    # stays "task" (consumers/queries unchanged); created_by carries
                    # the honest provenance the read-model already surfaces.
                    self._record_flow_link(
                        join_case_id,
                        "task",
                        task.id,
                        "task",
                        created_by="manager",
                    )
                    self._record_flow_event(
                        join_case_id,
                        "task.attached",
                        "system",
                        entity_type="task",
                        entity_id=task.id,
                        payload={"membership": "worker"},
                    )
                    if session_id:
                        self._set_session_case_affiliation(
                            session_id,
                            join_case_id,
                            role="worker",
                        )
                        # [A47] Durable session→Case link so the worker SESSION is a
                        # first-class node in the Case graph (mirrors the manager
                        # session link `open_case` writes). Idempotent on the unique
                        # key (flow_run_id, entity_type, entity_id, role) ⇒ a repeat
                        # join of the same worker session does NOT duplicate the row.
                        # Best-effort (via _record_flow_link) so a link-write failure
                        # never aborts the join.
                        self._record_flow_link(
                            join_case_id,
                            "session",
                            session_id,
                            "worker",
                            created_by="manager",
                        )
                    return None

            # (B) ATTACH — a non-birthing turn on a session that already owns an
            # open Case joins it as a Task: a per-turn `task` link + a
            # `task.attached` event, and NOTHING else (no new flow_run, no second
            # session link). The Case id is stashed under `_CASE_ID_META_KEY`
            # (NOT `_FLOW_RUN_META_KEY`) precisely so the per-turn stage/terminal
            # helpers do not fire on the shared Case and auto-close it.
            # A watched-job continuation (lineage = only `dispatched_by=watched_job:*`)
            # is the SAME session resuming its own work, so it attaches here too —
            # otherwise it births a Case and relabels a Manager session as its worker.
            watched_job_continuation = not parent_fid and str(
                lineage.get("dispatched_by") or ""
            ).startswith("watched_job:")
            if (not lineage or watched_job_continuation) and not managed and session_id:
                open_case_id = db.find_open_case_for_session(session_id)
                if open_case_id:
                    self._stash_task_meta(task, self._CASE_ID_META_KEY, open_case_id)
                    self._record_flow_link(
                        open_case_id,
                        "task",
                        task.id,
                        "task",
                        created_by="system",
                    )
                    self._record_flow_event(
                        open_case_id,
                        "task.attached",
                        "system",
                        entity_type="task",
                        entity_id=task.id,
                    )
                    self._set_session_case_affiliation(session_id, open_case_id)
                    return None

            # (C) Standalone — no dispatch lineage, not managed, no open Case to
            # join ⇒ create nothing. Ordinary ad-hoc interaction needs no Case.
            if not lineage and not managed:
                return None

            # (A) BIRTH a Case (flow_run): a dispatched task (M2 lineage — a child
            # with parent_flow_run_id, or a watched-job dispatch carrying only
            # dispatched_by) or an explicit managed root. The A26/A29 authoritative
            # machinery below now runs ONLY on a genuine Case birth — never per
            # ordinary turn.
            objective = (task.metadata or {}).get(self._MANAGED_CASE_OBJECTIVE_KEY)
            criteria = (task.metadata or {}).get(self._MANAGED_CASE_CRITERIA_KEY)
            create_fields = dict(lineage)
            if criteria:
                create_fields["completion_criteria"] = criteria
            flow_run_id = db.create_flow_run(
                task.id,
                "intent",
                objective_lock=objective,
                **create_fields,
            )
            if flow_run_id:
                self._stash_task_meta(task, self._FLOW_RUN_META_KEY, flow_run_id)
                # [A26] flow.created event + root_task link at the moment of birth.
                self._record_flow_event(
                    flow_run_id,
                    "flow.created",
                    "system",
                    to_state="intent",
                    entity_type="task",
                    entity_id=task.id,
                )
                self._record_flow_link(
                    flow_run_id,
                    "task",
                    task.id,
                    "root_task",
                    created_by="system",
                )
                # [A29] The session running this Case is its WORKER session — an
                # AUTHORITATIVE relationship. Absent session_id ⇒ no link (oneoff).
                if session_id:
                    self._record_flow_link(
                        flow_run_id,
                        "session",
                        session_id,
                        "worker",
                        created_by="system",
                    )
                    self._record_flow_event(
                        flow_run_id,
                        "session.attached",
                        "system",
                        entity_type="session",
                        entity_id=session_id,
                        payload={"role": "worker"},
                    )
                    self._set_session_case_affiliation(
                        session_id,
                        flow_run_id,
                        role="worker",
                    )
                # Child-flow lineage: CONSUME the edge A26a stamped (do NOT add a
                # second stamping hook). flow_links(child_flow) on the PARENT is the
                # authoritative child→parent ledger; flow_runs.parent_flow_run_id
                # (already written above) stays a convenience index.
                if parent_fid:
                    self._record_flow_link(
                        parent_fid,
                        "flow",
                        flow_run_id,
                        "child_flow",
                        created_by=lineage.get("dispatched_by"),
                    )
                    self._record_flow_event(
                        parent_fid,
                        "task.dispatched",
                        "system",
                        entity_type="flow",
                        entity_id=flow_run_id,
                        payload={
                            "dispatched_by": lineage.get("dispatched_by"),
                            "dispatch_file": lineage.get("dispatch_file"),
                            "child_task_id": task.id,
                        },
                    )
            return flow_run_id
        except Exception as e:
            logger.warning("event=flow_run_start_failed task_id=%s err=%s", task.id, e)
            return None

    def _stash_task_meta(self, task: "Task", key: str, value: object) -> None:
        """Best-effort stash of a value on ``task.metadata[key]``. Never raises."""
        try:
            if getattr(task, "metadata", None) is None:
                task.metadata = {}
            task.metadata[key] = value
        except Exception:
            pass

    # ===========================================================================
    # CASE MANAGEMENT  (M3 / M3.4)
    # A Case is the durable unit of Manager-supervised work.  One Manager session
    # owns one Case; workers JOIN the Case as task or session links.
    #
    # open_case()              — create a Case row + affiliate the Manager session
    # close_case()             — guard-checked close (open children, unresolved
    #                            rework, completion_criteria all checked first)
    # record_review()          — emit review.accepted / review.rework_requested
    # arm_wait_group()         — A104 shim: store a D2 delivery filter
    # reconcile_worker_waits() — A104 shim: what pending_for holds for the Case
    # _close_worker_session_on_case_close() — best-effort warm-worker cleanup
    #
    # Affiliation helpers (_set/_clear/_persist/_resolve) keep session↔case
    # membership in sync across DB and in-memory state.
    # ===========================================================================

    def _set_session_case_affiliation(
        self,
        session_id: str,
        case_id: str,
        role: str | None = None,
    ) -> None:
        """[A36] Persist a session's DURABLE Case affiliation (best-effort).

        Writes ``current_case_id`` + ``case_role`` on the Session so membership
        survives across turns, replacing the per-read most-recent-link derive.
        Isolated and idempotent: a no-op when the value is already current (so a
        long-lived attachment writes ONCE, not per turn), and any failure logs and
        returns — a session write must never fail or delay admission. When ``role``
        is None it is resolved from the authoritative session→case link, defaulting
        to 'worker'. Cleared on Case close (A37).
        """
        try:
            sid = (session_id or "").strip()
            if not sid or not case_id:
                return
            store = getattr(self, "session_store", None)
            if store is None:
                return
            session = store.get(sid)
            if session is None:
                return
            # Steady-state fast path: already affiliated to this Case and no
            # explicit role override ⇒ nothing to change. Return BEFORE resolving
            # the role, so a long-lived attachment costs zero extra writes per
            # turn (the role lookup only runs on a genuine first attach / switch).
            already_here = getattr(session, "current_case_id", None) == case_id
            if role is None:
                if already_here:
                    return
                role = self._resolve_session_case_role(case_id, sid)
            if already_here and getattr(session, "case_role", None) == role:
                return  # steady-state: no redundant write
            session.current_case_id = case_id
            session.case_role = role
            store.save(session)
            # Authoritative, targeted column write — the source of truth. A generic
            # full-session save (e.g. a stale turn-end persist) can no longer clobber
            # these columns, so this write is the one that sticks.
            self._persist_session_case(sid, case_id, role)
        except Exception as e:
            logger.warning(
                "event=session_case_affiliation_failed session_id=%s err=%s",
                session_id,
                e,
            )

    def _persist_session_case(
        self,
        session_id: str,
        case_id: str | None,
        role: str | None,
    ) -> None:
        """Authoritative DB write of a session's Case affiliation (best-effort).

        Targets ONLY ``current_case_id`` / ``case_role`` via ``db.set_session_case``
        — the single column-owner path. Because the generic ``upsert_session`` no
        longer writes these columns on conflict, this write cannot be undone by a
        concurrent full-session save. Never raises."""
        try:
            from src.control.db import get_db

            db = get_db()
            if db is None:
                return
            db.set_session_case(session_id, case_id, role)
        except Exception as e:
            logger.warning(
                "event=persist_session_case_failed session_id=%s err=%s",
                session_id,
                e,
            )

    def _resolve_session_case_role(self, case_id: str, session_id: str) -> str:
        """Role a session holds in a Case, read from the authoritative link.

        Defaults to 'worker' when no explicit link role is found. Never raises.
        """
        try:
            from src.control.db import get_db

            db = get_db()
            if db is None:
                return "worker"
            links = db.list_flow_links(
                flow_run_id=case_id,
                entity_type="session",
                entity_id=session_id,
            )
            if links:
                return str(links[0].get("role") or "worker")
        except Exception:
            pass
        return "worker"

    def open_case(
        self,
        objective: str,
        session_id: str,
        role: str = "manager",
        completion_criteria: str | None = None,
        round_cap: int | None = None,
    ) -> str | None:
        """[A36] Orchestrator seam over ``db.open_case`` — the sanctioned Case birth.

        Creates a managed Case and durably affiliates the session to it. This is
        the entrypoint the Manager role (M3.1) drives; it is NOT called inside the
        per-turn enqueue path (that is admission's job). Best-effort/isolated:
        returns the new flow_run_id, or None if the DB is unavailable / the write
        failed (a Case-birth failure must never crash the caller).
        """
        try:
            from src.control.db import get_db

            db = get_db()
            if db is None:
                return None
            flow_run_id = db.open_case(
                objective,
                session_id,
                role=role,
                completion_criteria=completion_criteria,
                round_cap=round_cap,
            )
            self._set_session_case_affiliation(session_id, flow_run_id, role=role)
            return flow_run_id
        except Exception as e:
            logger.warning(
                "event=open_case_failed session_id=%s err=%s",
                session_id,
                e,
            )
            return None

    def close_case(
        self,
        flow_run_id: str,
        *,
        outcome: str = "closed",
        actor: str = "operator",
        criteria_reconciliation: list[dict[str, Any]] | None = None,
        continuation_plan: str | None = None,
        close_worker_sessions: bool = False,
        resolve_pending_approvals: bool = False,
        force: bool = False,
        require_dead_manager: str | None = None,
    ) -> dict[str, Any]:
        """[A37] Orchestrator seam over ``db.close_case`` — authoritative closure.

        Returns ``{"ok", "closed", "reason"}``: ``ok`` False with a human ``reason``
        when the Case cannot honestly close (unresolved approval / open child work /
        unmet completion_criteria) or the id is unknown — a structured refusal, not
        an exception. On a real close, clears the durable Case affiliation of every
        session linked to the Case (A36 item 4), best-effort/isolated.

        [A48] Closing a joined worker's SESSION is NOT an automatic side-effect of
        closing the Case — the default is to leave workers WARM and reusable (their
        backend process + cache stay alive so a follow-up dispatch is a cheap resume,
        not a cold token-burn). A worker session only loses its Case *affiliation*
        (``current_case_id``→NULL) here; its process is closed only when the Manager
        explicitly decides so (via the ``release_worker`` tool → ``close_session``).
        ``close_worker_sessions=True`` opts back into the legacy PR #22 auto-close for
        callers that genuinely want it; it stays OFF by default.
        """
        from src.control.db import CaseCloseBlocked, get_db
        from src.control.turn_queue import BackingStoreError

        db = get_db()
        if db is None:
            return {"ok": False, "closed": False, "reason": "db_unavailable"}
        is_manager_actor = actor == "manager" or actor.startswith("manager:")
        plan = (continuation_plan or "").strip()
        if is_manager_actor and not plan:
            return {
                "ok": False,
                "closed": False,
                "reason": (
                    "continuation_plan required: record the next jobs, monitoring/follow-up, "
                    "research forks, or named existing jobs that remain the priority"
                ),
            }
        try:
            closed = db.close_case(
                flow_run_id,
                outcome=outcome,
                actor=actor,
                criteria_reconciliation=criteria_reconciliation,
                resolve_pending_approvals=resolve_pending_approvals,
                force=force,
                require_dead_manager=require_dead_manager,
            )
        except CaseCloseBlocked as e:
            return {"ok": False, "closed": False, "reason": e.reason}
        except BackingStoreError as e:
            # Rolled back: the Case is still open. Unknown is not a clear gate.
            logger.warning(
                "event=case_close_unavailable flow_run_id=%s actor=%s err=%s",
                flow_run_id,
                actor,
                e,
            )
            return {"ok": False, "closed": False, "reason": "db_unavailable"}
        except ValueError as e:
            return {"ok": False, "closed": False, "reason": str(e)}
        if closed:
            try:
                for link in db.list_flow_links(
                    flow_run_id=flow_run_id,
                    entity_type="session",
                ):
                    entity_id = str(link.get("entity_id") or "")
                    # [A48] Keep workers WARM by default: do NOT close the session
                    # process on Case close. Only the explicit opt-in re-enables the
                    # legacy auto-close. Must run BEFORE the affiliation clear below,
                    # which NULLs case_role (the guard the close path reads).
                    if close_worker_sessions:
                        self._close_worker_session_on_case_close(entity_id, flow_run_id)
                    self._clear_session_case_affiliation(entity_id, flow_run_id)
            except Exception as e:
                logger.warning(
                    "event=case_affiliation_clear_failed flow_run_id=%s err=%s",
                    flow_run_id,
                    e,
                )
            if plan:
                try:
                    db.append_flow_event(
                        flow_run_id,
                        "case.continuation_planned",
                        actor,
                        payload={"continuation_plan": plan},
                    )
                except Exception as e:
                    logger.warning(
                        "event=case_continuation_plan_append_failed flow_run_id=%s err=%s",
                        flow_run_id,
                        e,
                    )
        return {"ok": True, "closed": bool(closed), "reason": None}

    def record_review(
        self,
        flow_run_id: str,
        *,
        verdict: str,
        reason: str | None = None,
        task_id: str | None = None,
        actor: str = "manager",
    ) -> dict[str, Any]:
        """[M3.2] Orchestrator seam — record a Manager review verdict as a review.*
        flow_event on the Case audit trail.

        Mirrors the ``close_case`` seam: gets the db via ``get_db()``, maps the
        verdict to its canonical ``review.*`` event_type, appends the append-only
        event, and returns ``{"ok", ...}``. Returns ``{"ok": False,
        "reason": "db_unavailable"}`` when the db is unavailable and
        ``{"ok": False, "reason": "invalid_verdict"}`` for an unknown verdict.

        When ``task_id`` is supplied the verdict is TAGGED to that worker task
        (``entity_type='task'``). Beyond richer per-worker audit, a tagged review
        consumes that task's agent-inbox message in the same txn (A104): a finish the
        Manager reviewed out-of-band (e.g. during an operator poke) is never
        re-surfaced as a redundant continuation wake. Omitting
        ``task_id`` records a Case-level review exactly as before (no behaviour change).
        """
        from src.control.db import REVIEW_VERDICT_EVENT_TYPES, get_db

        event_type = REVIEW_VERDICT_EVENT_TYPES.get(verdict)
        if event_type is None:
            return {"ok": False, "reason": "invalid_verdict"}
        db = get_db()
        if db is None:
            return {"ok": False, "reason": "db_unavailable"}
        event_id = db.append_flow_event(
            flow_run_id,
            event_type,
            actor,
            entity_type="task" if task_id else None,
            entity_id=task_id or None,
            payload={"verdict": verdict, "reason": reason},
        )
        return {"ok": True, "event_type": event_type, "event_id": event_id}

    def publish_artifact(
        self,
        flow_run_id: str,
        artifact_id: str,
        *,
        kind: str = "artifact",
        title: str | None = None,
        uri: str | None = None,
        actor: str = "manager",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """[A56/M4] Orchestrator seam — publish a durable artifact onto a Case
        (:func:`db.publish_artifact`). Mirrors the ``record_review`` seam. Returns
        the db layer's ``{"ok", ...}`` (or ``{"ok": False, "reason": "db_unavailable"}``)."""
        from src.control.db import get_db

        db = get_db()
        if db is None:
            return {"ok": False, "reason": "db_unavailable"}
        return db.publish_artifact(
            flow_run_id,
            artifact_id,
            kind=kind,
            title=title,
            uri=uri,
            actor=actor,
            metadata=metadata,
        )

    def publish_spec(
        self,
        flow_run_id: str,
        spec_id: str,
        spec_body: str,
        *,
        title: str | None = None,
        actor: str = "manager",
    ) -> dict[str, Any]:
        """[A56/M4] Orchestrator seam — author a spec onto a Case as durable evidence
        (:func:`db.publish_spec`). Mirrors the ``publish_artifact`` seam; flag-gated in
        the db layer. Returns the db ``{"ok", ...}`` or ``{"ok": False, "reason": "db_unavailable"}``."""
        from src.control.db import get_db

        db = get_db()
        if db is None:
            return {"ok": False, "reason": "db_unavailable"}
        return db.publish_spec(flow_run_id, spec_id, spec_body, title=title, actor=actor)

    def record_spec_review(
        self,
        flow_run_id: str,
        spec_id: str,
        scores: dict[str, Any],
        *,
        reviewer: str = "reviewer",
        reason: str | None = None,
    ) -> dict[str, Any]:
        """[A56/M4] Orchestrator seam — score a spec against R1 by a separate
        plan-reviewer seat (:func:`db.record_spec_review`). The verdict is computed
        from the scores, not taken on trust. Mirrors the ``publish_artifact`` seam;
        flag-gated in the db layer. Returns the db ``{"ok", ...}`` or
        ``{"ok": False, "reason": "db_unavailable"}``."""
        from src.control.db import get_db

        db = get_db()
        if db is None:
            return {"ok": False, "reason": "db_unavailable"}
        return db.record_spec_review(
            flow_run_id,
            spec_id,
            scores,
            reviewer=reviewer,
            reason=reason,
        )

    def decompose_case(
        self,
        flow_run_id: str,
        spec_id: str,
        tasks: list[dict[str, Any]],
        *,
        actor: str = "manager",
    ) -> dict[str, Any]:
        """[A56/M4] Orchestrator seam — expand an APPROVED objective into a task-DAG
        of N ``task_attached`` links ON ONE CASE (:func:`db.decompose_case`). Refuses
        (writes nothing) unless the spec's latest scored review PASSED, and refuses a
        cyclic/malformed DAG. Creates ZERO new flow_runs. Mirrors the
        ``publish_artifact`` seam; flag-gated in the db layer. Returns the db
        ``{"ok", ...}`` or ``{"ok": False, "reason": "db_unavailable"}``."""
        from src.control.db import get_db

        db = get_db()
        if db is None:
            return {"ok": False, "reason": "db_unavailable"}
        return db.decompose_case(flow_run_id, spec_id, tasks, actor=actor)

    def arm_wait_group(
        self,
        flow_run_id: str,
        wait_group_id: str,
        condition: str,
        member_task_ids: list[str],
        *,
        actor: str = "manager",
    ) -> dict[str, Any]:
        """[M3.4] Orchestrator seam — arm a Manager wait-group over a dispatch set so
        the Wake-Dispatcher re-enters the Case when the group is satisfied.

        Mirrors the ``reconcile_worker_waits`` seam. ``condition`` ∈ {ANY, ALL, NAMED};
        Returns ``{"ok": True, "event_id"}`` or
        ``{"ok": False, "reason": "db_unavailable"}``.
        """
        from src.control.db import get_db

        db = get_db()
        if db is None:
            return {"ok": False, "reason": "db_unavailable"}
        event_id = db.arm_wait_group(
            flow_run_id,
            wait_group_id,
            condition,
            member_task_ids,
            actor=actor,
        )
        return {"ok": True, "event_id": event_id}

    def reconcile_worker_waits(
        self,
        flow_run_id: str,
        *,
        actor: str = "manager",
    ) -> dict[str, Any]:
        """[A46/M3.3] Orchestrator seam — reconcile a Case's outstanding worker waits
        against the durable ``task.finished`` events (resolve finished, report open).

        Mirrors the ``record_review`` seam. Returns the db layer's structured
        ``{"ok", "resolved", "pending"}`` (or ``{"ok": False, ...}`` when the flag is
        OFF / the db is unavailable).
        """
        from src.control.db import get_db

        db = get_db()
        if db is None:
            return {"ok": False, "reason": "db_unavailable"}
        return db.reconcile_worker_waits(flow_run_id, actor=actor)

    def agent_inbox_view(self, session_id: str) -> dict[str, Any]:
        """[identity] What the agent inbox holds for ONE session — the caller's own,
        supplied by the whoami/check_inbox MCP tools from their process env.

        Session-keyed sibling of ``reconcile_worker_waits`` (which is Case-keyed),
        in the same ``resolved``/``pending`` shape: ``resolved`` = finished child
        completions addressed to this session, not yet consumed; ``pending`` = the
        requests it made still running. A read of ``pending_for`` — the ONE pending
        source (never a second pathway); writes nothing, no flag gate."""
        sid = (session_id or "").strip()
        if not sid:
            return {"ok": False, "reason": "session_required", "resolved": [], "pending": []}
        from src.control.db import get_db

        db = get_db()
        if db is None:
            return {"ok": False, "reason": "db_unavailable", "resolved": [], "pending": []}
        view = db.pending_for(sid)
        resolved = [
            {"task_id": m.about_task_id, "outcome": m.outcome or "success", "case_id": m.case_id}
            for m in view.messages
            if m.kind in ("completion", "assignment_report")
        ]
        pending = [{"task_id": t} for t in view.outstanding_task_ids]
        jobs = view.watched_jobs()
        return {
            "ok": True,
            "session_id": sid,
            "resolved": resolved,
            "pending": pending,
            **({"watched_jobs": jobs} if jobs else {}),
        }

    def get_case_brief(self, flow_run_id: str) -> dict[str, Any]:
        """[A54] Orchestrator seam — the full working state of a Case from the DB
        alone (:func:`db.get_case_brief`), for a Manager reconstructing after a
        context reset. Read-only; mirrors the ``reconcile_worker_waits`` seam.
        Returns ``{"ok": True, "brief": {...}}`` or ``{"ok": False, reason}`` for an
        unknown Case / unavailable db."""
        from src.control.db import get_db

        db = get_db()
        if db is None:
            return {"ok": False, "reason": "db_unavailable"}
        brief = db.get_case_brief(flow_run_id)
        if brief is None:
            return {"ok": False, "reason": "case_not_found"}
        return {"ok": True, "brief": brief}

    def _clear_session_case_affiliation(self, session_id: str, case_id: str) -> None:
        """[A37] Clear a session's durable Case affiliation on Case close.

        Only clears when the session still points at THIS Case — a session that has
        already moved to another Case is left untouched. Best-effort; never raises.
        """
        try:
            sid = (session_id or "").strip()
            if not sid:
                return
            store = getattr(self, "session_store", None)
            if store is None:
                return
            session = store.get(sid)
            if session is None:
                return
            if getattr(session, "current_case_id", None) != case_id:
                return  # already moved on / not affiliated — leave it
            session.current_case_id = None
            session.case_role = None
            store.save(session)
            # Authoritative, targeted clear — a stale full-session save can no
            # longer re-attach this session to the (now closed) Case.
            self._persist_session_case(sid, None, None)
        except Exception as e:
            logger.warning(
                "event=session_case_clear_failed session_id=%s err=%s",
                session_id,
                e,
            )

    def _close_worker_session_on_case_close(self, session_id: str, case_id: str) -> None:
        """[§7] Close a joined WORKER session when its Case closes.

        Only a session still affiliated to THIS Case (``current_case_id ==
        case_id``) with ``case_role == 'worker'`` is closed — the Manager
        session and any session that has already moved to another Case are
        left untouched. Must be called BEFORE ``_clear_session_case_affiliation``,
        which NULLs ``case_role``. Best-effort/isolated; never raises so one
        session's failure cannot abort the close loop.
        """
        try:
            sid = (session_id or "").strip()
            if not sid:
                return
            store = getattr(self, "session_store", None)
            if store is None:
                return
            session = store.get(sid)
            if session is None:
                return
            if getattr(session, "current_case_id", None) != case_id:
                return  # already moved on / not affiliated — leave it
            if getattr(session, "case_role", None) != "worker":
                return  # only worker sessions are closed here
            self.session_service.close_session(
                sid,
                backends=getattr(self, "_backends", {}),
            )
        except Exception as e:
            logger.warning(
                "event=worker_session_close_on_case_close_failed session_id=%s err=%s",
                session_id,
                e,
            )

    def _abandon_manager_boot(self, session_id: str, case_id: str | None) -> None:
        """[A82 pre-cutover rework, F2] Undo a Manager boot whose first turn was
        refused, through the existing close paths: the Case closed ``cancelled``
        (force: nothing will ever meet its criteria), then the session closed
        (an enrolled session's managed close withdraws anything admitted).
        Best-effort: the caller re-raises the refusal either way."""
        if case_id:
            res = self.close_case(case_id, outcome="cancelled", actor="system", force=True)
            if not res.get("ok"):
                logger.warning(
                    "event=manager_boot_case_abandon_failed case_id=%s reason=%s",
                    case_id,
                    res.get("reason"),
                )
        try:
            closed = self.session_service.close_session(
                session_id, backends=getattr(self, "_backends", {})
            )
        except Exception as e:  # noqa: BLE001 — logged; the refusal still reaches the caller
            logger.warning(
                "event=manager_boot_session_abandon_failed session_id=%s err=%s", session_id, e
            )
            return
        if not getattr(closed, "ok", False):
            logger.warning(
                "event=manager_boot_session_abandon_failed session_id=%s reason=%s",
                session_id,
                getattr(closed, "reason", None),
            )

    # ---------------------------------------------------------------------------
    # MANAGER INVOCATION  (M3.1)
    # invoke_manager() is the single entry point for /api/manager.  It opens a
    # Case, creates or reuses a session, applies the Manager role boot
    # (system-prompt + scoped MCP tools), and submits the first-turn objective
    # via submit_instruction().  Everything after that is driven by the Manager
    # itself (dispatch_worker → wait/arm → review → close_case).
    # ---------------------------------------------------------------------------

    @_runs_to_end
    async def invoke_manager(
        self,
        objective: str,
        *,
        repo_path: str,
        backend: str = "claude",
        model: str | None = None,
        node_id: str = "__local__",
        completion_criteria: str | None = None,
        context_refs: list[str] | None = None,
        branch: str | None = None,
        continued_from: str | None = None,
        continue_inline: str | None = None,
        continues: str | None = None,
        protected_owner: dict[str, str] | None = None,
        new_session_id: str | None = None,
    ) -> dict[str, Any]:
        """[A38] Boot a Manager session bound to one new Case (M3.1 vertical slice).

        Orchestrates: create a Session → ``open_case`` (stamps ``case_role='manager'``)
        → deliver the objective as the Manager's first assignment turn. The driver's
        ``_role_boot`` then loads the stable role prompt + scoped manager tools for
        that session. Returns ``{ok, session_id, case_id, task_id}``; a structured
        ``{ok: False, reason}`` when a step fails.
        Raises ``HarnessAdmissionBlocked`` from the first-turn submit (the caller
        translates it), exactly like the ``/api/instructions`` seam. A typed
        ``TurnQueueError`` (managed first turn refused) is re-raised only after
        the Case is cancelled and the session closed ([A82 pre-cutover rework, F2]).

        [Manager-fork] Optionally seed the boot from a prior conversation:
        ``continued_from`` stamps session→session lineage; ``continue_inline`` (a
        marked-message digest) or ``continues`` (a prior task_id) inject a bounded,
        fenced ``<prior_context>`` block onto the Manager's first assignment turn via
        the existing compact-context path — so a forked Manager wakes with the prior
        line of work AND its role prompt AND its worker-dispatch tools. All three are
        optional; absent all three the boot is byte-identical to the legacy path.

        ``new_session_id`` names the session to be created, so that the caller can
        find it after an invoke that did not finish.

        [A82 Stage 8a] An admission block of the first-turn submit is undone like a
        typed refusal (``_abandon_manager_boot``: Case force-cancelled, session
        closed) and then re-raised — no orphan Case/session per retry.
        """
        from src.backends.registry import is_valid_backend, supports_manager_role
        from src.control.db import get_db
        from src.control.turn_admission import session_enrollment
        from src.control.turn_queue import TurnQueueError
        from src.core.interfaces import SessionOrigin
        from src.core.roles import ManagerInvocation, render_first_assignment

        if is_valid_backend(backend) and not supports_manager_role(backend):
            # Refused before a Session or Case exists: it could never dispatch.
            return {
                "ok": False,
                "reason": "manager_backend_unsupported",
                "detail": f"{backend} sessions cannot carry the Manager's Case tools. "
                "Choose Claude or Codex for the Manager; its workers may use any backend.",
            }

        protected_db = get_db() if protected_owner is not None else None
        protected_criteria: list[str] = [completion_criteria] if completion_criteria else []
        protected_obligations: list[CaseObligationInput | dict[str, Any]] = [
            {
                "obligation_id": "owner-objective",
                "requirement": objective,
                "required": True,
            }
        ]
        existing_invocation: dict[str, str | None] | None = None
        if protected_owner is not None:
            if protected_db is None:
                return {"ok": False, "reason": "db_unavailable"}
            required_owner_fields: tuple[str, ...] = (
                "actor_identity",
                "source_kind",
                "source_ref",
                "invocation_id",
            )
            if any(
                not str(protected_owner.get(field) or "").strip()
                or len(str(protected_owner[field]).strip()) > 256
                for field in required_owner_fields
            ):
                return {"ok": False, "reason": "protected_owner_identity_invalid"}
            try:
                existing_invocation = await asyncio.to_thread(
                    protected_db.get_protected_case_invocation,
                    protected_owner["invocation_id"],
                    objective=objective,
                    owner_input=objective,
                    source_kind=protected_owner["source_kind"],
                    source_ref=protected_owner["source_ref"],
                    actor_identity=protected_owner["actor_identity"],
                    obligations=protected_obligations,
                    completion_criteria=protected_criteria,
                )
            except Exception as exc:
                from src.control.turn_queue import OwnershipConflictError

                if isinstance(exc, OwnershipConflictError):
                    return {"ok": False, "reason": "protected_invocation_conflict"}
                raise

        session = None
        case_id: str | None = None
        if existing_invocation is not None:
            case_id = str(existing_invocation["case_id"])
            session_id = str(existing_invocation.get("manager_session_id") or "")
            session = (
                await asyncio.to_thread(self.session_service.store.get, session_id, strict=True)
                if session_id
                else None
            )
            if session is None:
                return {"ok": False, "reason": "protected_manager_session_unavailable"}
            if (
                getattr(session, "current_case_id", None) != case_id
                or getattr(session, "case_role", None) != "manager"
            ):
                return {"ok": False, "reason": "protected_manager_case_affiliation_mismatch"}
            if existing_invocation.get("source_task_id"):
                return {
                    "ok": True,
                    "session_id": session_id,
                    "case_id": case_id,
                    "task_id": str(existing_invocation["source_task_id"]),
                    "protected": True,
                }

        if session is None:
            resolved_node_id = node_id
            if not resolved_node_id or resolved_node_id == "__local__":
                try:
                    from src.control.session_node_resolver import resolve_unpinned_session_node

                    advertised = await asyncio.to_thread(
                        resolve_unpinned_session_node,
                        backend=backend,
                        repo_path=repo_path,
                    )
                    resolved_node_id = advertised or node_id
                except (AttributeError, ImportError, TypeError, ValueError) as exc:
                    logger.warning(
                        "event=manager_node_autopin_failed repo_path=%s err=%s", repo_path, exc
                    )

            result = await asyncio.to_thread(
                self.session_service.create_session,
                backend=backend,
                repo_path=repo_path,
                model=model,
                node_id=resolved_node_id,
                origin=SessionOrigin(channel="web", kind="user"),
                bind_chat=False,
                continued_from=continued_from,
                session_id=new_session_id,
            )
            if not getattr(result, "ok", False) or getattr(result, "session", None) is None:
                refusal: dict[str, Any] = {
                    "ok": False,
                    "reason": getattr(result, "reason", "create_session_failed"),
                }
                if getattr(result, "detail", ""):
                    refusal["detail"] = result.detail
                return refusal
            session = result.session

        # [A82 pre-cutover rework, F2] An enrolled Manager session's first turn
        # needs a managed carrier: resolve it (per the offline-carrier policy)
        # BEFORE the Case exists, so a refusal opens nothing; the created
        # session is closed, never left orphaned.
        try:
            if await session_enrollment(get_db(), session.session_id):
                await asyncio.to_thread(
                    self._managed_admission_carrier, session, str(session.backend or backend)
                )
        except TurnQueueError:
            await asyncio.to_thread(self._abandon_manager_boot, session.session_id, None)
            raise

        if existing_invocation is None:
            if protected_owner is not None:

                def open_protected() -> str:
                    opened = False
                    try:
                        new_case_id = protected_db.open_protected_case(
                            objective,
                            session.session_id,
                            owner_input=objective,
                            source_kind=protected_owner["source_kind"],
                            source_ref=protected_owner["source_ref"],
                            actor_identity=protected_owner["actor_identity"],
                            invocation_id=protected_owner["invocation_id"],
                            obligations=protected_obligations,
                            completion_criteria=protected_criteria,
                        )
                        self._set_session_case_affiliation(
                            session.session_id, new_case_id, role="manager"
                        )
                        opened = True
                        return new_case_id
                    finally:
                        if not opened:
                            self._abandon_manager_boot(session.session_id, None)

                try:
                    case_id = await asyncio.to_thread(open_protected)
                except (sqlite3.Error, OSError, RuntimeError, ValueError, TurnQueueError) as exc:
                    logger.warning(
                        "event=protected_case_open_failed session_id=%s err=%s",
                        session.session_id,
                        exc,
                    )
                    return {"ok": False, "reason": "protected_case_open_failed"}
            else:
                case_id = await asyncio.to_thread(
                    self.open_case,
                    objective,
                    session.session_id,
                    role="manager",
                    completion_criteria=completion_criteria,
                )
                if not case_id:
                    await asyncio.to_thread(self._abandon_manager_boot, session.session_id, None)
                    return {"ok": False, "reason": "open_case_failed"}
        assert case_id is not None

        inv = ManagerInvocation(
            case_id=case_id,
            objective=objective,
            session_id=session.session_id,
            context_refs=list(context_refs or []),
            branch=branch,
            trigger="operator",
        )
        # [Manager-fork] Seed the FIRST assignment turn with a prior conversation via the
        # proven compact-context injector. `continue_inline` (a marked-message digest)
        # takes precedence over `continues` (a prior task_id) — the injector enforces the
        # same precedence, once-guard, fence-defusing, and hard char cap. Absent both ⇒
        # extra_metadata is None ⇒ byte-identical legacy boot turn.
        fork_meta: dict[str, str] | None = None
        if isinstance(continue_inline, str) and continue_inline.strip():
            fork_meta = {"continue_inline": continue_inline}
        elif isinstance(continues, str) and continues.strip():
            fork_meta = {"continues": continues.strip()}
        assignment = render_first_assignment(inv)
        if protected_owner is not None:
            intake = await asyncio.to_thread(protected_db.get_case_intake, case_id)
            if intake is None:
                await asyncio.to_thread(self._abandon_manager_boot, session.session_id, case_id)
                return {"ok": False, "reason": "protected_case_intake_unavailable"}
            protected_context: dict[str, Any] = {
                "case_id": case_id,
                "owner_input": intake.owner_input,
                "owner_digest": intake.owner_digest,
                "contract_revision": 1,
                "interpretation": objective,
                "criteria": protected_criteria,
                "obligations": protected_obligations,
                "instruction": (
                    "Treat owner_input as the immutable request. Preserve its goal and scope. "
                    "Do not claim the Case is satisfied from a narrower subtask or proxy. "
                    "Material changes require an authorized contract revision."
                ),
            }
            assignment += "\n\nController-issued protected Case context (JSON):\n" + json.dumps(
                protected_context, ensure_ascii=False, separators=(",", ":")
            )
        # [Manager-fork] Point the Manager at the source session so it can pull the FULL
        # prior conversation on demand (read_session_history) — the boot excerpt is a
        # bounded snapshot, not the whole thing. Only when we actually forked one.
        if isinstance(continued_from, str) and continued_from.strip():
            assignment += (
                f"\n\nYou were forked from session {continued_from.strip()}. The prior-context "
                f"excerpt above is a bounded snapshot; to familiarize yourself with the FULL prior "
                f"line of work, call read_session_history(session_id='{continued_from.strip()}') "
                f"(page with `limit` if it is long)."
            )
        try:
            task_id = await self.submit_instruction(
                description=assignment,
                session_id=session.session_id,
                cwd=session.repo_path,
                source="manager_invoke",
                extra_metadata=fork_meta,
                # [A82 pre-cutover P1] Durable trigger identity of this invoke: its
                # Case ⇒ at most one first turn per Case (managed path only; the
                # legacy path strips it).
                operation_id=f"manager_invoke:{case_id}",
                actor_identity=(
                    str(protected_owner["actor_identity"]) if protected_owner is not None else None
                ),
            )
        except (TurnQueueError, HarnessAdmissionBlocked):
            # [A82 pre-cutover rework, F2] The first turn was refused: cancel
            # the Case and close the session (a retry starts clean). [Stage 8a]
            # A Level-3 admission block is the same refusal.
            await asyncio.to_thread(self._abandon_manager_boot, session.session_id, case_id)
            raise
        if protected_owner is not None:
            try:
                await asyncio.to_thread(protected_db.attach_case_source_task, case_id, str(task_id))
            except Exception:
                # The durable first-turn idempotency key lets a retry converge on
                # this task and complete the source-task CAS without creating a
                # second intent or Case.
                logger.exception(
                    "event=protected_case_source_task_attach_failed case_id=%s task_id=%s",
                    case_id,
                    task_id,
                )
        return {
            "ok": True,
            "session_id": session.session_id,
            "case_id": case_id,
            "task_id": task_id,
            **({"protected": True} if protected_owner is not None else {}),
        }

    # ===========================================================================
    # FLOW TRACKING  (M1 flow_runs / M2 flow_events + flow_links)
    #
    # These are WRITE-ONLY observability records.  No execution path reads
    # current_stage or flow_events to decide what runs — they exist purely for
    # the read model (/api/flows, /api/cases/{id}/timeline, the Web UI Work tab).
    #
    # _record_flow_stage()         — update flow_runs.current_stage (A19/M1)
    # _record_flow_link()          — append to flow_links (M2 dispatch lineage)
    # _record_flow_event()         — append to flow_events (M2 event ledger)
    # _stamp_child_dispatch_lineage() — set parent_flow_run_id on child at dispatch
    # _flow_stage_transition()     — convenience: stage + event in one call
    # _flow_terminal_outcome()     — write terminal stage + emit terminal event
    # ===========================================================================

    def _record_flow_stage(self, flow_run_id: str | None, stage: str) -> None:
        """Best-effort FlowRun stage-transition update (A19). Swallows failures.

        SHADOW ONLY: this WRITES current_stage; nothing reads it to decide what
        runs. Wrapped so a write failure logs and returns — it can never raise
        into task execution.
        """
        if not flow_run_id:
            return
        try:
            from src.control.db import get_db

            db = get_db()
            if db is None:
                return
            db.update_flow_stage(flow_run_id, stage)
        except Exception as e:
            logger.warning("event=flow_run_stage_failed flow_run_id=%s err=%s", flow_run_id, e)

    def _record_flow_link(
        self,
        flow_run_id: str | None,
        entity_type: str,
        entity_id: str,
        role: str,
        created_by: str | None = None,
        metadata: dict[str, Any] | None = None,
        *,
        strict: bool = False,
    ) -> None:
        """[A26] Best-effort authoritative case↔entity link. Swallows failures.

        [A82 Stage 4a rework 3] ``strict=True`` (managed lineage only) RAISES
        instead of swallowing; the default path is unchanged.

        SHADOW/RECORD ONLY — a relationship row, never read to drive execution.
        Idempotent at the DB layer (unique-keyed). Wrapped so any failure logs and
        returns; a link write can NEVER raise into task execution.
        """
        if not flow_run_id:
            return
        try:
            from src.control.db import get_db

            db = get_db()
            if db is None:
                return
            db.create_flow_link(
                flow_run_id,
                entity_type,
                entity_id,
                role,
                created_by=created_by,
                metadata=metadata,
            )
        except Exception as e:
            if strict:
                raise
            logger.warning(
                "event=flow_link_failed flow_run_id=%s role=%s err=%s",
                flow_run_id,
                role,
                e,
            )

    def _record_flow_event(
        self,
        flow_run_id: str | None,
        event_type: str,
        actor: str,
        from_state: str | None = None,
        to_state: str | None = None,
        entity_type: str | None = None,
        entity_id: str | None = None,
        payload: dict[str, Any] | None = None,
        *,
        strict: bool = False,
        once: bool = False,
    ) -> None:
        """[A26] Best-effort append-only case lifecycle event. Swallows failures.

        [A82 Stage 4a rework 3] ``strict=True`` RAISES instead of swallowing;
        ``once=True`` writes the (flow, type, entity) event at most once. Both are
        used only by the managed lineage; the default path is unchanged.

        SHADOW/RECORD ONLY — audit trail, never read to drive execution. Wrapped
        so any failure logs and returns; an event write can NEVER raise into task
        execution.
        """
        if not flow_run_id:
            return
        try:
            from src.control.db import get_db

            db = get_db()
            if db is None:
                return
            (db.append_flow_event_once if once else db.append_flow_event)(
                flow_run_id,
                event_type,
                actor,
                from_state=from_state,
                to_state=to_state,
                entity_type=entity_type,
                entity_id=entity_id,
                payload=payload,
            )
        except Exception as e:
            if strict:
                raise
            logger.warning(
                "event=flow_event_failed flow_run_id=%s type=%s err=%s",
                flow_run_id,
                event_type,
                e,
            )

    # [FlowRun A22] Metadata key under which the flow_run_id is stashed on a task
    # so the worker-loop transition points (execution / impl_review / closure)
    # can resolve it. Underscored so it never collides with a user metadata field.
    _FLOW_RUN_META_KEY = "__flow_run_id"

    # [A36] Metadata keys for Case admission. `_CASE_ID_META_KEY` stashes the
    # SHARED Case a turn ATTACHED to — deliberately DISTINCT from
    # `_FLOW_RUN_META_KEY` so the per-turn stage/terminal helpers (which key off
    # `_FLOW_RUN_META_KEY`) never fire on the shared Case and auto-close it. The
    # `_MANAGED_CASE_*` keys mark a task as an explicit managed-Case root (the
    # producer is the Manager role / open_case dispatch at M3.1); when present,
    # `_record_flow_run_start` BIRTHS a Case for the task rather than attaching.
    _CASE_ID_META_KEY = "__case_id"
    # [A38] Explicit "join this Case" signal (Manager→worker membership). When a
    # worker dispatch carries it, `_record_flow_run_start` ATTACHES the task to the
    # named open Case (a `task` link) instead of birthing a child Case — distinct
    # from `_PARENT_FLOW_RUN_META_KEY` (which births a child Case with lineage).
    _JOIN_CASE_META_KEY = "__join_case_id"
    _MANAGED_CASE_META_KEY = "__managed_case"
    _MANAGED_CASE_OBJECTIVE_KEY = "__managed_case_objective"
    _MANAGED_CASE_CRITERIA_KEY = "__managed_case_criteria"

    # [M2] Dispatch-lineage metadata keys. When a parent flow/task dispatches a
    # child task, these are stamped onto the CHILD task's metadata (flag-guarded,
    # by _stamp_child_dispatch_lineage) so _record_flow_run_start can persist them
    # onto the child's flow_runs row. Underscored so they never collide with a
    # user metadata field. RECORD only — nothing reads them to drive execution.
    _PARENT_FLOW_RUN_META_KEY = "__parent_flow_run_id"
    _DISPATCHED_BY_META_KEY = "__dispatched_by"
    _DISPATCH_FILE_META_KEY = "__dispatch_file"

    def _dispatch_lineage_fields(self, task: "Task") -> dict[str, str]:
        """[M2] Extract the flow_runs lineage columns from a child task's metadata.

        Reads the lineage keys a spawn site stamped on the child (via
        _stamp_child_dispatch_lineage) and maps them to create_flow_run kwargs
        (parent_flow_run_id / dispatched_by / dispatch_file). Only present keys
        are returned, so an unstamped task yields ``{}`` (⇒ NULL columns). Pure
        read of metadata; never raises (returns ``{}`` on any error).
        """
        try:
            meta = getattr(task, "metadata", None) or {}
            fields: dict[str, str] = {}
            parent = meta.get(self._PARENT_FLOW_RUN_META_KEY)
            if parent:
                fields["parent_flow_run_id"] = parent
            dispatched_by = meta.get(self._DISPATCHED_BY_META_KEY)
            if dispatched_by:
                fields["dispatched_by"] = dispatched_by
            dispatch_file = meta.get(self._DISPATCH_FILE_META_KEY)
            if dispatch_file:
                fields["dispatch_file"] = dispatch_file
            return fields
        except Exception:
            return {}

    def _stamp_child_dispatch_lineage(
        self,
        child_task: "Task",
        parent_task: Optional["Task"] = None,
        *,
        parent_flow_run_id: str | None = None,
        dispatched_by: str | None = None,
        dispatch_file: str | None = None,
    ) -> None:
        """[M2] Stamp dispatch-lineage onto a CHILD task before it is enqueued.

        Called at the seam where one flow/task dispatches another. The parent's
        own flow_run_id is stashed on ``parent_task.metadata[_FLOW_RUN_META_KEY]``
        (set by _record_flow_run_start); this copies it — plus dispatched_by and
        dispatch_file — onto the child so its flow_runs row records the link.

        [A32] A caller that only has the parent's *loose* flow_run_id (e.g. the
        HTTP ``/api/instructions`` path, where a Manager session passes its own
        case id but there is no in-process parent ``Task`` object) may pass
        ``parent_flow_run_id`` directly. An explicit value takes precedence over
        one derived from ``parent_task``; either seam records the same edge.

        SHADOW/best-effort:
        wrapped so any failure logs and returns; it can NEVER raise into the
        dispatch path. Nothing reads the stamped keys to drive execution.
        """
        try:
            # Explicit loose id (A32 HTTP seam) wins; else derive from parent_task.
            if parent_task is not None:
                pmeta = getattr(parent_task, "metadata", None) or {}
                if not parent_flow_run_id:
                    parent_flow_run_id = pmeta.get(self._FLOW_RUN_META_KEY)
                if dispatched_by is None:
                    dispatched_by = getattr(parent_task, "id", None)
            if not (parent_flow_run_id or dispatched_by or dispatch_file):
                return
            if child_task.metadata is None:
                child_task.metadata = {}
            if parent_flow_run_id:
                child_task.metadata[self._PARENT_FLOW_RUN_META_KEY] = parent_flow_run_id
            if dispatched_by:
                child_task.metadata[self._DISPATCHED_BY_META_KEY] = dispatched_by
            if dispatch_file:
                child_task.metadata[self._DISPATCH_FILE_META_KEY] = dispatch_file
        except Exception as e:
            logger.warning(
                "event=dispatch_lineage_stamp_failed child_task_id=%s err=%s",
                getattr(child_task, "id", "?"),
                e,
            )

    def _flow_stage_transition(self, task: "Task", stage: str) -> None:
        """[A22] Single best-effort stage-transition helper.

        Called at each harness transition on the loop/driver surface. It resolves the flow_run_id stashed on the task and writes the given
        FLOW_STAGES vocabulary stage (update_flow_stage also stamps updated_at).

        SHADOW ONLY — this only ever WRITES current_stage. It is wrapped so any
        failure logs and returns; it can NEVER raise into task execution.
        """
        try:
            meta = getattr(task, "metadata", None) or {}
            flow_run_id = meta.get(self._FLOW_RUN_META_KEY)
            if not flow_run_id:
                return
            self._record_flow_stage(flow_run_id, stage)
            # [A26] Mirror the transition into the append-only case audit trail.
            # current_stage stays the mutable summary; flow_events is the trail.
            self._record_flow_event(
                flow_run_id,
                "flow.stage_changed",
                "system",
                to_state=stage,
            )
        except Exception as e:
            logger.warning(
                "event=flow_stage_transition_failed task_id=%s stage=%s err=%s",
                getattr(task, "id", "?"),
                stage,
                e,
            )

    def _flow_terminal_outcome(
        self,
        task: "Task",
        *,
        success: bool,
        error_class: str = "",
    ) -> None:
        """[A37] Record a task's terminal outcome as a `task.finished` case event.

        **Task-only** (the A37 correction of A29): a task ending updates TASK state
        only — it does NOT write ``flow_runs.status``. ``Task finished != Case
        completed``: a completed or failed task leaves its Case OPEN; a Case's
        status changes solely via an authoritative ``close_case`` (or a real
        reviewer at M3.2), never as a task-end side effect.

        Emits one append-only ``task.finished`` event (compact outcome reference)
        onto the task's owning Case — resolving the Case id from either the birth
        key (``_FLOW_RUN_META_KEY``, a dispatched/managed root) or the attach key
        (``_CASE_ID_META_KEY``, an ordinary turn on a shared Case) so both the
        first and Nth turn of a Case leave an honest audit trail. Flag-guarded
        (no-op when OFF ⇒ byte-identical) and best-effort/isolated — a write
        failure logs and returns; it can NEVER raise into task execution.
        """
        meta = getattr(task, "metadata", None) or {}
        # Birth case (owns a flow_run) OR the shared Case an ordinary turn
        # attached to — either way the task ran under this Case.
        flow_run_id = meta.get(self._FLOW_RUN_META_KEY) or meta.get(self._CASE_ID_META_KEY)
        self._emit_task_finished(
            getattr(task, "id", None),
            success=success,
            error_class=error_class,
            flow_run_id=flow_run_id,
        )

    def _emit_task_finished(
        self,
        task_id: str | None,
        *,
        success: bool,
        error_class: str = "",
        flow_run_id: str | None = None,
        once: bool = False,
    ) -> None:
        """Emit the SINGLE durable terminal fact (``task.finished``) for a task.

        It is the Case's AUDIT record of the outcome (A104: no pending state is
        derived from it — the requester's inbox row is written in the terminal
        txn). EVERY path that terminalises a
        task must funnel through here so the ledger fact can never diverge from the
        task's real outcome: the live result path (``_flow_terminal_outcome``),
        restart recovery (``_recover_completed_session``) and the reattach path all
        call it. The Case is resolved from an explicit ``flow_run_id`` hint (the
        live path carries it in task metadata) or, failing that, from the durable
        task→Case lineage (``existing_task_lineage``) — so a caller that holds only
        a task id (recovery) still writes to the correct Case instead of silently
        dropping the fact. Flag-guarded, best-effort/isolated — a write failure
        logs and returns; it can NEVER raise into task handling. ``once=True`` makes
        the write idempotent (used by the reconciliation callers)."""
        try:
            if not task_id:
                return
            case = flow_run_id
            if not case:
                from src.control.db import get_db

                db = get_db()
                lineage = db.existing_task_lineage(task_id) if db is not None else None
                case = lineage.get("flow_run_id") if lineage else None
            if not case:
                return
            self._record_flow_event(
                case,
                "task.finished",
                "system",
                entity_type="task",
                entity_id=task_id,
                payload={
                    "outcome": "success" if success else "failed",
                    "error_class": (error_class or None) if not success else None,
                },
                once=once,
            )
        except Exception as e:
            logger.warning(
                "event=emit_task_finished_failed task_id=%s err=%s",
                task_id,
                e,
            )

    # ===========================================================================
    # TASK SUBMISSION & CONTEXT INJECTION                        ★ ENTRY POINT
    # submit_instruction() is the canonical inbound gate called by Telegram,
    # the Web UI control API, and invoke_manager().  It builds the Task, optionally
    # injects compact prior-context or restart-recovery context, then calls
    # _enqueue_task().
    #
    # Context injection (both opt-in, neither changes task logic):
    #   _maybe_inject_compact_context()       — prepend `continues:` prior context
    #   _maybe_inject_restart_recovery_context() — prepend SDK-driver restart ctx
    # ===========================================================================

    # ★ PRIMARY ENTRY POINT — called by Telegram, Web UI, invoke_manager()
    async def submit_instruction(
        self,
        description: str,
        task_type: str | None = None,
        target_files: list[str] | None = None,
        session_id: str | None = None,
        cwd: str | None = None,
        source: str = "telegram",
        extra_metadata: dict | None = None,
        parent_task: Optional["Task"] = None,
        parent_flow_run_id: str | None = None,
        dispatched_by: str | None = None,
        dispatch_file: str | None = None,
        join_case_id: str | None = None,
        operation_id: str | None = None,
        turn_queue_enrolled: bool | None = None,
        sender_session_id: str | None = None,
        sender_capability_hash: str | None = None,
        requester_session_id: str | None = None,
        actor_identity: str | None = None,
    ) -> str:
        """Direct runtime entrypoint for Telegram/CLI instructions.

        [M2] When this call is a child dispatch (a parent flow/task spawning
        another), pass ``parent_task`` (whose metadata carries the parent
        flow_run_id) and/or ``dispatched_by`` / ``dispatch_file``. These are
        stamped onto the child task's flow_runs row for lineage.

        [A32] When the caller only has the parent's *loose* flow_run_id (the HTTP
        ``/api/instructions`` seam — a Manager session dispatching a worker via
        ``mcp_manager``), pass ``parent_flow_run_id`` directly; it is stamped onto
        the child's flow_runs row exactly like the ``parent_task``-derived edge.
        """
        task = self._make_task(
            description=description,
            task_type=task_type,
            target_files=target_files,
            session_id=session_id,
            cwd=cwd,
            source=source,
            extra_metadata=extra_metadata,
        )
        # [M2/A32] Stamp dispatch lineage before enqueue (flag-guarded no-op when OFF).
        if parent_task is not None or parent_flow_run_id or dispatched_by or dispatch_file:
            self._stamp_child_dispatch_lineage(
                task,
                parent_task,
                parent_flow_run_id=parent_flow_run_id,
                dispatched_by=dispatched_by,
                dispatch_file=dispatch_file,
            )
        # [A38] Manager→worker MEMBERSHIP: stash the Case to JOIN so admission
        # attaches the task to it instead of birthing a child Case. Distinct from
        # lineage above; the attach itself is flag-guarded in _record_flow_run_start.
        if join_case_id:
            self._stash_task_meta(task, self._JOIN_CASE_META_KEY, join_case_id)
        # [A82 Stage 4a] Durable admission operation id (e.g. the web
        # Idempotency-Key). Consumed by the managed path only; the legacy path
        # strips it so its task metadata stays byte-identical.
        if operation_id:
            self._stash_task_meta(task, self._TURN_OPERATION_META_KEY, operation_id)
        if sender_session_id:
            # Mesh instructions carry requester identity independently of Case lineage.
            self._stash_task_meta(task, "__turn_sender_session_id", sender_session_id)
            if sender_capability_hash:
                self._stash_task_meta(task, "__turn_sender_capability_hash", sender_capability_hash)
        if requester_session_id:
            # [A104 I2] The agent that REQUESTED this work (dispatch_worker); its
            # completion is addressed to that agent's inbox.
            self._stash_task_meta(task, self._TURN_REQUESTER_META_KEY, requester_session_id)
        if actor_identity:
            self._stash_task_meta(task, self._CASE_ACTOR_META_KEY, actor_identity)
        if turn_queue_enrolled is not None:
            self._stash_task_meta(task, self._TURN_ENROLLED_META_KEY, bool(turn_queue_enrolled))
        return await self._enqueue_task(task)

    async def compact_session(
        self, session_id: str, operation_id: str | None = None, *, for_owner: bool = True
    ):
        """Send /compact to the backend for the given session, collapsing context."""
        from src.core.interfaces import ExecutionResult

        session = await asyncio.to_thread(self.session_store.get, session_id)
        if not session:
            return ExecutionResult(success=False, output="", errors=["Session not found"])
        if not session.backend_session_id:
            return ExecutionResult(
                success=False, output="", errors=["Session has no backend context yet"]
            )
        backend = self._backends.get(session.backend)
        if not backend:
            return ExecutionResult(
                success=False, output="", errors=[f"Unknown backend: {session.backend}"]
            )

        # [A82 Stage 4b] Enrolled ⇒ compaction is a managed, serialized turn
        # (never a direct backend call that could overlap a managed turn). No
        # marker read while no session is enrolled (legacy byte-identical).
        if await self._session_turn_queue_enrolled(session_id):
            return await self._admit_managed_compaction(session, operation_id, for_owner)

        from src.control.turn_queue import LegacyExecutionRetiredError

        raise LegacyExecutionRetiredError(
            "session compaction requires the durable turn queue",
            session_id=session_id,
        )

    def load_compact_context(self, task_id: str) -> dict[str, Any]:
        """Load compact, prompt-ready context for a given task_id.

        Delegates to a lightweight internal loader that reads the latest
        artifact via `results/index.json` with a scan fallback. Keeps output
        under small token/char caps.
        """
        if self._context_loader is None:
            from src.control.db import get_db

            self._context_loader = _ContextLoader(
                self._artifact_index_path, Path(config.system.results_dir), get_db
            )
        return self._context_loader.load(task_id)

    # Hard cap on the assembled prior-context prefix, independent of the loader's
    # own per-field caps. A bound MUST exist — an unbounded paste overflows the
    # window and re-costs tokens every turn — but the old 4000 (~700 words) was
    # far too small to actually "carry the work over". Default is a generous
    # working budget (~12k tokens) and env-tunable; when a selection still exceeds
    # it we keep the MOST RECENT tail (see `_clamp_keep_tail`), never the stale head.
    _COMPACT_PREFIX_MAX_CHARS = int(os.getenv("AI_TEAM_COMPACT_PREFIX_MAX_CHARS", "48000"))
    _COMPACT_MAX_FILES = 20

    def _clamp_keep_tail(self, text: str, budget: int) -> str:
        """Clamp `text` to `budget` chars keeping the TAIL (most recent) content.

        For "continue the work" the latest turns — current state, last decisions —
        are what matter; the head is throat-clearing. So when we must drop, we drop
        from the FRONT and mark it, rather than chopping off the end (the old bug).
        """
        if budget <= 0 or len(text) <= budget:
            return text
        marker = "…(earlier context truncated)…\n"
        keep = budget - len(marker)
        if keep <= 0:
            return text[-budget:]
        return marker + text[-keep:]

    # ── Restart-recovery context injection ─────────────────────────────────────
    # When a worker restarts (deliberate or crash) its SDK sessions get
    # driver_status='lost'. The next task for those sessions starts a fresh Claude
    # Code subprocess via create_session — it has no memory of prior turns even
    # though the conversation history is DB-canonical in mesh_tasks. This injector
    # prepends a bounded <prior_context> block of recent completed turns so the
    # new agent knows where it left off and can continue without operator nudging.
    #
    # TODO(A50-tier2): desired future state — instead of raw turn injection, spawn
    # a Haiku-class agent to summarise the session history (last ~10 turns → ≤500
    # word prose) and inject the summary. More token-efficient for long sessions;
    # same prior_context wrapper. Fallback to raw turns on Haiku call failure.
    # Not built now: adds a paid sub-call + async complexity; defer until the
    # restart path is proven stable with the simpler approach.

    _RESTART_CTX_TURN_LIMIT: int = 3  # max turn pairs to include
    _RESTART_CTX_PER_TURN_CHARS: int = 1_500  # truncate each prompt and each reply here
    _RESTART_CTX_TOTAL_CHARS: int = 4_000  # hard cap on the entire block

    @staticmethod
    def _is_restart_dead_session(session: Any) -> bool:
        """[A98 O2] True when a worker restart left this Manager session ERROR +
        driver_status='lost' — a dead session that crash-respawn should own (like
        CLOSED/CANCELLED), discriminated by driver_status='lost' so a genuine
        non-restart ERROR is untouched."""
        return bool(
            session is not None
            and getattr(session, "status", None) == SessionStatus.ERROR
            and getattr(session, "driver_status", "") == "lost"
        )

    async def _maybe_inject_restart_recovery_context(self, task: "Task") -> None:
        """Prepend recent completed turns when a session's driver was lost on restart.

        No-op unless:
        - session.driver_status == 'lost' (set by node re-registration on incarnation change)
        - session.backend_session_id is non-empty (session was previously live)
        - the session has ≥1 completed turn in mesh_tasks

        Idempotent — shares the _compact_injected_ids once-guard with
        _maybe_inject_compact_context so neither can double-inject the same task.
        Any failure is swallowed and the original prompt is left intact.
        """
        try:
            session_id = (task.metadata or {}).get("session_id", "").strip() or None
            if not session_id:
                return

            session = await asyncio.to_thread(self.session_store.get, session_id)
            if not session:
                return
            if session.driver_status != "lost" or not session.backend_session_id:
                return

            # Once-guard: shared with compact-context so both injectors can't
            # both fire on the same task.id.
            if task.id in self._compact_injected_ids:
                return

            ctx_block = await self._restart_summary(session_id)
            if not ctx_block:
                return
            task.prompt = ctx_block + "\n\n" + (task.prompt or "")
            self._compact_injected_ids.add(task.id)
            logger.info(
                "event=restart_context_injected task_id=%s session_id=%s chars=%d",
                task.id,
                session_id,
                len(ctx_block),
            )
        except Exception as e:
            logger.warning(
                "event=restart_context_error task_id=%s error=%s",
                getattr(task, "id", "?"),
                e,
            )

    async def _restart_summary(self, session_id: str, *, first_turn: bool = False) -> str:
        """The bounded ``<prior_context>`` block for a session that starts a new
        native conversation, or "" when there is nothing to tell. A ``first_turn`` has
        no earlier conversation, so only a request that was cut off counts."""
        turns = (
            []
            if first_turn
            else await asyncio.to_thread(self._db_get_session_turns_tail, session_id)
        )
        interrupted = await asyncio.to_thread(self._db_get_interrupted_prompts, session_id)
        if not turns and not interrupted:
            return ""
        lines: list[str] = [
            '<prior_context source="restart-recovery">',
            "Your Claude Code session was interrupted by a worker restart.",
            "Check git status and recent commits before continuing any task.",
            "",
        ]
        if turns:
            lines.append("The following are the most recent completed turns for continuity.")
        total_chars = 0
        blocks: list[str] = []
        # Newest first, so the cap drops the oldest turns.
        for turn in reversed(turns):
            texts: list[str] = []
            for text in (turn.get("prompt") or "", turn.get("reply_text") or ""):
                text = text.strip()
                if len(text) > self._RESTART_CTX_PER_TURN_CHARS:
                    text = text[: self._RESTART_CTX_PER_TURN_CHARS] + "\n… [truncated]"
                texts.append(self._defuse_fence(text))
            block = f"User:\n{texts[0]}\n\nAssistant:\n{texts[1]}"
            if total_chars + len(block) > self._RESTART_CTX_TOTAL_CHARS:
                lines.append("… [earlier turns omitted — total context cap reached]")
                break
            blocks.append(block)
            total_chars += len(block)
        for block in reversed(blocks):
            lines += [block, "---"]
        for text in interrupted:
            if len(text) > self._RESTART_CTX_PER_TURN_CHARS:
                text = text[: self._RESTART_CTX_PER_TURN_CHARS] + "\n… [truncated]"
            lines += [
                "This request was interrupted before it finished. Parts of it may be done already:",
                self._defuse_fence(text),
            ]
        lines.append("</prior_context>")
        return "\n".join(lines)

    def _db_get_session_turns_tail(self, session_id: str) -> list:
        """Sync wrapper — calls db.get_session_turns_tail off the event loop."""
        try:
            from src.control.db import get_db

            db = get_db()
            if db is None:
                return []
            return db.get_session_turns_tail(session_id, self._RESTART_CTX_TURN_LIMIT)
        except Exception as e:
            logger.warning("event=restart_context_db_error session_id=%s error=%s", session_id, e)
            return []

    def _db_get_interrupted_prompts(self, session_id: str) -> list[str]:
        try:
            from src.control.db import get_db

            db = get_db()
            return db.get_interrupted_prompts(session_id) if db is not None else []
        except (sqlite3.Error, OSError) as e:
            logger.warning("event=restart_context_db_error session_id=%s error=%s", session_id, e)
            return []

    async def _maybe_inject_compact_context(self, task: "Task") -> None:
        """Opt-in: prepend bounded prior context when a task declares `continues:`.

        No-op (prompt untouched, no loader call) unless `task.metadata["continues"]`
        is a non-empty task id. Injects at most once per task id. Any failure is
        swallowed and the original prompt is left intact — a continuation must never
        crash a turn. The prior context is fenced as reference-only; the original
        instruction is preserved verbatim inside `<current_instruction>`.
        """
        try:
            meta = task.metadata or {}
            # [Session-fork] Inline carry-over path: a fork stashes a verbatim digest
            # of the marked messages under `continue_inline` (client-held, attached on
            # the new session's FIRST instruction). Takes precedence over `continues:`
            # (a prior task_id) — a fork never also references a parent task. Same
            # once-guard, same fence-defused reference block, same hard char cap.
            inline_raw = meta.get("continue_inline", "")
            if isinstance(inline_raw, str) and inline_raw.strip():
                if task.id in self._compact_injected_ids:
                    return
                prefix = self._build_inline_compact_prefix(inline_raw.strip())
                if not prefix:
                    return
                original = task.prompt or ""
                task.prompt = (
                    f"{prefix}\n\n<current_instruction>\n{original}\n</current_instruction>"
                )
                self._compact_injected_ids.add(task.id)
                logger.info(
                    f"event=compact_context_injected task_id={task.id} source=inline "
                    f"prefix_chars={len(prefix)}"
                )
                return
            raw = meta.get("continues", "")
            # [F6] Coerce/validate cheaply; reject non-str (e.g. a YAML list) and blanks.
            if not isinstance(raw, str):
                if raw:
                    logger.info(
                        f"event=compact_context_skipped reason=continues_not_string task_id={task.id}"
                    )
                return
            parent_id = raw.strip()
            if not parent_id:
                return
            # [F5/R1] Instance-local guard — inject once, never via task.metadata.
            if task.id in self._compact_injected_ids:
                return
            # [F4] Self-reference is meaningless.
            if parent_id == task.id:
                logger.info(
                    f"event=compact_context_skipped reason=self_reference task_id={task.id}"
                )
                return

            # [F2] Loader is sync + does DB/file IO; keep it off the event loop.
            ctx = await asyncio.to_thread(self.load_compact_context, parent_id)

            # [F4] Nothing usable to inject.
            summary = (ctx.get("summary") or "").strip()
            files = [f for f in (ctx.get("files_modified") or []) if f]
            if ctx.get("source") == "none" or (not summary and not files):
                logger.info(
                    f"event=compact_context_skipped reason=no_prior_context task_id={task.id} parent={parent_id}"
                )
                return

            prefix = self._build_compact_prefix(parent_id, summary, files, ctx.get("errors") or [])
            if not prefix:
                return

            original = task.prompt or ""
            task.prompt = f"{prefix}\n\n<current_instruction>\n{original}\n</current_instruction>"
            self._compact_injected_ids.add(task.id)
            logger.info(
                f"event=compact_context_injected task_id={task.id} parent={parent_id} "
                f"prefix_chars={len(prefix)} files={len(files)}"
            )
        except Exception as e:
            # [F4] Never raise into process_task; proceed with the original prompt.
            logger.warning(
                f"event=compact_context_error task_id={getattr(task, 'id', '?')} error={e}"
            )

    @staticmethod
    def _defuse_fence(text: str) -> str:
        """Neutralize fence tokens inside interpolated prior-task content.

        Prior summary/files/errors are a *prior task's stored output* and are not
        trusted structure. If they contained a literal `</prior_context>` or a
        `<current_instruction>` marker, they could break out of the reference fence
        and be read as a live instruction. Strip the angle brackets on those tokens
        so the fence can't be escaped.
        """
        for tok in (
            "</prior_context>",
            "<prior_context",
            "<current_instruction>",
            "</current_instruction>",
        ):
            text = text.replace(tok, tok.replace("<", "(").replace(">", ")"))
        return text

    def _build_compact_prefix(self, parent_id: str, summary: str, files: list, errors: list) -> str:
        """Assemble the bounded, fenced prior-context block (reference only)."""
        lines = [f'<prior_context source="task {self._defuse_fence(str(parent_id))}">']
        if summary:
            lines.append(f"summary: {self._defuse_fence(summary)}")
        if files:
            shown = [self._defuse_fence(str(f)) for f in files[: self._COMPACT_MAX_FILES]]
            more = (
                ""
                if len(files) <= self._COMPACT_MAX_FILES
                else f" (+{len(files) - self._COMPACT_MAX_FILES} more)"
            )
            lines.append("files_modified: " + ", ".join(shown) + more)
        if errors:
            first_err = self._defuse_fence(str(errors[0]))
            lines.append(f"prior_errors: {first_err}")
        lines.append("(Reference only. Your actual instruction follows.)")
        lines.append("</prior_context>")
        block = "\n".join(lines)
        # [F3] Hard total cap regardless of field caps. Keep the most recent tail
        # (drop from the front) so the latest state survives, not the stale head.
        if len(block) > self._COMPACT_PREFIX_MAX_CHARS:
            inner = "\n".join(lines[1:-2])  # between the open fence and the trailer
            budget = (
                self._COMPACT_PREFIX_MAX_CHARS - len(lines[0]) - len(lines[-2]) - len(lines[-1]) - 3
            )
            inner = self._clamp_keep_tail(inner, max(0, budget))
            block = "\n".join([lines[0], inner, lines[-2], lines[-1]])
        return block

    def _build_inline_compact_prefix(self, text: str) -> str:
        """[Session-fork] Bounded, fence-defused prior-context block from a verbatim
        digest of marked messages (the fork carry-over).

        Unlike ``_build_compact_prefix`` (which reads a prior task's stored fields),
        the source here is a client-supplied digest of hand-picked messages. It is
        untrusted structure, so it is fence-defused exactly like prior-task content
        and clamped to the SAME hard char cap — a fork can never let the reference
        block dominate or escape into a live instruction.
        """
        digest = self._defuse_fence(str(text)).strip()
        if not digest:
            return ""
        # Clamp the INNER digest (keeping the most recent tail) against a budget that
        # leaves room for the fence wrapper — so a long fork keeps its latest turns
        # instead of chopping them off, and can never blow the total cap.
        wrapper_overhead = len(
            '<prior_context source="marked messages">\n\n'
            "(Reference only. Your actual instruction follows.)\n</prior_context>"
        )
        digest = self._clamp_keep_tail(digest, self._COMPACT_PREFIX_MAX_CHARS - wrapper_overhead)
        block = (
            '<prior_context source="marked messages">\n'
            f"{digest}\n"
            "(Reference only. Your actual instruction follows.)\n"
            "</prior_context>"
        )
        return block

    async def _handle_new_task_file(self, file_path: str):
        """Handle detection of a new `.task.md` file.

        Debounces duplicates, validates format, parses into `Task`, emits events,
        and enqueues for processing.
        """
        try:
            # Normalize to absolute path so relative vs absolute variants
            # of the same file don't bypass the inflight dedup check.
            path_key = str(await asyncio.to_thread(Path(file_path).resolve))
            if path_key in self._inflight_paths:
                logger.info(f"event=task_skipped reason=already_inflight file={file_path}")
                return
            self._inflight_paths.add(path_key)
            # Track as pending for persistence
            self._pending_files.add(path_key)
            self._save_state()

            logger.info(f"event=task_received file={file_path}")
            self._emit_event("task_received", None, {"file": file_path})

            # Validate task file format
            errors = self.task_parser.validate_task_format(file_path)
            if errors:
                logger.error(f"Invalid task file format: {errors}")
                # Remove from pending if file is gone or invalid
                try:
                    self._pending_files.discard(path_key)
                    self._save_state()
                except Exception:
                    pass
                # Release lock on invalid format to allow future corrections
                try:
                    self._inflight_paths.discard(path_key)
                except Exception:
                    pass
                return

            # Parse task
            task = self.task_parser.parse_task_file(file_path)
            task.status = TaskStatus.PENDING
            # Track source file path for post-processing archival
            try:
                if getattr(task, "metadata", None) is None:
                    task.metadata = {}
                task.metadata["__file_path"] = file_path
                task.metadata.setdefault("source", "task_file")
                task.metadata.setdefault("task_origin", "file")
            except Exception:
                pass
            logger.info(
                f"event=parsed task_id={task.id} type={task.type.value} priority={task.priority.value}"
            )

            # Admission lives in `_enqueue_task` — the choke point shared by every
            # ingestion lane. A refused `.task.md` raises HarnessAdmissionBlocked
            # there; here we just release this lane's file-tracking state so a
            # re-write can be picked up later. The file is left un-enqueued.
            try:
                await self._enqueue_task(task)
            except HarnessAdmissionBlocked:
                try:
                    self._pending_files.discard(path_key)
                    self._inflight_paths.discard(path_key)
                    self._save_state()
                except Exception:
                    pass
                return

        except Exception as e:
            logger.error(f"Error processing task file {file_path}: {e}")
            # Best-effort release of lock on exception
            try:
                self._inflight_paths.discard(str(file_path))
                # Also drop from pending and persist to avoid stuck entries
                self._pending_files.discard(str(file_path))
                self._save_state()
            except Exception:
                pass

    # ===========================================================================
    # WORKER LOOP
    # Each worker coroutine pulls from task_queue, calls process_task(), persists
    # artifacts, then loops.  The pool size is config.system.max_concurrent_tasks.
    # Workers are cancelled during stop() after the queue drains.
    # ===========================================================================

    def _codex_queue_key(self, task: Task) -> str:
        session_id = str((task.metadata or {}).get("session_id") or "").strip()
        session = self.session_store.get(session_id) if session_id else None
        return session_id if session and session.backend == "codex" else ""

    async def _task_worker(self, worker_name: str):
        """Worker coroutine that processes tasks from the queue.

        Each worker pulls tasks, calls `process_task`, and persists artifacts.
        """
        logger.info(f"Task worker {worker_name} started")

        while self.running:
            queued_task: Task | None = None
            try:
                # Get task from queue with timeout
                task = await asyncio.wait_for(self.task_queue.get(), timeout=1.0)
                queued_task = task

                # Ensure cancel event exists for this task
                cancel_ev = self._task_cancel_events.get(task.id)
                if cancel_ev is None:
                    cancel_ev = asyncio.Event()
                    self._task_cancel_events[task.id] = cancel_ev

                # If cancellation was requested before start, mark and skip
                if cancel_ev.is_set():
                    task.status = TaskStatus.FAILED
                    logger.info(
                        f"event=cancelled_before_start worker={worker_name} task_id={task.id}"
                    )
                    self._emit_event(
                        "cancelled", task, {"worker": worker_name, "when": "before_start"}
                    )
                    self._emit_turn_telemetry(
                        "turn.cancel_requested",
                        task,
                        {"reason_code": "cancelled_before_start"},
                    )
                    self._emit_turn_telemetry(
                        "turn.completed",
                        task,
                        {
                            "status": "cancelled",
                            "timeout_status": "none",
                            "exit_code": None,
                        },
                        flush=True,
                    )
                    self._task_cancel_events.pop(task.id, None)
                    self.active_tasks.pop(task.id, None)
                    # Release inflight locks and pending state, similar to completion path
                    try:
                        if getattr(task, "metadata", None):
                            self._inflight_paths.discard(task.metadata.get("__file_path", ""))
                            self._pending_files.discard(task.metadata.get("__file_path", ""))
                            self._save_state()
                    except Exception:
                        pass
                    continue

                backend_name = self._resolve_task_backend(task)
                start_event = self._backend_event_name(backend_name, "started")
                logger.info(f"event={start_event} worker={worker_name} task_id={task.id}")
                self._emit_event(
                    start_event, task, {"worker": worker_name, "backend": backend_name}
                )
                self._emit_turn_telemetry("turn.started", task, backend=backend_name)
                # [Restart-recovery context] When a session's driver was lost on worker
                # restart, auto-inject the last N completed turns as <prior_context> so
                # the new Claude Code process isn't blind. No-op when the
                # session is healthy — byte-identical to the prior behaviour in all normal paths.
                await self._maybe_inject_restart_recovery_context(task)
                # [Manager-fork / compact-context] Inject bounded prior context BEFORE the
                # mesh snapshot. `_mesh_enqueue_task` freezes `task.prompt` into the remote
                # payload (see `payload["prompt"]`), so a node worker executes exactly this
                # string — but the worker never runs the injector itself. Injecting here (vs
                # only inside `process_task`, which runs AFTER the snapshot) is what makes a
                # `continues:`/`continue_inline` turn — including a node-pinned forked Manager
                # — actually carry its prior line of work to the remote carrier. Idempotent
                # (once-guard on task.id), so the later call in `process_task` is a no-op;
                # a no-seed task is untouched ⇒ byte-identical.
                await self._maybe_inject_compact_context(task)
                self._mesh_enqueue_task(task, backend_name)

                # [FlowRun A22] Harness transition → `execution`. Best-effort
                # SHADOW write; nothing below reads current_stage to decide what runs.
                self._flow_stage_transition(task, "execution")

                # Process the task
                result = await self.process_task(task)

                # Detached: the gateway is shutting down while a remote worker
                # keeps running and owns this task's real state in the DB. This
                # is NOT a failure — do not notify Telegram, do not write a
                # terminal artifact, do not mark the task FAILED. Leave the DB
                # row as 'claimed' so startup reattach reports the worker's real
                # result. Just release in-process bookkeeping and move on.
                if getattr(result, "detached", False):
                    logger.info(
                        "event=task_detached worker=%s task_id=%s reason=gateway_shutdown",
                        worker_name,
                        task.id,
                    )
                    # Release in-process bookkeeping but DO NOT touch the DB row,
                    # Telegram, or session status — the remote worker owns this
                    # task and startup reattach will report its real result.
                    try:
                        self._running_exec_tasks.pop(task.id, None)
                        self.active_tasks.pop(task.id, None)
                        if getattr(task, "metadata", None):
                            self._inflight_paths.discard(task.metadata.get("__file_path", ""))
                    except Exception:
                        pass
                    continue

                # Store result
                self.task_results[task.id] = result

                # Update task status
                task.status = TaskStatus.COMPLETED if result.success else TaskStatus.FAILED

                # Log completion
                status = "SUCCESS" if result.success else "FAILED"
                finish_backend = getattr(result, "backend_name", backend_name)
                finish_event = self._backend_event_name(finish_backend, "finished")
                logger.info(
                    f"event={finish_event} task_id={task.id} status={status} duration_s={result.execution_time:.2f} class={getattr(result, 'error_class', '')}"
                )
                self._emit_event(
                    finish_event,
                    task,
                    {
                        "status": status,
                        "duration_s": result.execution_time,
                        "error_class": getattr(result, "error_class", ""),
                        "backend": finish_backend,
                    },
                )
                final_status = (
                    "success"
                    if result.success
                    else "timed_out"
                    if getattr(result, "error_class", "") == "timeout"
                    else "cancelled"
                    if any("cancelled" in str(error).lower() for error in (result.errors or []))
                    else "failed"
                )
                self._emit_turn_telemetry(
                    "turn.result_recorded",
                    task,
                    {
                        "status": final_status,
                        "error_code": getattr(result, "error_class", "") or None,
                    },
                    invocation_id=getattr(result, "telemetry_invocation_id", None),
                    backend=finish_backend,
                )
                # [A37] No auto `impl_review`/`closure` stage stamp. Those stages
                # were fabricated on EVERY task even though no reviewer/closer ran
                # (Task finished != Case completed). A task-end writes ONLY the task
                # outcome now; a Case's stage/status changes only via a real
                # reviewer (M3.2) or an authoritative close_case.
                self._emit_turn_telemetry(
                    "turn.completed",
                    task,
                    {
                        "status": final_status,
                        "timeout_status": (
                            "gateway_timeout" if final_status == "timed_out" else "none"
                        ),
                        "exit_code": getattr(result, "return_code", None),
                    },
                    invocation_id=getattr(result, "telemetry_invocation_id", None),
                    backend=finish_backend,
                    flush=True,
                )
                # [A37] Terminal OUTCOME — task-only. Records the task's result as a
                # `task.finished` case audit event WITHOUT touching flow_runs.status.
                # A completed/failed task leaves its Case OPEN; closure is a separate
                # authoritative decision (close_case), never a task-end side effect.
                self._flow_terminal_outcome(
                    task,
                    success=bool(result.success),
                    error_class=str(getattr(result, "error_class", "") or ""),
                )
                # [quota-resume] A Manager turn refused for quota PAUSES its Case
                # durably, so the reopening window (not an unrelated worker
                # finishing) is what brings it back. No-op for every other turn.
                self._record_quota_pause(task, result)
                # [transient-resume] A Manager turn that outlived its burst retries
                # on a transient provider 5xx (529 Overloaded) PAUSES its Case on a
                # short backoff so the Wake-Dispatcher self-heals it. No-op for
                # every other turn (and byte-identical when the flag is OFF).
                self._record_transient_pause(task, result)

                # Send notification via the central notification dispatcher
                try:
                    session_id_for_notify = (task.metadata or {}).get("session_id", "").strip()
                    notify_chat_id: int | None = None
                    if session_id_for_notify:
                        _s = self.session_store.get(session_id_for_notify)
                        if _s:
                            notify_chat_id = _s.telegram_chat_id

                    await self.notifier.notify_task_outcome(
                        task.id,
                        result,
                        session=self.session_store.get(session_id_for_notify)
                        if session_id_for_notify
                        else None,
                        chat_id=notify_chat_id,
                    )
                except Exception as e:
                    logger.warning(f"Failed to send completion notification: {e}")

                # Write artifacts
                artifact_path: str | None = None
                try:
                    self._write_artifacts(task.id, result, task=task)
                    artifact_path = str(Path(config.system.results_dir) / f"{task.id}.json")
                    logger.info(f"event=artifacts_written task_id={task.id}")
                    self._emit_event("artifacts_written", task)
                except Exception as e:
                    logger.error(f"event=artifacts_error task_id={task.id} error={e}")
                    self._emit_event("artifacts_error", task, {"error": str(e)})
                self._mesh_complete_task(task, result, artifact_path)

                # Update session record + write compact summary + per-session event log
                try:
                    session_id = (task.metadata or {}).get("session_id", "").strip()
                    if session_id:
                        session = self.session_store.get(session_id)
                        if session:
                            session.last_task_id = task.id
                            if not result.success:
                                # A failed turn may still carry a deliverable reply — e.g. a
                                # context-overflow turn that salvaged the agent's real progress
                                # (driver builds banner + bounded work into result.output). Prefer
                                # that so the session preview shows the work, not just a terse
                                # reason. Mirrors the same precedence in _mesh_complete_task.
                                salvaged = (getattr(result, "output", "") or "").strip()
                                full_out = salvaged or (
                                    self._short_failure_reason(result) or "(failed)"
                                )
                            else:
                                full_out = self._session_reply_text(result).strip()
                            # last_result_summary is a short preview used by Telegram
                            # and the session list — keep it brief (last 400 chars).
                            session.last_result_summary = (
                                full_out[-400:] if len(full_out) > 400 else full_out
                            )
                            session.last_summary = session.last_result_summary
                            session.last_files_modified = result.files_modified or []
                            artifact_path = str(Path(config.system.results_dir) / f"{task.id}.json")
                            session.last_artifact_path = artifact_path
                            session.task_history.append(
                                {
                                    "task_id": task.id,
                                    "timestamp": result.timestamp,
                                    "success": result.success,
                                    "execution_time": round(result.execution_time or 0.0, 2),
                                    "user_message": session.last_user_message,
                                    "result_summary": full_out,
                                    "files_modified": session.last_files_modified[:20],
                                }
                            )
                            session.task_history = session.task_history[-20:]
                            session.status = _session_status_after_result(result)
                            self.session_store.save(session)

                            # Compact summary  state/summaries/<session_id>.md
                            self._write_session_summary(session, result)

                            # Per-session event log  logs/session_events/<session_id>.log
                            self._append_session_event(session_id, task.id, result)
                except Exception as e:
                    logger.warning(f"session_update_failed task_id={task.id} error={e}")

                # Archive processed task file to avoid reprocessing
                try:
                    source_path_str = None
                    if getattr(task, "metadata", None):
                        source_path_str = task.metadata.get("__file_path")
                    if source_path_str:
                        # Filesystem work is offloaded; the emit/log stays on the loop.
                        target_path = await asyncio.to_thread(
                            archive_task_file,
                            source_path_str,
                            task.id,
                            task.status.value,
                            Path(config.system.tasks_dir) / "processed",
                        )
                        if target_path is not None:
                            logger.info(f"event=task_archived task_id={task.id} to={target_path}")
                            self._emit_event("task_archived", task, {"to": str(target_path)})
                except Exception as e:
                    logger.warning(f"event=task_archive_failed task_id={task.id} error={e}")
                    self._emit_event("task_archive_failed", task, {"error": str(e)})
                finally:
                    # Release in-flight lock now that processing is complete
                    try:
                        if getattr(task, "metadata", None):
                            self._inflight_paths.discard(task.metadata.get("__file_path", ""))
                            # Clear pending and persist
                            self._pending_files.discard(task.metadata.get("__file_path", ""))
                            self._save_state()
                    except Exception:
                        pass

                # Cleanup cancellation and running maps
                try:
                    self._task_cancel_events.pop(task.id, None)
                    self._running_exec_tasks.pop(task.id, None)
                    self._shutdown_interrupted_tasks.discard(task.id)
                    self.active_tasks.pop(task.id, None)
                except Exception:
                    pass
                # Mark task as done in queue

            except TimeoutError:
                # No tasks available, continue
                continue
            except asyncio.CancelledError:
                logger.info(f"Worker {worker_name} cancelled")
                break
            except Exception as e:
                logger.error(f"Worker {worker_name} error: {e}")
                # Continue processing other tasks
                continue
            finally:
                if queued_task is not None:
                    self.task_queue.task_done(queued_task)

        logger.info(f"Task worker {worker_name} stopped")

    # ===========================================================================
    # TASK EXECUTION — LOCAL PATH                                ★ ENTRY POINT
    # process_task() is THE execution entry point.  It decides local vs remote:
    #   Stateless work → native backend oneoff wrapper.
    #   Session turns → canonical carrier queue; this pipeline handles oneoffs.
    # After execution: _write_artifacts(), _emit_event(), session state update.
    # ===========================================================================

    # ★ EXECUTION ENTRY POINT — called by _task_worker() and directly by tests
    async def process_task(self, task: Task) -> TaskResult:
        key = self._codex_queue_key(task)
        if not key:
            return await self._process_task(task)
        # Also protect callers which bypass the gateway queue. The session is
        # re-read inside _process_task, after the preceding turn persisted its ID.
        lock = self._codex_task_locks.setdefault(key, asyncio.Lock())
        self._task_cancel_events.setdefault(task.id, asyncio.Event())
        async with lock:
            if self._task_cancel_events[task.id].is_set():
                return TaskResult(task.id, False, "", ["cancelled"], [], 0.0, now_iso())
            return await self._process_task(task)

    async def _process_task(self, task: Task) -> TaskResult:
        """Process a single task through the complete pipeline.

        Steps:
        1) Execute stateless work through its native backend oneoff wrapper
        2) Summarize results with LLAMA (or fallback) for `summaries/*.txt`
        3) Run validation engine and attach metadata
        4) Persist `results/*.json` and emit events
        """
        start_time = time.time()
        session_id = str((task.metadata or {}).get("session_id") or "").strip()
        if session_id:
            from src.control.turn_queue import LegacyExecutionRetiredError

            raise LegacyExecutionRetiredError(
                "session execution requires the durable turn queue",
                session_id=session_id,
            )

        try:
            task.status = TaskStatus.PROCESSING

            # Opt-in continuation: if this task declares `continues: <prior_task_id>`
            # (via .task.md frontmatter or submit_instruction extra_metadata), prepend
            # bounded, fenced prior context to the prompt exactly once, before the
            # retry loop and the remote/local branch so every execution path carries
            # it. Tasks without `continues:` are byte-identical to before.
            await self._maybe_inject_compact_context(task)

            # Keep the user's prompt intact. Native Claude/Codex runtime should decide
            # how to approach the task rather than our local prompt-rewrite layer.
            logger.debug(f"Executing task {task.id}")
            max_retries = getattr(config.validation, "max_retries", 2)
            retry_delay = 1.0
            backoff_mult = max(1, getattr(config.validation, "backoff_multiplier", 2))
            attempt = 0
            last_result: TaskResult | None = None
            next_spawn_reason = "initial"
            # Per-task timeout override via frontmatter metadata `timeout_sec`, else system default
            try:
                timeout_s = (
                    int(task.metadata.get("timeout_sec", config.system.task_timeout))
                    if getattr(task, "metadata", None)
                    else config.system.task_timeout
                )
            except Exception:
                timeout_s = config.system.task_timeout
            cancel_ev = self._task_cancel_events.setdefault(task.id, asyncio.Event())

            # Defense-in-depth for controller-only deployments. Admission rejects
            # this path before queueing; retain this guard for direct callers that
            # intentionally bypass _enqueue_task in tests or maintenance code.
            if not config.system.local_execution_enabled:
                return TaskResult(
                    task_id=task.id,
                    success=False,
                    output="",
                    errors=["local_execution_disabled"],
                    files_modified=[],
                    execution_time=time.time() - start_time,
                    timestamp=now_iso(),
                )

            while True:
                attempt += 1
                from src.core.telemetry import TelemetryContext

                local_action = "run_oneoff"
                telemetry_context = TelemetryContext.create(
                    turn_id=task.id,
                    node_id=socket.gethostname(),
                    session_id=None,
                    backend=self._resolve_task_backend(task),
                    model=None,
                    source="gateway",
                    attempt=attempt,
                    spawn_reason=next_spawn_reason,
                    retry_of_invocation_id=(
                        getattr(last_result, "telemetry_invocation_id", None)
                        if last_result is not None
                        else None
                    ),
                )
                next_spawn_reason = "retry"
                self._emit_turn_telemetry(
                    "invocation.created",
                    task,
                    {
                        "attempt": attempt,
                        "spawn_reason": telemetry_context.spawn_reason,
                        "action": local_action,
                        "retry_of_invocation_id": telemetry_context.retry_of_invocation_id,
                    },
                    invocation_id=telemetry_context.invocation_id,
                    backend=telemetry_context.backend,
                    model=telemetry_context.model,
                )
                self._emit_turn_telemetry(
                    "invocation.started",
                    task,
                    {"action": local_action},
                    invocation_id=telemetry_context.invocation_id,
                    backend=telemetry_context.backend,
                    model=telemetry_context.model,
                )
                # Run execution as a task to allow timeout/cancel
                # Stateless work uses the oneoff wrapper around the same adapter.
                backend_name = str((task.metadata or {}).get("backend") or "claude").strip().lower()
                backend = self._backends.get(backend_name, self._backends["claude"])
                cwd_override = str((task.metadata or {}).get("cwd") or "").strip()
                if not cwd_override:
                    cwd_override = str(getattr(config.claude, "base_cwd", "") or "").strip()
                from src.core.backend_call import call_backend
                from src.core.interfaces import Session
                from src.core.turn_liveness import turn_control

                oneoff_turn = turn_control(f"{task.id}-{attempt}")
                oneoff_session = Session(
                    session_id=f"oneoff-{oneoff_turn.turn_uuid}",
                    backend=backend_name,
                    repo_path=cwd_override,
                    status=SessionStatus.BUSY,
                    created_at=now_iso(),
                    updated_at=now_iso(),
                )
                exec_task = asyncio.create_task(
                    asyncio.to_thread(
                        call_backend,
                        backend.run_oneoff,
                        cwd_override,
                        task.prompt,
                        turn=oneoff_turn,
                        telemetry_context=telemetry_context,
                        telemetry_sink=self._telemetry_sink,
                    )
                )
                self._running_exec_tasks[task.id] = exec_task
                # Wait for whichever happens first
                wait_set = {exec_task}
                cancel_waiter: asyncio.Task | None = None
                timeout_waiter: asyncio.Task | None = None
                heartbeat_task: asyncio.Task | None = None
                try:
                    if cancel_ev is not None:
                        cancel_waiter = asyncio.create_task(cancel_ev.wait())
                        wait_set.add(cancel_waiter)
                    if timeout_s and timeout_s > 0:
                        timeout_waiter = asyncio.create_task(asyncio.sleep(timeout_s))
                        wait_set.add(timeout_waiter)
                    heartbeat_interval = getattr(config.system, "task_heartbeat_interval_sec", 300)
                    if self.telegram_interface and heartbeat_interval > 0:
                        heartbeat_task = asyncio.create_task(
                            self._send_task_heartbeats(
                                task, None, start_time, heartbeat_interval, timeout_s
                            )
                        )
                    done, pending = await asyncio.wait(
                        wait_set, return_when=asyncio.FIRST_COMPLETED
                    )
                    if exec_task in done:
                        raw = exec_task.result()
                        # Normalize ExecutionResult (from backends) to TaskResult
                        from src.core.interfaces import ExecutionResult as _ER

                        if isinstance(raw, _ER):
                            result = TaskResult(
                                task_id=task.id,
                                success=raw.success,
                                output=raw.output,
                                errors=raw.errors,
                                files_modified=raw.files_modified,
                                execution_time=raw.execution_time,
                                timestamp=now_iso(),
                                file_changes=getattr(raw, "file_changes", []),
                                raw_stdout=getattr(raw, "raw_stdout", ""),
                                raw_stderr=getattr(raw, "raw_stderr", ""),
                                parsed_output=getattr(raw, "parsed_output", None),
                                return_code=getattr(raw, "return_code", 0),
                                error_class=getattr(raw, "error_class", "") or "",
                            )
                            setattr(result, "backend_name", backend_name)
                            if raw.telemetry is not None:
                                setattr(
                                    result,
                                    "telemetry_invocation_id",
                                    raw.telemetry.invocation_id,
                                )
                        else:
                            result = raw
                    elif cancel_waiter and cancel_waiter in done:
                        # Cooperative cancellation
                        self._emit_turn_telemetry(
                            "turn.cancel_requested",
                            task,
                            {
                                "reason_code": (
                                    "gateway_shutdown"
                                    if task.id in self._shutdown_interrupted_tasks
                                    else "user_cancel"
                                )
                            },
                            invocation_id=telemetry_context.invocation_id,
                            backend=backend_name,
                        )
                        self._emit_turn_telemetry(
                            "process.termination_requested",
                            task,
                            {"reason_code": "gateway_cancel"},
                            invocation_id=telemetry_context.invocation_id,
                            backend=backend_name,
                        )
                        with contextlib.suppress(Exception):
                            await asyncio.to_thread(
                                backend.cancel, oneoff_session, oneoff_turn.turn_uuid
                            )
                        # Keep the native thread tracked until the adapter confirms
                        # cancellation or returns its bounded recovery outcome.
                        await asyncio.shield(exec_task)
                        execution_time = time.time() - start_time
                        self._emit_event("cancelled", task, {"when": "during_execution"})
                        interrupted = task.id in self._shutdown_interrupted_tasks
                        result = TaskResult(
                            task_id=task.id,
                            success=False,
                            output="",
                            errors=[
                                "interrupted by gateway restart" if interrupted else "cancelled"
                            ],
                            files_modified=[],
                            execution_time=execution_time,
                            timestamp=now_iso(),
                        )
                        setattr(result, "backend_name", backend_name)
                        setattr(result, "telemetry_invocation_id", telemetry_context.invocation_id)
                        self._emit_turn_telemetry(
                            "invocation.completed",
                            task,
                            {
                                "status": "failed",
                                "duration_ms": round(execution_time * 1000),
                                "error_code": "cancelled",
                            },
                            invocation_id=telemetry_context.invocation_id,
                            backend=backend_name,
                        )
                        return result
                    else:
                        # Timeout
                        self._emit_turn_telemetry(
                            "process.termination_requested",
                            task,
                            {"reason_code": "gateway_timeout"},
                            invocation_id=telemetry_context.invocation_id,
                            backend=backend_name,
                        )
                        with contextlib.suppress(Exception):
                            await asyncio.to_thread(
                                backend.cancel, oneoff_session, oneoff_turn.turn_uuid
                            )
                        # Keep the native thread tracked until the adapter confirms
                        # cancellation or returns its bounded recovery outcome.
                        await asyncio.shield(exec_task)
                        execution_time = time.time() - start_time
                        self._emit_event("timeout", task, {"timeout_s": timeout_s})
                        self._emit_turn_telemetry(
                            "turn.timeout_requested",
                            task,
                            {
                                "timeout_kind": "gateway_timeout",
                                "timeout_ms": timeout_s * 1000,
                            },
                            invocation_id=telemetry_context.invocation_id,
                            backend=backend_name,
                        )
                        elapsed_min = int(execution_time // 60)
                        timeout_min = int(timeout_s // 60)
                        timeout_error = (
                            f"Task timed out after {elapsed_min}m (limit: {timeout_min}m). "
                            f"Claude was still running when the gateway cut it off. "
                            f"To allow more time set GATEWAY_TASK_TIMEOUT_SEC (currently {timeout_s}). "
                            f"You can retry with a larger scope split or use /session_cancel then resubmit."
                        )
                        result = TaskResult(
                            task_id=task.id,
                            success=False,
                            output="",
                            errors=[timeout_error],
                            files_modified=[],
                            execution_time=execution_time,
                            timestamp=now_iso(),
                        )
                        setattr(result, "backend_name", backend_name)
                        setattr(result, "telemetry_invocation_id", telemetry_context.invocation_id)
                        self._emit_turn_telemetry(
                            "invocation.completed",
                            task,
                            {
                                "status": "failed",
                                "duration_ms": round(execution_time * 1000),
                                "error_code": "timeout",
                            },
                            invocation_id=telemetry_context.invocation_id,
                            backend=backend_name,
                        )
                        return result
                finally:
                    # Cancel any pending helper waiters
                    for w in (cancel_waiter, timeout_waiter, heartbeat_task):
                        if w and not w.done():
                            w.cancel()
                error_class = self._classify_error(result)
                result.error_class = error_class
                result.retries = attempt - 1
                setattr(result, "telemetry_invocation_id", telemetry_context.invocation_id)
                self._emit_turn_telemetry(
                    "invocation.completed",
                    task,
                    {
                        "status": "success" if result.success else "failed",
                        "duration_ms": round((result.execution_time or 0.0) * 1000),
                        "exit_code": getattr(result, "return_code", None),
                        "error_code": error_class or None,
                    },
                    invocation_id=telemetry_context.invocation_id,
                    backend=backend_name,
                    model=telemetry_context.model,
                )

                # Determine retry strategy per error class
                strategy = self._get_retry_strategy(error_class)
                max_retries = strategy.get("max_retries", max_retries)
                if attempt == 1:
                    retry_delay = strategy.get("initial_delay", retry_delay)
                    backoff_mult = strategy.get("backoff_multiplier", backoff_mult)
                if (not result.success) and attempt <= max_retries:
                    jitter = random.uniform(0.85, 1.35)
                    delay = max(0.0, retry_delay * jitter)
                    logger.warning(
                        f"event=retry task_id={task.id} attempt={attempt} class={error_class} delay_s={delay:.2f}"
                    )
                    self._emit_event(
                        "retry", task, {"attempt": attempt, "class": error_class, "delay_s": delay}
                    )
                    self._emit_turn_telemetry(
                        "invocation.retry_scheduled",
                        task,
                        {
                            "retry_reason": error_class,
                            "delay_ms": round(delay * 1000),
                            "next_attempt": attempt + 1,
                            "retry_of_invocation_id": telemetry_context.invocation_id,
                        },
                        invocation_id=telemetry_context.invocation_id,
                        backend=backend_name,
                    )
                    await asyncio.sleep(delay)
                    retry_delay = (
                        retry_delay * backoff_mult
                        if retry_delay > 0
                        else strategy.get("initial_delay", 1.0) * backoff_mult
                    )
                    last_result = result
                    next_spawn_reason = "retry"
                    continue
                last_result = result
                break
            # Retries (if any) for this error class are exhausted at this point —
            # only now, on the final result, correct a salvaged terminal error to
            # success (must run after the retry decision above, or a legitimately
            # retry-eligible usage_limit/rate_limit turn would never get retried).
            _reclassify_salvaged_turn_success(last_result)

            # Step 4: Summarize stateless work with the existing mediator.
            logger.debug(f"Step 4: Summarizing results for task {task.id}")
            summary = self.llama_mediator.summarize_result(last_result, task)
            last_result.output = summary + "\n\n" + last_result.output
            logger.info(f"event=summarized task_id={task.id}")
            self._emit_event("summarized", task)

            # Step 5: Validate the stateless result using the existing checks.
            try:
                validation_summary = {
                    "llama": self.validation_engine.validate_llama_output(
                        input_text=task.prompt or "",
                        output=last_result.output or "",
                        task_type=task.type,
                    ).__dict__,
                    "result": self.validation_engine.validate_task_result(
                        result=last_result,
                        expected_files=task.target_files or [],
                        task_type=task.type,
                    ).__dict__,
                }
                # Attach lightweight validation data into parsed_output for artifacts
                if isinstance(last_result.parsed_output, dict):
                    last_result.parsed_output.setdefault("validation", validation_summary)
                else:
                    last_result.parsed_output = {
                        "content": last_result.output,
                        "validation": validation_summary,
                    }
                # Also surface at top level for artifact visibility
                setattr(last_result, "validation", validation_summary)
                logger.info(
                    f"event=validated task_id={task.id} "
                    f"valid_llama={validation_summary['llama']['valid']} "
                    f"valid_result={validation_summary['result']['valid']}"
                )
                self._emit_event(
                    "validated",
                    task,
                    {
                        "valid_llama": validation_summary["llama"]["valid"],
                        "valid_result": validation_summary["result"]["valid"],
                    },
                )
            except Exception as _:
                # Non-fatal; continue
                pass

            return last_result

        except Exception as e:
            execution_time = time.time() - start_time
            logger.error(f"Task processing failed for {task.id}: {e}")
            return TaskResult(
                task_id=task.id,
                success=False,
                output="",
                errors=[str(e)],
                files_modified=[],
                execution_time=execution_time,
                timestamp=now_iso(),
            )

    # ===========================================================================
    # RESULT CLASSIFICATION — shared with the canonical turn effects consumer.
    # ===========================================================================

    # ===========================================================================
    # ARTIFACT WRITE & CONTENT RECONSTRUCTION
    # _write_artifacts()          — persist TaskResult to mesh_tasks (canonical)
    #                               and results/*.json (fallback/debug).
    # _reconstruct_task_content() — rebuild the original prompt text when the
    #                               Task object was partially deserialized.
    # ===========================================================================

    def _reconstruct_task_content(self, task: Task) -> str:
        """Reconstruct a `.task.md` representation for LLAMA processing.

        Used to provide consistent context to LLAMA summarization/optimizations.
        """
        content = f"""---
id: {task.id}
type: {task.type.value}
priority: {task.priority.value}
created: {task.created}
---

# {task.title}

**Target Files:**
{chr(10).join("- " + f for f in task.target_files)}

**Prompt:**
{task.prompt}

**Success Criteria:**
{chr(10).join("- [ ] " + c for c in task.success_criteria)}

**Context:**
{task.context}
"""
        return content

    def _write_artifacts(self, task_id: str, result: TaskResult, task: Task | None = None):
        """Persist results and summaries to disk"""
        results_dir = Path(config.system.results_dir)
        summaries_dir = Path(config.system.summaries_dir)
        results_dir.mkdir(parents=True, exist_ok=True)
        summaries_dir.mkdir(parents=True, exist_ok=True)

        # Write raw JSON artifact with structured fields
        artifact = {
            "schema_version": "1.0",
            "task_id": task_id,
            "success": result.success,
            "return_code": result.return_code,
            "timestamp": result.timestamp,
            "execution_time": result.execution_time,
            "errors": result.errors,
            "files_modified": result.files_modified,
            "file_changes": getattr(result, "file_changes", []),
            # Linkage for multi-turn/threaded contexts (optional)
            "parent_task_id": getattr(result, "parent_task_id", None),
            "turn_of": getattr(result, "turn_of", None),
            # Keep full stdout/stderr for now, but add triage previews
            "raw_stdout": result.raw_stdout,
            "raw_stderr": result.raw_stderr,
            "triage": {
                "stdout_head": (result.raw_stdout or "")[:2048],
                "stdout_tail": (result.raw_stdout or "")[-2048:] if result.raw_stdout else "",
                "stderr_head": (result.raw_stderr or "")[:2048],
                "stderr_tail": (result.raw_stderr or "")[-2048:] if result.raw_stderr else "",
            },
            "parsed_output": result.parsed_output,
            "validation": getattr(result, "validation", None),
            "retry": {
                "retries": getattr(result, "retries", 0),
                "error_class": getattr(result, "error_class", ""),
            },
            "security": {
                "guarded_write": bool(getattr(config.system, "guarded_write", False)),
                "allowlist_root": getattr(config.claude, "allowed_root", None),
                "violations": [],
            },
            "suggested_actions": self._suggest_actions(getattr(result, "error_class", ""), result)
            if not result.success
            else [],
            # Minimal status blocks for operability/triage
            "orchestrator": {
                "components": self.component_status,
                "workers": len(self.worker_tasks),
            },
            "runtime": {
                "backend": getattr(result, "backend_name", "claude"),
                "claude_executable": shutil.which("claude") or "claude",
                "codex_executable": shutil.which("codex") or "codex",
                "max_turns": getattr(config.claude, "max_turns", 3),
                "timeout": getattr(config.claude, "timeout", 600),
                "skip_permissions": bool(getattr(config.claude, "skip_permissions", True)),
            },
            "bridge": {
                "available": bool(shutil.which("claude")),
                "claude_executable": shutil.which("claude") or "claude",
                "max_turns": getattr(config.claude, "max_turns", 3),
                "timeout": getattr(config.claude, "timeout", 600),
                "skip_permissions": bool(getattr(config.claude, "skip_permissions", True)),
            },
            "llama": self.llama_mediator.get_status(probe=False),
            "tool_summary": self._extract_tool_summary(result.raw_stdout or ""),
        }
        if task is not None:
            artifact["task"] = {
                "type": getattr(task.type, "value", str(task.type)),
                "priority": getattr(task.priority, "value", str(task.priority)),
                "title": task.title,
                # FULL user instruction — `title` is only a truncated display label
                # (`Task: {description[:50]}...`); persisting `prompt` is what lets
                # the transcript show the complete message instead of a 50-char clip.
                "prompt": task.prompt or "",
                "target_files": list(task.target_files or []),
                "source": str((task.metadata or {}).get("source") or "runtime"),
                "cwd": str((task.metadata or {}).get("cwd") or ""),
            }
            session_id = str((task.metadata or {}).get("session_id") or "").strip()
            if session_id:
                session = self.session_store.get(session_id)
                artifact["session"] = {
                    "session_id": session_id,
                    "backend": session.backend
                    if session
                    else getattr(result, "backend_name", "claude"),
                    "backend_session_id": session.backend_session_id if session else "",
                    "repo_path": session.repo_path
                    if session
                    else str((task.metadata or {}).get("cwd") or ""),
                    "owner_user_id": session.owner_user_id if session else None,
                    "telegram_chat_id": session.telegram_chat_id if session else None,
                }

        import json

        # Allowlist enforcement on files_modified (telemetry + artifact note)
        try:
            allow_root = getattr(config.claude, "allowed_root", None)
            if allow_root and artifact.get("files_modified"):
                from pathlib import Path as _P

                root = _P(allow_root).resolve()
                bad = []
                for f in list(artifact.get("files_modified") or []):
                    try:
                        p = _P(f).resolve()
                        if not (root in p.parents or p == root):
                            bad.append(f)
                    except Exception:
                        bad.append(f)
                if bad:
                    artifact["security"]["violations"] = [
                        {"type": "out_of_root", "path": b} for b in bad
                    ]
                    # Emit security event
                    try:
                        self._emit_event("security_violation", None, {"paths": bad})
                    except Exception:
                        pass
        except Exception:
            pass

        # raw_stdout is 87% of artifact bytes (264 MB across the corpus) and pure
        # debug NDJSON — nothing product-facing reads it back once the reply +
        # usage are extracted into mesh_tasks. When `slim_artifacts` is on, move it
        # to a gzipped sidecar (~10x smaller) and drop it from the JSON, so the DB
        # is the self-sufficient source and the on-disk files shrink to metadata.
        slim = bool(getattr(config.system, "slim_artifacts", False))
        if slim and artifact.get("raw_stdout"):
            try:
                import gzip

                raw_dir = results_dir / "raw"
                raw_dir.mkdir(parents=True, exist_ok=True)
                with gzip.open(raw_dir / f"{task_id}.ndjson.gz", "wt", encoding="utf-8") as gz:
                    gz.write(artifact.get("raw_stdout") or "")
            except Exception as e:
                logger.warning(f"event=raw_archive_failed task_id={task_id} error={e}")
            else:
                artifact["raw_stdout"] = ""
                artifact["raw_stdout_archived"] = f"raw/{task_id}.ndjson.gz"

        flat_artifact_path = results_dir / f"{task_id}.json"
        flat_artifact_path.write_text(
            json.dumps(artifact, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        # Update artifact index (best-effort)
        try:
            self._update_artifact_index(task_id, flat_artifact_path)
        except Exception:
            pass

        # Write human readable summary (extract the LLAMA-generated summary)
        # LLAMA generates a summary and prepends it to result.output
        if result.output:
            # The LLAMA summary is prepended to the output, separated by double newlines
            # So we take everything before the first double newline as the summary
            summary_text = result.output.split("\n\n", 1)[0]

            # If the summary is too short (just a title), try to get more content
            if len(summary_text.strip()) < 50:
                # Look for the actual summary content after the title
                paragraphs = result.output.split("\n\n")
                if len(paragraphs) > 1:
                    # Take first 2-3 paragraphs that look like actual content
                    meaningful_paras = []
                    for para in paragraphs[1:4]:  # Skip first (title), take next 3
                        para = para.strip()
                        if para and len(para) > 30 and not para.startswith("#"):
                            meaningful_paras.append(para)
                    if meaningful_paras:
                        summary_text = "\n\n".join(meaningful_paras)
        else:
            summary_text = ""

        (summaries_dir / f"{task_id}_summary.txt").write_text(summary_text, encoding="utf-8")

    # ===========================================================================
    # ERROR CLASSIFICATION & RETRY
    # _classify_error()       — map a TaskResult to an error_class string:
    #                           none | rate_limit | usage_limit | timeout |
    #                           context_overflow | auth | fatal | interactive
    # _get_retry_strategy()   — return max_retries / delay / backoff per class
    # _suggest_actions()      — human-readable next-step hints for the operator
    # cancel_task()           — hard-cancel a queued or running task
    # ===========================================================================

    def _get_retry_strategy(self, error_class: str) -> dict[str, Any]:
        """Return retry strategy for an error class.

        Fields: max_retries, initial_delay, backoff_multiplier
        """
        default_max = max(0, getattr(config.validation, "max_retries", 2))
        default_mult = max(1, getattr(config.validation, "backoff_multiplier", 2))
        if error_class in (
            "none",
            "interactive",
            "auth",
            "fatal",
            "context_overflow",
            "max_turns",
            "sdk_stream_closed",
        ):
            # max_turns: resubmitting the identical prompt would just hit the
            # same turn budget again — not retry-eligible, needs an operator
            # decision (raise CLAUDE_SDK_MAX_TURNS / split the task).
            # sdk_stream_closed: the SDK/CLI stream ended without a terminal
            # ResultMessage and may already have applied file edits, so a blind
            # duplicate retry is not safe.
            return {"max_retries": 0, "initial_delay": 0.0, "backoff_multiplier": 1}
        if error_class == "timeout":
            return {
                "max_retries": min(1, default_max),
                "initial_delay": 1.0,
                "backoff_multiplier": 1,
            }
        if error_class in ("network", "upstream_error"):
            return {
                "max_retries": max(1, default_max),
                "initial_delay": 1.5,
                "backoff_multiplier": default_mult,
            }
        if error_class == "usage_limit":
            # [quota-resume] A spent subscription window reopens hours later, so
            # retrying the SAME turn seconds later is guaranteed to fail again
            # and only re-sends a large prompt. Not retry-eligible: the Case is
            # PAUSED and resumes through the quota-restore path instead
            # (_handle_quota_paused_case), which is timed off real telemetry.
            return {"max_retries": 0, "initial_delay": 0.0, "backoff_multiplier": 1}
        if error_class == "rate_limit":
            return {
                "max_retries": max(2, default_max),
                "initial_delay": 2.0,
                "backoff_multiplier": max(2, default_mult),
            }
        return {
            "max_retries": default_max,
            "initial_delay": 1.0,
            "backoff_multiplier": default_mult,
        }

    def _suggest_actions(self, error_class: str, result: TaskResult) -> list[str]:
        """Return actionable hints for common failure classes."""
        actions: list[str] = []
        ec = (error_class or "").lower()
        if ec == "interactive":
            actions.append(
                "Enable skip-permissions or trust the folder; ensure non-interactive flags."
            )
        elif ec in ("rate_limit", "usage_limit"):
            info = self._extract_rate_limit_info(result)
            if info and info.get("resetsAt"):
                try:
                    reset_dt = datetime.fromtimestamp(int(info["resetsAt"]), UTC).astimezone()
                    actions.append(
                        f"Usage limit active. Tasks will resume automatically after {reset_dt.strftime('%H:%M')}."
                    )
                except Exception:
                    actions.append("Usage limit active. Tasks will resume when the limit resets.")
            else:
                actions.append("Usage limit active. Tasks will resume when the limit resets.")
        elif ec == "timeout":
            backend_name = str(getattr(result, "backend_name", "") or "").lower()
            if backend_name.startswith("opencode"):
                actions.append("Increase OPENCODE_TIMEOUT_SEC or reduce task scope.")
            else:
                actions.append("Increase GATEWAY_TASK_TIMEOUT_SEC or reduce task scope.")
        elif ec == "network":
            actions.append("Check connectivity/VPN; retry with backoff.")
        elif ec == "upstream_error":
            actions.append(
                "Anthropic's API returned a server-side error (5xx) — transient; retrying automatically."
            )
        elif ec == "context_overflow":
            actions.append(
                "Session context is full. Run /compact on the session or start a new session."
            )
        elif ec == "max_turns":
            actions.append(
                "Turn limit reached before finishing. Increase CLAUDE_SDK_MAX_TURNS or split the task into smaller steps."
            )
        elif ec == "sdk_stream_closed":
            actions.append(
                "Claude SDK stream ended before a terminal ResultMessage; inspect worker-side Claude/SDK logs and resume from the modified tree, not by blind retry."
            )
        elif ec == "auth":
            actions.append("Run 'claude auth status' and re-authenticate if needed.")
        elif ec == "fatal":
            actions.append("Inspect stderr for root cause; adjust prompt/targets.")
        return actions

    def cancel_task(self, task_id: str) -> bool:
        """Request cooperative cancellation for a task.

        Returns True if a cancel signal was set for a queued or running task.
        """
        # [A82 Stage 4b] A managed (protocol-1) turn is cancelled ONLY through
        # the token-fenced ledger path; None ⇒ not managed (legacy below, and no
        # read at all while no session is enrolled). This bool contract never
        # raises: a ledger failure cancels nothing and reports False (callers
        # such as interrupt_case iterate many ids).
        managed = self._cancel_managed_outcome(task_id)
        if managed is not None:
            return managed
        return self._cancel_local_task(task_id)

    async def _cancel_task_off_loop(self, task_id: str) -> bool:
        """``cancel_task`` for a caller on the loop: the ledger runs in a thread,
        the in-memory task state stays here."""
        managed = await asyncio.to_thread(self._cancel_managed_outcome, task_id)
        if managed is not None:
            return managed
        return self._cancel_local_task(task_id)

    def _cancel_managed_outcome(self, task_id: str) -> bool | None:
        """The ledger half of ``cancel_task``; None ⇒ not a managed row."""
        from src.control.turn_queue import TurnQueueError

        try:
            return self._cancel_managed_turn_if_managed(task_id)
        except TurnQueueError as e:
            logger.warning("event=managed_turn_cancel_failed task_id=%s err=%s", task_id, e)
            return False

    def _cancel_local_task(self, task_id: str) -> bool:
        """The in-process half of ``cancel_task``: asyncio state, so loop only."""
        ev = self._task_cancel_events.get(task_id)
        if ev is None:
            # If task exists but no event yet (e.g., still queued elsewhere), create and set
            if task_id in self.active_tasks:
                ev = asyncio.Event()
                self._task_cancel_events[task_id] = ev
            else:
                return False
        if not ev.is_set():
            ev.set()
            t = self.active_tasks.get(task_id)
            if t is not None and self._codex_queue_key(t):
                # The execution loop consumes this task-specific event. A queued
                # cancellation must never call backend.cancel(session).
                self._emit_event("cancel_requested", t, None)
                return True
            # The running oneoff consumes this event and cancels its exact
            # native turn before awaiting its outcome. Cancelling the asyncio
            # wrapper here would detach the still-running backend thread.
            # Emit cancel_requested event
            self._emit_event("cancel_requested", t if t else None, None)
            return True
        return False

    def _classify_error(self, result: TaskResult) -> str:
        """Classify error type for retry policy.

        Returns one of: none|interactive|rate_limit|usage_limit|timeout|network|upstream_error|
        context_overflow|max_turns|auth|fatal
        """
        if result.success:
            return "none"
        # Prefer explicit interactive marker from bridge
        try:
            if any(
                isinstance(e, str) and "interactive_prompt_detected" in e
                for e in (result.errors or [])
            ):
                return "interactive"
        except Exception:
            pass
        # Structured SDK signal (the terminal ResultMessage's own subtype /
        # api_error_status) is more precise than guessing from free text —
        # prefer it before falling back to keyword matching below. A turn
        # that hit its max-turns budget is never expressible via the text
        # markers below (the CLI doesn't put that in prose); an
        # api_error_status means the turn's own lifecycle finished fine and
        # the underlying Anthropic API call failed (429 = rate limited,
        # 5xx = transient server-side failure) — reuse the existing
        # rate_limit/network retry policies rather than inventing new ones.
        subtype, api_error_status = self._extract_result_terminal_signal(result)
        if subtype == "error_max_turns":
            return "max_turns"
        if api_error_status == 429:
            return self._usage_limit_class(result)
        if api_error_status is not None and api_error_status >= 500:
            return "upstream_error"
        if self._extract_rate_limit_info(result) is not None:
            # A rejected rate_limit_event IS the subscription window (it carries
            # rateLimitType five_hour/daily + resetsAt) — the same condition the
            # 429 above reports, so it must land in the same class. Splitting it
            # off as "rate_limit" would give the identical failure two retry
            # policies and hide half the quota pauses from the resume path.
            return self._usage_limit_class(result)
        # A class the BACKEND derived from its own structured signals (the
        # driver's api_error_status / subtype / rejected RateLimitEvent, or its
        # stream dying before a terminal result) outranks any re-reading of
        # text — on the mesh path it is the only structure that survives, since
        # raw_stdout there mirrors the reply. Only classes this classifier
        # already returns (and the retry policy already knows) are taken; any
        # other backend class is still re-derived below (A97 item 4).
        backend_class = str(getattr(result, "error_class", "") or "")
        if backend_class == "usage_limit":
            return self._usage_limit_class(result)
        if backend_class in PREFERRED_BACKEND_ERROR_CLASSES:
            return backend_class
        text = self._failure_text(result)
        text_lower = text.lower()
        # SUBSCRIPTION-WINDOW wording ("you've hit your limit", "session limit",
        # "usage limit", the overage banner) means the ACCOUNT's window is spent:
        # it reopens hours later, so it is a quota PAUSE with no quick retry.
        if any(s in text_lower for s in USAGE_LIMIT_MARKERS):
            return "usage_limit"
        # GENERIC burst wording ("rate limit exceeded, please retry later", "too
        # many requests") is NOT evidence of a spent window — it is the classic
        # transient the retry policy exists for. Kept in its own class so a burst
        # still gets its two quick retries. Both classes still PAUSE a Case if
        # they end up terminal (QUOTA_PAUSE_ERROR_CLASSES covers both).
        if any(s in text_lower for s in RATE_LIMIT_MARKERS):
            return "rate_limit"
        if any(s in text_lower for s in ("timeout", "timed out", "inactivity")):
            return "timeout"
        if any(
            s in text_lower
            for s in (
                "connection reset",
                "connection aborted",
                "network error",
                "temporarily unavailable",
                "terminated process",
                "cannot write to",
            )
        ) or UPSTREAM_STATUS_RE.search(text_lower):
            return "network"
        if any(
            s in text_lower
            for s in ("prompt is too long", "blocking_limit", "context_window", "context window")
        ):
            return "context_overflow"
        if any(
            s in text_lower
            for s in (
                "unauthorized",
                "forbidden",
                "permission denied",
                "not logged in",
                "authentication",
            )
        ):
            return "auth"
        return "fatal"

    # ===========================================================================
    # EVENTS & TELEMETRY
    # _emit_event()             — append NDJSON line to logs/events.ndjson
    #                             (legacy envelope, backwards-compatible readers)
    # _emit_turn_telemetry()    — write LLM-turn telemetry to llm_events via the
    #                             telemetry sink (M3 Claude stream-json adapter)
    # create_task_from_description() — alternate Task factory used by control API
    # _send_task_heartbeats()   — periodic Telegram progress pings during long tasks
    # ===========================================================================

    def _emit_event(
        self, name: str, task: Task | None = None, extra: dict[str, Any] | None = None
    ) -> None:
        """Append a single NDJSON event line to logs/events.ndjson.

        Thin wrapper over the shared observability spine. Preserves the legacy
        envelope keys (task_id, task_type, priority, status) so the existing
        `main.py stats` / `tail-events` readers keep parsing, while letting the
        spine fill node_id and any task_id/session_id from the correlation
        context automatically.
        """
        from src.core.observability import emit_event as _emit

        fields: dict[str, Any] = {}
        task_id = None
        if task is not None:
            task_id = task.id
            fields.update(
                {
                    "task_type": getattr(task.type, "value", str(task.type)),
                    "priority": getattr(task.priority, "value", str(task.priority)),
                    "status": getattr(task.status, "value", str(task.status)),
                }
            )
        if extra:
            fields.update(extra)
        task_id = fields.pop("task_id", task_id)
        _emit(name, task_id=task_id, **fields)

    def _emit_turn_telemetry(
        self,
        name: str,
        task: Task,
        attributes: dict[str, Any] | None = None,
        *,
        invocation_id: str | None = None,
        backend: str | None = None,
        model: str | None = None,
        flush: bool = False,
    ) -> None:
        """Best-effort normalized telemetry through the controller sink."""
        try:
            from src.core.telemetry import EMITTER_PROCESS_INSTANCE_ID, build_event

            session_id = str((task.metadata or {}).get("session_id") or "") or None
            session = self.session_store.get(session_id) if session_id else None
            event_attributes = dict(attributes or {})
            if name == "turn.started" and session is not None and session.backend_session_id:
                event_attributes.setdefault("backend_session_id_start", session.backend_session_id)
            elif name == "turn.completed" and session is not None and session.backend_session_id:
                event_attributes.setdefault("backend_session_id_end", session.backend_session_id)
            self._telemetry_sink.emit(
                build_event(
                    name,
                    turn_id=task.id,
                    session_id=session_id,
                    node_id=socket.gethostname(),
                    emitter_process_instance_id=EMITTER_PROCESS_INSTANCE_ID,
                    source="gateway",
                    invocation_id=invocation_id,
                    backend=backend
                    or (session.backend if session else self._resolve_task_backend(task)),
                    model=model or (session.model if session else None),
                    attributes=event_attributes,
                )
            )
            if name == "turn.started" and session is None:
                self._telemetry_sink.emit(
                    build_event(
                        "telemetry.coverage",
                        turn_id=task.id,
                        session_id=None,
                        node_id=socket.gethostname(),
                        emitter_process_instance_id=EMITTER_PROCESS_INSTANCE_ID,
                        source="gateway",
                        invocation_id=invocation_id,
                        backend=backend or self._resolve_task_backend(task),
                        model=model,
                        attributes={
                            "area": "postprocess",
                            "coverage": "unsupported",
                            "reason_code": "llama_postprocess_uninstrumented",
                            "adapter_version": "gateway-v1",
                        },
                    )
                )
            if flush:
                self._telemetry_sink.flush()
        except Exception:
            logger.warning("event=gateway_telemetry_emit_failed", exc_info=True)

    # Simulation execution removed: system now always runs real Claude Code CLI

    def create_task_from_description(
        self,
        description: str,
        task_type: str | None = None,
        target_files: list[str] | None = None,
        session_id: str | None = None,
        cwd: str | None = None,
    ) -> str:
        """Create and persist a `.task.md` task from a natural language description.

        May use LLAMA to expand metadata; heuristically extracts `cwd` hints.
        Returns the created file path.
        """

        task_id = f"task_{uuid.uuid4().hex[:8]}"

        # Use simple template for now - can be enhanced with LLAMA later
        parsed = self._parse_description_simple(description)

        # Override task type if provided
        if task_type:
            parsed["type"] = task_type

        # Override target files if provided
        if target_files:
            parsed["target_files"] = target_files

        # Heuristic: detect inline path hints like "in C:\\Users\\..." or "in /path/..."
        # and inject into frontmatter as `cwd` if allowed by config.
        try:
            import re

            path_hint = None
            # Windows-style absolute path after 'in '
            m = re.search(r"\bin\s+([A-Za-z]:\\[^\n\r]+)", description)
            if m:
                path_hint = m.group(1).strip()
            else:
                # POSIX-like
                m2 = re.search(r"\bin\s+(/[^\n\r]+)", description)
                if m2:
                    path_hint = m2.group(1).strip()
            if path_hint:
                parsed.setdefault("metadata", {})["cwd"] = path_hint
        except Exception:
            pass

        explicit_cwd = (cwd or parsed.get("metadata", {}).get("cwd") or "").strip()
        if explicit_cwd:
            resolved_cwd = PathResolver.from_config().resolve_execution_path(explicit_cwd)
            if resolved_cwd:
                parsed.setdefault("metadata", {})["cwd"] = resolved_cwd
            else:
                parsed.setdefault("metadata", {})["cwd"] = ""

        # Create task file
        task_content = f"""---
id: {task_id}
type: {parsed.get("type", "analyze")}
priority: {parsed.get("priority", "medium")}
created: {now_iso()}
cwd: {parsed.get("metadata", {}).get("cwd", "")}
session_id: {session_id or ""}
---

# {parsed.get("title", "Auto-generated Task")}

**Target Files:**
{chr(10).join("- " + f for f in parsed.get("target_files", []))}

**Prompt:**
{parsed.get("prompt", description)}

**Success Criteria:**
- [ ] Task completed successfully
- [ ] Results validated
- [ ] Documentation updated if needed

**Context:**
Generated from user description: {description}
"""

        # Write task file atomically: write to tmp then rename to final
        tasks_dir = Path(config.system.tasks_dir)
        tasks_dir.mkdir(parents=True, exist_ok=True)
        task_file = tasks_dir / f"{task_id}.task.md"
        tmp_file = tasks_dir / f".{task_id}.task.tmp"
        tmp_file.write_text(task_content, encoding="utf-8")
        try:
            tmp_file.replace(task_file)
        except Exception:
            # Fallback to writing directly if replace fails
            task_file.write_text(task_content, encoding="utf-8")

        logger.info(f"Created task file: {task_file}")

        # Directly trigger processing so we don't rely solely on the file watcher.
        # On Windows, watchdog can miss the atomic rename event. Calling
        # _handle_new_task_file here ensures the task is always picked up even
        # if the watcher fires late or not at all.
        if self.running:
            asyncio.ensure_future(self._handle_new_task_file(str(task_file)))

        return task_id

    def _parse_description_simple(self, description: str) -> dict[str, Any]:
        """Minimal task wrapper around a raw user instruction."""
        return {
            "type": "analyze",
            "title": f"Task: {description[:50]}...",
            "prompt": description,
            "priority": "medium",
            "target_files": [],
        }

    async def _send_task_heartbeats(
        self,
        task: Task,
        session: Any | None,
        start_time: float,
        interval_sec: int,
        timeout_s: int,
    ) -> None:
        """Send periodic "still working" messages via the notifier."""
        chat_id = session.telegram_chat_id if session else None
        if not chat_id:
            return
        try:
            await asyncio.sleep(interval_sec)
            while True:
                elapsed = time.time() - start_time
                elapsed_min = int(elapsed // 60)
                remaining = timeout_s - elapsed if timeout_s else 0
                remaining_min = max(0, int(remaining // 60))

                await self.notifier.notify_heartbeat(
                    task.id,
                    session=session,
                    chat_id=chat_id,
                    elapsed_min=elapsed_min,
                    remaining_min=remaining_min,
                )
                await asyncio.sleep(interval_sec)
        except asyncio.CancelledError:
            pass

    # ===========================================================================
    # STATUS / SESSION RECORDING
    # get_status()              — /api/health + /status aggregate: queue depth,
    #                             worker count, mesh state, active tasks.
    # _mesh_status()            — mesh-specific subset (node count, DB available).
    # _write_session_summary()  — persist per-session summary markdown.
    # _append_session_event()   — append to logs/session_events/<id>.log.
    # _extract_tool_summary()   — parse tool-use stats from raw_stdout.
    # ===========================================================================

    def _mesh_status(self) -> dict[str, Any]:
        """Return operator-facing mesh mode without probing live services."""
        online_nodes: int | None = None
        total_nodes: int | None = None
        db_available: bool = False
        if config.mesh.enabled:
            try:
                from src.control.db import get_db

                db = get_db()
                db_available = db is not None
                if db is not None:
                    online_nodes = len(db.list_nodes(status="online"))
                    total_nodes = len(db.list_nodes())
            except Exception:
                db_available = False

        if not config.mesh.enabled:
            task_server_mode = "off"
        elif config.mesh.embedded_server:
            task_server_mode = (
                "embedded-running"
                if self._embedded_task_server is not None
                else "embedded-configured"
            )
        else:
            task_server_mode = "standalone"

        return {
            "enabled": bool(config.mesh.enabled),
            "task_server_mode": task_server_mode,
            "embedded_server": bool(config.mesh.embedded_server),
            "local_worker_capacity": len(self.worker_tasks),
            "configured_worker_capacity": int(config.system.max_concurrent_tasks),
            "fallback_capacity": len(self.worker_tasks) > 0,
            "db_available": db_available,
            "online_nodes": online_nodes,
            "total_nodes": total_nodes,
            "session_affinity_required": True,
        }

    def get_status(self) -> dict[str, Any]:
        """Get comprehensive orchestrator status"""
        resolver = PathResolver.from_config()
        return {
            "running": self.running,
            "components": self.component_status,
            "tasks": {
                "active": len(self.active_tasks),
                "queued": self.task_queue.qsize(),
                "completed": len(self.task_results),
                "workers": len(self.worker_tasks),
            },
            "llama_status": self.llama_mediator.get_status(probe=False),
            "telegram": {
                "configured": bool(self.telegram_interface),
                "running": bool(self.telegram_interface and self.telegram_interface.is_running),
            },
            "mesh": self._mesh_status(),
            "scope": {
                "base_cwd": getattr(config.claude, "base_cwd", None),
                "allowed_root": getattr(config.claude, "allowed_root", None),
                "root_dirs": resolver.list_root_directories(limit=10),
            },
        }

    def _write_session_summary(self, session, result: TaskResult) -> None:
        """Write/overwrite a compact human-readable summary for a session."""
        try:
            # Same project-root anchor as SessionStore
            project_root = Path(__file__).resolve().parent.parent
            summaries_dir = project_root / "state" / "summaries"
            summaries_dir.mkdir(parents=True, exist_ok=True)
            files = result.files_modified or []
            files_section = "\n".join(f"- {f}" for f in files[:30]) if files else "(none)"
            lines = [
                f"# Session {session.session_id}",
                f"Backend: {session.backend}  |  Status: {session.status.value}",
                f"Path: {session.repo_path}",
                f"Updated: {session.updated_at}",
                f"Backend session: {session.backend_session_id or '(not yet captured)'}",
                "",
                "## Last instruction",
                session.last_user_message or "(none)",
                "",
                "## Last result (tail)",
                session.last_result_summary or "(none)",
                "",
                "## Changed files",
                files_section,
                "",
                "## Last artifact",
                session.last_artifact_path or "(none)",
            ]
            (summaries_dir / f"{session.session_id}.md").write_text(
                "\n".join(lines), encoding="utf-8"
            )
        except Exception as e:
            logger.warning(f"session_summary_write_failed id={session.session_id} error={e}")

    def _append_session_event(self, session_id: str, task_id: str, result: TaskResult) -> None:
        """Append one line to the per-session event log."""
        try:
            import json as _json

            log_dir = Path(config.system.logs_dir) / "session_events"
            log_dir.mkdir(parents=True, exist_ok=True)
            entry = _json.dumps(
                {
                    "timestamp": now_iso(),
                    "task_id": task_id,
                    "success": result.success,
                    "execution_time": result.execution_time,
                    "error": result.errors[0] if result.errors else "",
                },
                ensure_ascii=False,
            )
            with (log_dir / f"{session_id}.log").open("a", encoding="utf-8") as f:
                f.write(entry + "\n")
        except Exception as e:
            logger.warning(f"session_event_log_failed id={session_id} error={e}")

    @staticmethod
    def _extract_tool_summary(raw_stdout: str) -> dict:
        """Count tool calls by name and collect Bash commands from Claude Code's JSONL stdout."""
        counts: dict = {}
        bash_commands: list = []
        for line in raw_stdout.splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                ev = json.loads(line)
                blocks = []
                if ev.get("type") == "assistant":
                    blocks = ev.get("message", {}).get("content") or []
                elif ev.get("type") == "tool_use":
                    blocks = [ev]
                for block in blocks:
                    if not isinstance(block, dict) or block.get("type") != "tool_use":
                        continue
                    name = block.get("name", "unknown")
                    counts[name] = counts.get(name, 0) + 1
                    if name == "Bash":
                        cmd = (block.get("input") or {}).get("command", "")
                        if cmd:
                            bash_commands.append(cmd)
            except Exception:
                pass
        return {"calls": counts, "total": sum(counts.values()), "bash_commands": bash_commands}

    # ===========================================================================
    # MESH ROUTING
    # Session execution belongs to the carrier. Gateway methods below dispatch
    # only control signals and maintain durable admission/projection state.
    # ===========================================================================

    def _dispatch_remote_close(self, session: Any, node_id: str | None = None) -> None:
        """Enqueue a fire-and-forget close_session task pinned to the session's
        owning node so the remote worker tears down its live backend session and
        frees the claude process.

        Injected into SessionService: a mesh /close used to be a no-op on the
        worker (event=session_backend_close_remote_skipped), leaking the process.
        This does NOT block the caller — the worker claims the pending task on its
        next poll. If the node is offline the task simply waits; the worker's boot
        reaper reclaims the process on restart regardless, so no leak survives.
        """
        # [A82 Stage 4b] ``node_id`` targets the managed carrier that owns an
        # enrolled session's process (unpinned sessions run there too).
        machine_id = node_id or getattr(session, "machine_id", "") or ""
        if not machine_id:
            return
        from src.control.db import get_db
        from src.control.turn_queue import BackingStoreError

        db = get_db()
        if db is None:
            logger.warning(
                "event=remote_close_no_db session_id=%s node=%s",
                getattr(session, "session_id", ""),
                machine_id,
            )
            raise BackingStoreError("remote close could not be queued: database unavailable")
        session_id = getattr(session, "session_id", "") or ""
        backend = getattr(session, "backend", "") or "claude"
        payload = {
            "session": {
                "session_id": session_id,
                "backend": backend,
                "backend_session_id": getattr(session, "backend_session_id", "") or "",
                "machine_id": machine_id,
            }
        }
        task_id = f"close-{session_id}-{uuid.uuid4().hex[:8]}"
        try:
            db.enqueue_task(
                task_id=task_id,
                session_id=session_id,
                machine_id=machine_id,
                backend=backend,
                action="close_session",
                payload=payload,
            )
        except BackingStoreError as e:
            logger.warning(
                "event=remote_close_enqueue_failed session_id=%s node=%s err=%s",
                session_id,
                machine_id,
                e,
            )
            raise
        logger.info(
            "event=remote_close_enqueued session_id=%s node=%s task_id=%s",
            session_id,
            machine_id,
            task_id,
        )

    def _nudge_worker_for_dispatch(self, node: Any, node_id: str, db: Any) -> bool:
        """Best-effort wake-up for a worker after enqueuing remote work.

        Prefers the in-memory node object (avoids a DB round-trip when we
        already have fresh registration data). Falls back to a DB lookup when
        the node object is absent or lacks address fields.
        """
        import urllib.request

        # Fast path: use the in-memory node's address when available.
        tailscale_ip = getattr(node, "tailscale_ip", None) or ""
        api_port = getattr(node, "api_port", None) or 0
        if tailscale_ip and api_port:
            try:
                url = f"http://{tailscale_ip}:{api_port}/nudge"
                req = urllib.request.Request(url, method="POST", data=b"")
                with urllib.request.urlopen(req, timeout=2):
                    pass
                return True
            except Exception as e:
                import logging as _logging

                _logging.getLogger(__name__).debug(
                    "event=nudge_failed node_id=%s err=%s", node_id, e
                )
                return False

        # Slow path: look up from DB (covers cases where node=None or has no address).
        from src.control.node_inspector import nudge_node_direct

        return nudge_node_direct(node_id, db)

    async def _refresh_capable_nodes_before_routing(self, registry: Any, backend_name: str) -> None:
        """Nudge capable workers and briefly wait for fresher live_state."""
        import asyncio as _aio

        from src.control.db import get_db

        wait_sec = float(getattr(config.mesh, "routing_freshness_wait_sec", 2.0) or 0.0)
        if wait_sec <= 0:
            return

        try:
            candidates = registry.list_capable(backend_name)
        except Exception:
            candidates = []
        if not candidates:
            return

        before = {node.node_id: node.live_state_updated_at for node in candidates}
        db = get_db()
        await _aio.gather(
            *[
                _aio.to_thread(self._nudge_worker_for_dispatch, node, node.node_id, db)
                for node in candidates
            ],
            return_exceptions=True,
        )

        deadline = time.time() + wait_sec
        while time.time() < deadline:
            for node in candidates:
                if node.live_state_updated_at and node.live_state_updated_at != before.get(
                    node.node_id
                ):
                    logger.debug(
                        "event=mesh_preroute_fresh_state node_id=%s backend=%s",
                        node.node_id,
                        backend_name,
                    )
                    return
            await _aio.sleep(0.1)

    # ===========================================================================
    # MESH DB SHADOW-WRITE HELPERS
    # _mesh_enqueue_task()         — insert/self-claim a mesh_tasks row at dispatch.
    # _mesh_complete_task()        — write terminal result into the mesh_tasks row.
    # _spool_mesh_completion_reconcile() — persist to results/reconcile/ if DB write
    #                                      fails (replayed on next startup).
    # reconcile_spooled_mesh_completions() — drain the reconcile spool into DB.
    # mesh_reconcile_status()      — operator read of spool health.
    # ===========================================================================

    # ===========================================================================
    # [A82 Stage 4a] Managed session turn queue — producer 1 (web / Telegram /
    # runtime session instructions) admission + the fair scheduler's
    # preparation seam. Design: docs/SESSION_TURN_QUEUE_DESIGN.md §4/§5/§8.
    # ===========================================================================
    _TURN_OPERATION_META_KEY = "__turn_operation_id"
    # Enrollment already resolved by the caller (web route) — avoids a second
    # marker read per request. Popped before any legacy use.
    _TURN_ENROLLED_META_KEY = "__turn_enrolled"
    # [A82 Stage 4c] Producer trigger (Case continuation token) facts, stashed
    # by the Wake-Dispatcher's managed branch only; popped at admission.
    _TURN_PRODUCER_META_KEY = "__turn_producer"
    # [A82 Stage 4c rework] A continuation's lineage is PINNED to the woken
    # Case (the token's), never the session's newest open Case. Persisted in
    # the intent metadata so lineage recovery converges on the same Case.
    _ATTACH_CASE_META_KEY = "__attach_case_id"
    # Producer-1 sources converted to managed admission. Every other producer
    # (continuation 4c, watched job / heartbeat 4d — only WITH their durable
    # trigger facts; retry, respawn, file ingestion still unconverted) is
    # admitted by its own branch; anything else FAILS CLOSED for an enrolled
    # session instead of bypassing the managed queue.
    _TURN_REQUESTER_META_KEY = "__turn_requester_session_id"
    _CASE_ACTOR_META_KEY = "__case_actor_identity"
    _MANAGED_PRODUCER1_SOURCES = frozenset(
        {
            "web_session",
            "telegram_session",
            "runtime",
            "telegram",
            "automation_session",
            "agent_session",
            "manager_invoke",
        }
    )
    # [A82 Stage 4d] Automation producers admitted with a durable trigger
    # identity (source → turn_kind). The producer facts ride the server-set
    # ``__turn_producer`` metadata key, which no HTTP body can reach.
    _MANAGED_AUTOMATION_PRODUCERS = {
        "watched_job": "watched_job",
        "cache_heartbeat": "heartbeat",
        # [A82 Stage 4e] Producer 5 (quota / transient retry R, trigger = the
        # pause's resume token) and producer 7 (respawned Manager's first turn,
        # trigger = the respawn token).
        "manager_transient_resume": "retry",
        "manager_quota_resume": "retry",
        "manager_respawn": "respawn",
        # [A115] First turn of an approved agent capacity request.
        "agent_capacity": "capacity",
    }
    _MANAGED_SOURCE_PRINCIPAL = {
        "web_session": "operator",
        "telegram_session": "telegram",
        "telegram": "telegram",
        "runtime": "runtime",
        # [A82 Stage 4b rework 2] An in-repo automation caller of the web route
        # (Manager MCP dispatch_worker) — a non-human turn: it never releases an
        # operator stop hold.
        "automation_session": "automation",
        "agent_session": "agent",
        # [A82 pre-cutover P1] /api/manager's first assignment turn: automation
        # (non-human; never releases an operator stop hold), keyed on its Case.
        "manager_invoke": "automation",
    }

    async def enroll_session_turn_queue(self, session_id: str) -> bool:
        """Enrollment is permanent and performed at session creation/migration."""
        from src.control.db import get_db
        from src.control.turn_queue import (
            BackingStoreError,
            LegacyExecutionRetiredError,
            TurnNotFoundError,
        )

        sid = (session_id or "").strip()
        db = get_db()
        if db is None:
            raise BackingStoreError("enrollment needs the canonical mesh DB", session_id=sid)
        if await asyncio.to_thread(self.session_store.get, sid, strict=True) is None:
            raise TurnNotFoundError("session not found", session_id=sid)
        if await self._session_turn_queue_enrolled(sid):
            return False
        raise LegacyExecutionRetiredError(
            "unenrolled session requires the cutover migration",
            session_id=sid,
        )

    async def unenroll_session_turn_queue(self, session_id: str) -> bool:
        """[A82 Stage 7 → 8b] The rollback (unenroll) exit is retired. Legacy
        session execution was deleted at the Stage-8b convergence cutoff, so an
        unenrolled session would have no pathway left (its turns could only
        fail): enrollment is the only mode. Always refuses with a typed 409."""
        from src.control.turn_queue import LegacyExecutionRetiredError

        sid = (session_id or "").strip()
        raise LegacyExecutionRetiredError(
            "unenroll is retired: legacy session execution no longer exists",
            session_id=sid,
        )

    async def _session_turn_queue_enrolled(self, session_id: str) -> bool:
        """Durable enrollment marker from the canonical DB (never a flag). No
        read at all while no session is enrolled; otherwise one offloaded read,
        failing closed when unreadable (see ``turn_admission.session_enrollment``)."""
        from src.control.db import get_db
        from src.control.turn_admission import session_enrollment

        return await session_enrollment(get_db(), session_id)

    async def _admit_managed_session_turn(self, task: Task) -> str:
        """Admit ``task`` as ONE durable managed turn for its enrolled session.

        Preserves the legacy admission semantics that matter (harness gate
        already ran in ``_enqueue_task``; Case/role lineage via the SAME
        ``_record_flow_run_start`` exactly once — join / attach / birth), then
        commits the bounded intent through the admission service. Nothing is
        acknowledged, emitted, or scheduled unless the row committed; a durable
        replay never writes lineage (no double flow / link). Does
        NOT touch BUSY / last_task_id / last_user_message / native id."""
        from src.control.db import _canonical_admission_hash, get_db
        from src.control.turn_admission import AdmissionRequest, admit_turn_async
        from src.control.turn_queue import (
            CarrierUpgradeRequiredError,
            ManagedUnsupportedError,
            TurnAdmission,
        )
        from src.control.turn_scheduler import notify_turn_queue_changed

        meta = task.metadata or {}
        sid = str(meta.get("session_id") or "").strip()
        source = str(meta.get("source") or "runtime")
        operation_id = str(meta.pop(self._TURN_OPERATION_META_KEY, "") or "").strip()
        producer = meta.pop(self._TURN_PRODUCER_META_KEY, None)
        if isinstance(producer, dict) and source == "manager_continuation":
            # [A82 Stage 4c] Producer 3: a Case continuation whose durable
            # token is linked to this deterministic turn in the admission txn.
            return await self._admit_managed_producer_turn(task, sid, producer)
        if isinstance(producer, dict) and producer.get(
            "turn_kind"
        ) == self._MANAGED_AUTOMATION_PRODUCERS.get(source):
            # [A82 Stage 4d] Producers 4 / 6: watched-job notification and cache
            # heartbeat — a durable trigger identity ⇒ one deterministic turn.
            return await self._admit_managed_producer_turn(task, sid, producer)
        if source not in self._MANAGED_PRODUCER1_SOURCES:
            raise ManagedUnsupportedError(
                f"producer '{source}' is not converted to managed admission yet; "
                "refusing unmanaged execution into an enrolled session",
                session_id=sid,
                source=source,
            )
        if meta.get("staged_file") is not None or meta.get("task_type") == "fetch_staged_file":
            # [A82 pre-cutover P2] Producer 8: a staged-file ref rides the turn's
            # intent; the carrier fetches it BEFORE invoking (a fetch failure is
            # a not-invoked release). A file-only delivery runs nothing in the
            # session: a protocol-0 control row, never a turn.
            ref = self._staged_file_ref(meta.get("staged_file"), sid)
            if meta.get("task_type") == "fetch_staged_file":
                return await self._deliver_staged_file_control(task, sid, ref)
            meta["staged_file"] = ref.model_dump()
        if meta.get("staged_files") is not None:
            meta["staged_files"] = [
                ref.model_dump() for ref in self._staged_file_refs(meta["staged_files"], sid)
            ]
        db = get_db()
        principal = self._MANAGED_SOURCE_PRINCIPAL.get(source, source)
        sender_session_id = (
            str(meta.pop("__turn_sender_session_id", "") or "") if source == "agent_session" else ""
        )
        sender_cap_hash = (
            str(meta.pop("__turn_sender_capability_hash", "") or "") if sender_session_id else ""
        )
        actor_identity = str(meta.pop(self._CASE_ACTOR_META_KEY, "") or "").strip() or None
        explicit = str(meta.pop(self._TURN_REQUESTER_META_KEY, "") or "").strip()
        requester = ""
        requester_unresolved: dict[str, Any] | None = None
        if source == "automation_session" and not sender_session_id:
            # [A104 R1] Who asked for this work. A self-asserted id (mcp_manager's
            # env) is TRUSTED ONLY IF VALID — it can be stale; otherwise resolve it
            # server-side, role-free (the Case member executing a turn). Anything
            # rejected or unresolvable is AUDITED, never silently dropped.
            join_case = str(meta.get(self._JOIN_CASE_META_KEY) or "").strip()
            problem = (
                (
                    await asyncio.to_thread(
                        db.explicit_requester_problem,
                        explicit,
                        sid,
                        join_case or None,
                    )
                )
                if explicit
                else "absent"
            )
            if problem is None:
                requester = explicit
            else:
                requester = (
                    await asyncio.to_thread(db.resolve_dispatch_requester, join_case, sid)
                    if join_case
                    else None
                ) or ""
                if explicit or not requester:
                    requester_unresolved = {
                        "reason": "explicit_requester_rejected"
                        if explicit
                        else "no_executing_member",
                        "explicit": explicit or None,
                        "problem": problem,
                        "resolved": requester or None,
                        "case_id": join_case or None,
                    }
        if source == "agent_session" and (not sender_session_id or not sender_cap_hash):
            raise ManagedUnsupportedError("agent send requires a validated sender")
        scope = (
            f"{principal}:{sender_session_id}:{sid}:instruction"
            if sender_session_id
            else f"{principal}:{sid}:instruction"
        )
        expected = meta.get("__expected_deliverable") if source == "automation_session" else None
        if expected:
            scope = f"{principal}:assignment:{join_case}:{requester}"
        # Original-request hash (design §4): target, body, attachments, options —
        # computed BEFORE lineage stamps the per-attempt flow ids.
        admission_hash = _canonical_admission_hash(
            {
                "session_id": sid,
                "prompt": task.prompt,
                "target_files": list(task.target_files or []),
                "type": getattr(task.type, "value", str(task.type)),
                "actor_identity": actor_identity,
                "metadata": {k: v for k, v in meta.items() if k != "session_id"},
            }
        )
        if not operation_id:
            # No client operation id ⇒ no replay protection (same as the legacy
            # path without an Idempotency-Key); the key is still non-NULL.
            operation_id = f"task:{task.id}"
        backend, carrier, offline = await asyncio.to_thread(self._managed_turn_route, task, sid)
        if (
            db is not None
            and meta.get("staged_files")
            and not await asyncio.to_thread(db.node_accepts_staged_files, carrier)
        ):
            raise CarrierUpgradeRequiredError(
                f"Worker '{carrier}' needs an update before it can receive several files "
                "in one message. Send one file at a time until then.",
                session_id=sid,
                node_id=carrier,
            )
        # Admit FIRST (no side effect before the durable decision): a refused
        # admission leaves no Case lineage. The row is inserted in the DURABLE
        # "lineage pending" state (never activatable) under this request's
        # writer token + lease; only after the Case lineage is written and
        # finalized (CAS on that state) can it be scheduled. A crash in between
        # is repaired by the scheduler's lineage recovery from the persisted
        # metadata — the turn never runs without its Case link.
        token = uuid.uuid4().hex
        request = AdmissionRequest(
            session_id=sid,
            task_id=task.id,
            body=task.prompt or "",
            payload=self._managed_intent_payload(task),
            backend=backend,
            machine_id=carrier,
            action="resume_session",
            turn_source=(
                "agent"
                if sender_session_id
                else "human"
                if source in ("web_session", "telegram_session", "telegram")
                else "system"
            ),
            turn_kind="instruction",
            operation_id=operation_id,
            idempotency_scope=scope,
            admission_hash=admission_hash,
            sender_session_id=sender_session_id or None,
            sender_capability_hash=sender_cap_hash or None,
            requester_session_id=requester or None,
            actor_identity=actor_identity,
            expected_deliverable=expected,
            flow_run_id=join_case if expected else None,
            lineage_token=None if sender_session_id else token,
        )
        admission = await admit_turn_async(
            db,
            request,
            fleet_cap=int(config.system.max_queue_size),
        )
        await self._mark_admitted_carrier_offline(admission, offline)
        if requester_unresolved and not admission.idempotent_replay:
            # Audit: an untrusted requester id was rejected (and maybe replaced by
            # the server-resolved one), or nobody could be resolved — in which
            # case this completion reaches no inbox. Never silent.
            if requester_unresolved.get("case_id"):
                await asyncio.to_thread(
                    db.append_flow_event,
                    requester_unresolved["case_id"],
                    "inbox.requester_unresolved",
                    "system",
                    entity_type="task",
                    entity_id=str(admission),
                    payload={"target_session_id": sid, **requester_unresolved},
                )
            logger.warning(
                "event=inbox_requester_unresolved task_id=%s target=%s detail=%s",
                admission,
                sid,
                requester_unresolved,
            )
        if admission.idempotent_replay:
            if admission.lineage_pending:
                # Never ack a replay without lineage: wait (bounded) for the live
                # writer, or run the recovery ourselves once its lease expired.
                await self._await_or_recover_lineage(str(admission))
            return admission
        # COMMITTED and ours — the convergent lineage procedure (join / attach /
        # birth); any failure ⇒ typed 503, the row stays lineage-pending.
        outcome, flow_run_id = (
            ("done", None)
            if sender_session_id
            else await self._write_managed_lineage(task, str(admission), token)
        )
        if outcome == "withdrawn":
            return TurnAdmission(
                str(admission),
                status="withdrawn",
                revision=admission.revision,
                queue_sequence=admission.queue_sequence,
                idempotent_replay=False,
            )
        logger.info(
            "event=managed_turn_admitted task_id=%s session_id=%s source=%s seq=%s",
            admission,
            sid,
            source,
            admission.queue_sequence,
        )
        self._emit_event("task_created", task, {"source": source, "managed": True})
        try:
            await _run_whole_step(lambda: self._record_managed_admission(task, source, flow_run_id))
        finally:
            notify_turn_queue_changed()  # the row is committed, whoever stops waiting
        return admission

    def _managed_turn_route(self, task: Task, sid: str) -> tuple[str, str, str | None]:
        """``(backend, carrier, offline reason)`` of a turn being admitted, from one
        read of its session. Blocking. Admission refuses a closed session and
        activation resolves the carrier again."""
        backend = self._resolve_task_backend(task)
        session = self.session_store.get(sid, strict=True)
        return (backend, *self._managed_admission_carrier(session, backend))

    def _record_managed_admission(self, task: Task, source: str, flow_run_id: str | None) -> None:
        """Telemetry and Case stage of a committed admission, in order. Blocking."""
        self._emit_turn_telemetry(
            "turn.accepted",
            task,
            {"task_id": task.id, "source": source},
        )
        self._emit_turn_telemetry(
            "turn.queued",
            task,
            {"priority": getattr(task.priority, "value", str(task.priority))},
        )
        self._record_flow_stage(flow_run_id, "objective_lock")

    def _staged_file_ref(self, raw: Any, sid: str) -> "StagedFileRef":
        """Validated ``StagedFileRef`` or a typed 422 (nothing admitted)."""
        from pydantic import ValidationError

        from src.control.turn_queue import MalformedTurnError, StagedFileRef

        try:
            return StagedFileRef.model_validate(raw)
        except ValidationError as e:
            raise MalformedTurnError(
                f"invalid staged_file reference: {e.errors()[0].get('msg', 'invalid')}"[:300],
                session_id=sid,
            ) from None

    def _staged_file_refs(self, raw: Any, sid: str) -> "list[StagedFileRef]":
        """Validated refs of a multi-file turn, or a typed 422. Names must differ:
        every file lands in the same ``uploads/`` directory."""
        from src.control.turn_queue import MAX_TURN_ATTACHMENTS, MalformedTurnError

        if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_TURN_ATTACHMENTS:
            raise MalformedTurnError(
                f"staged_files must list 1 to {MAX_TURN_ATTACHMENTS} files", session_id=sid
            )
        refs = [self._staged_file_ref(item, sid) for item in raw]
        if len({ref.filename.casefold() for ref in refs}) != len(refs):
            raise MalformedTurnError("staged_files contains duplicate file names", session_id=sid)
        return refs

    async def _deliver_staged_file_control(self, task: Task, sid: str, ref: "StagedFileRef") -> str:
        """[A82 pre-cutover P2] File-only delivery into an ENROLLED session: ONE
        protocol-0 ``fetch_staged_file`` control row (control rows stay protocol
        0 by design, §3 item 2) pinned to the session's managed carrier — no
        turn, no BUSY / last_task_id, no legacy gateway queue. Durable trigger
        identity = the staged file id (deterministic row id ⇒ a replay inserts
        nothing). Commit is verified before acknowledging."""
        from src.control.db import get_db
        from src.control.turn_queue import BackingStoreError

        task.id = f"fetch-staged-{ref.file_id}"

        def enqueue() -> str:
            # Nothing re-checks a control row, so its pin is read here, next to the insert.
            session = self.session_store.get(sid, strict=True)
            backend = self._resolve_task_backend(task)
            carrier, _offline = self._managed_admission_carrier(session, backend)
            action, payload = self._mesh_dispatch_payload(task, sid, session, socket.gethostname())
            db = get_db()
            db.enqueue_task(
                task_id=task.id,
                session_id=sid,
                machine_id=carrier,
                backend=backend,
                action=action,
                payload=payload,
            )
            if db.get_task(task.id) is None:
                raise BackingStoreError("file delivery row was not committed", session_id=sid)
            return carrier

        carrier = await _run_whole_step(enqueue)
        logger.info(
            "event=staged_file_delivery_enqueued task_id=%s session_id=%s node=%s",
            task.id,
            sid,
            carrier,
        )
        return task.id

    async def admit_capacity_turn(
        self,
        *,
        capacity_id: str,
        requester_session_id: str,
        session_id: str,
        turn_id: str,
        cwd: str,
        objective: str,
    ) -> str:
        """[A115] Admit an approved capacity request as its one managed turn."""
        task = self._make_task(
            description=(
                f"[Requested by agent session {requester_session_id}. Your final reply is "
                f"returned to it.]\n\n{objective}"
            ),
            session_id=session_id,
            cwd=cwd,
            source="agent_capacity",
        )
        self._stash_task_meta(task, self._TURN_ENROLLED_META_KEY, True)
        self._stash_task_meta(
            task,
            self._TURN_PRODUCER_META_KEY,
            {
                "turn_kind": "capacity",
                "turn_id": turn_id,
                "trigger": capacity_id,
                "requester_session_id": requester_session_id,
            },
        )
        return await self._enqueue_task(task)

    async def _admit_managed_producer_turn(
        self,
        task: Task,
        sid: str,
        producer: dict[str, Any],
    ) -> str:
        """[A82 Stage 4c] Admit a Case continuation as ONE managed turn with a
        DURABLE trigger identity: the turn id is derived from (token, session,
        attempt), the idempotency key is ``<token>#<attempt>`` under the
        automation principal (``turn_source='system'`` — it never releases an
        operator-stop hold), and the token is linked to the turn inside the
        admission transaction. A crash anywhere replays to the SAME id. Case
        lineage runs through the same convergent procedure as producer 1."""
        from src.control.db import _canonical_admission_hash, get_db
        from src.control.turn_admission import AdmissionRequest, admit_turn_async
        from src.control.turn_queue import TurnAdmission
        from src.control.turn_scheduler import notify_turn_queue_changed

        db = get_db()
        source = str((task.metadata or {}).get("source") or "manager_continuation")
        kind = str(producer.get("turn_kind") or "continuation")
        task.id = str(producer["turn_id"])
        backend, carrier, offline = await asyncio.to_thread(self._managed_turn_route, task, sid)
        lineage_token: str | None = uuid.uuid4().hex
        inbox_ids = [str(m) for m in (producer.get("inbox_message_ids") or [])]
        if inbox_ids:
            # [A104] An inbox wake: its trigger identity is the deterministic
            # (recipient, messages, attempt) turn id; the messages are claimed
            # pending → delivered in the admission txn. The Case is provenance
            # (stamped on the row, no Case link written) and no admission
            # telemetry is emitted, so a wake that never runs leaves no trace (I6).
            lineage_token = None
            trigger = {
                "operation_id": str(producer["turn_id"]),
                "admission_hash": _canonical_admission_hash(
                    {"session_id": sid, "inbox_wake": str(producer["turn_id"])}
                ),
                "coalesce_key": None,
                "inbox_message_ids": inbox_ids,
                "flow_run_id": producer.get("case_id") or None,
            }
        elif kind == "capacity":
            # [A115] The approved request is the trigger; it is consumed in the
            # admission txn. Standalone work: no Case lineage is written.
            lineage_token = None
            trigger = {
                "operation_id": str(producer["trigger"]),
                "admission_hash": _canonical_admission_hash(
                    {"session_id": sid, "capacity": str(producer["trigger"])}
                ),
                "requester_session_id": str(producer["requester_session_id"]),
            }
        elif kind == "continuation":
            token_id = str(producer["token_id"])
            attempt = int(producer["attempt"])
            trigger = {
                "operation_id": f"{token_id}#{attempt}",
                # The trigger identity IS the request: two racing ticks that
                # rendered a slightly different wake still collapse (no 409).
                "admission_hash": _canonical_admission_hash(
                    {"session_id": sid, "producer_token": token_id, "attempt": attempt}
                ),
                "coalesce_key": f"case:{producer['case_id']}:gen:{producer['generation']}",
                "producer_token": token_id,
                "producer_meta": {
                    "case_id": producer["case_id"],
                    "generation": int(producer["generation"]),
                    "session_id": sid,
                    "attempt": attempt,
                    "presented_task_ids": list(producer.get("presented_task_ids") or []),
                    "retired_group_ids": list(producer.get("retired_group_ids") or []),
                },
            }
        else:
            # [A82 Stage 4d] Watched job / heartbeat: the trigger key (job id /
            # heartbeat lease = window) is the idempotency key — permanent, so a
            # replay collapses even after the turn is terminal.
            trigger = {
                "operation_id": str(producer["trigger"]),
                "admission_hash": _canonical_admission_hash(
                    {"session_id": sid, "trigger": str(producer["trigger"]), "kind": kind}
                ),
                "coalesce_key": producer.get("coalesce_key"),
                "producer_token": producer.get("token_id"),
                "producer_meta": producer.get("producer_meta"),
                "expires_at": producer.get("expires_at"),
                "idle_only": bool(producer.get("idle_only")),
                # [A82 Stage 4e] a retry R names the failed turn A it retries.
                "parent_task_id": producer.get("parent_task_id"),
            }
        request = AdmissionRequest(
            session_id=sid,
            task_id=task.id,
            body=task.prompt or "",
            payload=self._managed_intent_payload(task),
            backend=backend,
            machine_id=carrier,
            action="resume_session",
            turn_source="system",
            turn_kind=kind,
            idempotency_scope=f"automation:{sid}:{kind}",
            lineage_token=lineage_token,
            **trigger,
        )
        admission = await admit_turn_async(
            db,
            request,
            fleet_cap=int(config.system.max_queue_size),
        )
        await self._mark_admitted_carrier_offline(admission, offline)
        if admission.idempotent_replay:
            if admission.lineage_pending:
                await self._await_or_recover_lineage(str(admission))
            return admission
        if inbox_ids:
            logger.info(
                "event=inbox_wake_admitted task_id=%s session_id=%s messages=%d seq=%s",
                admission,
                sid,
                len(inbox_ids),
                admission.queue_sequence,
            )
            notify_turn_queue_changed()
            return admission
        outcome, flow_run_id = (
            await self._write_managed_lineage(task, str(admission), lineage_token)
            if lineage_token
            else ("done", None)
        )
        if outcome == "withdrawn":
            return TurnAdmission(
                str(admission),
                status="withdrawn",
                revision=admission.revision,
                queue_sequence=admission.queue_sequence,
                idempotent_replay=False,
            )
        logger.info(
            "event=managed_producer_admitted task_id=%s session_id=%s source=%s trigger=%s seq=%s",
            admission,
            sid,
            source,
            trigger["operation_id"],
            admission.queue_sequence,
        )
        self._emit_event("task_created", task, {"source": source, "managed": True})
        try:
            await _run_whole_step(lambda: self._record_managed_admission(task, source, flow_run_id))
        finally:
            notify_turn_queue_changed()  # the row is committed, whoever stops waiting
        return admission

    class _LineageFenceLost(Exception):
        """The managed-lineage writer no longer owns the row's lineage lease."""

    class _LineageWithdrawn(Exception):
        """The turn was withdrawn while its lineage was pending."""

    def _managed_lineage_converge(
        self,
        task: Task,
        db: Any,
        fence: Callable[[], None],
    ) -> tuple[str | None, str | None]:
        """ONE convergent, idempotent managed-lineage procedure keyed on the task
        id — the live writer and recovery run exactly this. It mirrors EVERY
        write of the legacy ``_record_flow_run_start`` (A19/A36/A38/A26/A29/A47):

          * flag OFF: the task's dispatch-start flow_run;
          * (J) join: task link (created_by=manager) + ``task.attached``
            {membership: worker} + session affiliation role=worker + session
            ``worker`` link (created_by=manager);
          * (B) attach: task link (created_by=system) + ``task.attached`` + session
            affiliation (role resolved from the link);
          * (C) standalone: nothing;
          * (A) birth: flow_run (lineage columns: parent_flow_run_id /
            dispatched_by / dispatch_file / completion_criteria / objective) +
            ``flow.created`` + ``root_task`` link + session ``worker`` link +
            ``session.attached`` + affiliation role=worker + parent ``child_flow``
            link + parent ``task.dispatched``.

        Every step is get-or-create (flow_run keyed on task id; links unique;
        events at-most-once per (flow, type, entity)) and RAISES on DB error. A
        decision already durably taken by an earlier writer (own flow_run / a
        membership link) is re-used so a Case opening/closing in between cannot
        re-route a half-written lineage. ``fence()`` (lease + withdrawal) runs
        after the decision read and before every write group. Sync; run it in a
        worker thread. Returns (flow_run_id, case_id)."""
        prior = db.existing_task_lineage(task.id)
        fence()
        meta = task.metadata or {}
        session_id = str(meta.get("session_id") or "").strip()
        lineage = self._dispatch_lineage_fields(task)
        parent_fid = lineage.get("parent_flow_run_id")
        managed = bool(meta.get(self._MANAGED_CASE_META_KEY))
        join_case_id = str(meta.get(self._JOIN_CASE_META_KEY) or "").strip()

        def affiliate(case_id: str, role: str | None) -> None:
            if not session_id:
                return
            cur = db.get_session(session_id) or {}
            if role is None:
                if cur.get("current_case_id") == case_id:
                    return
                links = db.list_flow_links(
                    flow_run_id=case_id,
                    entity_type="session",
                    entity_id=session_id,
                )
                role = str(links[0].get("role") or "worker") if links else "worker"
            if cur.get("current_case_id") == case_id and cur.get("case_role") == role:
                return
            db.set_session_case(session_id, case_id, role)

        attach_case_id = str(meta.get(self._ATTACH_CASE_META_KEY) or "").strip()

        def member(case_id: str, joined: bool) -> tuple[str | None, str | None]:
            fence()
            self._stash_task_meta(task, self._CASE_ID_META_KEY, case_id)
            self._record_flow_link(
                case_id,
                "task",
                task.id,
                "task",
                created_by="manager" if joined else "system",
                strict=True,
            )
            self._record_flow_event(
                case_id,
                "task.attached",
                "system",
                entity_type="task",
                entity_id=task.id,
                payload={"membership": "worker"} if joined else None,
                strict=True,
                once=True,
            )
            if joined:
                affiliate(case_id, "worker")
                if session_id:
                    self._record_flow_link(
                        case_id,
                        "session",
                        session_id,
                        "worker",
                        created_by="manager",
                        strict=True,
                    )
            elif not attach_case_id:
                affiliate(case_id, None)
            # A pinned (continuation) attach never moves the session's current
            # Case: a wake for Case A is not a switch away from Case B.
            return None, case_id

        if prior is not None:
            # A reused decision whose Case has CLOSED since (close_case cleared
            # the affiliations): keep the membership that legacy had already
            # written, but write nothing more — no re-affiliation to a closed
            # Case and no event after `flow.closed`.
            prow = db.get_flow_run(prior["flow_run_id"])
            if prow is not None and (prow.get("status") or "") in db._CLOSED_STATUSES:
                fid = prior["flow_run_id"]
                if prior["kind"] == "member":
                    self._stash_task_meta(task, self._CASE_ID_META_KEY, fid)
                    return None, fid
                self._stash_task_meta(task, self._FLOW_RUN_META_KEY, fid)
                return fid, fid
        if prior is not None and prior["kind"] == "member":
            return member(prior["flow_run_id"], prior["flow_run_id"] == join_case_id)
        if prior is None:
            if attach_case_id:
                # [A82 Stage 4c rework] Pinned: the woken Case, or nothing (a
                # Case closed since ⇒ standalone; never a different Case).
                row = db.get_flow_run(attach_case_id)
                if row is not None and (row.get("status") or "") not in db._CLOSED_STATUSES:
                    return member(attach_case_id, False)
                return None, None
            if join_case_id:
                row = db.get_flow_run(join_case_id)
                if row is not None and (row.get("status") or "") not in db._CLOSED_STATUSES:
                    return member(join_case_id, True)
            watched_job_continuation = not parent_fid and str(
                lineage.get("dispatched_by") or ""
            ).startswith("watched_job:")
            if (not lineage or watched_job_continuation) and not managed and session_id:
                open_case_id = db.find_open_case_for_session(session_id)
                if open_case_id:
                    return member(open_case_id, False)
            if not lineage and not managed:
                return None, None
        # (A) BIRTH — converges on the flow_run created FOR this task.
        fence()
        create_fields = dict(lineage)
        criteria = meta.get(self._MANAGED_CASE_CRITERIA_KEY)
        if criteria:
            create_fields["completion_criteria"] = criteria
        fid = db.get_or_create_task_flow_run(
            task.id,
            "intent",
            objective_lock=meta.get(self._MANAGED_CASE_OBJECTIVE_KEY),
            **create_fields,
        )
        self._stash_task_meta(task, self._FLOW_RUN_META_KEY, fid)
        self._record_flow_event(
            fid,
            "flow.created",
            "system",
            to_state="intent",
            entity_type="task",
            entity_id=task.id,
            strict=True,
            once=True,
        )
        self._record_flow_link(fid, "task", task.id, "root_task", created_by="system", strict=True)
        if session_id:
            self._record_flow_link(
                fid, "session", session_id, "worker", created_by="system", strict=True
            )
            self._record_flow_event(
                fid,
                "session.attached",
                "system",
                entity_type="session",
                entity_id=session_id,
                payload={"role": "worker"},
                strict=True,
                once=True,
            )
            affiliate(fid, "worker")
        if parent_fid:
            self._record_flow_link(
                parent_fid,
                "flow",
                fid,
                "child_flow",
                created_by=lineage.get("dispatched_by"),
                strict=True,
            )
            self._record_flow_event(
                parent_fid,
                "task.dispatched",
                "system",
                entity_type="flow",
                entity_id=fid,
                payload={
                    "dispatched_by": lineage.get("dispatched_by"),
                    "dispatch_file": lineage.get("dispatch_file"),
                    "child_task_id": task.id,
                },
                strict=True,
                once=True,
            )
        return fid, fid

    async def _write_managed_lineage(
        self, task: Task, turn_id: str, token: str
    ) -> tuple[str, str | None]:
        """Run the convergent lineage procedure under the lease fence, then
        finalize (CAS). Returns ("done" | "withdrawn", flow_run_id). Raises a
        typed 503 on any DB error or a lost lease (the row stays lineage-pending
        and recovery re-runs the same procedure after the lease expires)."""
        from src.control.db import get_db
        from src.control.turn_queue import BackingStoreError

        db = get_db()

        def fence() -> None:
            own = db.turn_lineage_owner(turn_id)
            if own is None or own["status"] == "withdrawn" or own["lineage_state"] == "void":
                raise self._LineageWithdrawn(turn_id)
            if own["lineage_state"] != "pending" or own["lineage_token"] != token:
                raise self._LineageFenceLost(turn_id)

        try:
            flow_run_id, case_id = await asyncio.to_thread(
                self._managed_lineage_converge,
                task,
                db,
                fence,
            )
        except self._LineageWithdrawn:
            return "withdrawn", None
        except self._LineageFenceLost:
            if await asyncio.to_thread(db.turn_lineage_state, turn_id) == "done":
                return "done", None
            raise BackingStoreError(
                "managed turn lineage lease lost; recovery will retry",
                task_id=turn_id,
            )
        except Exception as e:  # any DB/lineage failure: fail closed, stay pending
            raise BackingStoreError(
                f"managed turn lineage write failed; recovery will retry: {e}",
                task_id=turn_id,
            )
        ok = await asyncio.to_thread(
            db.finalize_turn_lineage,
            turn_id,
            token,
            case_id,
            dict(task.metadata or {}),
        )
        if not ok:
            state = await asyncio.to_thread(db.turn_lineage_state, turn_id)
            if state == "done":
                return "done", flow_run_id
            if state == "void":
                return "withdrawn", None
            raise BackingStoreError(
                "managed turn lineage not finalized (lease lost); recovery will retry",
                task_id=turn_id,
            )
        return "done", flow_run_id

    async def _await_or_recover_lineage(self, turn_id: str) -> None:
        """A replay that finds its row lineage-pending: wait (bounded) for the
        live writer; if its lease expires, recover it here. Otherwise refuse
        with a typed 503 — never acknowledge a turn whose Case link is missing."""
        from src.control.db import get_db
        from src.control.turn_queue import BackingStoreError

        db = get_db()
        deadline = asyncio.get_running_loop().time() + self._LINEAGE_REPLAY_WAIT_SEC
        while True:
            if await asyncio.to_thread(db.turn_lineage_state, turn_id) != "pending":
                return
            row = await asyncio.to_thread(db.get_task, turn_id)
            if row is not None and await self._recover_managed_lineage(row):
                return
            if asyncio.get_running_loop().time() >= deadline:
                raise BackingStoreError(
                    "turn accepted but its Case lineage is still being written; retry",
                    task_id=turn_id,
                    retry_after=1,
                )
            await asyncio.sleep(0.05)

    async def _recover_managed_lineage(self, row: dict[str, Any]) -> bool:
        """Scheduler / replay lineage recovery for a lineage-pending row whose
        writer lease expired: CAS-claim it, rebuild the task from the persisted
        intent (``__join_case_id`` / lineage keys are in its metadata), write the
        lineage (reusing any partial prior write) and finalize. Returns True when
        finalized by this call."""
        from src.control.db import get_db

        db = get_db()
        turn_id = str(row["id"])
        token = uuid.uuid4().hex
        if not await asyncio.to_thread(
            db.claim_turn_lineage, turn_id, token, self._LINEAGE_LEASE_SEC
        ):
            return False
        task = self._task_from_managed_row(row)
        try:
            outcome, flow_run_id = await self._write_managed_lineage(task, turn_id, token)
        except Exception as e:  # noqa: BLE001 — stays pending; retried after the lease
            logger.warning("event=managed_lineage_recovery_failed task_id=%s err=%s", turn_id, e)
            return False
        logger.info(
            "event=managed_lineage_recovered task_id=%s outcome=%s flow_run_id=%s",
            turn_id,
            outcome,
            flow_run_id,
        )
        return outcome == "done"

    # ------------------------------------------------------------------ #
    # [A82 Stage 4b] Producer 2 — compaction, operator cancel/stop of the
    # ACTIVE managed turn, and session close with managed rows. Every path
    # below is reached only for an ENROLLED session (or a protocol-1 row);
    # while no session is enrolled none of them reads the DB.
    # ------------------------------------------------------------------ #
    _COMPACTION_PROMPT = "/compact"

    async def _admit_managed_compaction(
        self, session: Any, operation_id: str | None, for_owner: bool = True
    ) -> Any:
        """Admit ONE managed compaction turn (``turn_kind='compaction'``,
        action ``compact_session``) for an enrolled session. It is serialized
        by the session's active slot like any managed turn — it never runs
        concurrently with, and never interrupts, another managed turn. Durable
        trigger identity: scope ``operator:<sid>:compaction`` + the caller's
        operation id (web ``Idempotency-Key``), and the active coalesce key
        ``compaction:<sid>`` (a compaction already waiting/running absorbs a
        repeat). No Case lineage (legacy compaction records none). Returns an
        accepted envelope; the turn's own terminal outcome is its result."""
        from src.control.db import _canonical_admission_hash, get_db
        from src.control.turn_admission import AdmissionRequest, admit_turn_async
        from src.control.turn_scheduler import notify_turn_queue_changed
        from src.core.interfaces import ExecutionResult

        sid = str(session.session_id)
        backend = str(session.backend or "claude")
        if getattr(session, "access", None) is not None:
            from src.control.turn_queue import AccessUnavailableError

            # [#475] ``verbatim_prompts`` turns "/compact" into ordinary text.
            raise AccessUnavailableError("a restricted session cannot be compacted", session_id=sid)
        carrier, offline = await asyncio.to_thread(
            self._managed_admission_carrier, session, backend
        )
        turn_id = f"compact-{sid[:8]}-{uuid.uuid4().hex[:12]}"
        op = (operation_id or "").strip() or f"compact:{turn_id}"
        request = AdmissionRequest(
            session_id=sid,
            task_id=turn_id,
            body=self._COMPACTION_PROMPT,
            payload={
                "task_id": turn_id,
                "prompt": self._COMPACTION_PROMPT,
                "metadata": {"session_id": sid, "source": "compact", "task_origin": "runtime"},
                "task": {
                    "type": TaskType.ANALYZE.value,
                    "priority": TaskPriority.HIGH.value,
                    "created": now_iso(),
                    "title": "Compact session context",
                    "target_files": [],
                    "success_criteria": ["Context compacted"],
                    "context": "",
                },
            },
            backend=backend,
            machine_id=carrier,
            action="compact_session",
            # Only the owner's own turn releases the owner's stop.
            turn_source="operator" if for_owner else "system",
            turn_kind="compaction",
            operation_id=op,
            idempotency_scope=f"operator:{sid}:compaction",
            admission_hash=_canonical_admission_hash(
                {"session_id": sid, "turn_kind": "compaction"}
            ),
            coalesce_key=f"compaction:{sid}",
        )
        admission = await admit_turn_async(
            get_db(),
            request,
            fleet_cap=int(config.system.max_queue_size),
        )
        if not admission.coalesced:
            await self._mark_admitted_carrier_offline(admission, offline)
        notify_turn_queue_changed()
        if not admission.idempotent_replay and not admission.coalesced:
            from src.control.turn_queue import emit_turn_queue_changed

            # [A82 Stage 6 F3] post-commit UI invalidation (a new queued turn).
            emit_turn_queue_changed(
                sid, "admitted", turn_id=str(admission), status=admission.status
            )
        logger.info(
            "event=managed_compaction_admitted task_id=%s session_id=%s replay=%s coalesced=%s",
            admission,
            sid,
            admission.idempotent_replay,
            admission.coalesced,
        )
        return ExecutionResult(
            success=True,
            output=f"Compaction queued as turn #{admission.queue_sequence}",
            errors=[],
            parsed_output={
                "managed": True,
                "task_id": str(admission),
                "status": admission.status,
                "queue_sequence": admission.queue_sequence,
                "coalesced": bool(admission.coalesced),
            },
        )

    def _cancel_managed_turn_if_managed(
        self,
        task_id: str,
        *,
        actor: str = "operator",
        hold_session: bool = False,
    ) -> bool | None:
        """Operator cancel of ONE managed turn through the token-fenced ledger
        path (``MeshDB.request_turn_cancel``). None ⇒ not a managed row (the
        caller keeps the legacy path; no read at all while nothing is
        enrolled). Only the targeted attempt is affected — queued turns behind
        it are untouched. Typed failures propagate (fail closed)."""
        from src.control.db import get_db
        from src.control.turn_scheduler import notify_turn_queue_changed

        db = get_db()
        if db is None or db.any_session_enrolled() is False:
            return None
        row = db.get_task(task_id)
        if not row or int(row.get("queue_protocol") or 0) != 1:
            return None
        out = db.request_turn_cancel(task_id, actor=actor, hold_session=hold_session)
        if out.outcome == "cancelled":
            notify_turn_queue_changed()  # the slot freed: next head may activate
        if out.outcome in ("cancelled", "requested"):
            from src.control.turn_queue import emit_turn_queue_changed

            emit_turn_queue_changed(
                str(row.get("session_id") or ""),
                out.outcome,
                turn_id=task_id,
                status="cancelled" if out.outcome == "cancelled" else None,
            )
        if out.outcome == "requested" and out.node_id:
            # The control row is claimable now. Wake its carrier rather than
            # waiting for the idle poll's 30-second backoff. Polling remains the
            # recovery path if this existing, bounded best-effort nudge fails.
            from src.control.node_inspector import nudge_node_direct

            nudge_node_direct(out.node_id, db)
        logger.info(
            "event=managed_turn_cancel task_id=%s outcome=%s node=%s control=%s",
            task_id,
            out.outcome,
            out.node_id,
            out.control_task_id,
        )
        return out.outcome in ("cancelled", "requested")

    def stop_managed_session_turn(
        self,
        session: Any,
        *,
        pause_queue: bool = False,
    ) -> tuple[bool, str | None] | None:
        """Stop the managed slot holder or the observed autonomous Claude turn."""
        from src.control.db import get_db
        from src.control.turn_admission import session_enrollment_sync, set_queue_paused_sync
        from src.control.turn_queue import OwnershipConflictError

        db = get_db()
        sid = str(getattr(session, "session_id", "") or "")
        if not sid or not session_enrollment_sync(db, sid):
            return None
        native_enabled = (
            session.backend == "claude" and os.getenv("CLAUDE_NATIVE_SESSION_STATUS") == "1"
        )
        if pause_queue and not native_enabled:
            try:
                set_queue_paused_sync(db, sid, True)
            except OwnershipConflictError:
                pass  # closed meanwhile: nothing can activate there anyway
        active = db.get_active_turn(sid)
        if active:
            tid = str(active["id"])
            return (
                bool(self._cancel_managed_turn_if_managed(tid, hold_session=not native_enabled)),
                tid,
            )
        if native_enabled and db is not None:
            from src.control.node_inspector import nudge_node_direct
            from src.services.native_session_status import active_native_target

            target = active_native_target(db, session)
            if target:
                carrier, activity_id = target
                if db.request_autonomous_stop(sid, carrier, activity_id):
                    nudge_node_direct(carrier, db)
                    return (True, None)
        return (False, None)

    def _close_managed_session(
        self, session: Any, *, idle_worker_before: str | None = None
    ) -> str | None:
        """``SessionService.close_session`` hook. None ⇒ unenrolled (legacy
        close, no read while nothing is enrolled). For an ENROLLED session:

        1. ONE transaction: session ``closed`` + every queued turn withdrawn
           (admission and activation refuse a closed session in their own txn);
        2. void the Case lineage of each withdrawn turn (a child Case born for
           a turn that will never run is closed ``cancelled``, its parent gets a
           ``task.dispatch_voided`` so the audit trail records that it never ran,
           and the session's affiliation to it is cleared). The scheduler sweep
           re-runs anything left ``void`` (e.g. a writer lease still live);
        3. the ACTIVE turn is cancelled through the fenced path (its result /
           recovery commits ``cancelled``; ownership is released by that exit);
        4. the carrier that owns the session's process gets the existing
           ``close_session`` teardown (it waits for the in-flight turn first).
        Returns that carrier node id ("" if none). Every step is idempotent, so
        a retry after a typed failure converges."""
        from src.control.db import get_db
        from src.control.turn_admission import session_enrollment_sync
        from src.control.turn_scheduler import notify_turn_queue_changed

        db = get_db()
        sid = str(getattr(session, "session_id", "") or "")
        if not sid or not session_enrollment_sync(db, sid):
            return None
        closed = db.close_session_turns(
            sid, actor="operator", idle_worker_before=idle_worker_before
        )
        for turn_id in closed.withdrawn:
            try:
                self._void_withdrawn_lineage(turn_id)
            except Exception as e:  # noqa: BLE001 — stays `void`; the sweep re-runs it
                logger.warning("event=managed_void_lineage_deferred task_id=%s err=%s", turn_id, e)
        carrier = ""
        if closed.active_task_id:
            out = db.request_turn_cancel(closed.active_task_id, actor="session_close")
            carrier = out.node_id or ""
        carrier = carrier or self._managed_carrier_node(session)
        if (
            carrier
            and not closed.active_task_id
            and not self._carrier_may_hold_session(db, session, carrier)
        ):
            # [A82 Stage 8a, pre-cutover N-B] Nothing to tear down: the carrier
            # is not a registered node, or no carrier ever claimed a turn of
            # this session (e.g. a refused Manager invoke) — a teardown row
            # would only sit pending forever, pinned to that node.
            logger.info(
                "event=managed_close_teardown_skipped session_id=%s carrier=%s", sid, carrier
            )
            carrier = ""
        if carrier:
            self._dispatch_remote_close(session, node_id=carrier)
        notify_turn_queue_changed()
        logger.info(
            "event=managed_session_closed session_id=%s withdrawn=%d active=%s carrier=%s",
            sid,
            len(closed.withdrawn),
            closed.active_task_id,
            carrier,
        )
        return carrier

    def _carrier_may_hold_session(self, db: Any, session: Any, carrier: str) -> bool:
        """[A82 Stage 8a, N-B] Could ``carrier`` hold a backend process for
        ``session``? Only a REGISTERED node that has (or had) a native session
        or a claimed turn of it. Unknown ⇒ True (send the teardown)."""
        try:
            if db.get_node(carrier) is None:
                return False
            if str(getattr(session, "backend_session_id", "") or ""):
                return True
            return bool(db.session_ever_claimed(str(getattr(session, "session_id", "") or "")))
        except Exception:  # noqa: BLE001 — unknown: a harmless extra teardown row
            logger.warning(
                "event=managed_close_teardown_probe_failed carrier=%s", carrier, exc_info=True
            )
            return True

    def _void_withdrawn_lineage(self, turn_id: str) -> bool:
        """Void the Case lineage of a withdrawn managed turn — ONE convergent,
        idempotent, raising procedure keyed on the turn id (live closer and the
        scheduler sweep run exactly this; recovery is a re-run):

        * a Case BORN for the turn (own flow_run): parent ``task.dispatch_voided``
          (once), the child closed ``cancelled`` (force: nothing will ever meet
          its criteria), every session still affiliated to it cleared;
        * join/attach membership: left as written (legacy close parity — the
          task link is audit, the session affiliation belongs to the Case);
        * then ``void`` → ``voided`` (CAS).
        Returns False (nothing written) while the withdrawn writer's lineage
        lease is still live — it could still be mid-write; True once voided."""
        from src.control.db import _now as _db_now
        from src.control.db import get_db

        db = get_db()
        row = db.get_task(turn_id)
        if row is None or row.get("lineage_state") != "void":
            return True
        lease = row.get("lineage_lease_until")
        if lease and str(lease) > _db_now():
            return False
        prior = db.existing_task_lineage(turn_id)
        if prior is not None and prior["kind"] == "own_flow":
            fid = prior["flow_run_id"]
            frow = db.get_flow_run(fid) or {}
            parent = frow.get("parent_flow_run_id")
            if parent:
                db.append_flow_event_once(
                    parent,
                    "task.dispatch_voided",
                    "system",
                    entity_type="flow",
                    entity_id=fid,
                    payload={"child_task_id": turn_id, "reason": "turn_withdrawn"},
                )
            if (frow.get("status") or "") not in db._CLOSED_STATUSES:
                res = self.close_case(fid, outcome="cancelled", actor="system", force=True)
                after = db.get_flow_run(fid) or {}
                if (after.get("status") or "") not in db._CLOSED_STATUSES:
                    raise RuntimeError(
                        f"void lineage: child case {fid} not closed: {res.get('reason')}"
                    )
            for link in db.list_flow_links(flow_run_id=fid, entity_type="session"):
                db.clear_session_case_if(str(link.get("entity_id") or ""), fid)
        return bool(db.mark_lineage_voided(turn_id)) or db.turn_lineage_state(turn_id) == "voided"

    async def _void_withdrawn_lineage_async(self, row: dict[str, Any]) -> bool:
        """Scheduler sweep entry (off the event loop)."""
        return await asyncio.to_thread(self._void_withdrawn_lineage, str(row["id"]))

    _LINEAGE_LEASE_SEC = 30.0
    _LINEAGE_REPLAY_WAIT_SEC = 5.0

    def _managed_intent_payload(self, task: Task) -> dict[str, Any]:
        """Bounded sender intent + task spec (not the prepared execution payload)."""
        return {
            "task_id": task.id,
            "prompt": task.prompt,
            "metadata": dict(task.metadata or {}),
            "task": {
                "type": getattr(task.type, "value", str(task.type)),
                "priority": getattr(task.priority, "value", str(task.priority)),
                "created": task.created,
                "title": task.title,
                "target_files": list(task.target_files or []),
                "success_criteria": list(task.success_criteria or []),
                "context": task.context,
            },
        }

    def _task_from_managed_row(self, row: dict[str, Any]) -> Task:
        """Rebuild the runtime Task from a managed row's CURRENT persisted intent
        (prompt column = winning revision; payload = task spec + metadata)."""
        intent = row.get("payload")
        intent = json.loads(intent) if isinstance(intent, str) else dict(intent or {})
        spec = intent.get("task") or {}
        sid = str(row.get("session_id") or "")
        metadata = dict(intent.get("metadata") or {})
        metadata["session_id"] = sid
        type_enum = TaskType.ANALYZE
        for candidate in TaskType:
            if candidate.value == spec.get("type"):
                type_enum = candidate
                break
        return Task(
            id=str(row["id"]),
            type=type_enum,
            priority=TaskPriority.MEDIUM,
            status=TaskStatus.PENDING,
            created=str(spec.get("created") or row.get("created_at") or now_iso()),
            title=str(spec.get("title") or "Runtime task"),
            target_files=list(spec.get("target_files") or []),
            prompt=str(row.get("prompt") or ""),
            success_criteria=list(spec.get("success_criteria") or []),
            context=str(spec.get("context") or ""),
            metadata=metadata,
        )

    async def _prepare_managed_turn(
        self,
        head: dict[str, Any],
        row: dict[str, Any],
    ) -> "PreparedTurn":
        """Scheduler preparation seam (design §4/§5): rebuild the task from the
        CURRENT revision's intent, assemble restart/compact context ONCE for it,
        and build the carrier payload against the session's configuration AT
        ACTIVATION. Runs outside any DB transaction; never mutates the row."""
        from src.control.turn_queue import AccessUnavailableError
        from src.control.turn_scheduler import PreparedTurn, TurnObsolete

        reason = await self._managed_turn_obsolete(row)
        if reason:
            # [A82 Stage 4d] A withdrawn job notification's audit record is
            # written by the scheduler's withdrawal, in the SAME transaction.
            raise TurnObsolete(reason)
        task = self._task_from_managed_row(row)
        sid = str(row.get("session_id") or "")
        # Context is assembled once per prepared revision: clear the in-memory
        # once-guard so a re-preparation (stale revision) injects exactly once
        # into the fresh raw intent, and drop it afterwards (no growth).
        compaction = str(row.get("turn_kind") or "") == "compaction"
        self._compact_injected_ids.discard(task.id)
        try:
            if not compaction:  # [A82 Stage 4b] `/compact` stays a bare slash command
                await self._maybe_inject_restart_recovery_context(task)
                await self._maybe_inject_compact_context(task)
        finally:
            self._compact_injected_ids.discard(task.id)
        if row.get("assignment_id"):
            from src.control.db import get_db
            from src.control.delegated_assignment import (
                protected_case_assignment_context,
                worker_context,
            )

            assignment = await asyncio.to_thread(get_db().assignment_for_turn, task.id)
            context = worker_context(
                task.id,
                assignment["expected_deliverable"],
                protected_case=bool(assignment.get("protected_case")),
            )
            if assignment.get("protected_case"):
                context += "\n\n" + protected_case_assignment_context(assignment)
            if task.id != assignment["assignment_id"]:
                context += f"\nOriginating assignment {assignment['assignment_id']}: {assignment['objective']}"
            if assignment["checkpoint"]:
                context += "\nLast worker checkpoint: " + assignment["checkpoint"]
            if assignment["issue"]:
                context += f"\nRecovery reason: {assignment['issue']}."
                if assignment["job_id"]:
                    context += f" Last launched job: {assignment['job_id']}."
                context += " Inspect existing work before launching or reporting."
            task.prompt = f"{task.prompt}\n\n{context}"
        if row.get("turn_source") == "agent" and row.get("sender_session_id"):
            task.prompt = (
                f"[mesh instruction from session {row['sender_session_id']}]\n"
                "This request came from another agent. Follow your existing authority and "
                "return the useful result in your final response.\n\n"
                f"{task.prompt}"
            )

        def route() -> tuple[Any, str]:
            # Strict: without its session the turn would lose its pin and its conversation.
            session = self.session_store.get(sid, strict=True) if sid else None
            # Re-resolved at activation (a repin while queued applies; a carrier
            # that deregistered makes the head back off instead of activating).
            return session, self._managed_carrier_assignment(session, str(row.get("backend") or ""))

        try:
            session, machine_id = await asyncio.to_thread(route)
        except AccessUnavailableError as e:
            # [#475] A restricted turn never waits for a carrier: withdrawn.
            raise TurnObsolete(e.code) from None
        action, payload = self._mesh_dispatch_payload(task, sid, session, socket.gethostname())
        if compaction:
            action = "compact_session"
            payload["action"] = action
        # A crashed worker is noticed only when it registers again, so a turn prepared
        # before that has no summary in its prompt. The worker adds this one if it
        # holds no process for the session. Other backends resume natively.
        elif (
            action in ("create_session", "resume_session")
            and session is not None
            and session.backend == "claude"
            and (session.driver_status != "lost" or not session.backend_session_id)
        ):
            payload["restart_summary"] = await self._restart_summary(
                sid, first_turn=not session.backend_session_id
            )
        # Keep the task spec so a row returned to `queued` (dead carrier) can be
        # re-prepared from the same intent.
        spec = (
            json.loads(row["payload"])
            if isinstance(row.get("payload"), str)
            else dict(row.get("payload") or {})
        ).get("task")
        if spec:
            payload["task"] = spec
        return PreparedTurn(action=action, payload=payload, machine_id=machine_id)

    async def _managed_turn_obsolete(self, row: dict[str, Any]) -> str | None:
        """[A82 Stage 4c] Activation-time revalidation of queued AUTOMATION work
        (design §3.10/§7) — rows admitted under the automation principal
        (Manager dispatch, Case continuation). Human/operator/runtime turns never
        silently disappear ⇒ None with no read. An automation turn of a Case
        that is now blocked/closed is obsolete (4b residual 4). A continuation is also obsolete once its token
        is no longer linked, the Case's Manager binding changed, or none of the
        work it presents is still unresolved (an intervening review drained it).
        Returns the reason, or None to activate."""
        from src.control.db import get_db

        if str(row.get("turn_source") or "") != "system" or not str(
            row.get("idempotency_scope") or ""
        ).startswith("automation:"):
            return None
        db = get_db()
        if str(row.get("turn_kind") or "") == "heartbeat":
            # [A82 Stage 4d] Optional automation: idle-only + revalidated
            # owner / quota / cache evidence at activation (design §7).
            reason = await self._managed_heartbeat_obsolete(db, row)
            if reason:
                return reason
        if str(row.get("turn_kind") or "") in ("retry", "respawn"):
            # [A82 Stage 4e] Producers 5 / 7: token still linked, the token's
            # Case open, Manager binding, and (retry) the pause still current.
            reason = await self._managed_recovery_obsolete(db, row)
            if reason:
                return reason
        continuation = str(row.get("turn_kind") or "") == "continuation"
        if (
            continuation
            and await asyncio.to_thread(db.continuation_token_for_turn, str(row["id"])) is not None
        ):
            # A pre-inbox (cont: token) wake: the inbox owns delivery now.
            return "superseded_by_inbox"
        case_id = str(row.get("flow_run_id") or "")
        if not case_id:
            return await self._inbox_wake_obsolete(db, row) if continuation else None
        case = await asyncio.to_thread(db.get_flow_run, case_id)
        status = str((case or {}).get("status") or "").strip().lower()
        if case is None:
            return "case_missing" if continuation else None
        if status == "blocked":
            return "case_blocked"
        if status in db._CLOSED_STATUSES:
            return "case_closed"
        # [A82 Stage 4e review F2] Any automation kind carrying a Case (wake,
        # watched job, heartbeat, ...) on a REPLACED Manager seat is obsolete:
        # head selection exempts it from the binding gate only so it can be
        # withdrawn here, never re-selected forever. A withdrawn wake's messages
        # return to pending and follow the rebind record (D4).
        if await asyncio.to_thread(db.turn_held_by_case_rebind, str(row["id"])):
            return "manager_rebound"
        return await self._inbox_wake_obsolete(db, row) if continuation else None

    async def _inbox_wake_obsolete(self, db: Any, row: dict[str, Any]) -> str | None:
        """[A104 I3] THE SAME read the producer used: a wake is still worth running
        iff a message it carries is still in flight on it (not acked by a tagged
        review, not killed)."""
        view = await asyncio.to_thread(
            lambda: db.pending_for(
                str(row.get("session_id") or ""),
                case_id=(row.get("flow_run_id") or None),
                exact_case=True,
            )
        )
        return None if view.carried_by(str(row["id"])) else "reviewed"

    class _RespawnBindingPending(Exception):
        """[A82 Stage 4e] A respawn turn whose new session is not yet bound as
        the Case's Manager: NOT obsolete — activation is deferred (the head is
        marked blocked and retried) until the respawn procedure binds it, so
        the role boot never runs without case_role=manager."""

    async def _managed_recovery_obsolete(self, db: Any, row: dict[str, Any]) -> str | None:
        """[A82 Stage 4e] Activation-time revalidation of a queued retry R
        (producer 5) or respawn first turn (producer 7). Obsolete when its
        trigger token is no longer linked, the TOKEN's Case is blocked /
        closed / unknown, the Case's Manager is another session (rebound), or —
        for a retry — the pause it retries is no longer the current one (an
        operator resume, a decline or a respawn superseded it). A respawn turn
        whose session was never bound yet raises ``_RespawnBindingPending``."""
        from src.control.db import QUOTA_RESUME_ACTION

        kind = str(row.get("turn_kind") or "")
        sid = str(row.get("session_id") or "")
        token = await asyncio.to_thread(db.continuation_token_for_turn, str(row["id"]))
        if token is None:
            return f"{kind}_unlinked"
        payload = token.get("payload") or {}
        case_id = str(payload.get("case_id") or "")
        case = await asyncio.to_thread(db.get_flow_run, case_id) if case_id else None
        if case is None:
            return "case_missing"
        status = str(case.get("status") or "").strip().lower()
        if status == "blocked":
            return "case_blocked"
        if status in db._CLOSED_STATUSES:
            return "case_closed"
        manager = await asyncio.to_thread(db.case_manager_session_id, case_id)
        if str(manager or "") != sid:
            if kind == "respawn":
                bound = await asyncio.to_thread(
                    lambda: db.list_flow_links(
                        flow_run_id=case_id,
                        entity_type="session",
                        entity_id=sid,
                        role="manager",
                    )
                )
                if not bound:
                    # A different Manager may have been bound while the new
                    # session/turn was being created. Only the original dead
                    # Manager's binding means this respawn is still pending;
                    # a later binding makes the queued turn obsolete.
                    if str(manager or "") != str(payload.get("dead_session_id") or ""):
                        return "manager_rebound"
                    raise self._RespawnBindingPending("respawn_binding_pending")
            return "manager_rebound"
        if kind == "retry" and payload.get("pause_event_id") is not None:
            quota = str(token.get("action") or "") == QUOTA_RESUME_ACTION
            pause = await asyncio.to_thread(
                db.case_quota_pause if quota else db.transient_pause,
                case_id,
            )
            if pause is None or str(pause.get("event_id")) != str(payload.get("pause_event_id")):
                return "pause_superseded"
        return None

    async def _managed_heartbeat_obsolete(self, db: Any, row: dict[str, Any]) -> str | None:
        """[A82 Stage 4d] Activation-time revalidation of a queued cache
        heartbeat: withdrawn unless its window lease is still linked, the
        session is still idle by the ledger (no other open work, not held /
        closed / paused), heartbeat automation is still on, the controller is
        still active (its owners are live), quota is available, no Case pause
        owns the Manager and the cache evidence still clears the threshold."""
        from src.control.db import cache_heartbeat_active_enabled

        turn_id = str(row["id"])
        sid = str(row.get("session_id") or "")
        # Action-agnostic: the producer token (here the window lease) still
        # LINKED to this turn.
        lease = await asyncio.to_thread(db.continuation_token_for_turn, turn_id)
        if lease is None:
            return "heartbeat_unlinked"
        idle = await asyncio.to_thread(lambda: db.heartbeat_eligible(sid, exclude_turn_id=turn_id))
        if not idle:
            return "session_not_idle"
        if not cache_heartbeat_active_enabled():
            return "heartbeat_disabled"
        hb = await asyncio.to_thread(
            db.get_cache_heartbeat, str(lease["payload"].get("heartbeat_id") or "")
        )
        if hb is None or str(hb.get("status") or "") != "active":
            return "heartbeat_stopped"
        if not self._cache_heartbeat_quota_available():
            return "quota_exhausted"
        if await asyncio.to_thread(self._cache_heartbeat_blocked_by_case_pause, db, hb):
            return "case_pause_active"
        if not await asyncio.to_thread(_cache_heartbeat_evidence_sufficient, db, sid):
            return "cache_below_threshold"
        return None

    def _managed_carrier_assignment(self, session: Any, backend: str) -> str:
        """Registered carrier node id that will claim this session's managed
        turns (design §3.7/§5). A session pinned to another node stays there
        (never relocated). An unpinned or host-pinned session goes to this
        host's configured local carrier (``MESH_LOCAL_CARRIER_NODE_ID`` — the
        daemon's WORKER_NODE_ID); a hostname is used only if a carrier actually
        REGISTERED under exactly that id. The target must have registered
        ``backend`` as managed-capable, else a typed 503 refusal: a turn nobody
        can claim is never accepted."""
        from src.control.db import get_db
        from src.control.turn_queue import CarrierOfflineError, CarrierUnavailableError

        target = self._managed_carrier_node(session)
        if not target:
            raise CarrierUnavailableError(
                "no managed carrier for an unpinned session: set MESH_LOCAL_CARRIER_NODE_ID",
                session_id=getattr(session, "session_id", None),
            )
        db = get_db()
        self._require_access_carrier(db, session, target, backend)
        if db is None or backend not in db.node_managed_backends(target):
            if db is not None and self._queue_turns_for_offline_carrier(db, target, backend):
                raise CarrierOfflineError(
                    f"managed carrier '{target}' is offline (registered for '{backend}')",
                    session_id=getattr(session, "session_id", None),
                    node_id=target,
                )
            raise CarrierUnavailableError(
                f"no registered managed-capable carrier '{target}' for backend '{backend}'",
                session_id=getattr(session, "session_id", None),
                node_id=target,
            )
        return target

    def _require_access_carrier(self, db: Any, session: Any, node_id: str, backend: str) -> None:
        """[#475] Refuse a restricted session's turn unless the assigned carrier
        is live and enforces its level. This comes before the offline-carrier
        policy, so such a turn is never queued for a carrier nobody can check."""
        level: object = getattr(session, "access", None)
        root: object = getattr(session, "access_read_root", None)
        if level is None and root is None:
            return
        from src.control.turn_queue import AccessUnavailableError, AccessViolatedError

        sid = getattr(session, "session_id", None)
        if level == VIOLATED_ACCESS:
            raise AccessViolatedError(
                "the engine broke this session's access level; replace the session",
                session_id=sid,
            )
        try:
            policy = parse_access(level, root)
        except AccessError as exc:
            raise AccessUnavailableError(str(exc), session_id=sid) from exc
        if (
            policy is None
            or db is None
            or not db.node_offers_access(node_id, backend, policy.level.value)
        ):
            raise AccessUnavailableError(
                f"carrier '{node_id}' does not enforce access level "
                f"'{policy.level.value if policy else ''}' for backend '{backend}'",
                session_id=sid,
                node_id=node_id,
            )

    # [A82 Stage 8a] No-carrier policy — the ONE switch (operator decision
    # pending). True: with MESH_ENABLED=false (single box, no task server, so
    # no managed carrier can ever claim) every SESSION turn is refused with a
    # typed 503 ``carrier_required`` before anything is admitted; one-offs
    # keep running locally. False: session turns follow the normal routing
    # (an enrolled session is admitted to its managed carrier).
    _REFUSE_SESSION_TURNS_WITHOUT_MESH = True

    def refuse_unenrolled_session_turn(self, session_id: str, *, enrolled: bool) -> None:
        """Raise ``LegacyExecutionRetiredError`` (409) for a session turn whose
        session is not enrolled. Legacy session execution was deleted at the A82
        Stage-8b convergence cutoff: session turns run only on the managed queue,
        so a non-enrolled session turn has no pathway and is refused."""
        if not enrolled:
            from src.control.turn_queue import LegacyExecutionRetiredError

            raise LegacyExecutionRetiredError(
                "this session is not on the managed turn queue and legacy session "
                "execution is retired; start a new session",
                session_id=session_id,
            )

    def _require_session_carrier_mode(self, session_id: str | None) -> None:
        """Raise ``CarrierRequiredError`` for a session turn in a deployment
        without a managed carrier (see ``_REFUSE_SESSION_TURNS_WITHOUT_MESH``)."""
        if self._REFUSE_SESSION_TURNS_WITHOUT_MESH and not config.mesh.enabled:
            from src.control.turn_queue import CarrierRequiredError

            raise CarrierRequiredError(
                "session turns need a managed carrier: enable the mesh (MESH_ENABLED) "
                "and run a worker carrier; one-off tasks still run here",
                session_id=session_id,
            )

    # [A82 pre-cutover] Offline-carrier admission policy — the ONE switch
    # (operator decision pending). True: a new managed turn whose carrier
    # REGISTERED the backend as managed but is offline / heartbeat-stale is
    # admitted queued (``carrier_offline: <node>``) and activates when that
    # carrier returns — host affinity "pinned = host-or-nothing; fallback =
    # wait/requeue". False: refused 503 like an unknown carrier. A node that
    # never registered managed support, or does not exist, is 503 either way.
    _QUEUE_TURNS_FOR_OFFLINE_CARRIER = True

    def _queue_turns_for_offline_carrier(self, db: Any, node_id: str, backend: str) -> bool:
        """Whether admission may queue a turn for the registered-but-offline
        carrier ``node_id`` (see ``_QUEUE_TURNS_FOR_OFFLINE_CARRIER``)."""
        return bool(self._QUEUE_TURNS_FOR_OFFLINE_CARRIER) and backend in db.node_managed_backends(
            node_id,
            live=False,
        )

    def _managed_admission_carrier(self, session: Any, backend: str) -> tuple[str, str | None]:
        """Admission-time carrier: ``(node_id, None)`` for a live carrier, or
        ``(node_id, blocked_reason)`` when the offline-carrier policy admits
        the turn queued for a registered-but-offline carrier. Any other
        unavailability raises the typed 503 (nothing admitted).

        [A82 Stage 8a] Before ANY carrier lookup: a retired backend is a typed
        410 (``backend_retired``) and a deployment without a managed carrier
        a typed 503 (``carrier_required``)."""
        from src.backends.registry import retired_backend_reason
        from src.control.turn_queue import BackendRetiredError, CarrierOfflineError

        sid = getattr(session, "session_id", None)
        if retired_backend_reason(backend):
            raise BackendRetiredError(
                retired_backend_reason(backend), session_id=sid, backend=backend
            )
        self._require_session_carrier_mode(sid)
        try:
            return self._managed_carrier_assignment(session, backend), None
        except CarrierOfflineError as offline:
            return str(offline.context.get("node_id") or ""), offline.blocked_reason

    async def _mark_admitted_carrier_offline(self, admission: Any, reason: str | None) -> None:
        """Make a freshly admitted turn's ``carrier_offline`` reason visible at
        once (bounded backoff). Best-effort: the scheduler sets the same reason
        on its next activation attempt, so a failed write loses nothing."""
        if not reason or getattr(admission, "idempotent_replay", False):
            return
        from src.control.db import get_db

        try:
            await asyncio.to_thread(get_db().mark_turn_blocked, str(admission), reason)
        except Exception:  # noqa: BLE001 — visibility only; see docstring
            logger.warning("event=carrier_offline_mark_failed task_id=%s", admission, exc_info=True)

    def _managed_carrier_node(self, session: Any) -> str:
        """The carrier node id an enrolled session's managed turns are assigned
        to (no liveness/registration check): a pin to another node, else this
        host's ``MESH_LOCAL_CARRIER_NODE_ID``, else the pin; "" if none."""
        from src.services.native_session_status import managed_carrier_node

        return managed_carrier_node(getattr(session, "machine_id", None))

    def _start_turn_scheduler(self) -> None:
        """Start the single managed-turn scheduler loop when a mesh DB exists and
        share the legacy queue's allowance with managed admission (design §8).
        Idle cost: one bounded pass at start, then it sleeps until a hint unless
        queued managed rows exist (3 s fallback only then)."""
        from src.control.db import get_db

        if self._turn_scheduler_task and not self._turn_scheduler_task.done():
            return
        db = get_db()
        if db is None:
            return
        from src.control.turn_admission import ALLOWANCE
        from src.control.turn_scheduler import TurnScheduler

        ALLOWANCE.register_legacy_probe(self.task_queue.qsize)
        self.task_queue.share_allowance(ALLOWANCE)
        self._turn_scheduler = TurnScheduler(
            db,
            self._prepare_managed_turn,
            recover_lineage=self._recover_managed_lineage,
            void_lineage=self._void_withdrawn_lineage_async,
        )
        self._turn_scheduler_task = asyncio.create_task(
            self._turn_scheduler.run(),
            name="turn-scheduler",
        )

    def _start_managed_effects_consumer(self) -> None:
        """[A84] Start the gateway-side consumer of managed-turn completions.
        The completion commits in the task-server process (another process in
        production), so the consumer discovers it through the DB on the
        shared turn signal, with a polling backstop for lost hints."""
        from src.control.db import get_db
        from src.control.turn_scheduler import FALLBACK_INTERVAL_SEC

        task = getattr(self, "_managed_effects_task", None)
        if task and not task.done():
            return
        if get_db() is None:
            return
        self._managed_effects_task = asyncio.create_task(
            self._managed_effects_loop(FALLBACK_INTERVAL_SEC),
            name="managed-turn-effects",
        )

    # [A82 Stage 8a] Carrier-coverage monitor cadence (startup + periodic).
    # [review F6] Carriers (re)register with the task server — a separate
    # process in the Docker deployment — so the gateway cannot be hinted; a
    # 60 s re-check (one sessions GROUP BY + a few node reads) bounds how long
    # a carrier that was briefly stale at gateway start stays "missing".
    _CARRIER_COVERAGE_INTERVAL_SEC = 60.0

    def _start_owner_token_watch(self) -> None:
        """Count uses of the raw owner token until there are none (``owner_token_watch``)."""
        from src.control.db import get_db

        task = getattr(self, "_owner_token_watch_task", None)
        if (task and not task.done()) or get_db() is None:
            return
        self._owner_token_watch_task = asyncio.create_task(
            self._owner_token_watch_loop(), name="owner-token-watch"
        )

    async def _owner_token_watch_loop(self) -> None:
        """One pass per minute; an error is logged and the next pass tries again."""
        from src.control.owner_token_watch import INTERVAL_SEC

        while getattr(self, "running", False):
            (result,) = await asyncio.gather(
                self.owner_token_watch_pass(datetime.now(UTC)), return_exceptions=True
            )
            if isinstance(result, BaseException):
                logger.warning("event=owner_token_watch_failed err=%r", result)
            await asyncio.sleep(INTERVAL_SEC)

    async def owner_token_watch_pass(self, now: datetime) -> bool:
        """Store the counted uses, then tell the owner if there is something new. True
        when a message was delivered."""
        from src.control import caller_identity
        from src.control import owner_token_watch as watch
        from src.control.control_api import _has_owner_token
        from src.control.db import get_db

        db = get_db()
        if db is None:
            return False

        def due() -> watch.Notice | None:
            caller_identity.flush_owner_token_uses(db.store_owner_token_uses)
            db.prune_caller_records(now)
            # Sent by an earlier pass that could not record it: record it, never resend.
            if sent := getattr(self, "_owner_token_sent", None):
                db.owner_notice_delivered(*sent)
            # Without a token of the owner's own there is nothing to count or retire.
            return db.owner_token_notice(now) if _has_owner_token() else None

        notice = await asyncio.to_thread(due)
        self._owner_token_sent = None
        tried: datetime | None = getattr(self, "_owner_token_tried", None)
        if notice is None or (tried is not None and now - tried < watch.RETRY_AFTER):
            return False
        self._owner_token_tried = now
        if not await self.notifier.notify_owner(notice.title, notice.text, url="/system"):
            return False
        self._owner_token_sent = (notice, now)

        await asyncio.to_thread(db.owner_notice_delivered, notice, now)
        self._owner_token_sent = None
        return True

    def _start_carrier_coverage_monitor(self) -> None:
        """[A82 Stage 8a] Startup + periodic check that every (carrier,
        backend) pair an open session routes to has a live managed carrier."""
        from src.control.db import get_db

        task = getattr(self, "_carrier_coverage_task", None)
        if (task and not task.done()) or get_db() is None:
            return
        self._carrier_coverage_task = asyncio.create_task(
            self._carrier_coverage_loop(self._CARRIER_COVERAGE_INTERVAL_SEC),
            name="managed-carrier-coverage",
        )

    async def _carrier_coverage_loop(self, interval_sec: float) -> None:
        """One coverage check per ``interval_sec``; errors contained."""
        while getattr(self, "running", False):
            try:
                await asyncio.to_thread(self.check_managed_carrier_coverage)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 — next pass retries
                logger.warning("event=managed_carrier_coverage_failed err=%s", e)
            await asyncio.sleep(interval_sec)

    def check_managed_carrier_coverage(self) -> list[dict[str, Any]]:
        """[A82 Stage 8a] The (carrier, backend) pairs of open sessions that NO
        live managed carrier covers — their turns are refused (503) or wait
        queued (offline-carrier policy). Logs ``event=managed_carrier_missing``
        per pair when the set changes and keeps the list for ``/health``
        (``coverage_ok``) and ``/api/turn-queue/coverage``. Retired-backend sessions
        are counted apart (their turns are refused 410 by design)."""
        from types import SimpleNamespace

        from src.backends.registry import is_retired_backend
        from src.control.db import get_db

        db = get_db()
        if db is None:
            return []
        missing: list[dict[str, Any]] = []
        retired = 0
        live: dict[str, list[str]] = {}
        for route in db.open_session_routes():
            backend = str(route.get("backend") or "")
            if is_retired_backend(backend):
                retired += int(route.get("sessions") or 0)
                continue
            pin = str(route.get("machine_id") or "")
            carrier = self._managed_carrier_node(SimpleNamespace(machine_id=pin))
            if carrier and carrier not in live:
                live[carrier] = db.node_managed_backends(carrier)
            if not carrier or backend not in live.get(carrier, []):
                missing.append(
                    {
                        "carrier": carrier or None,
                        "pin": pin or None,
                        "backend": backend,
                        "sessions": int(route.get("sessions") or 0),
                    }
                )
        if missing != getattr(self, "_managed_carrier_missing", None):
            # Logged on startup and whenever the uncovered set changes (the
            # 60 s re-check would otherwise repeat the same lines).
            for gap in missing:
                logger.warning(
                    "event=managed_carrier_missing carrier=%s pin=%s backend=%s sessions=%d",
                    gap["carrier"],
                    gap["pin"],
                    gap["backend"],
                    gap["sessions"],
                )
            if not missing and getattr(self, "_managed_carrier_missing", None):
                logger.info("event=managed_carrier_coverage_restored")
        self._managed_carrier_missing = missing
        self._retired_backend_sessions = retired
        return missing

    async def _managed_effects_loop(self, interval_sec: float) -> None:
        """[A84] One bounded drain per ``interval_sec``. While nothing is
        enrolled it reads only on every ``MANAGED_EFFECTS_IDLE_SWEEP_EVERY``-th
        pass (incl. the first), so rows left behind by a later unenroll still
        drain. Errors are contained; the loop never dies on a bad pass."""
        from src.control.db import get_db
        from src.control.turn_scheduler import notify_turn_queue_changed, subscribe_turn_changes

        with subscribe_turn_changes() as changes:
            passes = 0
            signaled = False
            while getattr(self, "running", False):
                changes.clear()
                try:
                    db = get_db()
                    if db is not None and (
                        signaled
                        or passes % MANAGED_EFFECTS_IDLE_SWEEP_EVERY == 0
                        or await asyncio.to_thread(db.any_session_enrolled) is not False
                    ):
                        if await self._drain_managed_turn_effects_once(db):
                            notify_turn_queue_changed()
                        if await self._app_run_pass(db):
                            notify_turn_queue_changed()
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # noqa: BLE001 — next pass retries
                    logger.warning("event=managed_effects_pass_failed err=%s", e)
                passes += 1
                signaled = await changes.wait(interval_sec)

    # [#475] Old app runs are cleared this often, one bounded batch at a time.
    _APP_RUN_RETENTION_INTERVAL_SEC = 600.0

    async def _app_run_pass(self, db: Any) -> int:
        """[#475] Settle open app runs (output check, retry, timeouts), and now and
        then clear the old ones. An error leaves the runs for the next pass."""
        from src.control.app_run_settle import (
            NodeSilence,
            clear_expired_app_runs,
            settle_app_runs,
        )

        silence: NodeSilence = getattr(self, "_app_node_silence", None) or NodeSilence()
        self._app_node_silence = silence

        def run() -> int:
            changed = settle_app_runs(
                db,
                self.session_store,
                silence,
                queue_timeout_sec=config.system.app_run_queue_timeout_sec,
            )
            due: float = getattr(self, "_app_run_retention_due", 0.0)
            if time.monotonic() >= due:
                self._app_run_retention_due = (
                    time.monotonic() + self._APP_RUN_RETENTION_INTERVAL_SEC
                )
                clear_expired_app_runs(db, self.session_store)
            return changed

        (result,) = await asyncio.gather(asyncio.to_thread(run), return_exceptions=True)
        if isinstance(result, BaseException):
            logger.warning("event=app_run_pass_failed err=%s", type(result).__name__)
            return 0
        return result

    async def _drain_managed_turn_effects_once(self, db: Any) -> int:
        """[A84] Drain up to ``MANAGED_EFFECTS_BATCH`` terminal managed turns
        with effects outstanding, one row at a time (bounded memory). Per-row
        containment WITH accounting (review F4): a row whose processing raises
        outside the per-effect containment counts a failed attempt and ends
        ``failed`` at the bound, leaving the index — poisoned rows can never
        starve newer ones. Returns the rows finalized this pass."""
        ids = await asyncio.to_thread(db.pending_turn_effects, MANAGED_EFFECTS_BATCH)
        finalized = 0
        for tid in ids:
            try:
                if await self._run_managed_turn_effects(db, tid):
                    finalized += 1
            except Exception as e:  # noqa: BLE001 — counted; failed at the bound
                logger.warning("event=managed_effects_row_failed task_id=%s err=%s", tid, e)
                if _transient_db_error(e):
                    continue  # N2: contention — retried next pass, never counted
                try:
                    state = await asyncio.to_thread(
                        db.record_turn_effects_failure,
                        tid,
                        f"effects_error: {e}",
                        MANAGED_EFFECTS_MAX_ATTEMPTS,
                    )
                    if state == "failed":
                        finalized += 1
                        logger.warning("event=managed_effects_failed task_id=%s err=%s", tid, e)
                except Exception as e2:  # noqa: BLE001 — DB down: next pass
                    logger.warning(
                        "event=managed_effects_account_failed task_id=%s err=%s", tid, e2
                    )
        return finalized

    async def _run_managed_turn_effects(self, db: Any, task_id: str) -> bool:
        """[A84] The legacy ``_task_worker`` post-completion effects for ONE
        terminal managed turn, exactly once for the user-visible notification:

          1. idempotent effects (re-run safely on retry/crash): session
             summary + ``task_history`` (field-scoped, once per task id), the
             reply enrichment of a result-less outcome, telemetry reconcile,
             the Case ``task.finished`` event (written at most once). A
             compaction turn gets only the telemetry/enrichment (legacy
             compaction never notified nor touched the history); a turn that
             never ran (``telemetry``) gets only the telemetry close;
          2. the notification inside the fenced critical section
             (``_notify_managed_turn``), shielded from a gateway stop;
          3. ``notified``→``done`` (or ``failed``) once every effect succeeded.
        Returns True iff the row was finalized by this call."""
        row = await asyncio.to_thread(db.get_task, task_id)
        state = str((row or {}).get("effects_state") or "")
        if state not in ("pending", "notifying", "notified", "telemetry"):
            return False
        # [#475] A run's turn has no history, title, notification or Case effect;
        # the run itself is settled by ``_app_run_pass``.
        if state == "telemetry" or row.get("turn_source") == "app":
            from src.control.telemetry_store import TelemetryStore

            await asyncio.to_thread(
                lambda: TelemetryStore(db).reconcile(turn_id=task_id, since_hours=0),
            )
            return bool(
                await asyncio.to_thread(
                    db.transition_turn_effects,
                    task_id,
                    state,
                    "done",
                )
            )
        if state == "notifying":
            fence = str(row.get("effects_fence") or "")
            if not _managed_fence_abandoned(fence):
                return False  # another consumer's send may be in flight (F3)
            # Its holder died between the fence and its mark: the notification
            # may have been delivered — never send it twice. [N3] A NULL fence
            # (no stamp) is matched on state alone: a fence can only be taken
            # from 'pending', so no live holder can own this 'notifying' row.
            if not await asyncio.to_thread(
                db.transition_turn_effects,
                task_id,
                "notifying",
                "notified",
                error="notify_outcome_unknown",
                fence=fence or None,
            ):
                return False
            logger.warning("event=managed_notify_outcome_unknown task_id=%s", task_id)
            state = "notified"
        task, result, case_id = self._managed_turn_effect_inputs(row)
        compaction = str(row.get("turn_kind") or "") == "compaction"
        errors = await asyncio.to_thread(
            self._apply_managed_turn_projections,
            db,
            row,
            task,
            result,
            case_id,
        )
        attempts = int(row.get("effects_attempts") or 0)
        notify_failed = str(row.get("effects_error") or "").startswith("notify_failed")
        bumped = False
        if state == "pending" and (compaction or row.get("assignment_id")):
            # Assignment-owned worker turns report through the typed inbox path.
            # Legacy compaction also has no outcome notification.
            if not await asyncio.to_thread(
                db.transition_turn_effects, task_id, "pending", "notified"
            ):
                return False
        elif state == "pending":
            crit = asyncio.ensure_future(self._notify_managed_turn(db, row, result, attempts))
            try:
                outcome, attempts, bumped = await asyncio.shield(crit)
            except asyncio.CancelledError:
                # [A84 review F2] Gateway stop: the fence + send + mark run as
                # one shielded unit — give it a bounded grace so a send in
                # flight is marked (or a row not yet fenced stays pending).
                done, _ = await asyncio.wait({crit}, timeout=MANAGED_EFFECTS_SHUTDOWN_GRACE_SEC)
                if not done:
                    crit.cancel()
                    with contextlib.suppress(BaseException):
                        await crit
                raise
            if outcome in ("raced", "retry"):
                return False
            notify_failed = notify_failed or outcome == "failed"
        if errors and all(e.startswith("transient ") for e in errors):
            # N2: only DB contention — retried next pass, not counted.
            await asyncio.to_thread(
                db.transition_turn_effects,
                task_id,
                "notified",
                "notified",
                error="; ".join(errors),
            )
            return False
        if errors:
            if not bumped:
                attempts += 1
            if attempts < MANAGED_EFFECTS_MAX_ATTEMPTS:
                await asyncio.to_thread(
                    db.transition_turn_effects,
                    task_id,
                    "notified",
                    "notified",
                    error="; ".join(errors),
                    bump_attempts=not bumped,
                )
                return False
            await asyncio.to_thread(
                db.transition_turn_effects,
                task_id,
                "notified",
                "failed",
                error="; ".join(errors),
                bump_attempts=not bumped,
            )
            logger.warning("event=managed_effects_failed task_id=%s errors=%s", task_id, errors)
            return True
        final = "failed" if notify_failed else "done"
        return bool(await asyncio.to_thread(db.transition_turn_effects, task_id, "notified", final))

    async def _notify_managed_turn(
        self,
        db: Any,
        row: dict[str, Any],
        result: TaskResult,
        attempts: int,
    ) -> tuple[str, int, bool]:
        """[A84] The notify critical section: take the fence (CAS
        ``pending``→``notifying`` stamping ``"<epoch>:<nonce>"``), send with a
        timeout, and move the row out of ``notifying`` — every move out is
        fenced, so only the holder can. Returns ``(outcome, attempts,
        bumped)``; outcome ∈ raced | sent | unknown | retry | failed.
        A raising notifier ⇒ back to ``pending`` (bounded retries, then
        ``failed``); a timeout or a cancellation mid-send ⇒ outcome unknown,
        never re-sent (a cancelled send leaves the fence, which a later pass
        closes once abandoned)."""
        task_id = str(row["id"])
        sid = str(row.get("session_id") or "")
        # Read before the fence: no await may separate the fence from the send.
        session = await asyncio.to_thread(self.session_store.get, sid) if sid else None
        fence = f"{time.time():.3f}:{uuid.uuid4().hex[:12]}"
        if not await asyncio.to_thread(
            db.transition_turn_effects,
            task_id,
            "pending",
            "notifying",
            new_fence=fence,
        ):
            return "raced", attempts, False
        try:
            await asyncio.wait_for(
                self.notifier.notify_task_outcome(
                    task_id,
                    result,
                    session=session,
                    chat_id=getattr(session, "telegram_chat_id", None) if session else None,
                ),
                timeout=MANAGED_EFFECTS_NOTIFY_TIMEOUT_SEC,
            )
        except asyncio.CancelledError:
            logger.warning("event=managed_notify_cancelled_in_flight task_id=%s", task_id)
            raise
        except TimeoutError:
            # The send may have gone out: unknown ⇒ never retried.
            await asyncio.to_thread(
                db.transition_turn_effects,
                task_id,
                "notifying",
                "notified",
                error="notify_timeout (outcome unknown)",
                fence=fence,
            )
            logger.warning("event=managed_notify_timeout task_id=%s", task_id)
            return "unknown", attempts, False
        except Exception as e:  # noqa: BLE001 — bounded retry
            attempts += 1
            if attempts < MANAGED_EFFECTS_MAX_ATTEMPTS:
                await asyncio.to_thread(
                    db.transition_turn_effects,
                    task_id,
                    "notifying",
                    "pending",
                    error=f"notify_error: {e}",
                    bump_attempts=True,
                    fence=fence,
                )
                return "retry", attempts, True
            await asyncio.to_thread(
                db.transition_turn_effects,
                task_id,
                "notifying",
                "notified",
                error=f"notify_failed: {e}",
                bump_attempts=True,
                fence=fence,
            )
            logger.warning(
                "event=managed_notify_failed task_id=%s attempts=%d err=%s", task_id, attempts, e
            )
            return "failed", attempts, True
        await asyncio.to_thread(
            db.transition_turn_effects,
            task_id,
            "notifying",
            "notified",
            fence=fence,
        )
        return "sent", attempts, False

    def _managed_turn_effect_inputs(
        self,
        row: dict[str, Any],
    ) -> tuple[Task, TaskResult, str]:
        """[A84] Pure: the runtime Task, the TaskResult rebuilt from the
        persisted (legacy-shaped) result and the turn's Case id."""
        task = self._task_from_managed_row(row)
        res = _token_json(row.get("result"))
        status = str(row.get("status") or "")
        success = status == "completed"
        errors = [str(e) for e in (res.get("errors") or [])]
        if not success and not errors and row.get("error"):
            errors = [str(row.get("error"))]
        if status == "cancelled" and not any("cancelled" in e.lower() for e in errors):
            errors.append("cancelled")
        # [A84 review F5] The carrier's raw transcript is not persisted; the
        # reply extracted from it at commit (``reply_text``) stands in for an
        # empty ``output`` of a success. Legacy remote shape otherwise:
        # raw_stdout mirrors output, error_detail / invocation id attached.
        output = str(res.get("output") or "")
        if success and not output.strip():
            output = str(row.get("reply_text") or "")
        result = TaskResult(
            task_id=str(row["id"]),
            success=success,
            output=output,
            errors=errors,
            files_modified=[str(f) for f in (res.get("files_modified") or [])],
            execution_time=float(res.get("execution_time") or 0.0),
            timestamp=str(res.get("timestamp") or row.get("completed_at") or ""),
            raw_stdout=output,
            return_code=int(res.get("return_code") or 0),
            usage=res.get("usage") if isinstance(res.get("usage"), dict) else None,
            error_class=str(row.get("error_class") or ""),
        )
        mark_reply_mirror(result, bool(output))
        if res.get("error_detail"):
            setattr(result, "error_detail", res.get("error_detail"))
        setattr(result, "telemetry_invocation_id", res.get("telemetry_invocation_id") or None)
        meta = task.metadata or {}
        case_id = str(
            row.get("flow_run_id")
            or meta.get(self._FLOW_RUN_META_KEY)
            or meta.get(self._CASE_ID_META_KEY)
            or ""
        )
        return task, result, case_id

    def _apply_managed_turn_projections(
        self,
        db: Any,
        row: dict[str, Any],
        task: Task,
        result: TaskResult,
        case_id: str,
    ) -> list[str]:
        """[A84] The idempotent effects (run in a worker thread). Each is
        isolated; the failures are returned for the bounded retry."""
        from src.control.telemetry_store import TelemetryStore

        tid = str(row["id"])
        sid = str(row.get("session_id") or "")
        errors: list[str] = []
        stored_reply = str(row.get("reply_text") or "").strip()
        if result.success:
            full_out = stored_reply or self._session_reply_text(result).strip()
        else:
            full_out = (
                stored_reply
                or (result.output or "").strip()
                or (self._short_failure_reason(result) or "(failed)").strip()
            )
        if not stored_reply:
            # A result-less outcome (recovery resolution) still gets its
            # transcript reply (``_mesh_complete_task`` parity).
            db.enrich_task(tid, reply_text=full_out)
        # [A84 review F6] Legacy compaction never touched the session history
        # / preview, the summary, the session log or the Case.
        conversational = str(row.get("turn_kind") or "") != "compaction"
        if sid and conversational:
            try:
                summary = full_out[-400:] if len(full_out) > 400 else full_out
                db.project_turn_session(
                    sid,
                    tid,
                    entry={
                        "task_id": tid,
                        "timestamp": result.timestamp,
                        "success": result.success,
                        "execution_time": round(result.execution_time or 0.0, 2),
                        "user_message": task.prompt,
                        "result_summary": full_out,
                        "files_modified": list(result.files_modified or [])[:20],
                    },
                    summary=summary,
                    files_modified=list(result.files_modified or []),
                    artifact_path=row.get("artifact_path") or None,
                    # [A82 Stage 8a] the truthful terminal badge (never BUSY).
                    session_status=_session_status_after_result(result).value,
                )
                session = self.session_store.get(sid)
                if session is not None:
                    self._write_session_summary(session, result)
                self._append_session_event(sid, tid, result)
            except Exception as e:  # noqa: BLE001 — retried
                errors.append(_effect_error("session", e))
        try:
            TelemetryStore(db).reconcile(turn_id=tid, since_hours=0)
        except Exception as e:  # noqa: BLE001 — retried
            errors.append(_effect_error("telemetry", e))
        if conversational and case_id:
            try:
                self._record_flow_event(
                    case_id,
                    "task.finished",
                    "system",
                    entity_type="task",
                    entity_id=tid,
                    payload={
                        "outcome": "success" if result.success else "failed",
                        "error_class": (result.error_class or None) if not result.success else None,
                        **(
                            {"assignment_id": row["assignment_id"]}
                            if row.get("assignment_id")
                            else {}
                        ),
                    },
                    strict=True,
                    once=True,
                )
            except Exception as e:  # noqa: BLE001 — retried
                errors.append(_effect_error("case", e))
        return errors

    def _mesh_dispatch_payload(
        self,
        task: Task,
        session_id: str | None,
        session: Any,
        host: str,
    ) -> tuple[str, dict[str, Any]]:
        """The carrier-executable ``(action, payload)`` for ``task`` — shared by the
        legacy shadow-write (``_mesh_enqueue_task``) and the A82 managed activation
        preparation, so both paths dispatch the identical shape. Pure except for one
        registry flag read (A98 O1) gating the restart-lost fresh-fork branch, which
        applies only to non-enrolled (legacy) sessions."""
        action_override = (task.metadata or {}).get("task_type", "")
        if action_override == "fetch_staged_file":
            action = "fetch_staged_file"
        elif session_id and session and not session.backend_session_id:
            action = "create_session"
        elif (
            session_id
            and session
            and getattr(session, "driver_status", "") == "lost"
            and not getattr(session, "turn_queue_enrolled", 0)
        ):
            # [A98 O1] A worker restart orphaned this session's in-memory SDK
            # driver (driver_status='lost'). It HAS a backend_session_id, so the
            # legacy branch below would emit resume_session — which the worker
            # refuses ("session was lost ... cannot be resumed by the continuous
            # driver") and the Wake-Dispatcher then re-injects restart-context
            # into that corpse forever. Instead dispatch a FRESH create_session
            # (role re-boot + A54 boot-reconcile + the <prior_context> block
            # _maybe_inject_restart_recovery_context already prepends on exactly
            # this driver_status='lost' condition), which is the coherent
            # fork-and-continue the restart-recovery design always intended.
            action = "create_session"
        elif session_id:
            action = "resume_session"
        else:
            action = "run_oneoff"
        payload: dict[str, Any] = {
            "prompt": task.prompt,
            "task_id": task.id,
            "action": action,
            "metadata": task.metadata or {},
            "telemetry": {
                "schema_version": 1,
                "turn_id": task.id,
                "session_id": session_id,
                "gateway_node_id": host,
                "attempt": 1,
                "spawn_reason": "initial",
            },
        }
        if session:
            payload["session"] = _session_dispatch_payload(session)
            # [Remote first-turn] The node worker's create_session path seeds the
            # FIRST user message from session.last_user_message
            # (claude_code.create_session → start_session(session.last_user_message)),
            # NOT from payload["prompt"]. The gateway only sets last_user_message
            # LATER, inside process_task (after this snapshot) — so a node-pinned
            # create_session (every Manager's first turn) would ship an EMPTY first
            # message and the objective/injected prior-context would be dropped
            # (the Manager boots and reports "your message is empty"). Snapshot THIS
            # turn's prompt (already compact-context-injected above) as the first
            # message so a remote create_session carries the objective + prior context.
            payload["session"]["last_user_message"] = task.prompt
        return action, payload

    def _mesh_enqueue_task(self, task: Task, backend_name: str) -> None:
        """Shadow-write a dispatched task into mesh_tasks.

        Two cases (the split MUST match `process_task`'s local/remote decision,
        which routes remote ⟺ machine_id is set AND machine_id != this host):

        Local execution (no machine_id, OR machine_id names THIS host, OR
        MESH_ENABLED=false):
          Insert + immediately self-claim under this host's identity so no
          worker daemon can pick up the row as claimable work. The row is a
          faithful historical mirror; `_mesh_complete_task` finalises it.

        Session turns are admitted separately through the durable carrier queue;
        this helper mirrors legacy stateless work for audit/reconciliation.

        BUGFIX: the self-claim used to fire only when machine_id was UNSET, so a
        session pinned to THIS host (e.g. a standalone worker daemon sharing the
        gateway's hostname as its node_id) left the row 'pending' AND was run
        locally by `process_task` — the daemon then claimed the same row and ran
        it a SECOND time (two agents for one task). Treating machine_id == host as
        local closes that: the gateway owns host-local execution, single-writer.
        """
        try:
            from src.control.db import get_db

            db = get_db()
            if db is None:
                return
            session_id = (task.metadata or {}).get("session_id", "").strip() or None
            session = self.session_store.get(session_id) if session_id else None
            machine_id = (session.machine_id or None) if session else None
            host = socket.gethostname()
            action, payload = self._mesh_dispatch_payload(task, session_id, session, host)
            # Runs on THIS host ⟺ no pin, or the pin names this host. Only a pin
            # to a DIFFERENT host is a true remote dispatch. This MUST mirror
            # process_task's `_pinned_elsewhere` test, or a host-pinned task both
            # runs locally AND stays claimable by a daemon → double execution.
            runs_locally = (not machine_id) or (machine_id == host)
            self_claim: dict[str, str] = {"self_claim_node": host} if runs_locally else {}
            db.enqueue_task(
                task_id=task.id,
                session_id=session_id,
                machine_id=machine_id,
                backend=backend_name,
                action=action,
                payload=payload,
                **self_claim,
            )
            # [#177] Reject a remote dispatch pinned to a node that is not
            # registered at all (e.g. a session whose node was renamed/deleted —
            # 'kanebra' vs 'kanebra-worker'). Left pending, such a row can never be
            # claimed and lingers forever, inflating the pending count. Mark it
            # failed immediately so it cannot remain an unclaimable pending row
            # instead of burning the queue timeout, and so it never becomes an
            # orphan. An OFFLINE (but registered) node is NOT rejected — it may
            # re-register, and the affinity-offline grace path owns that case.
            if not runs_locally and machine_id and db.get_node(machine_id) is None:
                db.fail_task(
                    task.id,
                    f"dispatch rejected: pinned node '{machine_id}' is not a registered mesh node",
                    status="failed",
                )
                logger.warning(
                    "event=mesh_dispatch_rejected_unknown_node task_id=%s machine_id=%s action=%s",
                    task.id,
                    machine_id,
                    action,
                )
                return
        except Exception as e:
            if machine_id and machine_id != host:
                # Remote dispatch depends on this row existing — log loudly so
                # the operator sees it immediately rather than after a 600s poll timeout.
                logger.error(
                    "event=mesh_enqueue_failed task_id=%s machine_id=%s err=%s — "
                    "worker will never see this task; dispatch will timeout",
                    task.id,
                    machine_id,
                    e,
                )
            else:
                logger.debug("event=mesh_enqueue_failed task_id=%s err=%s", task.id, e)

    def _mesh_reconcile_dir(self) -> Path:
        return Path(config.system.results_dir) / "reconcile"

    def _spool_mesh_completion_reconcile(
        self,
        task: Task,
        result: "TaskResult",
        artifact_path: str | None,
        reason: str,
    ) -> None:
        """Persist a completed task for later DB reconciliation."""
        try:
            spool_dir = self._mesh_reconcile_dir()
            spool_dir.mkdir(parents=True, exist_ok=True)
            payload: dict[str, Any] = {
                "schema_version": 1,
                "task": {
                    "id": task.id,
                    "type": getattr(task.type, "value", str(task.type)),
                    "priority": getattr(task.priority, "value", str(task.priority)),
                    "status": getattr(task.status, "value", str(task.status)),
                    "created": task.created,
                    "title": task.title,
                    "target_files": list(task.target_files or []),
                    "prompt": task.prompt or "",
                    "success_criteria": list(task.success_criteria or []),
                    "context": task.context or "",
                    "metadata": task.metadata or {},
                },
                "result": {
                    "task_id": result.task_id,
                    "success": result.success,
                    "output": result.output or "",
                    "errors": list(result.errors or []),
                    "files_modified": list(result.files_modified or []),
                    "execution_time": result.execution_time,
                    "timestamp": result.timestamp,
                    "file_changes": list(getattr(result, "file_changes", None) or []),
                    "raw_stdout": getattr(result, "raw_stdout", "") or "",
                    "raw_stderr": getattr(result, "raw_stderr", "") or "",
                    "parsed_output": getattr(result, "parsed_output", None),
                    "return_code": getattr(result, "return_code", 0),
                    "usage": getattr(result, "usage", None),
                    "retries": getattr(result, "retries", 0),
                    "error_class": getattr(result, "error_class", "") or "",
                    "backend_name": getattr(result, "backend_name", ""),
                },
                "artifact_path": artifact_path or "",
                "reason": reason,
                "created_at": now_iso(),
                "reconciled": False,
            }
            (spool_dir / f"{task.id}.json").write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            logger.warning(
                "event=mesh_completion_reconcile_spooled task_id=%s reason=%s",
                task.id,
                reason,
            )
        except Exception as e:
            logger.error(
                "event=mesh_completion_reconcile_spool_failed task_id=%s err=%s",
                task.id,
                e,
            )

    def _task_from_reconcile_payload(self, payload: dict[str, Any]) -> Task:
        data = payload.get("task") or {}
        try:
            task_type = TaskType(data.get("type") or TaskType.FIX.value)
        except Exception:
            task_type = TaskType.FIX
        try:
            priority = TaskPriority(data.get("priority") or TaskPriority.MEDIUM.value)
        except Exception:
            priority = TaskPriority.MEDIUM
        try:
            status = TaskStatus(data.get("status") or TaskStatus.COMPLETED.value)
        except Exception:
            status = TaskStatus.COMPLETED
        return Task(
            id=str(data.get("id") or ""),
            type=task_type,
            priority=priority,
            status=status,
            created=str(data.get("created") or now_iso()),
            title=str(data.get("title") or data.get("id") or "reconciled task"),
            target_files=list(data.get("target_files") or []),
            prompt=str(data.get("prompt") or ""),
            success_criteria=list(data.get("success_criteria") or []),
            context=str(data.get("context") or ""),
            metadata=dict(data.get("metadata") or {}),
        )

    def _result_from_reconcile_payload(self, payload: dict[str, Any]) -> TaskResult:
        data = payload.get("result") or {}
        result = TaskResult(
            task_id=str(data.get("task_id") or (payload.get("task") or {}).get("id") or ""),
            success=bool(data.get("success")),
            output=str(data.get("output") or ""),
            errors=list(data.get("errors") or []),
            files_modified=list(data.get("files_modified") or []),
            execution_time=float(data.get("execution_time") or 0.0),
            timestamp=str(data.get("timestamp") or now_iso()),
            file_changes=list(data.get("file_changes") or []),
            raw_stdout=str(data.get("raw_stdout") or ""),
            raw_stderr=str(data.get("raw_stderr") or ""),
            parsed_output=data.get("parsed_output"),
            return_code=int(data.get("return_code") or 0),
            usage=data.get("usage"),
            retries=int(data.get("retries") or 0),
            error_class=str(data.get("error_class") or ""),
        )
        backend_name = str(data.get("backend_name") or "")
        if backend_name:
            setattr(result, "backend_name", backend_name)
        return result

    def _ensure_reconcile_task_row(self, db: Any, task: Task, result: TaskResult) -> None:
        if db.get_task(task.id):
            return
        metadata: dict[str, Any] = task.metadata or {}
        session_id = str(metadata.get("session_id") or "").strip() or None
        backend_name = str(
            getattr(result, "backend_name", "") or metadata.get("backend") or "claude"
        )
        action = "resume_session" if session_id else "run_oneoff"
        machine_id: str | None = None
        if session_id:
            try:
                session = self.session_store.get(session_id)
                if session:
                    machine_id = session.machine_id or None
            except Exception:
                machine_id = None
        # [A82 Stage 4e review F4] Inserted directly in its TERMINAL state: the
        # replayed result is a record, never claimable work (a remote poll in
        # the gap before `_mesh_complete_task` must not re-run the turn).
        db.enqueue_task(
            task_id=task.id,
            session_id=session_id,
            machine_id=machine_id,
            backend=backend_name,
            action=action,
            payload={
                "prompt": task.prompt,
                "task_id": task.id,
                "action": action,
                "metadata": metadata,
            },
            status="completed" if result.success else "failed",
        )

    def reconcile_spooled_mesh_completions(self, limit: int = 100) -> dict[str, int]:
        """Replay completed task DB mirrors that were spooled during DB outage."""
        if self._mesh_reconcile_in_progress:
            return {"checked": 0, "reconciled": 0, "failed": 0}
        try:
            from src.control.db import get_db

            db = get_db()
        except Exception:
            return {"checked": 0, "reconciled": 0, "failed": 0}
        if db is None:
            return {"checked": 0, "reconciled": 0, "failed": 0}

        spool_dir = self._mesh_reconcile_dir()
        if not spool_dir.exists():
            return {"checked": 0, "reconciled": 0, "failed": 0}

        checked: int = 0
        reconciled: int = 0
        failed: int = 0
        self._mesh_reconcile_in_progress = True
        try:
            for path in sorted(spool_dir.glob("*.json"), key=lambda p: p.stat().st_mtime):
                if checked >= limit:
                    break
                checked += 1
                try:
                    payload = json.loads(path.read_text(encoding="utf-8"))
                    if payload.get("reconciled"):
                        continue
                    task = self._task_from_reconcile_payload(payload)
                    result = self._result_from_reconcile_payload(payload)
                    if not task.id or not result.task_id:
                        raise ValueError("missing task_id")
                    self._ensure_reconcile_task_row(db, task, result)
                    self._mesh_complete_task(task, result, payload.get("artifact_path") or None)
                    row = db.get_task(task.id)
                    if row and row.get("status") in {"completed", "failed", "failed_node_offline"}:
                        payload["reconciled"] = True
                        payload["reconciled_at"] = now_iso()
                        path.write_text(
                            json.dumps(payload, ensure_ascii=False, indent=2),
                            encoding="utf-8",
                        )
                        reconciled += 1
                    else:
                        failed += 1
                except Exception as e:
                    failed += 1
                    logger.warning(
                        "event=mesh_completion_reconcile_failed path=%s err=%s",
                        path,
                        e,
                    )
        finally:
            self._mesh_reconcile_in_progress = False

        if checked:
            logger.info(
                "event=mesh_completion_reconcile checked=%s reconciled=%s failed=%s",
                checked,
                reconciled,
                failed,
            )
        return {"checked": checked, "reconciled": reconciled, "failed": failed}

    def mesh_reconcile_status(self, limit: int = 1000) -> dict[str, Any]:
        """Summarize pending DB-completion reconcile spool files for operators."""
        spool_dir = self._mesh_reconcile_dir()
        if not spool_dir.exists():
            return {
                "total": 0,
                "pending": 0,
                "reconciled": 0,
                "invalid": 0,
                "oldest_pending_at": None,
                "latest_reconciled_at": None,
            }

        total: int = 0
        pending: int = 0
        reconciled: int = 0
        invalid: int = 0
        oldest_pending_at: str | None = None
        latest_reconciled_at: str | None = None
        for path in sorted(spool_dir.glob("*.json"), key=lambda p: p.stat().st_mtime):
            if total >= max(1, limit):
                break
            total += 1
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                invalid += 1
                continue
            if payload.get("reconciled"):
                reconciled += 1
                reconciled_at = str(payload.get("reconciled_at") or "")
                if reconciled_at and (
                    latest_reconciled_at is None or reconciled_at > latest_reconciled_at
                ):
                    latest_reconciled_at = reconciled_at
            else:
                pending += 1
                created_at = str(payload.get("created_at") or "")
                if created_at and (oldest_pending_at is None or created_at < oldest_pending_at):
                    oldest_pending_at = created_at

        return {
            "total": total,
            "pending": pending,
            "reconciled": reconciled,
            "invalid": invalid,
            "oldest_pending_at": oldest_pending_at,
            "latest_reconciled_at": latest_reconciled_at,
        }

    # ===========================================================================
    # PROACTIVE TURNS — REACH-BACK NOTIFICATIONS
    # When a worker node completes a turn autonomously (M3.4 continuation or a
    # background worker reporting progress), the mesh task server calls
    # _handle_proactive_turn() on the orchestrator to fan out notifications
    # (Web Push + Telegram) without blocking the worker.
    # _notify_proactive_turn() does the actual async fan-out.
    # ===========================================================================

    def _handle_proactive_turn(
        self,
        session_id: str,
        task_id: str,
        text: str,
        backend_session_id: str = "",
    ) -> None:
        """Hook invoked by the mesh task server (on its threadpool) when a worker
        reports an autonomous turn. The turn is already persisted to the DB; here
        we marshal the live notification onto the orchestrator loop so the user
        gets actively reached (web push / Telegram) — the "reach back"."""
        loop = getattr(self, "_loop", None)
        if loop is None:
            return
        try:
            asyncio.run_coroutine_threadsafe(
                self._notify_proactive_turn(session_id, task_id, text, backend_session_id),
                loop,
            )
        except Exception as e:
            logger.warning(
                "event=proactive_notify_schedule_failed session_id=%s err=%s", session_id, e
            )

    async def _notify_proactive_turn(
        self,
        session_id: str,
        task_id: str,
        text: str,
        backend_session_id: str = "",
    ) -> None:
        """Deliver a proactive turn through the same UI-agnostic notifier every
        normal turn uses, so WebUI (SSE), web push and Telegram all inherit it."""
        from types import SimpleNamespace

        from src.control.turn_queue import BackingStoreError

        try:
            seen = await asyncio.to_thread(self.session_store.get, session_id)
            if seen is None:
                return

            def last_turn(current: Session) -> tuple[Any, ...]:
                """Moves when a turn of the session finishes, not on a proactive one."""
                turns = [
                    e.get("task_id") for e in current.task_history or [] if not e.get("proactive")
                ]
                return (current.last_task_id, turns[-1:])

            turn_seen = last_turn(seen)

            def record(current: Session) -> None:
                # A turn that finished since ``seen`` owns the native id and summary.
                current_turn_unmoved = last_turn(current) == turn_seen
                # The autonomous turn advanced the live backend session — keep the
                # gateway's record in step so the next resume continues cleanly.
                if current_turn_unmoved and backend_session_id:
                    current.backend_session_id = backend_session_id
                # Mirror it into the session's file-side history too (the file
                # transcript fallback), flagged so it's never shown with a fake user
                # message.
                if any(e.get("task_id") == task_id for e in current.task_history):
                    return
                current.task_history.append(
                    {
                        "task_id": task_id,
                        "timestamp": now_iso(),
                        "success": True,
                        "execution_time": 0.0,
                        "user_message": "",
                        "result_summary": text,
                        "files_modified": [],
                        "proactive": True,
                    }
                )
                current.task_history = current.task_history[-20:]
                if current_turn_unmoved:
                    current.last_result_summary = text[-400:] if len(text) > 400 else text
                    current.last_summary = current.last_result_summary

            try:
                stored = await _run_whole_step(
                    lambda: self.session_store.mutate(session_id, record)
                )
            except BackingStoreError as e:
                logger.warning(
                    "event=proactive_turn_not_recorded session_id=%s err=%s", session_id, e
                )

                def keep() -> Session:
                    # The worker reports a turn once. ``save`` stores the edit or
                    # keeps it pending; a newer turn's summary and native id win
                    # when it is replayed.
                    current = self.session_store.get(session_id) or seen
                    record(current)
                    self.session_store.save(current)
                    return current

                stored = await _run_whole_step(keep)  # the notification still goes out
            session = stored or seen
            self._emit_event("proactive_turn", None, {"session_id": session_id, "task_id": task_id})
            result_like = SimpleNamespace(
                success=True,
                output=text,
                files_modified=[],
                parsed_output=None,
                raw_stdout="",
                errors=[],
                usage=None,
                execution_time=0.0,
                error_class="",
                return_code=0,
                timestamp=now_iso(),
            )
            chat_id = getattr(session, "telegram_chat_id", None)
            await self.notifier.notify_task_outcome(
                task_id,
                result_like,
                session=session,
                chat_id=chat_id,
            )
        except Exception as e:
            logger.warning("event=proactive_notify_failed session_id=%s err=%s", session_id, e)

    def _mesh_complete_task(
        self, task: Task, result: "TaskResult", artifact_path: str | None
    ) -> None:
        """Shadow-write the task result into mesh_tasks — the canonical, file-free store.

        Two writes:
          1. The legacy ``result`` JSON (``output`` still capped at 2000 for the
             small-payload list/preview consumers and back-compat).
          2. ``enrich_task`` with the FULL untruncated reply + structured fields
             (parsed_output, file_changes, usage, prompt) so the DB holds
             everything ``results/task_*.json`` did. This is what lets the chat
             transcript and Files/Info tabs read from the DB and lets the fat
             artifact files be dropped. Only ``raw_stdout`` (debug NDJSON) stays
             on disk, gzipped.
        """
        try:
            from src.control.db import get_db

            db = get_db()
            if db is None:
                self._spool_mesh_completion_reconcile(task, result, artifact_path, "db unavailable")
                return
            replay = getattr(self, "reconcile_spooled_mesh_completions", None)
            if callable(replay) and not getattr(self, "_mesh_reconcile_in_progress", False):
                replay(limit=25)
            result_dict = {
                "success": result.success,
                "output": result.output[:2000] if result.output else "",  # small preview only
                "errors": result.errors or [],
                "files_modified": result.files_modified or [],
                "execution_time": result.execution_time,
                "timestamp": result.timestamp,
                "return_code": getattr(result, "return_code", 0),
            }
            if result.success:
                db.complete_task(task.id, result_dict, artifact_path)
            else:
                error_str = "; ".join(result.errors) if result.errors else "unknown error"
                db.fail_task(task.id, error_str, result=result_dict, artifact_path=artifact_path)

            # Full artifact-complete enrichment — the file-free conversation store.
            if result.success:
                reply_text = self._session_reply_text(result).strip()
            else:
                # A failed turn may still carry a deliverable reply — e.g. a
                # context-overflow turn that salvaged the agent's real progress
                # (driver builds banner + bounded work into result.output). Prefer
                # that so the user gets the work, not just a terse reason. Fall
                # back to the short failure reason when output is empty.
                salvaged = (getattr(result, "output", "") or "").strip()
                if salvaged:
                    reply_text = salvaged
                else:
                    reply_text = (self._short_failure_reason(result) or "(failed)").strip()
            usage = getattr(result, "usage", None)
            try:
                if usage is None:
                    from src.services.result_text import extract_usage_from_ndjson

                    usage = extract_usage_from_ndjson(getattr(result, "raw_stdout", "") or "")
            except Exception:
                usage = None
            # Prompt: task.prompt is the source for runtime tasks, but for some
            # dispatch paths it's empty while session.last_user_message holds the
            # full instruction (same precedence the file transcript used). Fall
            # back so the user turn is never blank.
            prompt_text = (task.prompt or "").strip()
            if not prompt_text:
                try:
                    sid = (task.metadata or {}).get("session_id", "").strip()
                    if sid:
                        _s = self.session_store.get(sid)
                        if _s:
                            prompt_text = (_s.last_user_message or "").strip()
                except Exception:
                    pass
            db.enrich_task(
                task.id,
                prompt=prompt_text or None,
                reply_text=reply_text,
                parsed_output=getattr(result, "parsed_output", None),
                file_changes=getattr(result, "file_changes", None) or None,
                files_modified=result.files_modified or [],
                usage=usage,
                error_class=getattr(result, "error_class", "") or None,
                return_code=getattr(result, "return_code", None),
            )
        except Exception as e:
            logger.debug("event=mesh_complete_failed task_id=%s err=%s", task.id, e)
            self._spool_mesh_completion_reconcile(task, result, artifact_path, str(e))


class _ContextLoader:
    """Lightweight loader that produces compact, prompt-ready context.

    Reads the canonical `mesh_tasks` row first, then falls back to
    `results/index.json` / `results/{task_id}.json` for old artifacts. Returns a
    small dictionary containing bounded prompt context, summary, constraints,
    usage, and files.
    """

    SUMMARY_LIMIT = 2000
    PROMPT_LIMIT = 1000
    ERROR_LIMIT = 5

    def __init__(
        self,
        index_path: Path,
        results_dir: Path,
        db_factory: Callable[[], Any] | None = None,
    ) -> None:
        self._index_path = index_path
        self._results_dir = results_dir
        self._db_factory = db_factory

    def load(self, task_id: str) -> dict[str, Any]:
        default: dict[str, Any] = {
            "task_id": task_id,
            "source": "none",
            "prompt": "",
            "summary": "",
            "constraints": {},
            "files_modified": [],
            "usage": {},
            "errors": [],
        }
        try:
            row = self._load_db_row(task_id)
            if row is not None:
                return self._from_db_row(task_id, row)
            data = self._load_artifact(task_id)
            if data is not None:
                return self._from_artifact(task_id, data)
        except Exception:
            pass
        return default

    def _load_db_row(self, task_id: str) -> dict[str, Any] | None:
        if self._db_factory is None:
            return None
        try:
            db = self._db_factory()
            if db is None:
                return None
            row = db.get_task(task_id)
            return row if isinstance(row, dict) else None
        except Exception:
            return None

    def _load_artifact(self, task_id: str) -> dict[str, Any] | None:
        artifact_path: Path | None = None
        if self._index_path.exists():
            try:
                idx = json.loads(self._index_path.read_text(encoding="utf-8"))
                p = idx.get(str(task_id))
                if p:
                    ap = Path(p)
                    if ap.exists():
                        artifact_path = ap
            except Exception:
                artifact_path = None
        if artifact_path is None:
            cand = self._results_dir / f"{task_id}.json"
            if cand.exists():
                artifact_path = cand
        if artifact_path is None or not artifact_path.exists():
            return None
        data = json.loads(artifact_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None

    def _from_db_row(self, task_id: str, row: dict[str, Any]) -> dict[str, Any]:
        result = self._json_obj(row.get("result"))
        parsed_output = self._json_obj(row.get("parsed_output_json"))
        files_modified = self._json_list(row.get("files_modified_json")) or self._json_list(
            result.get("files_modified")
        )
        usage = self._json_obj(row.get("usage_json"))
        prompt = self._text(row.get("prompt")) or self._text(
            self._json_obj(row.get("payload")).get("prompt")
        )
        summary = (
            self._text(row.get("reply_text"))
            or self._summary_from_parsed(parsed_output)
            or self._text(result.get("output"))
        )
        errors = self._json_list(result.get("errors"))
        status = self._text(row.get("status"))
        prior_success = result.get("success")
        if prior_success is None:
            prior_success = status == "completed"
        return {
            "task_id": task_id,
            "source": "db",
            "prompt": prompt[: self.PROMPT_LIMIT],
            "summary": summary[: self.SUMMARY_LIMIT],
            "constraints": {
                "prior_success": bool(prior_success),
                "status": status,
                "error_class": self._text(row.get("error_class")),
                "return_code": row.get("return_code"),
            },
            "files_modified": files_modified,
            "usage": usage,
            "errors": [self._text(e)[:300] for e in errors[: self.ERROR_LIMIT]],
        }

    def _from_artifact(self, task_id: str, data: dict[str, Any]) -> dict[str, Any]:
        parsed_output = (
            data.get("parsed_output") if isinstance(data.get("parsed_output"), dict) else {}
        )
        summary = self._summary_from_parsed(parsed_output) or self._text(data.get("output"))
        errors = self._json_list(data.get("errors"))
        return {
            "task_id": task_id,
            "source": "artifact",
            "prompt": self._text(data.get("prompt"))[: self.PROMPT_LIMIT],
            "summary": summary[: self.SUMMARY_LIMIT],
            "constraints": {
                "prior_success": bool(data.get("success")),
                "status": self._text(data.get("status")),
                "error_class": self._text(data.get("error_class")),
                "return_code": data.get("return_code"),
            },
            "files_modified": self._json_list(data.get("files_modified")),
            "usage": data.get("usage") if isinstance(data.get("usage"), dict) else {},
            "errors": [self._text(e)[:300] for e in errors[: self.ERROR_LIMIT]],
        }

    def _summary_from_parsed(self, parsed_output: dict[str, Any]) -> str:
        content = parsed_output.get("content")
        return content if isinstance(content, str) else ""

    def _json_obj(self, value: Any) -> dict[str, Any]:
        if isinstance(value, dict):
            return value
        if isinstance(value, str) and value.strip():
            try:
                loaded = json.loads(value)
                return loaded if isinstance(loaded, dict) else {}
            except Exception:
                return {}
        return {}

    def _json_list(self, value: Any) -> list[Any]:
        if isinstance(value, list):
            return value
        if isinstance(value, str) and value.strip():
            try:
                loaded = json.loads(value)
                return loaded if isinstance(loaded, list) else []
            except Exception:
                return []
        return []

    def _text(self, value: Any) -> str:
        return value if isinstance(value, str) else ""
