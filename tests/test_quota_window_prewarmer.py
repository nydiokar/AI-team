"""Keeping the 5-hour window ticking — decision, verification and bounds.

The value being protected: when the operator starts work, the window should
ALREADY be running, so their session spends the tail of one window and gets a
fresh one soon after, instead of anchoring a brand-new five hours at 08:30.

What is asserted here:
  * the trigger is telemetry, not a clock — "no reset_at in the future" is the
    only thing that means "no window is running";
  * an open window is never re-activated (that is the operator's own window);
  * every activation is VERIFIED by re-observing the provider, and an activation
    that does not produce a window counts as a failure;
  * the bounds hold: one per window, daily budget, minimum interval, and a
    circuit breaker that stops the mechanism rather than retrying into it.

No provider contact: the adapter is a fake, so nothing here can spend a token.
"""

import asyncio
from datetime import datetime, timedelta, timezone

from src.services.quota_window_prewarmer import QuotaWindowPrewarmer


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _now() -> datetime:
    return datetime.now(timezone.utc)


class _FakeStore:
    def __init__(self, rows):
        self.rows = rows

    def latest_snapshots(self):
        return self.rows


class _FakeAdapter:
    """Activation that opens a window in the fake store, exactly as the real one
    would be observed to."""

    provider = "claude"

    def __init__(self, store, *, ok=True, opens_window=True, window_hours=5):
        self.store = store
        self.ok = ok
        self.opens_window = opens_window
        self.window_hours = window_hours
        self.calls = 0

    async def activate(self, bucket_id="five_hour"):
        self.calls += 1
        if self.opens_window:
            self.store.rows = [_snapshot(reset_in_hours=self.window_hours)]
        return {"ok": self.ok, "usd": 0.001, "error": "" if self.ok else "TimeoutError"}


class _LaggingStore:
    """Provider telemetry that TRAILS the activation: the freshly opened window
    is invisible on the first read after it and only surfaces on the next one."""

    def __init__(self):
        self.rows = [_snapshot(reset_in_hours=None)]
        self.opened = False
        self.reads_after_open = 0

    def latest_snapshots(self):
        if self.opened:
            self.reads_after_open += 1
            if self.reads_after_open >= 2:
                self.rows = [_snapshot(reset_in_hours=5)]
        return self.rows


class _LaggingAdapter:
    provider = "claude"

    def __init__(self, store):
        self.store = store
        self.calls = 0

    async def activate(self, bucket_id="five_hour"):
        self.calls += 1
        self.store.opened = True
        return {"ok": True, "usd": 0.001, "error": ""}


class _FakeCoordinator:
    def __init__(self, rows, **adapter_kw):
        self.store = _FakeStore(rows)
        self.adapters = [_FakeAdapter(self.store, **adapter_kw)]
        self.observations = 0

    async def observe_once(self):
        self.observations += 1


def _snapshot(*, reset_in_hours=None, used_percent=0.0, provider="claude",
              bucket_id="five_hour"):
    row = {
        "provider": provider, "bucket_id": bucket_id, "used_percent": used_percent,
        "limit_reached": 0, "observed_at": _iso(_now()),
        "telemetry_quality": "authoritative", "reset_at": None,
    }
    if reset_in_hours is not None:
        row["reset_at"] = _iso(_now() + timedelta(hours=reset_in_hours))
    return row


def _closed_window():
    """The live shape of "no window is running": the provider reports the bucket
    with no reset instant at all (observed on this host at 04:25Z 2026-08-19)."""
    return [_snapshot(reset_in_hours=None)]


def _mk(rows, **kw):
    coordinator = _FakeCoordinator(rows, **kw.pop("adapter", {}))
    # verify_delay_sec=0: the re-read that absorbs telemetry lag must not make the
    # suite wait for it. Its timing is asserted on its own below.
    kw.setdefault("verify_delay_sec", 0)
    return QuotaWindowPrewarmer(coordinator=coordinator, enabled=True, **kw), coordinator


# --------------------------------------------------------------------------- #
# 1. The decision                                                              #
# --------------------------------------------------------------------------- #

def test_no_open_window_is_the_only_activation_trigger():
    warmer, _ = _mk(_closed_window())
    assert warmer.decide(_closed_window()[0]).action == "activate"


def test_an_open_window_is_never_re_activated():
    """The operator's own usage already opened it — spending a turn buys nothing
    and the next decision point is just after it closes."""
    warmer, _ = _mk([_snapshot(reset_in_hours=2)])
    decision = warmer.decide(_snapshot(reset_in_hours=2))

    assert decision.action == "skip_window_open"
    assert decision.next_check_at is not None
    assert decision.next_check_at > _now() + timedelta(hours=1, minutes=55)


def test_an_elapsed_reset_counts_as_closed():
    """A reset instant in the past is a window that already ended, not an open
    one — this is what the tick right after a boundary sees."""
    warmer, _ = _mk([])
    assert warmer.decide(_snapshot(reset_in_hours=-1)).action == "activate"


def test_no_telemetry_never_activates_blind():
    warmer, _ = _mk([])
    assert warmer.decide(None).action == "skip_no_telemetry"


def test_stale_or_incomplete_telemetry_does_not_activate():
    warmer, _ = _mk([])
    for row in (
        {**_snapshot(), "telemetry_quality": "unavailable"},
        {**_snapshot(), "used_percent": None},
        {**_snapshot(), "observed_at": _iso(_now() - timedelta(hours=1))},
        {**_snapshot(), "telemetry_quality": "partial", "unavailable_reason": "claude_get_usage_stale_after_failure"},
    ):
        assert warmer.decide(row).action == "skip_no_telemetry"


def test_fresh_inactive_claude_reading_remains_eligible():
    warmer, _ = _mk([])
    row = {**_snapshot(), "telemetry_quality": "partial", "unavailable_reason": "quota_bucket_incomplete"}
    assert warmer.decide(row).action == "activate"


# --------------------------------------------------------------------------- #
# 2. Verification against the provider                                         #
# --------------------------------------------------------------------------- #

def test_activation_is_verified_by_re_observing():
    warmer, coord = _mk(_closed_window())

    decision = asyncio.run(warmer.tick_once())

    assert coord.adapters[0].calls == 1
    assert coord.observations == 2            # before deciding AND after acting
    assert decision.reason == "opened"
    assert warmer.state.consecutive_failures == 0
    assert warmer.read_status()["window_open"] is True


def test_a_turn_that_opens_no_window_is_a_failure_not_a_success():
    """The anchored-window premise is not assumed. If the provider took the turn
    and no window appeared — and still has not on the re-read — the mechanism is
    wrong about this account and must not keep firing on schedule."""
    warmer, coord = _mk(_closed_window(), adapter={"opens_window": False})

    asyncio.run(warmer.tick_once())

    assert warmer.state.last_outcome == "no_window_observed"
    assert warmer.state.consecutive_failures == 1


def test_telemetry_lag_is_re_read_before_the_activation_is_called_a_failure():
    """LIVE 2026-08-19T17:22Z: the activation worked, but the verification read
    4s later still showed no window — the boundary only surfaced ~15 minutes
    later. Judging on the first read alone walks a HEALTHY prewarmer toward a
    circuit breaker that then needs manual revalidation."""
    coord = _FakeCoordinator(_closed_window())
    coord.store = _LaggingStore()
    coord.adapters = [_LaggingAdapter(coord.store)]
    warmer = QuotaWindowPrewarmer(coordinator=coord, enabled=True, verify_delay_sec=0)

    decision = asyncio.run(warmer.tick_once())

    assert coord.store.reads_after_open >= 2       # it looked again
    assert decision.reason == "opened"
    assert warmer.state.last_outcome == "opened"
    assert warmer.state.consecutive_failures == 0


def test_a_failed_turn_counts_as_a_failure():
    warmer, _ = _mk(_closed_window(), adapter={"ok": False, "opens_window": False})

    asyncio.run(warmer.tick_once())

    assert warmer.state.last_outcome == "failed"
    assert warmer.state.consecutive_failures == 1


def test_repeated_failure_opens_the_circuit_and_stops_spending():
    warmer, coord = _mk(_closed_window(),
                        adapter={"ok": False, "opens_window": False},
                        min_interval_sec=0, max_consecutive_failures=2)

    asyncio.run(warmer.tick_once())
    asyncio.run(warmer.tick_once())
    calls_at_circuit = coord.adapters[0].calls
    asyncio.run(warmer.tick_once())            # must NOT spend again

    assert warmer.state.circuit_open is True
    assert warmer.state.circuit_recoverable is True   # a transient circuit
    assert coord.adapters[0].calls == calls_at_circuit
    assert warmer.decide(_closed_window()[0]).action == "skip_circuit_open"


# --------------------------------------------------------------------------- #
# 2b. The transient circuit self-heals — "keep ticking" is the whole point     #
# --------------------------------------------------------------------------- #

def test_a_healthy_open_window_resets_the_failure_tally():
    """Failures separated by hours of a HEALTHY open window are not "consecutive"
    in any meaningful sense. Observing an open window is positive proof the account
    is fine and must clear the tally — otherwise one transient blip every couple of
    hours latches the circuit forever (live incident 2026-09-27T04:12Z)."""
    warmer, _ = _mk(_closed_window(), max_consecutive_failures=3)
    warmer.state.consecutive_failures = 2

    decision = warmer.decide(_snapshot(reset_in_hours=3))

    assert decision.action == "skip_window_open"
    assert warmer.state.consecutive_failures == 0


def test_a_healthy_open_window_clears_a_transient_circuit():
    warmer, _ = _mk(_closed_window())
    warmer._open_circuit("consecutive_failures", recoverable=True)

    decision = warmer.decide(_snapshot(reset_in_hours=3))

    assert warmer.state.circuit_open is False
    assert decision.action == "skip_window_open"


def test_transient_circuit_allows_a_half_open_trial_after_cooldown():
    warmer, _ = _mk(_closed_window(), circuit_cooldown_sec=3600)
    warmer._open_circuit("consecutive_failures", recoverable=True)

    # Still cooling down: no trial.
    assert warmer.decide(_closed_window()[0]).action == "skip_circuit_open"

    # Cooldown elapsed: exactly one trial is allowed.
    warmer.state.circuit_opened_at = _now() - timedelta(seconds=3601)
    assert warmer.decide(_closed_window()[0]).action == "activate"


def test_half_open_trial_still_requires_telemetry_and_budget():
    warmer, _ = _mk(_closed_window(), circuit_cooldown_sec=60, max_per_day=1)
    warmer._open_circuit("consecutive_failures", recoverable=True)
    warmer.state.circuit_opened_at = _now() - timedelta(seconds=120)
    assert warmer.decide(None).action == "skip_no_telemetry"
    warmer.state.activations_today = 1
    assert warmer.decide(_closed_window()[0]).action == "skip_budget"


def test_half_open_trial_respects_minimum_interval():
    warmer, _ = _mk(_closed_window(), circuit_cooldown_sec=60)
    warmer._open_circuit("consecutive_failures", recoverable=True)
    warmer.state.circuit_opened_at = _now() - timedelta(seconds=120)
    warmer.state.last_activation_at = _now()
    assert warmer.decide(_closed_window()[0]).action == "skip_min_interval"


def test_a_successful_half_open_trial_closes_the_circuit():
    # cooldown is floored to 60s in the constructor, so age the circuit past it.
    warmer, coord = _mk(_closed_window(), circuit_cooldown_sec=60, min_interval_sec=0)
    warmer._open_circuit("consecutive_failures", recoverable=True)
    warmer.state.circuit_opened_at = _now() - timedelta(seconds=120)

    decision = asyncio.run(warmer.tick_once())   # trial fires, opens a window

    assert coord.adapters[0].calls == 1
    assert decision.reason == "opened"
    assert warmer.state.circuit_open is False
    assert warmer.state.consecutive_failures == 0


def test_a_failed_half_open_trial_reopens_with_longer_backoff():
    warmer, coord = _mk(_closed_window(),
                        adapter={"ok": False, "opens_window": False},
                        circuit_cooldown_sec=60, min_interval_sec=0)
    warmer._open_circuit("consecutive_failures", recoverable=True)
    warmer.state.circuit_opened_at = _now() - timedelta(seconds=120)

    asyncio.run(warmer.tick_once())              # the one trial fails

    assert coord.adapters[0].calls == 1
    assert warmer.state.circuit_open is True
    assert warmer.state.circuit_backoff_level == 1
    # Backoff doubled (60s * 2^1 = 120s) and opened_at reset to now, so the next
    # trial is not immediately due.
    assert warmer.decide(_closed_window()[0]).action == "skip_circuit_open"


def test_cost_and_anchor_circuits_do_not_self_heal_on_an_open_window():
    """A cost/anchor circuit means the environment or window semantics are not what
    we think — spec §13/§18 says only a human clears it. An open window must NOT."""
    warmer, _ = _mk(_closed_window())
    warmer._open_circuit("anchor_drift", recoverable=False)

    decision = warmer.decide(_snapshot(reset_in_hours=3))

    assert warmer.state.circuit_open is True
    assert decision.action == "skip_circuit_open"


# --------------------------------------------------------------------------- #
# 3. Bounds                                                                    #
# --------------------------------------------------------------------------- #

def test_min_interval_holds_back_a_second_activation():
    warmer, _ = _mk(_closed_window(), min_interval_sec=3600)
    warmer.state.last_activation_at = _now() - timedelta(minutes=5)

    assert warmer.decide(_closed_window()[0]).action == "skip_min_interval"


def test_daily_budget_is_enforced():
    warmer, _ = _mk(_closed_window(), max_per_day=2, min_interval_sec=0)
    warmer.state.activation_day = _now().date().isoformat()
    warmer.state.activations_today = 2

    assert warmer.decide(_closed_window()[0]).action == "skip_budget"


def test_the_daily_counter_rolls_over():
    warmer, _ = _mk(_closed_window(), max_per_day=1, min_interval_sec=0)
    warmer.state.activation_day = "2020-01-01"
    warmer.state.activations_today = 99

    assert warmer.decide(_closed_window()[0]).action == "activate"
    assert warmer.state.activations_today == 0


def test_disabled_prewarmer_starts_no_task_and_spends_nothing():
    coord = _FakeCoordinator(_closed_window())
    warmer = QuotaWindowPrewarmer(coordinator=coord, enabled=False)

    asyncio.run(warmer.start())

    assert warmer._task is None
    assert coord.adapters[0].calls == 0


def test_only_the_five_hour_bucket_is_considered():
    """The seven-day bucket is a budget, not a window that can be started early."""
    warmer, _ = _mk([_snapshot(reset_in_hours=40, bucket_id="seven_day")])
    assert warmer._latest_five_hour() is None


def test_sleep_delay_is_clamped_to_a_sane_range():
    warmer, _ = _mk(_closed_window())
    assert warmer._delay_until(_now() + timedelta(seconds=5)) == 60
    assert warmer._delay_until(_now() + timedelta(days=3)) == 6 * 60 * 60
    assert warmer._delay_until(None) == warmer.poll_interval_sec


# --------------------------------------------------------------------------- #
# 4. The spec's own falsification tests, run continuously                       #
# --------------------------------------------------------------------------- #

def test_anchor_drift_disables_activation():
    """Spec §7/§16: an ANCHORED window's boundary does not move once the window
    starts. If it moves forward while the previous boundary had NOT elapsed, the
    window is sliding — prewarming it is worthless, so activation stops."""
    warmer, _ = _mk([])
    first = _snapshot(reset_in_hours=4)
    second = _snapshot(reset_in_hours=5)          # boundary moved, old not elapsed

    assert warmer.note_anchor_drift(first) is False
    assert warmer.note_anchor_drift(second) is True
    assert warmer.state.semantics_suspect is True
    assert warmer.decide(second).action == "skip_circuit_open"


def test_an_ordinary_window_rollover_is_not_drift():
    """The boundary moving AFTER the old one elapsed is just the next window —
    the normal case, and it must not trip the detector."""
    warmer, _ = _mk([])
    warmer.note_anchor_drift(_snapshot(reset_in_hours=-0.1))   # window just ended
    assert warmer.note_anchor_drift(_snapshot(reset_in_hours=5)) is False
    assert warmer.state.circuit_open is False


def test_sub_second_jitter_on_the_same_boundary_is_not_drift():
    """Observed live: the same boundary is re-reported as 12:30:00.057Z and
    12:30:00.157Z."""
    warmer, _ = _mk([])
    base = _now() + timedelta(hours=3)
    warmer.note_anchor_drift({"reset_at": _iso(base)})
    assert warmer.note_anchor_drift({"reset_at": _iso(base + timedelta(seconds=1))}) is False


def test_activation_cost_is_measured_from_provider_utilization():
    """Spec §13: prompt length is not a cost guarantee — the delta is."""
    warmer, coord = _mk(_closed_window())

    asyncio.run(warmer.tick_once())

    assert warmer.state.last_cost_percent is not None
    assert warmer.read_status()["history"][-1]["cost_percent"] is not None


def test_two_cost_spikes_open_the_circuit():
    """A 'minimal' turn that burns real quota means the activation environment is
    not what we think it is — stop, don't tune."""
    class _FatAdapter(_FakeAdapter):
        async def activate(self, bucket_id="five_hour"):
            self.calls += 1
            self.store.rows = [_snapshot(reset_in_hours=5, used_percent=40.0)]
            return {"ok": True, "usd": 5.0, "error": ""}

    coord = _FakeCoordinator(_closed_window())
    coord.adapters = [_FatAdapter(coord.store)]
    warmer = QuotaWindowPrewarmer(coordinator=coord, enabled=True, min_interval_sec=0,
                                  max_activation_percent=2.0)

    asyncio.run(warmer.tick_once())
    assert warmer.state.cost_spikes == 1
    coord.store.rows = _closed_window()
    warmer.state.seen_reset_at = None
    asyncio.run(warmer.tick_once())

    assert warmer.state.cost_spikes == 2
    assert warmer.state.circuit_open is True
    assert warmer.state.circuit_reason == "cost_exceeded"


def test_unknown_principal_never_activates():
    """Spec §9A: without a known quota-owning identity we do not know whose
    window we would be starting."""
    class _AnonAdapter(_FakeAdapter):
        async def identify_principal(self):
            return type("P", (), {"label": "principal_unknown"})()

    coord = _FakeCoordinator(_closed_window())
    coord.adapters = [_AnonAdapter(coord.store)]
    warmer = QuotaWindowPrewarmer(coordinator=coord, enabled=True)

    decision = asyncio.run(warmer.tick_once())

    assert decision.reason == "principal_unknown"
    assert coord.adapters[0].calls == 0


def test_a_known_principal_activates_normally():
    class _NamedAdapter(_FakeAdapter):
        async def identify_principal(self):
            return type("P", (), {"label": "local-claude-account"})()

    coord = _FakeCoordinator(_closed_window())
    coord.adapters = [_NamedAdapter(coord.store)]
    warmer = QuotaWindowPrewarmer(coordinator=coord, enabled=True)

    asyncio.run(warmer.tick_once())

    assert coord.adapters[0].calls == 1
