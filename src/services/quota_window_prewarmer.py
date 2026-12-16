"""Keep the Claude 5-hour subscription window TICKING, around the clock.

WHY THIS EXISTS
---------------
A Claude subscription window is anchored by first use: the five-hour clock starts
on the first chargeable interaction and reopens five hours later. So the moment
the operator starts serious work decides how much of that work fits before the
wall. Starting at 08:30 into a cold account means one window covers 08:30-13:30
and nothing resets until 13:30. If a window had already been opened at ~04:00,
the same 08:30 start lands 30 minutes before a reset — the operator spends the
tail of one window and gets a whole fresh one at 09:00. Two windows of headroom
for the same morning, at the cost of one near-zero-token turn.

That value only exists BEFORE work starts, which is why this runs unattended and
without quiet hours: a warm-up that waits for the operator to be awake is just
the operator pressing a button, and buys nothing.

WHAT IT IS NOT
--------------
Not a clock. ``docs/SESSION_WINDOW_WARMING_SPEC.md`` §2 is explicit that a
five-hour reset timestamp does NOT prove a five-hour anchored window, and
Anthropic has re-anchored limits before. So every decision here is made from a
FRESH observation of the provider's own telemetry, and every activation is
VERIFIED by re-observing afterwards:

    observe → is a window open? → (no) activate → observe again → did one open?

If the verification says no window opened, the activation is recorded as
ineffective and the prewarmer backs off instead of firing again on schedule. A
broken assumption shows up as a logged fact, not as silent token burn.

COST SHAPE
----------
One activation per window, at most: the schedule is derived from the provider's
own ``reset_at``, and an already-open window is skipped (the operator's own
usage opened it — nothing to do). That is ≤ ~5 turns/day of a haiku "Return only:
0" with no tools, no MCP, no project settings (see
``claude_usage_control.open_claude_window_with_minimal_turn``). Bounded twice
more by ``max_per_day`` and ``min_interval_sec``, and a consecutive-failure
circuit breaker stops it entirely rather than retrying into a provider incident.
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from src.services.quota_window_coordinator import normalize_utc, utc_iso, utc_now

logger = logging.getLogger(__name__)

#: The bucket whose rhythm we keep. The seven-day bucket is a budget, not a
#: window you can start early, and the weekly scoped buckets are per-model.
FIVE_HOUR_BUCKET: str = "five_hour"


@dataclass
class PrewarmDecision:
    """One evaluation of "should a window be opened right now?" — the whole
    decision surface, so it can be asserted in tests without a provider."""

    action: str  # activate | skip_window_open | skip_budget
    # | skip_min_interval | skip_circuit_open
    # | skip_no_telemetry
    reason: str = ""
    reset_at: datetime | None = None
    next_check_at: datetime | None = None


@dataclass
class PrewarmState:
    """Everything the scheduler remembers between ticks. Deliberately in-memory:
    a restart re-derives the truth from the provider on the next observation,
    which is strictly more trustworthy than anything we could persist."""

    activations_today: int = 0
    activation_day: str = ""
    last_activation_at: datetime | None = None
    consecutive_failures: int = 0
    cost_spikes: int = 0
    circuit_open: bool = False
    circuit_reason: str = ""
    #: A transient (consecutive-failures) circuit self-heals; a cost/anchor one
    #: does not (it means the environment/semantics are wrong — a human clears it).
    circuit_recoverable: bool = False
    circuit_opened_at: datetime | None = None
    circuit_backoff_level: int = 0
    last_outcome: str = ""
    last_cost_percent: float | None = None
    #: Newest ``reset_at`` seen for a window believed to still be running — the
    #: baseline for anchor-drift detection (spec §7's mandatory second reading).
    seen_reset_at: datetime | None = None
    semantics_suspect: bool = False
    history: list[dict[str, Any]] = field(default_factory=list)


class QuotaWindowPrewarmer:
    """Telemetry-driven, verify-every-time window keeper for ONE provider.

    Reads through the coordinator (its store for the latest observation, its
    adapter for a fresh one and for activation), so it owns no provider contact
    of its own — spec §15: the scheduler never parses provider output.
    """

    def __init__(
        self,
        *,
        coordinator: Any,
        enabled: bool = False,
        provider: str = "claude",
        min_interval_sec: int = 3600,
        max_per_day: int = 8,
        delay_after_reset_sec: int = 120,
        poll_interval_sec: int = 300,
        verify_delay_sec: int = 90,
        max_consecutive_failures: int = 3,
        max_activation_percent: float = 2.0,
        circuit_cooldown_sec: int = 3600,
        circuit_cooldown_max_sec: int = 21600,
        now: Callable[[], datetime] = utc_now,
        event_sink: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> None:
        self.coordinator = coordinator
        self.enabled = enabled
        self.provider = provider
        self.min_interval_sec = max(0, int(min_interval_sec))
        self.max_per_day = max(0, int(max_per_day))
        self.delay_after_reset_sec = max(0, int(delay_after_reset_sec))
        self.poll_interval_sec = max(60, int(poll_interval_sec))
        #: Wait before the SECOND verification read when the first sees no window
        #: yet — the provider's telemetry trails an activation (see tick_once).
        self.verify_delay_sec = max(0, int(verify_delay_sec))
        self.max_consecutive_failures = max(1, int(max_consecutive_failures))
        #: Spec §13: prompt length is NOT a cost guarantee — an agent turn can
        #: silently load settings, MCP schemas and project rules. The only honest
        #: measure is the provider's own utilization delta across the activation.
        self.max_activation_percent = max(0.0, float(max_activation_percent))
        #: A transient (consecutive-failures) circuit is NOT a permanent latch:
        #: after this cooldown it allows ONE half-open trial activation, doubling
        #: the wait per failed trial up to the cap. This is what keeps warming
        #: "ticking" through a passing provider/auth blip without a manual restart.
        #: cost/anchor circuits stay latched — those need a human, by design.
        self.circuit_cooldown_sec = max(60, int(circuit_cooldown_sec))
        self.circuit_cooldown_max_sec = max(
            self.circuit_cooldown_sec, int(circuit_cooldown_max_sec)
        )
        self._now = now
        self._event_sink = event_sink
        self.state = PrewarmState()
        self._task: asyncio.Task | None = None

    # -- lifecycle ----------------------------------------------------------
    async def start(self) -> None:
        if not self.enabled:
            logger.info("event=quota_prewarmer_disabled")
            return
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop())
            logger.info(
                "event=quota_prewarmer_started min_interval=%ds max_per_day=%d",
                self.min_interval_sec,
                self.max_per_day,
            )

    async def stop(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None

    async def _loop(self) -> None:
        try:
            while True:
                delay = self.poll_interval_sec
                try:
                    decision = await self.tick_once()
                    delay = self._delay_until(decision.next_check_at)
                except Exception as e:  # never kill the loop
                    logger.warning("event=quota_prewarmer_tick_failed err=%s", e)
                await asyncio.sleep(delay)
        except asyncio.CancelledError:
            logger.info("event=quota_prewarmer_stopped")
            raise

    def _delay_until(self, when: datetime | None) -> int:
        """Sleep until the next decision point, clamped so a bad timestamp can
        never park the loop forever (or spin it)."""
        if when is None:
            return self.poll_interval_sec
        seconds = int((when - self._now()).total_seconds())
        return max(60, min(seconds, 6 * 60 * 60))

    # -- decision -----------------------------------------------------------
    def _latest_five_hour(self) -> dict[str, Any] | None:
        store = getattr(self.coordinator, "store", None)
        if store is None:
            return None
        try:
            reader = getattr(store, "latest_snapshots", None)
            rows = reader() if callable(reader) else (store.status().get("latest_snapshots") or [])
        except Exception:
            return None
        for row in rows:
            if row.get("provider") == self.provider and row.get("bucket_id") == FIVE_HOUR_BUCKET:
                return row
        return None

    def note_anchor_drift(self, snapshot: dict[str, Any] | None) -> bool:
        """Spec §7/§16: falsify the anchored-window premise continuously.

        An ANCHORED window's boundary is fixed once the window starts — later
        interactions must not move it. A SLIDING one moves its boundary as usage
        continues, and prewarming a sliding window is worthless. The operator's
        own traffic supplies the "second request" the spec requires, so all we
        have to do is notice: a ``reset_at`` that moves FORWARD while the
        previously-seen boundary had not yet elapsed is drift.

        Returns True when drift was observed on this reading. Drift stops
        activation (circuit) rather than degrading it — "any ambiguity disables
        automation" (spec §18).
        """
        if snapshot is None:
            return False
        reset_at = normalize_utc(snapshot.get("reset_at"))
        if reset_at is None:
            self.state.seen_reset_at = None  # window closed — no baseline
            return False
        previous = self.state.seen_reset_at
        self.state.seen_reset_at = reset_at
        if previous is None:
            return False
        now = self._now()
        moved = (reset_at - previous).total_seconds()
        # Tolerance: the provider re-reports the same boundary with sub-second
        # jitter (observed: 12:30:00.057Z vs 12:30:00.157Z).
        if moved <= 60:
            return False
        if previous <= now:
            return False  # the old window simply ended
        self.state.semantics_suspect = True
        self._open_circuit("anchor_drift", recoverable=False)
        self._emit(
            "prewarm.anchor_drift",
            {
                "previous_reset_at": utc_iso(previous),
                "reset_at": utc_iso(reset_at),
                "moved_seconds": int(moved),
            },
        )
        logger.warning(
            "event=quota_prewarm_anchor_drift previous=%s now=%s moved=%ds "
            "(window may not be first-use anchored; activation disabled)",
            utc_iso(previous),
            utc_iso(reset_at),
            int(moved),
        )
        return True

    def decide(self, snapshot: dict[str, Any] | None) -> PrewarmDecision:
        """Pure decision from ONE observation. No I/O — this is the part worth
        asserting exhaustively.

        A window is OPEN iff the provider reports a ``reset_at`` still in the
        future. The absence of a reset instant is exactly what "no window is
        running" looks like on the wire, and it is the only trigger to activate.
        """
        now = self._now()
        self._roll_day(now)

        if not usable_window(snapshot, now):
            return PrewarmDecision(
                action="skip_no_telemetry",
                reason="invalid_or_stale_snapshot",
                next_check_at=now + timedelta(seconds=self.poll_interval_sec),
            )
        reset_at = normalize_utc(snapshot.get("reset_at"))
        window_open = reset_at is not None and reset_at > now

        # A healthy OPEN window is positive proof the account and the mechanism
        # are fine, so it clears a TRANSIENT (consecutive-failures) circuit and
        # the failure tally. It deliberately does NOT clear a cost/anchor circuit:
        # those mean the environment or window semantics are not what we think,
        # which only a human should re-validate (spec §13/§18).
        if window_open and self.state.circuit_open and self.state.circuit_recoverable:
            self._close_circuit("window_open")

        half_open = False
        if self.state.circuit_open:
            if self.state.circuit_recoverable:
                due = (self.state.circuit_opened_at or now) + timedelta(
                    seconds=self._circuit_cooldown_sec()
                )
                if now >= due:
                    # Cooldown elapsed: allow ONE half-open trial. tick_once closes
                    # the circuit on success, or reopens it with a longer backoff.
                    half_open = True
                else:
                    return PrewarmDecision(
                        action="skip_circuit_open",
                        reason=self.state.circuit_reason or "circuit_open",
                        next_check_at=due,
                    )
            else:
                return PrewarmDecision(
                    action="skip_circuit_open",
                    reason=self.state.circuit_reason or "circuit_open",
                    next_check_at=now + timedelta(seconds=self.poll_interval_sec),
                )
        if window_open:
            # Someone (usually the operator) is already inside a window. Nothing
            # to buy: come back just after it closes, which is the ONLY moment
            # opening a new one is both possible and worth a turn.
            self.state.consecutive_failures = 0
            return PrewarmDecision(
                action="skip_window_open",
                reason="window_already_open",
                reset_at=reset_at,
                next_check_at=reset_at + timedelta(seconds=self.delay_after_reset_sec),
            )

        if snapshot.get("limit_reached") or snapshot["used_percent"] >= 100:
            return PrewarmDecision(
                action="skip_limit_reached",
                reason="provider_quota_exhausted",
                next_check_at=now + timedelta(seconds=self.poll_interval_sec),
            )
        if self.max_per_day and self.state.activations_today >= self.max_per_day:
            return PrewarmDecision(
                action="skip_budget",
                reason=f"daily_budget_spent:{self.state.activations_today}",
                next_check_at=self._next_utc_midnight(now),
            )
        last = self.state.last_activation_at
        if last is not None:
            earliest = last + timedelta(seconds=self.min_interval_sec)
            if earliest > now:
                return PrewarmDecision(
                    action="skip_min_interval",
                    reason="min_interval_not_elapsed",
                    next_check_at=earliest,
                )
        return PrewarmDecision(
            action="activate",
            reason="circuit_half_open" if half_open else "no_open_window",
        )

    def _roll_day(self, now: datetime) -> None:
        day = now.date().isoformat()
        if self.state.activation_day != day:
            self.state.activation_day = day
            self.state.activations_today = 0

    def _next_utc_midnight(self, now: datetime) -> datetime:
        return datetime.combine(
            now.date() + timedelta(days=1),
            datetime.min.time(),
            tzinfo=UTC,
        )

    # -- circuit breaker (self-healing for transient failures) --------------
    def _circuit_cooldown_sec(self) -> int:
        """Backoff before the next half-open trial: doubles per failed trial,
        capped. Bounds cost — at most one trial per cooldown."""
        level = max(0, int(self.state.circuit_backoff_level))
        return min(self.circuit_cooldown_sec * (2**level), self.circuit_cooldown_max_sec)

    def _open_circuit(self, reason: str, *, recoverable: bool) -> None:
        self.state.circuit_open = True
        self.state.circuit_reason = reason
        self.state.circuit_recoverable = recoverable
        self.state.circuit_opened_at = self._now()

    def _close_circuit(self, reason: str) -> None:
        was_open = self.state.circuit_open
        self.state.circuit_open = False
        self.state.circuit_reason = ""
        self.state.circuit_recoverable = False
        self.state.circuit_backoff_level = 0
        self.state.circuit_opened_at = None
        self.state.consecutive_failures = 0
        if was_open:
            self._emit("prewarm.circuit_closed", {"reason": reason})
            logger.info("event=quota_prewarm_circuit_closed reason=%s", reason)

    # -- one full cycle -----------------------------------------------------
    async def tick_once(self) -> PrewarmDecision:
        """observe → decide → (activate → observe again → verify).

        The re-observation is the point of this method: it is what makes the
        prewarmer adapt to a provider that changed its window behaviour instead
        of firing on a clock that used to be right.
        """
        await self._observe()
        await self._prune()
        before = self._latest_five_hour()
        self.note_anchor_drift(before)
        decision = self.decide(before)
        if decision.action != "activate":
            self._emit(
                f"prewarm.{decision.action}",
                {
                    "reason": decision.reason,
                    "reset_at": utc_iso(decision.reset_at),
                },
            )
            return decision

        adapter = self._adapter()
        if adapter is None:
            return PrewarmDecision(
                action="skip_no_telemetry",
                reason="no_activatable_adapter",
                next_check_at=self._now() + timedelta(seconds=self.poll_interval_sec),
            )
        if not await self._principal_known(adapter):
            # Spec §9A: without a known quota-owning identity we cannot tell
            # whose window we would be starting — observe only.
            self._emit("prewarm.skip_principal_unknown", {})
            return PrewarmDecision(
                action="skip_no_telemetry",
                reason="principal_unknown",
                next_check_at=self._now() + timedelta(seconds=self.poll_interval_sec),
            )

        self._emit("prewarm.activation_started", {})
        started = self._now()
        result: dict[str, Any] = await adapter.activate(FIVE_HOUR_BUCKET)
        now = self._now()
        self.state.last_activation_at = now
        self.state.activations_today += 1

        # VERIFY. The provider's own telemetry, read after the fact, is the only
        # acceptable evidence that a window actually opened.
        await self._observe()
        verified = self._latest_five_hour()
        opened_reset_at = normalize_utc((verified or {}).get("reset_at"))
        opened = opened_reset_at is not None and opened_reset_at > now
        if bool(result.get("ok")) and not opened:
            # The turn succeeded but no window is visible YET. Live on
            # 2026-08-19 that was pure telemetry lag — the boundary the read at
            # +4s could not see was there 15 minutes later — and scoring it as a
            # failure walks a healthy prewarmer toward a circuit breaker that
            # requires manual revalidation. Re-read once, after a bounded wait,
            # before judging. Free: `get_usage` is a control request, not a turn.
            await asyncio.sleep(self.verify_delay_sec)
            await self._observe()
            verified = self._latest_five_hour()
            opened_reset_at = normalize_utc((verified or {}).get("reset_at"))
            opened = opened_reset_at is not None and opened_reset_at > now
        return self.finish_attempt(
            before,
            verified,
            result,
            verified_since=started,
            half_open=decision.reason == "circuit_half_open",
        )

    def finish_attempt(
        self,
        before: dict[str, Any] | None,
        verified: dict[str, Any] | None,
        result: dict[str, Any],
        *,
        verified_since: datetime,
        half_open: bool,
        uncertain_if_unverified: bool = False,
    ) -> PrewarmDecision:
        now = self._now()
        observed_at = normalize_utc((verified or {}).get("observed_at"))
        if not usable_window(verified, now) or observed_at is None or observed_at < verified_since:
            verified = None
        opened_reset_at = normalize_utc((verified or {}).get("reset_at"))
        opened = opened_reset_at is not None and opened_reset_at > now
        self.state.seen_reset_at = opened_reset_at  # new baseline for drift

        # COST, measured the only honest way (spec §13): the provider's own
        # utilization delta across the activation, not the prompt we sent.
        cost_percent = _delta(_percent(before), _percent(verified))
        self.state.last_cost_percent = cost_percent
        result = {**result, "cost_percent": cost_percent}
        if (
            cost_percent is not None
            and self.max_activation_percent > 0
            and cost_percent > self.max_activation_percent
        ):
            self.state.cost_spikes += 1
            self._emit(
                "prewarm.cost_exceeded",
                {
                    "cost_percent": cost_percent,
                    "limit": self.max_activation_percent,
                },
            )
            logger.warning(
                "event=quota_prewarm_cost_exceeded delta_percent=%.2f limit=%.2f spikes=%d",
                cost_percent,
                self.max_activation_percent,
                self.state.cost_spikes,
            )
            if self.state.cost_spikes >= 2:
                # Spec §13: two unexplained spikes ⇒ open the circuit and require
                # manual revalidation. A "minimal" turn that is not minimal means
                # the activation environment is not what we think it is.
                self._open_circuit("cost_exceeded", recoverable=False)
                self._emit("prewarm.circuit_opened", {"reason": "cost_exceeded"})

        if bool(result.get("ok")) and opened:
            self.state.consecutive_failures = 0
            if self.state.circuit_open and self.state.circuit_recoverable:
                # A half-open trial (or a self-opened window) succeeded — resume
                # normal ticking instead of staying latched until a restart.
                self._close_circuit("activation_succeeded")
            self.state.last_outcome = "opened"
            self._record(now, "opened", result, opened_reset_at)
            self._emit(
                "prewarm.activation_succeeded",
                {
                    "usd": result.get("usd"),
                    "reset_at": utc_iso(opened_reset_at),
                },
            )
            logger.info(
                "event=quota_prewarm_window_opened reset_at=%s usd=%s",
                utc_iso(opened_reset_at),
                result.get("usd"),
            )
            return PrewarmDecision(
                action="activate",
                reason="opened",
                reset_at=opened_reset_at,
                next_check_at=opened_reset_at + timedelta(seconds=self.delay_after_reset_sec),
            )

        # Either the turn failed, or it succeeded and NO window appeared — which
        # would mean the anchored-window premise no longer holds. Both are
        # failures of this mechanism and must not be retried on schedule.
        self.state.consecutive_failures += 1
        self.state.last_outcome = (
            "uncertain"
            if result.get("uncertain") or (uncertain_if_unverified and result.get("ok"))
            else "no_window_observed"
            if result.get("ok")
            else "failed"
        )
        self._record(now, self.state.last_outcome, result, opened_reset_at)
        if half_open:
            # The one trial we allowed after the cooldown failed too — keep the
            # circuit open but back off longer before the next trial (bounded by
            # circuit_cooldown_max_sec). Never a permanent latch.
            self.state.circuit_backoff_level += 1
            self.state.circuit_opened_at = now
            self._emit(
                "prewarm.circuit_reopened",
                {
                    "backoff_level": self.state.circuit_backoff_level,
                    "outcome": self.state.last_outcome,
                },
            )
            logger.warning(
                "event=quota_prewarm_circuit_reopened backoff_level=%d outcome=%s",
                self.state.circuit_backoff_level,
                self.state.last_outcome,
            )
        elif self.state.consecutive_failures >= self.max_consecutive_failures:
            self._open_circuit("consecutive_failures", recoverable=True)
            self._emit(
                "prewarm.circuit_opened",
                {
                    "failures": self.state.consecutive_failures,
                    "last_outcome": self.state.last_outcome,
                },
            )
            logger.warning(
                "event=quota_prewarm_circuit_opened failures=%d outcome=%s",
                self.state.consecutive_failures,
                self.state.last_outcome,
            )
        else:
            self._emit(
                "prewarm.activation_failed",
                {
                    "outcome": self.state.last_outcome,
                    "error": result.get("error"),
                },
            )
        return PrewarmDecision(
            action="activate",
            reason=self.state.last_outcome,
            next_check_at=now + timedelta(seconds=max(self.poll_interval_sec, 900)),
        )

    async def _observe(self) -> None:
        """Refresh telemetry through the coordinator. Free: ``get_usage`` is a
        control request, not a model turn."""
        observe = getattr(self.coordinator, "observe_once", None)
        if observe is None:
            return
        try:
            await observe()
        except Exception as e:
            logger.debug("event=quota_prewarm_observe_failed err=%s", e)

    async def _prune(self) -> None:
        """Bounded store (A93): the worker drives its coordinator only through
        this prewarmer and never starts the coordinator's own loop, so retention
        rides this tick through the coordinator's SAME once-per-UTC-day seam —
        not a second scheduler. Best-effort: never stops the prewarm loop."""
        prune = getattr(self.coordinator, "prune_once_daily", None)
        if prune is None:
            return
        try:
            await prune()
        except Exception as e:
            logger.warning("event=quota_prewarm_prune_failed err=%s", e)

    async def _principal_known(self, adapter: Any) -> bool:
        """Spec §9A: activation requires a known quota-owning identity. The read
        is cached inside the adapter, so this costs nothing."""
        identify = getattr(adapter, "identify_principal", None)
        if identify is None:
            return True
        try:
            principal = await identify()
        except Exception:
            return False
        label = str(getattr(principal, "label", "") or "")
        return bool(label) and label != "principal_unknown"

    def _adapter(self) -> Any | None:
        for adapter in getattr(self.coordinator, "adapters", []) or []:
            if getattr(adapter, "provider", "") != self.provider:
                continue
            if callable(getattr(adapter, "activate", None)):
                return adapter
        return None

    # -- observability ------------------------------------------------------
    def _record(
        self,
        when: datetime,
        outcome: str,
        result: dict[str, Any],
        reset_at: datetime | None,
    ) -> None:
        self.state.history.append(
            {
                "at": utc_iso(when),
                "outcome": outcome,
                "usd": result.get("usd"),
                "cost_percent": result.get("cost_percent"),
                "reset_at": utc_iso(reset_at),
                "error": result.get("error") or "",
            }
        )
        del self.state.history[:-50]

    def _emit(self, name: str, payload: dict[str, Any]) -> None:
        if self._event_sink is None:
            return
        try:
            self._event_sink(name, {"provider": self.provider, **payload})
        except Exception:
            pass

    def read_status(self, *, sample: dict[str, Any] | None = None) -> dict[str, Any]:
        """Read-only status for the operator (Control API / diagnostics)."""
        snapshot = sample if sample is not None else self._latest_five_hour()
        reset_at = normalize_utc((snapshot or {}).get("reset_at"))
        if self.provider == "codex" and codex_projected_reset(snapshot):
            reset_at = None
        now = self._now()
        return {
            "enabled": self.enabled,
            "provider": self.provider,
            "window_open": bool(reset_at is not None and reset_at > now),
            "reset_at": utc_iso(reset_at),
            "observed_at": (snapshot or {}).get("observed_at"),
            "used_percent": (snapshot or {}).get("used_percent"),
            "activations_today": self.state.activations_today,
            "last_activation_at": utc_iso(self.state.last_activation_at),
            "last_outcome": self.state.last_outcome,
            "last_cost_percent": self.state.last_cost_percent,
            "consecutive_failures": self.state.consecutive_failures,
            "cost_spikes": self.state.cost_spikes,
            "circuit_open": self.state.circuit_open,
            "circuit_reason": self.state.circuit_reason,
            "circuit_recoverable": self.state.circuit_recoverable,
            "circuit_opened_at": utc_iso(self.state.circuit_opened_at),
            "circuit_backoff_level": self.state.circuit_backoff_level,
            # False until something falsifies the anchored-window premise; the
            # spec's classification question, answered continuously.
            "semantics_suspect": self.state.semantics_suspect,
            "history": list(self.state.history[-10:]),
        }


def usable_window(snapshot: dict[str, Any] | None, now: datetime) -> bool:
    row = snapshot or {}
    observed_at = normalize_utc(row.get("observed_at"))
    used = row.get("used_percent")
    quality = row.get("telemetry_quality")
    reset = row.get("reset_at")
    return (
        observed_at is not None
        and 0 <= (now - observed_at).total_seconds() <= 300
        and not isinstance(used, bool)
        and isinstance(used, (int, float))
        and math.isfinite(used)
        and 0 <= used <= 100
        and (
            quality == "authoritative"
            or (quality == "partial" and row.get("unavailable_reason") == "quota_bucket_incomplete")
        )
        and (reset is None or normalize_utc(reset) is not None)
    )


CODEX_WINDOW_LENGTH = timedelta(hours=5)
CODEX_RESET_TOLERANCE = timedelta(seconds=10)


def codex_projected_reset(sample: dict[str, Any] | None) -> bool:
    """Detect Codex's zero-use countdown forecast, which can move on each idle read."""
    row = sample or {}
    if (
        row.get("telemetry_quality") != "authoritative"
        or row.get("used_percent") != 0
        or row.get("limit_reached")
        or row.get("window_duration_seconds") != 18000
    ):
        return False
    observed_at = normalize_utc(row.get("observed_at"))
    reset_at = normalize_utc(row.get("reset_at"))
    return bool(
        observed_at
        and reset_at
        and abs(reset_at - observed_at - CODEX_WINDOW_LENGTH) <= CODEX_RESET_TOLERANCE
    )


def _percent(snapshot: dict[str, Any] | None) -> float | None:
    value = (snapshot or {}).get("used_percent")
    return float(value) if isinstance(value, (int, float)) else None


def _delta(before: float | None, after: float | None) -> float | None:
    """Utilization consumed by the activation. A window that did not exist before
    reads as 0%, so a missing ``before`` is treated as zero — but a missing
    ``after`` yields None rather than a fabricated number."""
    if after is None:
        return None
    return round(after - (before if before is not None else 0.0), 3)


def build_prewarmer_from_config(
    *,
    coordinator: Any,
    enabled: bool,
    event_sink: Callable[[str, dict[str, Any]], None] | None = None,
) -> QuotaWindowPrewarmer:
    from config.settings import config

    quota = getattr(config, "quota", None)
    return QuotaWindowPrewarmer(
        coordinator=coordinator,
        enabled=enabled,
        min_interval_sec=int(getattr(quota, "prewarm_min_interval_sec", 3600)),
        max_per_day=int(getattr(quota, "prewarm_max_per_day", 8)),
        delay_after_reset_sec=int(getattr(quota, "prewarm_delay_after_reset_sec", 120)),
        max_activation_percent=float(getattr(quota, "prewarm_max_activation_percent", 2.0)),
        circuit_cooldown_sec=int(getattr(quota, "prewarm_circuit_cooldown_sec", 3600)),
        circuit_cooldown_max_sec=int(getattr(quota, "prewarm_circuit_cooldown_max_sec", 21600)),
        poll_interval_sec=int(getattr(quota, "observe_interval_sec", 300)),
        event_sink=event_sink,
    )
