"""Backend Account + Usage Visibility (#30/#33) tests.

Asserts the honesty contract: provable facts are surfaced; limits/reset/identity
are always null + a reason; usage is never fabricated when absent.
"""

import types

import pytest
from fastapi.testclient import TestClient

from src.control import control_api
from src.control.routes import monitoring
from src.services.backend_usage import build_backend_usage


def _cfg():
    return types.SimpleNamespace(
        claude=types.SimpleNamespace(default_model="sonnet"),
        codex=types.SimpleNamespace(default_model=None),
        opencode=types.SimpleNamespace(default_model="opencode/big-pickle"),
    )


class _FakeTS:
    def __init__(self, by_backend):
        self._by = by_backend

    def list_turns(self, backend=None, limit=200):
        return list(self._by.get(backend, []))

    def list_model_usage(self, backend=None, limit=200, aggregation="sum"):
        return list(self._by.get(f"{backend}:models", []))


def test_no_telemetry_reports_registry_facts_only():
    v = build_backend_usage(_cfg(), valid_backends=["claude", "codex"], telemetry_store=None)
    assert v["telemetry_available"] is False
    assert v["limits_source"] is None
    claude = next(b for b in v["backends"] if b["backend"] == "claude")
    assert claude["configured_model"] == "sonnet"
    assert claude["usage_coverage"] == "telemetry_unavailable"


def test_limits_and_identity_are_always_null_with_reason():
    # Even WITH telemetry + usage, no backend proves a limit or account identity.
    ts = _FakeTS({"claude": [{"observed_models": ["claude-x"], "metrics": {"input_tokens": 5}}]})
    v = build_backend_usage(_cfg(), valid_backends=["claude"], telemetry_store=ts)
    claude = v["backends"][0]
    assert claude["daily_limit"] is None
    assert claude["weekly_limit"] is None
    assert claude["limit_reset_at"] is None
    assert claude["limit_reason"] == "no_backend_limit_source"
    assert claude["account_identity"] is None
    assert claude["account_identity_reason"] == "no_backend_identity_source"


def test_usage_summed_from_turns():
    ts = _FakeTS(
        {
            "claude": [
                {
                    "observed_models": ["m1"],
                    "requested_model": "sonnet",
                    "metrics": {"input_tokens": 100, "output_tokens": 50, "total_tokens": 150},
                },
                {"observed_models": ["m1"], "metrics": {"input_tokens": 10, "output_tokens": 5}},
            ]
        }
    )
    v = build_backend_usage(_cfg(), valid_backends=["claude"], telemetry_store=ts)
    claude = v["backends"][0]
    assert claude["recent_turn_count"] == 2
    assert claude["recent_usage"]["input_tokens"] == 110
    assert claude["recent_usage"]["output_tokens"] == 55
    assert claude["usage_coverage"] == "observed"
    assert "m1" in claude["observed_models"] and "sonnet" in claude["observed_models"]


def test_no_turns_gives_null_usage_not_zero():
    ts = _FakeTS({})  # no turns for anyone
    v = build_backend_usage(_cfg(), valid_backends=["codex"], telemetry_store=ts)
    codex = v["backends"][0]
    assert codex["recent_usage"] is None  # NOT {} or 0
    assert codex["recent_turn_count"] == 0
    assert codex["usage_coverage"] == "no_data"


def test_turns_without_usage_fields_are_honest():
    ts = _FakeTS({"claude": [{"observed_models": ["m1"], "metrics": {}}]})
    v = build_backend_usage(_cfg(), valid_backends=["claude"], telemetry_store=ts)
    claude = v["backends"][0]
    assert claude["recent_usage"] is None
    assert claude["usage_coverage"] == "usage_fields_absent"


def test_codex_cumulative_usage_takes_peak_not_sum():
    # Codex reports CUMULATIVE running-total counters per turn (context grows each
    # turn). Summing them is the "166,700,822 tok" bug. The fix takes the PEAK.
    # Three growing snapshots:
    #   total_tokens: 40M -> 80M -> 120M  (sum would be 240M; peak is 120M)
    #   input_tokens: 30M -> 60M -> 90M   (sum would be 180M; peak is 90M)
    ts = _FakeTS(
        {
            "codex": [
                {
                    "observed_models": ["gpt-x"],
                    "metrics": {"total_tokens": 40_000_000, "input_tokens": 30_000_000},
                },
                {
                    "observed_models": ["gpt-x"],
                    "metrics": {"total_tokens": 80_000_000, "input_tokens": 60_000_000},
                },
                {
                    "observed_models": ["gpt-x"],
                    "metrics": {"total_tokens": 120_000_000, "input_tokens": 90_000_000},
                },
            ]
        }
    )
    v = build_backend_usage(_cfg(), valid_backends=["codex"], telemetry_store=ts)
    codex = v["backends"][0]
    # Prove the turns were actually read first.
    assert codex["recent_turn_count"] == 3
    # PEAK, not SUM. Sum of total_tokens would be 240_000_000; peak is 120_000_000.
    assert codex["recent_usage"]["total_tokens"] == 120_000_000
    # Discriminate on a SECOND key too. Sum would be 180_000_000; peak is 90_000_000.
    assert codex["recent_usage"]["input_tokens"] == 90_000_000
    assert codex["usage_coverage"] == "observed"


def test_usage_aggregation_field_reflects_backend():
    # Each backend row must advertise HOW recent_usage was aggregated so a UI/caller
    # can trust the number: codex -> "peak", additive backends (claude) -> "sum".
    ts = _FakeTS(
        {
            "codex": [{"observed_models": ["gpt-x"], "metrics": {"total_tokens": 40_000_000}}],
            "claude": [{"observed_models": ["m1"], "metrics": {"input_tokens": 100}}],
        }
    )
    v = build_backend_usage(_cfg(), valid_backends=["claude", "codex"], telemetry_store=ts)
    codex = next(b for b in v["backends"] if b["backend"] == "codex")
    claude = next(b for b in v["backends"] if b["backend"] == "claude")
    assert codex["usage_aggregation"] == "peak"
    assert claude["usage_aggregation"] == "sum"


def test_additive_backend_still_sums_two_keys():
    # Regression guard the other direction: an additive backend (claude) must keep
    # SUMMING per-invocation deltas. Values chosen so sum != max on BOTH keys:
    #   input_tokens: 100 + 10 = 110  (max would be 100)
    #   output_tokens: 50 + 5  = 55   (max would be 50)
    ts = _FakeTS(
        {
            "claude": [
                {"observed_models": ["m1"], "metrics": {"input_tokens": 100, "output_tokens": 50}},
                {"observed_models": ["m1"], "metrics": {"input_tokens": 10, "output_tokens": 5}},
            ]
        }
    )
    v = build_backend_usage(_cfg(), valid_backends=["claude"], telemetry_store=ts)
    claude = v["backends"][0]
    assert claude["recent_turn_count"] == 2
    assert claude["recent_usage"]["input_tokens"] == 110  # sum, not peak (100)
    assert claude["recent_usage"]["output_tokens"] == 55  # sum, not peak (50)
    assert claude["usage_aggregation"] == "sum"


def test_every_observed_model_gets_its_own_usage_without_catalog_allowlist():
    model_names = [f"codex-model-{number}" for number in range(12)] + ["gpt-6.2-sol"]
    usage_rows = [
        {
            "model": model,
            "recent_turn_count": 1,
            "input_tokens": index + 1,
            "output_tokens": 2,
            "cache_read_tokens": 0,
            "cache_creation_tokens": 0,
        }
        for index, model in enumerate(model_names)
    ]
    ts = _FakeTS(
        {
            "codex": [{"observed_models": model_names, "metrics": {"input_tokens": 100}}],
            "codex:models": usage_rows,
        }
    )

    codex = build_backend_usage(_cfg(), valid_backends=["codex"], telemetry_store=ts)["backends"][0]

    assert codex["observed_models"] == model_names
    assert len(codex["model_usage"]) == len(model_names)
    sol = next(row for row in codex["model_usage"] if row["model"] == "gpt-6.2-sol")
    assert sol["recent_usage"]["input_tokens"] == len(model_names)
    assert sol["recent_turn_count"] == 1
    assert sol["usage_aggregation"] == "peak"


def test_list_turns_failure_is_survived():
    class _Boom:
        def list_turns(self, backend=None, limit=200):
            raise RuntimeError("db down")

    v = build_backend_usage(_cfg(), valid_backends=["claude"], telemetry_store=_Boom())
    # Falls back to registry facts without raising.
    assert v["backends"][0]["usage_coverage"] == "no_data"


# --- API ---

TOKEN = "test-usage-token"


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(control_api, "_dashboard_token", lambda: TOKEN)
    monkeypatch.setattr(control_api, "_telemetry_store", lambda: None)
    return TestClient(control_api.build_control_api(types.SimpleNamespace()))


def test_usage_endpoint_requires_auth(client):
    r = client.get("/api/backends/usage")
    assert r.status_code in (401, 403)


def test_usage_endpoint_shape(client):
    r = client.get("/api/backends/usage", headers={"Authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 200
    body = r.json()
    assert "backends" in body and isinstance(body["backends"], list)
    assert body["limits_source"] is None
    # Every backend row carries the honesty fields.
    for b in body["backends"]:
        assert "limit_reason" in b and b["daily_limit"] is None
        assert "account_identity" in b


def test_usage_endpoint_carries_unlisted_model_usage(client, monkeypatch):
    telemetry = _FakeTS(
        {
            "codex": [{"observed_models": ["gpt-6.2-sol"], "metrics": {"input_tokens": 17}}],
            "codex:models": [
                {
                    "model": "gpt-6.2-sol",
                    "recent_turn_count": 1,
                    "input_tokens": 17,
                    "output_tokens": 3,
                }
            ],
        }
    )
    monkeypatch.setattr(control_api, "_telemetry_store", lambda: telemetry)

    response = client.get("/api/backends/usage", headers={"Authorization": f"Bearer {TOKEN}"})

    assert response.status_code == 200
    codex = next(row for row in response.json()["backends"] if row["backend"] == "codex")
    assert codex["model_usage"][0]["model"] == "gpt-6.2-sol"
    assert codex["model_usage"][0]["recent_usage"]["input_tokens"] == 17


def test_usage_endpoint_rejects_reads_when_concurrency_limit_is_full(client):
    slots = monitoring._BACKEND_USAGE_READ_SLOTS
    acquired = [slots.acquire(blocking=False) for _ in range(4)]
    assert all(acquired)
    try:
        response = client.get("/api/backends/usage", headers={"Authorization": f"Bearer {TOKEN}"})
        assert response.status_code == 429
        assert response.json()["detail"] == "backend_usage_busy"
    finally:
        for was_acquired in acquired:
            if was_acquired:
                slots.release()
