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

    input_tokens = getattr(usage, "input", None)
    cached_tokens = getattr(usage, "input_cached", None)
    other_tokens = getattr(usage, "input_other", None)
    if any(
        not isinstance(value, int) or isinstance(value, bool)
        for value in (input_tokens, cached_tokens, other_tokens)
    ):
        return

    provider_config = getattr(provider, "provider_config", {})
    if not isinstance(provider_config, dict):
        provider_config = {}
    hit_rate = (
        f"{cached_tokens / input_tokens * 100:.1f}%"
        if input_tokens > 0
        else "unavailable"
    )
    if not model:
        try:
            model = getattr(provider, "get_model", lambda: "unknown")()
        except Exception:  # noqa: BLE001
            model = "unknown"

    logger.info(
        "DIAG prompt.cache.cohort provider_id=%s provider_type=%s model=%s "
        "origin=%s target=%s phase=%s stream=%s status=%s "
        "total_input_tokens=%s cache_read_tokens=%s "
        "input_other_tokens=%s cache_creation_tokens=unavailable "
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
        cached_tokens,
        other_tokens,
        hit_rate,
    )
