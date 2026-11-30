"""Approximate LLM token cost estimation (Cockpit — session cost visibility).

Honesty-first, mirroring ``backend_usage.py``: when a session's model cannot be
mapped to a known price table we return ``known=False`` and a ``null`` cost with
a reason, never a fabricated number.

Prices are per **million tokens** in USD. Cache economics follow the published
prompt-caching structure shared by Anthropic and OpenAI: a cache *write*
(creation) bills at 1.25× the base input rate and a cache *read* at ~0.10× the
base input rate. Base input/output rates per model family (per MTok): Opus $5/$25,
Sonnet $3/$15, Haiku $1/$5; Claude Fable 5 $10/$50; gpt-5.6-sol $5/$30,
gpt-5.6-terra $2/$12, gpt-5.6-luna $0.20/$1.20, gpt-5.5 $5/$30, gpt-5.3-codex
$1.75/$14.

Sources (as of 2026-08-03): Anthropic platform pricing page (claude families +
Fable 5), OpenAI API pricing page + openai.com/index/advancing-the-price-performance-frontier-with-gpt-5-6
(gpt-5.6 terra/luna dropped to $2/$12 and $0.20/$1.20 on 2026-07-30). Each entry
carries its rate as a single source-of-truth row here; a model absent from this
table renders an honest ``known=False`` estimate. Bump the table when a provider
revises pricing — it is the single source of truth for cost math in the gateway.
"""
from __future__ import annotations

from typing import Dict, List, Optional

from pydantic import BaseModel

_CACHE_WRITE_MULTIPLIER: float = 1.25
_CACHE_READ_MULTIPLIER: float = 0.10


class PriceRates(BaseModel):
    """Per-million-token USD rates for one model family."""
    input: float
    output: float
    cache_write: float
    cache_read: float


def _family(input_usd: float, output_usd: float) -> PriceRates:
    return PriceRates(
        input=input_usd,
        output=output_usd,
        cache_write=round(input_usd * _CACHE_WRITE_MULTIPLIER, 4),
        cache_read=round(input_usd * _CACHE_READ_MULTIPLIER, 4),
    )


# Substring → rates. Keys are matched against a lowercased model id; the longest
# matching key wins (so "gpt-5.5" never prices "gpt-5.5-pro"). Covers the model
# families used by the Claude Code and Codex backends today.
_PRICE_TABLE: Dict[str, PriceRates] = {
    "opus": _family(5.0, 25.0),
    # Exact observed model; official platform pricing verified 2026-11-16:
    # https://platform.claude.com/docs/en/about-claude/pricing
    "opus-5-5": PriceRates(input=4.0, output=20.0, cache_write=5.0, cache_read=0.2),
    "opus-5.5": PriceRates(input=4.0, output=20.0, cache_write=5.0, cache_read=0.2),
    "sonnet": _family(3.0, 15.0),
    "haiku": _family(1.0, 5.0),
    # Claude Fable 5 (Mythos class) — platform.claude.com pricing, 2026-08-03.
    "fable": _family(10.0, 50.0),
    # OpenAI GPT standard rates via Codex/API; model-specific rates are sourced
    # at the corresponding entries below:
    # https://developers.openai.com/api/docs/pricing
    # Sol/Terra cached input is 5% of base, not the older 10% default.
    "gpt-6-astra": _family(10.0, 50.0),
    "gpt-6-sol": _family(2.0, 10.0),
    "gpt-6.1-sol": PriceRates(input=2.0, output=10.0, cache_write=2.5, cache_read=0.1),
    # GPT-6.2 Sol standard token pricing for Codex, verified 2026-11-30:
    # https://help.openai.com/en/articles/20001415-chatgpt-rate-card-enterprise-token-based-pricing
    # API pricing confirms the 30-minute cache-write rate:
    # https://developers.openai.com/api/docs/pricing
    "gpt-6.2-sol": PriceRates(input=2.0, output=10.0, cache_write=2.5, cache_read=0.1),
    "gpt-6.1-terra": PriceRates(input=1.0, output=5.0, cache_write=1.25, cache_read=0.05),
    "gpt-6-luna": _family(0.1, 0.5),
    "gpt-5.6-sol": _family(5.0, 30.0),
    "gpt-5.6-terra": _family(2.0, 12.0),    # 2026-07-30 cut from $2.50/$15
    "gpt-5.6-luna": _family(0.2, 1.2),      # 2026-07-30 cut from $1/$6
    "gpt-5.5": _family(5.0, 30.0),
    "gpt-5.3-codex": _family(1.75, 14.0),
}


class TokenTotals(BaseModel):
    """Per-session token totals (mirrors db.get_session_token_totals + grand sum)."""
    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_creation: int = 0
    total: int = 0  # grand total across all four buckets


class CostEstimate(BaseModel):
    """Approximate USD cost for a set of token totals under one model's rates."""
    known: bool
    model_priced: Optional[str] = None      # the model id the rates were keyed on
    reason: Optional[str] = None            # populated when known is False
    currency: str = "USD"
    usd_total: Optional[float] = None
    usd_input: Optional[float] = None
    usd_output: Optional[float] = None
    usd_cache_write: Optional[float] = None
    usd_cache_read: Optional[float] = None
    rates: Optional[PriceRates] = None


def _match_rates(model: Optional[str]) -> Optional[PriceRates]:
    if not model:
        return None
    needle: str = model.lower()
    best: Optional[PriceRates] = None
    best_len: int = -1
    for key, rates in _PRICE_TABLE.items():
        if key in needle and len(key) > best_len:
            best = rates
            best_len = len(key)
    return best


def priced_models() -> List[str]:
    """The model families this module can price (for diagnostics/tests)."""
    return list(_PRICE_TABLE.keys())


def estimate_cost(model: Optional[str], totals: TokenTotals) -> CostEstimate:
    """Estimate USD cost for ``totals`` under ``model``'s rates.

    Returns an honest ``known=False`` estimate (null cost + reason) when the
    model cannot be mapped — never a fabricated number.
    """
    rates: Optional[PriceRates] = _match_rates(model)
    if rates is None:
        return CostEstimate(
            known=False,
            model_priced=model,
            reason="unknown_model_pricing" if model else "no_model",
        )

    per_million: float = 1_000_000.0
    usd_input: float = round(totals.input / per_million * rates.input, 6)
    usd_output: float = round(totals.output / per_million * rates.output, 6)
    usd_cache_write: float = round(
        totals.cache_creation / per_million * rates.cache_write, 6
    )
    usd_cache_read: float = round(totals.cache_read / per_million * rates.cache_read, 6)
    usd_total: float = round(
        usd_input + usd_output + usd_cache_write + usd_cache_read, 6
    )
    return CostEstimate(
        known=True,
        model_priced=model,
        usd_total=usd_total,
        usd_input=usd_input,
        usd_output=usd_output,
        usd_cache_write=usd_cache_write,
        usd_cache_read=usd_cache_read,
        rates=rates,
    )
