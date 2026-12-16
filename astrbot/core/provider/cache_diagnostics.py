"""Content-free request-shape and prompt-cache usage diagnostics."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import secrets
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Mapping
from typing import Any

from astrbot import logger
from astrbot.core.provider.entities import LLMResponse

_FINGERPRINT_KEY = secrets.token_bytes(32)
_REQUEST_SHAPE_HISTORY_LIMIT = 256
_REQUEST_SHAPE_HISTORY_TTL_SECONDS = 15 * 60
_ComponentFingerprint = tuple[str, str, int]
_RequestShape = tuple[tuple[_ComponentFingerprint, ...], tuple[_ComponentFingerprint, ...]]
_REQUEST_SHAPE_HISTORY: OrderedDict[str, tuple[float, _RequestShape]] = OrderedDict()
_REQUEST_SHAPE_HISTORY_LOCK = threading.Lock()


def _json_safe(value: Any) -> Any:
    """Normalize SDK payload values without retaining their serialized contents."""
    if isinstance(value, str):
        if value.startswith("data:") and ";base64," in value[:128]:
            header, _, body = value.partition(",")
            return {
                "__inline_media__": header[:96],
                "encoded_length": len(body),
            }
        return value
    if value is None or isinstance(value, (int, float, bool)):
        return value
    if isinstance(value, bytes):
        return {"__binary_length__": len(value)}
    if isinstance(value, Mapping):
        if value.get("type") in {
            "image_url",
            "input_image",
            "image",
            "audio_url",
            "input_audio",
            "audio",
        }:
            return {
                str(key): (
                    {"__media_length__": len(item)}
                    if isinstance(item, (str, bytes)) and key in {"url", "data"}
                    else _json_safe(item)
                )
                for key, item in value.items()
            }
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        try:
            return _json_safe(model_dump(mode="json"))
        except Exception:  # noqa: BLE001
            return {"__type__": type(value).__name__}
    return {"__type__": type(value).__name__}


def _fingerprint_text(value: str) -> tuple[str, int]:
    # Avoid hashing and serializing large inline image/audio data for diagnostics.
    if value.startswith("data:") and ";base64," in value[:128]:
        header, _, body = value.partition(",")
        normalized: Any = {
            "__inline_media__": header[:96],
            "encoded_length": len(body),
        }
        serialized = json.dumps(normalized, sort_keys=True, separators=(",", ":")).encode()
    else:
        serialized = value.encode("utf-8")
    digest = hmac.new(_FINGERPRINT_KEY, serialized, hashlib.sha256).hexdigest()[:16]
    return digest, len(serialized)


def _fingerprint(value: Any) -> tuple[str, int]:
    if isinstance(value, str):
        return _fingerprint_text(value)
    serialized = json.dumps(
        _json_safe(value),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    digest = hmac.new(_FINGERPRINT_KEY, serialized, hashlib.sha256).hexdigest()[:16]
    return digest, len(serialized)


def _payload_components(
    payloads: Mapping[str, Any],
    extra_body: Mapping[str, Any] | None,
) -> tuple[tuple[tuple[str, str, int], ...], tuple[tuple[str, str, int], ...]]:
    components: list[tuple[str, str, int]] = []
    options: list[tuple[str, str, int]] = []

    def add(target: list[tuple[str, str, int]], path: str, value: Any) -> None:
        digest, size = _fingerprint(value)
        target.append((path, digest, size))

    for key in ("system", "messages", "tools", "tool_choice"):
        if key not in payloads:
            continue
        value = payloads[key]
        if key == "messages" and isinstance(value, (list, tuple)):
            for index, message in enumerate(value):
                add(components, f"messages[{index}]", message)
        else:
            add(components, key, value)

    for key in sorted(set(payloads) - {"system", "messages", "tools", "tool_choice"}):
        add(options, f"request.{key}", payloads[key])
    for key, value in sorted((extra_body or {}).items(), key=lambda item: str(item[0])):
        add(options, f"extra_body.{key}", value)
    return tuple(components), tuple(options)


def log_prompt_request_shape(
    provider: object,
    payloads: Mapping[str, Any],
    *,
    conversation_id: str | None,
    extra_body: Mapping[str, Any] | None = None,
    stream: bool = False,
) -> str | None:
    """Log structural prompt changes; this does not model provider tokenization."""
    if not logger.isEnabledFor(logging.DEBUG):
        return None
    if not isinstance(conversation_id, str) or not conversation_id:
        return None

    provider_config = getattr(provider, "provider_config", {})
    if not isinstance(provider_config, dict):
        provider_config = {}
    model = payloads.get("model")
    if not isinstance(model, str) or not model:
        try:
            model = getattr(provider, "get_model", lambda: "unknown")()
        except Exception:  # noqa: BLE001
            model = "unknown"

    comparison_key = _fingerprint(
        (
            provider_config.get("id", "unknown"),
            provider_config.get("type", "unknown"),
            model,
            conversation_id,
            stream,
        )
    )[0]
    current, current_options = _payload_components(payloads, extra_body)
    request_id = uuid.uuid4().hex[:12]
    now = time.monotonic()

    with _REQUEST_SHAPE_HISTORY_LOCK:
        while _REQUEST_SHAPE_HISTORY:
            oldest_key, (created_at, _) = next(iter(_REQUEST_SHAPE_HISTORY.items()))
            if now - created_at <= _REQUEST_SHAPE_HISTORY_TTL_SECONDS:
                break
            _REQUEST_SHAPE_HISTORY.pop(oldest_key)

        previous_entry = _REQUEST_SHAPE_HISTORY.get(comparison_key)
        _REQUEST_SHAPE_HISTORY[comparison_key] = (
            now,
            (current, current_options),
        )
        _REQUEST_SHAPE_HISTORY.move_to_end(comparison_key)
        while len(_REQUEST_SHAPE_HISTORY) > _REQUEST_SHAPE_HISTORY_LIMIT:
            _REQUEST_SHAPE_HISTORY.popitem(last=False)

    provider_id = provider_config.get("id", "unknown")
    provider_type = provider_config.get("type", "unknown")
    if previous_entry is None:
        logger.debug(
            "DIAG prompt.request_shape provider_id=%s provider_type=%s model=%s "
            "conversation_key=%s request_id=%s stream=%s status=first_request "
            "component_count=%s",
            provider_id,
            provider_type,
            model,
            comparison_key,
            request_id,
            stream,
            len(current),
        )
        return request_id

    _, (previous, previous_options) = previous_entry
    common_count = 0
    first_difference = "none"
    previous_size = current_size = 0
    for index in range(max(len(previous), len(current))):
        old_component = previous[index] if index < len(previous) else None
        new_component = current[index] if index < len(current) else None
        if old_component != new_component:
            if old_component is not None:
                first_difference = old_component[0]
                previous_size = old_component[2]
            if new_component is not None:
                first_difference = new_component[0]
                current_size = new_component[2]
            break
        common_count += 1

    logger.debug(
        "DIAG prompt.request_shape provider_id=%s provider_type=%s model=%s "
        "conversation_key=%s request_id=%s stream=%s status=%s "
        "matching_components_before_difference=%s "
        "previous_component_count=%s current_component_count=%s "
        "first_changed_component=%s previous_serialized_bytes=%s "
        "current_serialized_bytes=%s request_options_changed=%s",
        provider_id,
        provider_type,
        model,
        comparison_key,
        request_id,
        stream,
        "unchanged" if first_difference == "none" else "changed",
        common_count,
        len(previous),
        len(current),
        first_difference,
        previous_size,
        current_size,
        previous_options != current_options,
    )
    return request_id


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
        "request_id=%s origin=%s target=%s phase=%s stream=%s status=%s "
        "total_input_tokens=%s cache_read_tokens=%s "
        "input_other_tokens=%s cache_creation_tokens=unavailable "
        "hit_rate=%s usage_source=token_usage",
        provider_config.get("id", "unknown"),
        provider_config.get("type", "unknown"),
        model,
        getattr(response, "_prompt_cache_diagnostic_request_id", None)
        or "unavailable",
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
