"""Unit tests for the approximate LLM cost estimator (src.services.pricing).

Pure math + honesty-first behavior — no backend, no DB.
"""

from src.services.pricing import TokenTotals, estimate_cost, priced_models


def _one_million_each() -> TokenTotals:
    t = TokenTotals(
        input=1_000_000,
        output=1_000_000,
        cache_read=1_000_000,
        cache_creation=1_000_000,
    )
    t.total = 4_000_000
    return t


def test_opus_rates_and_cache_math():
    est = estimate_cost("claude-opus-4-1", _one_million_each())
    assert est.known is True
    # base $5/$25 per MTok; cache write 1.25x input, cache read 0.10x input.
    assert est.usd_input == 5.0
    assert est.usd_output == 25.0
    assert est.usd_cache_write == 6.25
    assert est.usd_cache_read == 0.5
    assert est.usd_total == 36.75


def test_sonnet_family_substring_match():
    est = estimate_cost("claude-sonnet-4-6", _one_million_each())
    assert est.known is True
    # 3 + 15 + 3.75 + 0.30
    assert est.usd_total == 22.05


def test_haiku_family():
    est = estimate_cost("haiku", _one_million_each())
    assert est.known is True
    # 1 + 5 + 1.25 + 0.10
    assert est.usd_total == 7.35


def test_unknown_model_is_honest_not_fabricated():
    est = estimate_cost("gpt-5-codex", _one_million_each())
    assert est.known is False
    assert est.usd_total is None
    assert est.reason == "unknown_model_pricing"


def test_no_model_reason():
    est = estimate_cost(None, _one_million_each())
    assert est.known is False
    assert est.reason == "no_model"


def test_zero_totals_known_model_is_zero_cost():
    est = estimate_cost("opus", TokenTotals())
    assert est.known is True
    assert est.usd_total == 0.0


def test_priced_families_present():
    families = set(priced_models())
    # A65: claude + fable + gpt-5.x families are all priceable.
    assert {"opus", "sonnet", "haiku", "fable"}.issubset(families)
    assert "gpt-5.6-terra" in families and "gpt-5.5" in families
    assert "gpt-5.3-codex" in families


def test_current_sol_cached_input_uses_published_five_percent_rate():
    est = estimate_cost("gpt-6.1-sol", _one_million_each())
    assert est.known
    assert est.usd_input == 2
    assert est.usd_output == 10
    assert est.usd_cache_read == 0.1
    assert est.usd_cache_write == 2.5
    assert est.usd_total == 14.6


def test_gpt62_sol_uses_published_standard_rates():
    est = estimate_cost("gpt-6.2-sol", _one_million_each())
    assert est.known
    assert est.usd_input == 2.0
    assert est.usd_output == 10.0
    assert est.usd_cache_read == 0.1
    assert est.usd_cache_write == 2.5
    assert est.usd_total == 14.6


def test_current_terra_astra_luna_and_previous_sol_have_standard_rates():
    for model, expected in [
        ("gpt-6.1-terra", 7.3),
        ("gpt-6-astra", 73.5),
        ("gpt-6-luna", 0.735),
        ("gpt-6-sol", 14.7),
    ]:
        est = estimate_cost(model, _one_million_each())
        assert est.known and est.usd_total == expected
