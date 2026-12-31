"""The production policy API, carrier claim/receipt and canonical SQLite path."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import timedelta
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from config import config
from src.control import task_server
from src.control.db import get_db
from src.control.routes.cost import build_router
from src.services import claude_usage_control
from src.services.quota_policy_store import QuotaPolicy
from src.services.quota_provider_registry import QUOTA_PROVIDER_SPECS
from src.services.quota_scheduler import QuotaScheduler
from src.services.quota_window_coordinator import (
    QuotaSnapshot,
    QuotaWindowCoordinator,
    QuotaWindowStore,
    TelemetryQuality,
    _principal_hash,
    normalize_utc,
    utc_iso,
    utc_now,
)
from src.worker.agent import WorkerAgent
from tests.test_guards_fail_closed import _refused

TOKEN = "quota-fixture"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
OWNER = {"node_id": "carrier", "incarnation_id": "fixture-incarnation"}


class FakeRuntime:
    def __init__(self) -> None:
        self.reads = {"claude": 0, "codex": 0}
        self.turns = {"claude": 0, "codex": 0}
        self.cadence_uncertain = False
        self.lag = 0

    def _reset(self, provider):
        if not self.turns[provider] or self.cadence_uncertain:
            return None
        if self.lag:
            self.lag -= 1
            return None
        return utc_now() + timedelta(hours=5)

    async def read_claude(self, **_):
        self.reads["claude"] += 1
        reset = self._reset("claude")
        window = {
            "utilization": 1 if reset else 0,
            "resets_at": reset.isoformat() if reset else None,
        }
        return {
            "rate_limits_available": True,
            "subscription_type": "max",
            "rate_limits": {
                "five_hour": window,
                "seven_day": window,
            },
        }

    async def warm_claude(self, **_):
        self.turns["claude"] += 1
        return {"ok": True, "usd": 0.001}

    def read_account_rate_limits(self, timeout):
        self.reads["codex"] += 1
        reset = self._reset("codex")
        return {
            "plan_type": "pro",
            "primary": {
                "used_percent": 1 if reset else 0,
                "window_minutes": 300,
                "resets_at": int(reset.timestamp()) if reset else None,
            },
            "secondary": {
                "used_percent": 5,
                "window_minutes": 10080,
                "resets_at": int((utc_now() + timedelta(days=4)).timestamp()),
            },
        }

    def prewarm_quota(self, run_id, prompt, timeout):
        assert len(run_id) == 32
        assert prompt == claude_usage_control.QUOTA_ACTIVATION_PROMPT
        self.turns["codex"] += 1
        return {"ok": True}

    def quota_prewarm_quiet(self, _run_id):
        return True


@pytest.fixture
def quota(tmp_path, monkeypatch):
    monkeypatch.setattr(config.quota, "db_path", str(tmp_path / "quota.db"))
    monkeypatch.setattr(config.quota, "claude_principal_key", "test-claude-account")
    monkeypatch.setattr(config.quota, "codex_principal_key", "test-codex-account")
    monkeypatch.setattr(task_server, "_worker_token", lambda: TOKEN)
    monkeypatch.delenv("QUOTA_PREWARM_ENABLED", raising=False)
    fake = FakeRuntime()
    monkeypatch.setattr(
        claude_usage_control, "read_claude_usage_raw_with_new_client", fake.read_claude
    )
    monkeypatch.setattr(
        claude_usage_control, "open_claude_window_with_minimal_turn", fake.warm_claude
    )
    monkeypatch.setattr(claude_usage_control, "claude_code_version", lambda *_, **__: "fixture")
    db = get_db()
    db.upsert_node("carrier", "", 1, ["claude", "codex"], 2, incarnation_id=OWNER["incarnation_id"])
    db.heartbeat_node(
        "carrier",
        live_state=json.dumps(
            {
                "incarnation_id": OWNER["incarnation_id"],
                "quota_protocol": 1,
                "quota_principals": {
                    p: _principal_hash(p, f"test-{p}-account") for p in ("claude", "codex")
                },
            }
        ),
    )
    coordinator = QuotaWindowCoordinator(
        store=QuotaWindowStore(config.quota.db_path), adapters=[], enabled=True
    )
    scheduler = QuotaScheduler(coordinator, db, {}, local_execution=False, notifier=None)
    gateway_app = FastAPI()
    gateway_app.include_router(
        build_router(
            SimpleNamespace(quota_scheduler=scheduler, quota_coordinator=coordinator),
            require_auth=task_server._require_auth,
        )
    )
    gateway = TestClient(gateway_app)
    carrier = TestClient(task_server.app)

    class HTTP:
        def post(self, path, body, timeout):
            result = carrier.post(path, headers=AUTH, json=body)
            if result.is_error:
                raise HTTPError(path, result.status_code, result.text, {}, None)
            return result.json()

    agent = WorkerAgent.__new__(WorkerAgent)
    agent.cfg = SimpleNamespace(node_id="carrier")
    agent._incarnation_id = OWNER["incarnation_id"]
    agent._backends = {"claude": object(), "codex": fake}
    agent._http = HTTP()
    agent._active_meta = {}
    agent._heartbeat_now = asyncio.Event()
    agent._semaphore = asyncio.Semaphore(2)
    agent._slots_used = 0
    from src.worker.managed_result_spool import ManagedResultSpool

    agent._result_spool = ManagedResultSpool(tmp_path)
    agent._claim_store = None
    agent._managed_claims = {}
    agent._pending_result_delivery = set()
    agent._delivering = set()
    agent._delivery_parked = set()
    agent._result_delivery_semaphore = asyncio.Semaphore(2)
    agent._quota_acks = 0
    agent._quota_acks_since = time.monotonic()
    return SimpleNamespace(
        scheduler=scheduler,
        db=db,
        coordinator=coordinator,
        fake=fake,
        gateway=gateway,
        carrier=carrier,
        agent=agent,
    )


def configure(quota, provider, observe, warm, rev=0, **changes):
    defaults = {
        "observation_enabled": observe,
        "prewarm_enabled": warm,
        "node_id": "carrier",
        "principal_hash": _principal_hash(provider, f"test-{provider}-account"),
        "verify_delay_sec": 0,
    }
    policy = QuotaPolicy(**{**defaults, **changes})
    return quota.gateway.put(
        f"/api/quota-config/{provider}",
        headers=AUTH,
        json={
            "expected_revision": rev,
            "policy": policy.model_dump(),
        },
    )


async def tick(quota, *, deliver=True, now=None):
    await quota.scheduler.tick(now)
    if not deliver:
        return
    rows = quota.carrier.get("/tasks/pending", headers=AUTH, params={"node_id": "carrier"}).json()
    for row in rows:
        quota.agent._active_meta[row["id"]] = {"phase": "scheduled"}
        await quota.agent._handle_task(row)


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["claude", "codex"])
@pytest.mark.parametrize(
    "observe,warm", [(False, False), (True, False), (False, True), (True, True)]
)
async def test_independent_switches_through_api_and_carrier(quota, provider, observe, warm):
    assert configure(quota, provider, observe, warm).status_code == 200
    for _ in range(12):
        await tick(quota)
    assert quota.fake.turns[provider] == int(warm)
    assert bool(quota.fake.reads[provider]) == (observe or warm)
    windows = quota.gateway.get("/api/quota-windows", headers=AUTH).json()
    matching = [
        r
        for r in windows["latest_snapshots"]
        if r["bucket_id"] == QUOTA_PROVIDER_SPECS[provider].prewarm_bucket
    ]
    assert bool(matching) == (observe or warm)
    state = windows["quota_policy"]["providers"][provider]["state"]
    assert state["activations_today"] == int(warm)
    assert state["last_outcome"] == ("opened" if warm else "")


def _age_snapshots(quota, seconds):
    """Move stored readings into the past, as if the poll ran that long ago."""
    with quota.coordinator.store._write() as conn:
        for row in conn.execute("SELECT rowid, observed_at FROM snapshots").fetchall():
            aged = normalize_utc(row["observed_at"]) - timedelta(seconds=seconds)
            conn.execute(
                "UPDATE snapshots SET observed_at=? WHERE rowid=?", (utc_iso(aged), row["rowid"])
            )


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["claude", "codex"])
async def test_observation_backs_off_only_while_readings_are_identical(
    quota, monkeypatch, provider
):
    start = utc_now()
    reading = {"used": 7, "reset": start + timedelta(hours=3)}
    weekly_reset = start + timedelta(days=4)

    async def claude(**_):
        window = {"utilization": reading["used"], "resets_at": reading["reset"].isoformat()}
        weekly = {"utilization": 20, "resets_at": weekly_reset.isoformat()}
        return {
            "rate_limits_available": True,
            "subscription_type": "max",
            "rate_limits": {"five_hour": window, "seven_day": weekly},
        }

    def codex(_timeout):
        if reading["used"] is None:
            raise RuntimeError("provider unavailable")
        return {
            "primary": {
                "used_percent": reading["used"],
                "window_minutes": 300,
                "resets_at": int(reading["reset"].timestamp()),
            },
            "secondary": {
                "used_percent": 20,
                "window_minutes": 10080,
                "resets_at": int(weekly_reset.timestamp()),
            },
        }

    monkeypatch.setattr(claude_usage_control, "read_claude_usage_raw_with_new_client", claude)
    monkeypatch.setattr(quota.fake, "read_account_rate_limits", codex)
    assert configure(quota, provider, True, False).status_code == 200

    async def poll():
        """Run one due observation and return the wait it scheduled."""
        _age_snapshots(quota, 300)
        with quota.coordinator.store._write() as conn:
            conn.execute("UPDATE quota_schedule SET next_observe=0")
        now = utc_now()
        for _ in range(3):
            await tick(quota, now=now)
        due = quota.scheduler.read_status()["providers"][provider]["next_observe"]
        return due - now.timestamp()

    assert await poll() == pytest.approx(300)  # nothing to compare with yet
    assert await poll() == pytest.approx(780)
    reading["used"] = 8
    assert await poll() == pytest.approx(300)
    assert await poll() == pytest.approx(780)
    reading["reset"] = utc_now() + timedelta(minutes=8)
    assert await poll() == pytest.approx(300)
    # Unchanged, but the window ends first: look again just after the reset.
    assert await poll() == pytest.approx(8 * 60 + 30, abs=5)
    reading["used"] = None
    assert await poll() == pytest.approx(300)


@pytest.mark.asyncio
async def test_quota_acks_are_logged_as_one_summary(quota, caplog):
    assert configure(quota, "claude", True, False).status_code == 200
    with caplog.at_level("INFO", logger="src.worker.agent"):
        for _ in range(3):
            await tick(quota)
        assert quota.agent._quota_acks == 1
        assert "_acked" not in caplog.text
        quota.agent._quota_acks_since -= 3600
        quota.agent._note_quota_receipt_acked()
    assert caplog.text.count("event=quota_receipts_acked count=2 minutes=60") == 1
    assert quota.agent._quota_acks == 0


@pytest.mark.asyncio
async def test_codex_home_reads_only_the_selected_provider_reply(quota, monkeypatch):
    from src.control.telemetry_store import TelemetryStore
    from src.core.telemetry import build_event

    now = utc_now()
    old_reset = now - timedelta(weeks=2)
    store = quota.coordinator.store
    store.insert_snapshot(
        QuotaSnapshot(
            provider="codex",
            principal_hash=_principal_hash("codex", "principal_unknown"),
            bucket_id="codex_five_hour",
            observed_at=old_reset - timedelta(hours=5),
            telemetry_quality=TelemetryQuality.AUTHORITATIVE,
            used_percent=100,
            reset_at=old_reset,
            limit_reached=True,
            window_duration_seconds=18000,
            raw_status="codex_app_server_rate_limits",
        )
    )
    event = build_event(
        "model.session_usage",
        turn_id="turn",
        node_id="carrier",
        backend="codex",
        emitter_process_instance_id="fixture",
        source="backend",
        event_time=now,
        attributes={
            "rate_limit_primary_used_percent": 99,
            "rate_limit_primary_window_minutes": 300,
            "rate_limit_primary_resets_at": int((now + timedelta(hours=5)).timestamp()),
        },
    )
    TelemetryStore(quota.db).insert_events([event], rebuild=False)

    def home():
        response = quota.gateway.get("/api/quota-windows", headers=AUTH)
        assert response.status_code == 200
        assert "observed_usage" not in response.json()
        return response.json()["codex_windows"]

    assert configure(quota, "codex", True, False, principal_hash="").status_code == 409
    assert configure(quota, "codex", True, False).status_code == 200
    assert home() == []
    primary_reset = int((now + timedelta(minutes=4)).timestamp())

    def provider_reply(_timeout):
        quota.fake.reads["codex"] += 1
        return {
            "primary": {"used_percent": 9, "window_minutes": 300, "resets_at": primary_reset},
            "secondary": {
                "used_percent": 17,
                "window_minutes": 10080,
                "resets_at": int((now + timedelta(days=6)).timestamp()),
            },
        }

    monkeypatch.setattr(quota.fake, "read_account_rate_limits", provider_reply)
    for _ in range(3):
        await tick(quota)
    windows = home()
    assert {w["bucket_id"]: w["used_percent"] for w in windows} == {
        "codex_five_hour": 9,
        "codex_seven_day": 17,
    }
    assert all(
        w["principal_hash"] == _principal_hash("codex", "test-codex-account") for w in windows
    )
    assert quota.fake.reads["codex"] == 1
    assert quota.fake.turns["codex"] == 0
    assert [
        w.bucket_id
        for w in quota.scheduler.policies.current_codex_windows(now + timedelta(minutes=4))
    ] == ["codex_seven_day"]
    assert quota.scheduler.policies.current_codex_windows(now + timedelta(minutes=15)) == []
    assert configure(quota, "codex", True, False, rev=1, principal_hash="a" * 64).status_code == 200
    assert home() == []


@pytest.mark.asyncio
async def test_codex_delivery_after_policy_change_cannot_publish(quota):
    assert configure(quota, "codex", True, False).status_code == 200
    await tick(quota, deliver=False)
    await tick(quota)
    received = quota.scheduler.policies.active("codex")
    assert received["phase"] == "received"
    assert (
        configure(quota, "codex", True, False, rev=1, observe_interval_sec=600).status_code == 200
    )
    await tick(quota, deliver=False)
    assert quota.coordinator.store.latest_snapshots() == []


@pytest.mark.asyncio
async def test_quota_route_reports_refused_task_claim(quota):
    assert configure(quota, "codex", True, False).status_code == 200
    await tick(quota, deliver=False)
    await tick(quota, deliver=False)
    op = quota.scheduler.policies.active("codex")
    path = f"/tasks/{op['id']}/quota"
    client = TestClient(task_server.app, raise_server_exceptions=False)
    with _refused(get_db(), "UPDATE", "mesh_tasks"):
        response = client.post(path, headers=AUTH, json=OWNER)
    assert response.status_code == 503, response.text
    assert response.json()["detail"] == "quota_observation_unavailable"
    assert get_db().get_task(op["id"])["status"] == "pending"
    assert quota.scheduler.policies.operation(op["id"])["phase"] == "queued"
    assert client.post(path, headers=AUTH, json=OWNER).status_code == 200


@pytest.mark.asyncio
async def test_quota_policy_write_refusal_releases_transport_claim(quota):
    assert configure(quota, "codex", True, False).status_code == 200
    await tick(quota, deliver=False)
    await tick(quota, deliver=False)
    op = quota.scheduler.policies.active("codex")
    path = f"/tasks/{op['id']}/quota"
    with quota.coordinator.store._write() as conn:
        conn.execute(
            "CREATE TRIGGER claim_refused BEFORE UPDATE ON quota_operations "
            "BEGIN SELECT RAISE(ABORT, 'outage'); END"
        )
    response = quota.carrier.post(path, headers=AUTH, json=OWNER)
    assert response.status_code == 503
    assert quota.db.get_task(op["id"])["status"] == "pending"
    with quota.coordinator.store._write() as conn:
        conn.execute("DROP TRIGGER claim_refused")
    assert quota.carrier.post(path, headers=AUTH, json=OWNER).status_code == 200


@pytest.mark.asyncio
async def test_policy_update_fences_queue_and_never_undoes_submitted_claim(quota):
    assert configure(quota, "codex", False, True).status_code == 200
    for _ in range(3):
        await tick(quota)
    await tick(quota, deliver=False)
    op = quota.scheduler.policies.active("codex")
    assert json.loads(op["request"])["kind"] == "activate"
    path = f"/tasks/{op['id']}/quota"
    assert (
        quota.carrier.post(f"/tasks/{op['id']}/claim", headers=AUTH, json=OWNER).status_code == 409
    )
    assert configure(quota, "codex", False, False, rev=0).status_code == 409
    assert configure(quota, "codex", False, False, rev=1).status_code == 200
    assert quota.carrier.post(path, headers=AUTH, json=OWNER).status_code == 409
    assert quota.fake.turns["codex"] == 0

    assert configure(quota, "codex", False, True, rev=2).status_code == 200
    for _ in range(3):
        await tick(quota)
    await tick(quota, deliver=False)
    op = quota.scheduler.policies.active("codex")
    path = f"/tasks/{op['id']}/quota"
    assert quota.carrier.post(path, headers=AUTH, json=OWNER).status_code == 200
    assert quota.carrier.post(path, headers=AUTH, json=OWNER).status_code == 409
    assert configure(quota, "codex", False, False, rev=3).status_code == 200
    assert (
        quota.carrier.post(
            path,
            headers=AUTH,
            json={
                **OWNER,
                "incarnation_id": "wrong",
                "receipt": {"ok": True},
            },
        ).status_code
        == 409
    )
    quota.fake.turns["codex"] = 1  # already-submitted operation settles after disable
    for _ in range(2):
        assert (
            quota.carrier.post(
                path,
                headers=AUTH,
                json={
                    **OWNER,
                    "receipt": {"ok": True},
                },
            ).status_code
            == 200
        )
    quota.scheduler = QuotaScheduler(
        QuotaWindowCoordinator(
            store=QuotaWindowStore(config.quota.db_path), adapters=[], enabled=True
        ),
        quota.db,
        {},
        local_execution=False,
        notifier=None,
    )
    for _ in range(7):
        await tick(quota)
    assert quota.scheduler.policies.unsettled("codex") is None
    status = quota.scheduler.read_status()["providers"]["codex"]
    assert status["state"]["activations_today"] == 1
    assert status["state"]["last_outcome"] == "opened"


@pytest.mark.asyncio
async def test_persisted_budget_uncertainty_and_delayed_verification(quota):
    assert configure(quota, "codex", False, True, max_per_day=1).status_code == 200
    quota.fake.cadence_uncertain = True
    for _ in range(12):
        await tick(quota)
    status = quota.scheduler.read_status()["providers"]["codex"]
    assert status["state"]["last_outcome"] == "uncertain"
    assert status["state"]["activations_today"] == 1
    assert quota.fake.reads["codex"] == 3
    assert quota.fake.turns["codex"] == 1
    assert quota.scheduler.policies.unsettled("codex") is None

    assert (
        configure(quota, "codex", False, True, rev=1, max_per_day=1, verify_delay_sec=1).status_code
        == 200
    )
    for _ in range(8):
        await tick(quota)
    assert quota.scheduler.read_status()["providers"]["codex"]["reason"] == "daily_budget_spent:1"
    assert quota.fake.turns["codex"] == 1


@pytest.mark.asyncio
async def test_codex_idle_short_window_cannot_prewarm_an_exhausted_account(quota, monkeypatch):
    def exhausted(_timeout):
        return {
            "primary": {"used_percent": 0, "window_minutes": 300, "resets_at": None},
            "secondary": {
                "used_percent": 100,
                "window_minutes": 10080,
                "resets_at": int((utc_now() + timedelta(days=4)).timestamp()),
            },
        }

    monkeypatch.setattr(quota.fake, "read_account_rate_limits", exhausted)
    assert configure(quota, "codex", True, True).status_code == 200
    for _ in range(5):
        await tick(quota)
    assert quota.fake.turns["codex"] == 0
    assert (
        quota.scheduler.read_status()["providers"]["codex"]["reason"]
        == "codex_weekly_quota_exhausted"
    )
    windows = quota.scheduler.policies.current_codex_windows(utc_now())
    assert [w.bucket_id for w in windows if w.limit_reached] == ["codex_seven_day"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "behavior, expected",
    [
        ("opened", "opened"),
        ("opened_zero", "opened"),
        ("stays_idle", "uncertain"),
        ("weekly_exhausted", "codex_weekly_quota_exhausted"),
        ("monthly", "codex_window_duration_mismatch:43200"),
    ],
)
async def test_codex_rolling_idle_reset_through_carrier(quota, monkeypatch, behavior, expected):
    clock = utc_now()
    opened_at = None
    opens_window = behavior in ("opened", "opened_zero")

    def limits(_timeout):
        reset = (
            opened_at + timedelta(hours=5)
            if opens_window and opened_at
            else clock + timedelta(hours=5)
        )
        return {
            "primary": {
                "used_percent": int(behavior == "opened" and opened_at is not None),
                "window_minutes": 43200 if behavior == "monthly" else 300,
                "resets_at": int(reset.timestamp()),
            },
            "secondary": {
                "used_percent": 100 if behavior == "weekly_exhausted" else 30,
                "window_minutes": 10080,
                "resets_at": int((clock + timedelta(days=4)).timestamp()),
            },
        }

    def activate(*args):
        nonlocal opened_at
        opened_at = clock
        return activate_fixture(*args)

    activate_fixture = quota.fake.prewarm_quota
    monkeypatch.setattr(quota.fake, "read_account_rate_limits", limits)
    monkeypatch.setattr(quota.fake, "prewarm_quota", activate)
    monkeypatch.setattr("src.services.quota_window_coordinator.utc_now", lambda: clock)
    # The adapter's default clock is bound at definition time.
    from src.services.quota_operations import CodexRateLimitsQuotaAdapter

    monkeypatch.setattr(
        "src.services.quota_operations.CodexRateLimitsQuotaAdapter",
        lambda **kwargs: CodexRateLimitsQuotaAdapter(**kwargs, now=lambda: clock),
    )
    clock += timedelta(seconds=1)
    assert (
        configure(
            quota, "codex", False, True, observe_interval_sec=60, verify_delay_sec=90
        ).status_code
        == 200
    )
    for _ in range(3):
        await tick(quota, now=clock)
    status = quota.scheduler.read_status()["providers"]["codex"]
    assert status["reason"] == (expected if behavior == "monthly" else "codex_idle_unconfirmed")
    assert quota.fake.turns["codex"] == 0

    clock += timedelta(seconds=61)
    for _ in range(9):
        await tick(quota, now=clock)
    if behavior in ("monthly", "weekly_exhausted"):
        assert quota.fake.turns["codex"] == 0
        assert quota.scheduler.read_status()["providers"]["codex"]["reason"] == expected
        return
    assert quota.fake.turns["codex"] == 1
    clock += timedelta(seconds=95)
    for _ in range(6):
        await tick(quota, now=clock)
    status = quota.scheduler.read_status()["providers"]["codex"]
    assert status["state"]["last_outcome"] == expected
    assert quota.fake.turns["codex"] == 1


@pytest.mark.asyncio
async def test_mismatch_and_simultaneous_ticks_never_submit(quota):
    assert configure(quota, "claude", False, True, principal_hash="a" * 64).status_code == 200
    await asyncio.gather(*(quota.scheduler.tick() for _ in range(10)))
    for _ in range(8):
        await tick(quota)
    assert quota.fake.turns["claude"] == 0
    assert (
        quota.scheduler.read_status()["providers"]["claude"]["reason"]
        == "invalid_or_stale_snapshot"
    )


def test_api_bounds_and_auth(quota):
    assert quota.gateway.get("/api/quota-config").status_code == 401
    assert (
        quota.gateway.put("/api/quota-config/codex", headers=AUTH, content=b"x" * 16385).status_code
        == 413
    )
    assert (
        quota.gateway.put("/api/quota-config/codex", headers=AUTH, content=b"{}").status_code == 422
    )
    assert quota.carrier.post("/tasks/" + "a" * 32 + "/quota", json=OWNER).status_code == 401
    assert (
        quota.carrier.post(
            "/tasks/" + "a" * 32 + "/quota", headers=AUTH, content=b"x" * 16385
        ).status_code
        == 413
    )


@pytest.mark.asyncio
async def test_lost_worker_receipt_replays_from_the_existing_spool(quota, monkeypatch):
    assert configure(quota, "codex", False, True).status_code == 200
    transport = quota.agent._http
    send = transport.post
    failed = False

    def drop_one_activation_receipt(path, body, timeout):
        nonlocal failed
        if (
            body.get("receipt")
            == {
                "ok": True,
                "uncertain": False,
                "error": "",
                "usd": None,
                "quiet": True,
                "evidence": None,
            }
            and not failed
        ):
            failed = True
            raise OSError("controller unavailable")
        return send(path, body, timeout)

    monkeypatch.setattr(transport, "post", drop_one_activation_receipt)
    for _ in range(4):
        await tick(quota)
    assert failed and quota.fake.turns["codex"] == 1
    assert len(quota.agent._result_spool.list_spooled()) == 1
    from src.worker.managed_result_spool import ManagedResultSpool

    quota.agent._result_spool = ManagedResultSpool(quota.agent._result_spool.dir.parent)
    quota.agent._pending_result_delivery.clear()
    assert quota.agent._replay_result_spool() == 1
    assert await quota.agent._redeliver_spooled_results() == 1
    for _ in range(7):
        await tick(quota)
    assert quota.fake.turns["codex"] == 1
    assert quota.scheduler.read_status()["providers"]["codex"]["state"]["last_outcome"] == "opened"


@pytest.mark.asyncio
@pytest.mark.parametrize("final_outcome", ["opened", "uncertain"])
async def test_acceptance_requires_five_cycles_for_each_provider(quota, final_outcome):
    from src.services.quota_acceptance import check_quota_acceptance

    class Notifier:
        messages = []

        def quota_acceptance_channel_ready(self):
            return True

        async def notify_quota_acceptance(self, message):
            self.messages.append(message)
            return 7

    notifier = Notifier()
    store = quota.scheduler.policies
    now = utc_now()
    at = now.timestamp()
    assert configure(quota, "claude", False, True).status_code == 200
    await check_quota_acceptance(store, notifier, now)
    assert configure(quota, "codex", False, True).status_code == 200
    await check_quota_acceptance(store, notifier, now + timedelta(seconds=1))
    with store.store._write() as conn:
        for provider in ("claude", "codex"):
            principal = store.policies()[provider][1].principal_hash
            for i in range(5 if provider == "claude" else 4):
                run_id = f"{provider}-{i}"
                conn.execute(
                    "INSERT INTO quota_operations(id,provider,node,request,created,expires,phase) "
                    "VALUES (?,?,'carrier','{}',?,?,'done')",
                    (run_id, provider, at, at),
                )
                conn.execute(
                    "INSERT INTO quota_attempts(id,provider,principal,revision,node,started,ended,"
                    "outcome,reset_at,context) VALUES (?,?,?,1,'carrier',?,?,'opened','future','{}')",
                    (run_id, provider, principal, at + i + 2, at + i + 2),
                )
    await check_quota_acceptance(store, notifier, now + timedelta(minutes=1))
    assert notifier.messages == []

    with store.store._write() as conn:
        conn.execute(
            "INSERT INTO quota_operations(id,provider,node,request,created,expires,phase) "
            "VALUES ('codex-final','codex','carrier','{}',?,?,'done')",
            (at, at),
        )
        conn.execute(
            "INSERT INTO quota_attempts(id,provider,principal,revision,node,started,ended,"
            "outcome,reset_at,context) VALUES ('codex-final','codex',?,1,'carrier',?,?,?,'future','{}')",
            (store.policies()["codex"][1].principal_hash, at + 8, at + 8, final_outcome),
        )
    from src.services.quota_policy_store import QuotaPolicyStore

    reopened = QuotaPolicyStore(QuotaWindowStore(config.quota.db_path))
    await asyncio.gather(
        *(check_quota_acceptance(reopened, notifier, now + timedelta(minutes=1)) for _ in range(3))
    )
    assert len(notifier.messages) == 1
    assert ("PASS" if final_outcome == "opened" else "FAIL") in notifier.messages[0]
    assert reopened.status(now)["acceptance"]["delivery"] == "sent:7"


@pytest.mark.asyncio
async def test_offline_legacy_claude_carrier_does_not_release_cutover(quota):
    quota.db.set_runtime_flag("QUOTA_PREWARM_ENABLED", True)
    quota.db.upsert_node("legacy", "", 1, ["claude"], 2, incarnation_id="old")
    await tick(quota)
    quota.db.mark_node_offline("legacy")
    await tick(quota)
    assert not quota.scheduler.policies.legacy_prewarm_retired()
    assert "claude" not in quota.scheduler.policies.policies()

    quota.db.upsert_node("legacy", "", 1, ["claude"], 2, incarnation_id="new")
    quota.db.heartbeat_node(
        "legacy",
        live_state=json.dumps(
            {
                "incarnation_id": "new",
                "quota_protocol": 1,
            }
        ),
    )
    await tick(quota)
    revision, policy = quota.scheduler.policies.policies()["claude"]
    assert quota.scheduler.policies.legacy_prewarm_retired()
    assert revision == 1 and policy.prewarm_enabled and policy.node_id == "carrier"
    assert not quota.fake.turns["claude"]


@pytest.mark.asyncio
async def test_quota_verdict_uses_configured_chat_without_polling_package(monkeypatch):
    from io import BytesIO
    from urllib.parse import parse_qs

    from src.services import notification_service

    monkeypatch.setattr(config.telegram, "bot_token", "fixture-token")
    monkeypatch.setattr(config.telegram, "notification_chat_id", 77)
    calls = []

    def send(url, *, data, timeout):
        calls.append((url, parse_qs(data.decode()), timeout))
        return BytesIO(b'{"ok":true,"result":{"message_id":19}}')

    monkeypatch.setattr(notification_service, "urlopen", send)
    notifier = notification_service.NotificationService(
        orchestrator=SimpleNamespace(telegram_interface=None)
    )
    assert notifier.quota_acceptance_channel_ready()
    assert await notifier.notify_quota_acceptance("Quota acceptance PASS") == 19
    assert calls == [
        (
            "https://api.telegram.org/botfixture-token/sendMessage",
            {
                "chat_id": ["77"],
                "text": ["Quota acceptance PASS"],
            },
            10,
        )
    ]
