from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from typing import Any

from astrbot.core.config.wake_prefix import resolve_provider_wake_prefix
from astrbot.core.provider.modalities import (
    log_context_sanitize_stats,
    sanitize_contexts_by_modalities,
)
from astrbot.core.star.context import Context

from .turn_state import get_interaction_turn_runtime_config
from .types import InteractionPromptBuildConfig


def _int_or_default(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def build_interaction_prompt_build_config(
    plugin_context: Context,
    event,
) -> InteractionPromptBuildConfig:
    cfg = get_interaction_turn_runtime_config(event)
    if cfg is None:
        cfg = plugin_context.get_config(umo=event.unified_msg_origin)
    if not isinstance(cfg, Mapping):
        cfg = {}
    provider_settings = cfg.get("provider_settings", {})
    if not isinstance(provider_settings, Mapping):
        provider_settings = {}
    provider_settings = deepcopy(dict(provider_settings))
    file_extract = provider_settings.get("file_extract", {})
    if not isinstance(file_extract, Mapping):
        file_extract = {}
    provider_wake_prefix = resolve_provider_wake_prefix(cfg)
    interaction_settings = cfg.get("interaction_middleware", {})
    try:
        contributor_timeout = float(
            interaction_settings.get("contributor_timeout", 1.0)
            if isinstance(interaction_settings, Mapping)
            else 1.0
        )
    except (TypeError, ValueError):
        contributor_timeout = 1.0
    try:
        plugin_enrichment_timeout = float(
            interaction_settings.get("plugin_enrichment_timeout", 3.0)
            if isinstance(interaction_settings, Mapping)
            else 3.0
        )
    except (TypeError, ValueError):
        plugin_enrichment_timeout = 3.0
    interaction_settings = (
        interaction_settings if isinstance(interaction_settings, Mapping) else {}
    )

    def nonnegative_int(
        name: str,
        default: int,
        *,
        source: Mapping[str, Any] = interaction_settings,
    ) -> int:
        try:
            return max(0, int(source.get(name, default) or default))
        except (TypeError, ValueError):
            return default

    return InteractionPromptBuildConfig(
        provider_settings=provider_settings,
        timezone=cfg.get("timezone"),
        provider_wake_prefix=provider_wake_prefix,
        file_extract_enabled=bool(file_extract.get("enable", False)),
        file_extract_msh_api_key=str(file_extract.get("moonshotai_api_key", "")),
        max_quoted_fallback_images=int(
            provider_settings.get("max_quoted_fallback_images", 20) or 20
        ),
        contributor_timeout=max(0.1, contributor_timeout),
        plugin_enrichment_timeout=max(0.1, plugin_enrichment_timeout),
        router_history_window_size=max(
            0,
            _int_or_default(
                provider_settings.get("prompt_history_router_rounds", 6),
                6,
            ),
        ),
        router_history_max_tokens=max(
            0,
            _int_or_default(
                provider_settings.get("prompt_history_router_tokens", 1200),
                1200,
            ),
        ),
        personal_policy_history_window_size=max(
            0,
            _int_or_default(
                provider_settings.get("prompt_history_policy_rounds", 6),
                6,
            ),
        ),
        personal_policy_history_max_tokens=nonnegative_int(
            "prompt_history_policy_tokens",
            3000,
            source=provider_settings,
        ),
        core_execution_history_window_size=max(
            0,
            _int_or_default(
                provider_settings.get("prompt_history_executor_rounds", 12),
                12,
            ),
        ),
        core_execution_history_max_tokens=nonnegative_int(
            "prompt_history_executor_tokens",
            6000,
            source=provider_settings,
        ),
        core_execution_ledger_record_limit=nonnegative_int(
            "core_execution_ledger_record_limit", 4
        ),
        core_execution_ledger_max_tokens=nonnegative_int(
            "core_execution_ledger_max_tokens", 6000
        ),
    )


def build_model_context_messages(
    rendered_messages: list[dict[str, Any]],
    *,
    provider: object | None = None,
) -> list[dict[str, Any]]:
    contexts: list[dict[str, Any]] = []
    provider_config = getattr(provider, "provider_config", None)
    provider_config = provider_config if isinstance(provider_config, dict) else {}
    keep_prompt_boundaries = (
        str(provider_config.get("type", "") or "").strip()
        == "anthropic_chat_completion"
        or bool(provider_config.get("anthropic_prompt_cache", False))
    )
    for message in rendered_messages:
        if not isinstance(message, dict):
            continue
        context_message = deepcopy(message)
        if not keep_prompt_boundaries:
            context_message.pop("_no_save", None)
            context_message.pop("_prompt_transient", None)
            context_message.pop("_prompt_cacheable", None)
        contexts.append(context_message)
    modalities = provider_config.get("modalities")
    if isinstance(modalities, list):
        contexts, stats = sanitize_contexts_by_modalities(contexts, modalities)
        log_context_sanitize_stats(stats)
    return contexts


__all__ = [
    "build_interaction_prompt_build_config",
    "build_model_context_messages",
]
