"""Shared GLM-5.3-Flash identity and token pricing for Z.ai's standard API."""
from __future__ import annotations

GLM_MODEL_ID = "glm-5.3-flash"
MILLION = 1_000_000
DEFAULT_INPUT_USD_PER_MTOK = 0.15
DEFAULT_CACHED_INPUT_USD_PER_MTOK = 0.03
DEFAULT_OUTPUT_USD_PER_MTOK = 0.50


def estimate_usage_cost_usd(
    *,
    uncached_input_tokens: int,
    output_tokens: int,
    input_rate: float,
    cached_input_tokens: int = 0,
    cached_input_rate: float = DEFAULT_CACHED_INPUT_USD_PER_MTOK,
    cache_write_tokens: int = 0,
    output_rate: float = DEFAULT_OUTPUT_USD_PER_MTOK,
) -> float:
    """Price provider-reported usage; cache reads get the discounted rate.

    Cache writes are charged at the regular input rate. Z.ai currently lists
    cache storage as free for a limited time, but those tokens still require
    input processing; the discounted cached-input rate applies to cache reads.
    """
    return (
        (uncached_input_tokens + cache_write_tokens) * input_rate
        + cached_input_tokens * cached_input_rate
        + output_tokens * output_rate
    ) / MILLION


def openai_cached_input_tokens(usage: dict, prompt_tokens: int) -> int:
    """Read cached-token counts from common OpenAI-compatible usage shapes."""
    details = usage.get("prompt_tokens_details")
    if not isinstance(details, dict):
        details = {}
    candidates = (
        usage.get("cache_read_input_tokens"),
        usage.get("cache_read_tokens"),
        usage.get("cached_tokens"),
        usage.get("prompt_cache_hit_tokens"),
        details.get("cached_tokens"),
        details.get("cache_read_tokens"),
        details.get("cache_read_input_tokens"),
    )
    cached = next(
        (value for value in candidates if isinstance(value, int) and not isinstance(value, bool) and value >= 0),
        0,
    )
    return min(cached, max(0, prompt_tokens))
