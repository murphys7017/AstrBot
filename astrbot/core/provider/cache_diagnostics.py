"""Content-free prompt cache usage diagnostics."""

from __future__ import annotations

from astrbot import logger
from astrbot.core.provider.entities import LLMResponse


def log_prompt_cache_cohort(
    provider: object,
    response: LLMResponse,
    *,
    origin: str,
    target: str = "unknown",
    phase: str = "unknown",
    model: str | None = None,
    stream: bool = False,
    status: str = "completed",
) -> None:
    """Log normalized cache usage without recording prompt or conversation text."""
    usage = getattr(response, "usage", None)
    if usage is None:
        return

    provider_config = getattr(provider, "provider_config", {})
    if not isinstance(provider_config, dict):
        provider_config = {}
    input_tokens = usage.input
    hit_rate = (
        f"{usage.input_cached / input_tokens * 100:.1f}%"
        if input_tokens > 0
        else "unavailable"
    )
    if not model:
        model = getattr(provider, "get_model", lambda: "unknown")()

    logger.info(
        "DIAG prompt.cache.cohort provider_id=%s provider_type=%s model=%s "
        "origin=%s target=%s phase=%s stream=%s status=%s "
        "total_input_tokens=%s cache_read_tokens=%s "
        "input_non_cached_tokens=%s cache_creation_tokens=unavailable "
        "hit_rate=%s usage_source=token_usage",
        provider_config.get("id", "unknown"),
        provider_config.get("type", "unknown"),
        model,
        origin,
        target,
        phase,
        stream,
        status,
        input_tokens,
        usage.input_cached,
        usage.input_other,
        hit_rate,
    )
