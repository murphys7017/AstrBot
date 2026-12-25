"""
Conversation history collector for prompt context packing.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from copy import deepcopy
from typing import TYPE_CHECKING, Any

from astrbot.core import logger
from astrbot.core.agent.message import Message
from astrbot.core.conversation_context import (
    conversation_session,
    public_context,
    visible_history,
)
from astrbot.core.memory.history_source import (
    extract_turn_payloads,
    parse_conversation_history,
)
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.provider.cache_diagnostics import log_prompt_cache_cohort
from astrbot.core.provider.entities import ProviderRequest
from astrbot.core.star.context import Context

from ..context_types import ContextSlot
from ..interfaces.context_collector_inferface import ContextCollectorInterface

if TYPE_CHECKING:
    from astrbot.core.astr_main_agent import MainAgentBuildConfig


_CURRENT_CONVERSATION_HISTORY_CACHE_EXTRA_KEY = (
    "_prompt_current_conversation_history_cache"
)
_PENDING_HISTORY_CHECKPOINT_TASKS: dict[tuple[int, str], asyncio.Task] = {}
_FAILED_HISTORY_CHECKPOINT_TARGETS: dict[tuple[int, str], tuple[int, str, str]] = {}


class ConversationHistoryCollector(ContextCollectorInterface):
    """Collect the current conversation history as normalized turn pairs."""

    parallel_safe = True

    async def collect(
        self,
        event: AstrMessageEvent,
        plugin_context: Context,
        config: MainAgentBuildConfig,
        provider_request: ProviderRequest | None = None,
    ) -> list[ContextSlot]:
        history_payload = await self._resolve_history_source(
            event,
            plugin_context,
            provider_request,
        )
        if history_payload is None:
            return []

        source_payload = history_payload
        cached_checkpoint_payload = self._get_cached_checkpoint_payload(
            event,
            provider_request,
            source_payload,
        )
        if cached_checkpoint_payload is not None:
            history_payload = cached_checkpoint_payload
        else:
            history_payload = deepcopy(history_payload)
            await self._apply_history_checkpoint(
                plugin_context,
                config,
                history_payload,
            )
            self._cache_checkpoint_payload(
                event,
                provider_request,
                source_payload,
                history_payload,
            )
        return [self._build_history_slot(provider_request, history_payload)]

    @staticmethod
    def _get_cached_checkpoint_payload(
        event: AstrMessageEvent,
        provider_request: ProviderRequest | None,
        source_payload: dict[str, Any],
    ) -> dict[str, Any] | None:
        cache = event.get_extra(_CURRENT_CONVERSATION_HISTORY_CACHE_EXTRA_KEY, {})
        if not isinstance(cache, dict):
            return None
        if (
            cache.get("provider_request") is not provider_request
            or cache.get("payload") is not source_payload
        ):
            return None
        checkpoint_payload = cache.get("checkpoint_payload")
        return (
            deepcopy(checkpoint_payload)
            if isinstance(checkpoint_payload, dict)
            else None
        )

    @staticmethod
    def _cache_checkpoint_payload(
        event: AstrMessageEvent,
        provider_request: ProviderRequest | None,
        source_payload: dict[str, Any],
        checkpoint_payload: dict[str, Any],
    ) -> None:
        cache = event.get_extra(_CURRENT_CONVERSATION_HISTORY_CACHE_EXTRA_KEY, {})
        if not isinstance(cache, dict):
            return
        if (
            cache.get("provider_request") is not provider_request
            or cache.get("payload") is not source_payload
        ):
            return
        cache["checkpoint_payload"] = deepcopy(checkpoint_payload)
        event.set_extra(_CURRENT_CONVERSATION_HISTORY_CACHE_EXTRA_KEY, cache)

    async def _apply_history_checkpoint(
        self,
        plugin_context: Context,
        config: MainAgentBuildConfig,
        history_payload: dict[str, Any],
    ) -> None:
        conversation_id = history_payload.get("conversation_id")
        all_turns = history_payload.get("turns")
        if not isinstance(conversation_id, str) or not isinstance(all_turns, list):
            return

        db = getattr(plugin_context, "_db", None)
        get_checkpoint = getattr(db, "get_prompt_history_checkpoint", None)
        upsert_checkpoint = getattr(db, "upsert_prompt_history_checkpoint", None)
        if not callable(get_checkpoint) or not callable(upsert_checkpoint):
            return

        try:
            checkpoint = await get_checkpoint(conversation_id)
            covered_turn_count = int(getattr(checkpoint, "covered_turn_count", 0) or 0)
            checkpoint_summary = str(getattr(checkpoint, "summary", "") or "")
            checkpoint_digest = str(
                getattr(checkpoint, "covered_prefix_digest", "") or ""
            )
            epoch = int(getattr(checkpoint, "history_epoch", 0) or 0)
            if not (
                checkpoint_summary
                and 0 < covered_turn_count <= len(all_turns)
                and checkpoint_digest
                == _history_prefix_digest(all_turns[:covered_turn_count])
            ):
                covered_turn_count = 0
                checkpoint_summary = ""

            settings = getattr(config, "provider_settings", {})
            if not isinstance(settings, dict):
                return
            exact_recent_rounds = _positive_int(
                settings.get("prompt_history_exact_recent_rounds"),
                100,
            )
            batch_rounds = _positive_int(
                settings.get("prompt_history_checkpoint_batch_rounds"),
                50,
            )
            history_token_budget = _positive_int(
                settings.get("prompt_history_default_tokens"),
                100000,
            )
            trigger_ratio = _ratio_or_default(
                settings.get("prompt_history_checkpoint_trigger_ratio"),
                0.75,
            )
            remaining_turns = all_turns[covered_turn_count:]
            eligible_turn_count = max(0, len(remaining_turns) - exact_recent_rounds)
            compress_count = (eligible_turn_count // batch_rounds) * batch_rounds
            history_tokens = _estimate_history_tokens(remaining_turns)
            checkpoint_due = history_tokens >= history_token_budget * trigger_ratio

            if compress_count > 0 and checkpoint_due:
                provider_id = str(
                    settings.get("llm_compress_provider_id") or ""
                ).strip()
                provider = (
                    plugin_context.get_provider_by_id(provider_id)
                    if provider_id
                    else None
                )
                if provider is not None:
                    task_key = (id(db), conversation_id)
                    covered_target_count = covered_turn_count + compress_count
                    covered_target_digest = _history_prefix_digest(
                        all_turns[:covered_target_count]
                    )
                    target = (
                        covered_target_count,
                        provider_id,
                        covered_target_digest,
                    )
                    if (
                        task_key not in _PENDING_HISTORY_CHECKPOINT_TASKS
                        and _FAILED_HISTORY_CHECKPOINT_TARGETS.get(task_key) != target
                    ):
                        task = asyncio.create_task(
                            _generate_and_store_history_checkpoint(
                                db=db,
                                provider=provider,
                                conversation_id=conversation_id,
                                previous_summary=checkpoint_summary,
                                turns=deepcopy(remaining_turns[:compress_count]),
                                covered_turn_count=covered_target_count,
                                covered_prefix_digest=covered_target_digest,
                                expected_epoch=epoch,
                                summary_tokens=_positive_int(
                                    settings.get(
                                        "prompt_history_checkpoint_summary_tokens"
                                    ),
                                    1200,
                                ),
                            )
                        )
                        _PENDING_HISTORY_CHECKPOINT_TASKS[task_key] = task

                        def on_checkpoint_done(
                            done_task: asyncio.Task,
                            *,
                            key: tuple[int, str] = task_key,
                            failed_target: tuple[int, str, str] = target,
                        ) -> None:
                            _history_checkpoint_task_done(
                                done_task,
                                key=key,
                                failed_target=failed_target,
                            )

                        task.add_done_callback(on_checkpoint_done)

            if checkpoint_summary and covered_turn_count:
                history_payload["checkpoint_summary"] = checkpoint_summary
                history_payload["checkpoint_epoch"] = epoch
                history_payload["checkpoint_covered_turns"] = covered_turn_count
                history_payload["turns"] = all_turns[covered_turn_count:]
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Prompt history checkpoint update failed: error_type=%s",
                type(exc).__name__,
                exc_info=True,
            )

    async def _resolve_history_source(
        self,
        event: AstrMessageEvent,
        plugin_context: Context,
        provider_request: ProviderRequest | None,
    ) -> dict[str, Any] | None:
        conversation_payload = await self._load_current_conversation_history(
            event,
            plugin_context,
            provider_request,
        )
        if conversation_payload is not None:
            return conversation_payload

        if public_context(event, plugin_context):
            return {"source": "conversation_manager.public_history", "turns": []}

        if provider_request is None:
            return None

        conversation = getattr(provider_request, "conversation", None)
        if conversation is not None:
            history_payload = self._load_conversation_history(
                raw_history=getattr(conversation, "history", None),
                source_name="provider_request.conversation.history",
            )
            if history_payload is not None:
                return history_payload

        return self._load_conversation_history(
            raw_history=getattr(provider_request, "contexts", None),
            source_name="provider_request.contexts",
        )

    async def _load_current_conversation_history(
        self,
        event: AstrMessageEvent,
        plugin_context: Context,
        provider_request: ProviderRequest | None,
    ) -> dict[str, Any] | None:
        conversation_manager = getattr(plugin_context, "conversation_manager", None)
        if conversation_manager is None:
            return None

        try:
            context_session = conversation_session(event)
            only_public = public_context(event, plugin_context)
            conversation_id = await conversation_manager.get_curr_conversation_id(
                context_session
            )
            if not conversation_id:
                return None
            cache = event.get_extra(
                _CURRENT_CONVERSATION_HISTORY_CACHE_EXTRA_KEY,
                {},
            )
            if isinstance(cache, dict):
                cached_conversation_id = cache.get("conversation_id")
                cached_payload = cache.get("payload")
                if (
                    cached_conversation_id == conversation_id
                    and isinstance(cached_payload, dict)
                    and cache.get("provider_request") is provider_request
                ):
                    return cached_payload

            # The request normally carries the same conversation object that
            # was used to resolve the current ID. Reuse its already-loaded
            # history while keeping the manager's ID as the authority.
            request_conversation = getattr(provider_request, "conversation", None)
            if (
                request_conversation is not None
                and getattr(request_conversation, "cid", None) == conversation_id
            ):
                payload = self._load_conversation_history(
                    raw_history=visible_history(
                        getattr(request_conversation, "history", None),
                        public=only_public,
                    ),
                    source_name="conversation_manager.current_conversation.history",
                )
                if payload is not None:
                    payload["conversation_id"] = conversation_id
                    event.set_extra(
                        _CURRENT_CONVERSATION_HISTORY_CACHE_EXTRA_KEY,
                        {
                            "conversation_id": conversation_id,
                            "provider_request": provider_request,
                            "payload": payload,
                        },
                    )
                    return payload

            conversation = await conversation_manager.get_conversation(
                context_session,
                conversation_id,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Failed to collect current official conversation history: umo=%s error=%s",
                event.unified_msg_origin,
                exc,
                exc_info=True,
            )
            return None

        if conversation is None:
            return None
        payload = self._load_conversation_history(
            raw_history=visible_history(
                getattr(conversation, "history", None), public=only_public
            ),
            source_name="conversation_manager.current_conversation.history",
        )
        if payload is not None:
            payload["conversation_id"] = getattr(conversation, "cid", conversation_id)
            event.set_extra(
                _CURRENT_CONVERSATION_HISTORY_CACHE_EXTRA_KEY,
                {
                    "conversation_id": conversation_id,
                    "provider_request": provider_request,
                    "payload": payload,
                },
            )
        return payload

    def _load_conversation_history(
        self,
        *,
        raw_history: str | list[dict[str, Any]] | None,
        source_name: str,
    ) -> dict[str, Any] | None:
        try:
            messages = parse_conversation_history(raw_history)
            turns = extract_turn_payloads(messages, preserve_assistant_source=True)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Failed to collect conversation history from %s: %s",
                source_name,
                exc,
                exc_info=True,
            )
            return None

        if not turns:
            return None

        # Only the reading feature can scope comments to a material and position.
        # Exclude them before checkpointing; a comments-only history is still
        # authoritative and must not fall back to unscoped request contexts.
        return {
            "source": source_name,
            "turns": [
                turn for turn in turns
                if turn.get("assistant_source") != "reading_commentary"
            ],
        }

    @staticmethod
    def _resolve_conversation_id(
        provider_request: ProviderRequest | None,
    ) -> str | None:
        if provider_request is None or provider_request.conversation is None:
            return None
        raw_conversation_id = getattr(provider_request.conversation, "cid", None)
        if isinstance(raw_conversation_id, str) and raw_conversation_id.strip():
            return raw_conversation_id
        return None

    def _build_history_slot(
        self,
        provider_request: ProviderRequest | None,
        history_payload: dict[str, Any],
    ) -> ContextSlot:
        conversation_id = history_payload.get("conversation_id")
        if not isinstance(conversation_id, str) or not conversation_id.strip():
            conversation_id = self._resolve_conversation_id(provider_request)

        turns = history_payload["turns"]
        source_name = history_payload["source"]
        checkpoint_summary = history_payload.get("checkpoint_summary")
        meta = {
            "format": "turn_pairs",
            "turn_count": len(turns),
            "checkpoint_epoch": history_payload.get("checkpoint_epoch"),
            "checkpoint_covered_turns": history_payload.get(
                "checkpoint_covered_turns", 0
            ),
        }

        return ContextSlot(
            name="conversation.history",
            value={
                "format": "turn_pairs",
                "source": source_name,
                "conversation_id": conversation_id,
                "turn_count": len(turns),
                "turns": turns,
                "checkpoint_summary": checkpoint_summary,
            },
            category="memory",
            source=source_name,
            meta=meta,
        )


def _positive_int(value: object, default: int) -> int:
    try:
        return max(1, int(value))
    except (TypeError, ValueError):
        return default


def _ratio_or_default(value: object, default: float) -> float:
    try:
        ratio = float(value)
    except (TypeError, ValueError):
        return default
    return ratio if 0.0 < ratio <= 1.0 else default


def _estimate_history_tokens(turns: list[object]) -> int:
    serialized = json.dumps(turns, ensure_ascii=False, default=str)
    chinese_count = sum("\u4e00" <= char <= "\u9fff" for char in serialized)
    other_count = len(serialized) - chinese_count
    return int(chinese_count * 0.6 + other_count * 0.3 + 0.999999)


def _history_prefix_digest(turns: list[object]) -> str:
    payload = json.dumps(turns, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _build_checkpoint_prompt(
    previous_summary: str,
    turns: list[object],
    *,
    max_tokens: int,
) -> str:
    history = json.dumps(turns, ensure_ascii=False, separators=(",", ":"), default=str)
    previous = previous_summary or "(no earlier checkpoint)"
    return (
        "Update a durable conversation continuity summary. Preserve stable user "
        "preferences, identity facts, ongoing goals, decisions, unresolved tasks, "
        "and the latest state. Do not invent facts. Write in the conversation's "
        "language and keep the result within approximately "
        f"{max_tokens} tokens.\n\n"
        f"Existing summary:\n{previous}\n\n"
        f"New chronological conversation turns:\n{history}\n\n"
        "Return only the updated summary."
    )


async def _generate_and_store_history_checkpoint(
    *,
    db: object,
    provider: object,
    conversation_id: str,
    previous_summary: str,
    turns: list[object],
    covered_turn_count: int,
    covered_prefix_digest: str,
    expected_epoch: int,
    summary_tokens: int,
) -> bool:
    try:
        prompt = _build_checkpoint_prompt(
            previous_summary,
            turns,
            max_tokens=summary_tokens,
        )
        response = await provider.text_chat(
            contexts=[Message(role="user", content=prompt)],
            max_tokens=summary_tokens,
        )
        log_prompt_cache_cohort(
            provider,
            response,
            origin="background_history_checkpoint",
            target="history_checkpoint",
            phase="history_summary",
            stream=False,
        )
        summary = str(getattr(response, "completion_text", "") or "").strip()
        if not summary:
            return False
        checkpoint = await db.upsert_prompt_history_checkpoint(
            conversation_id=conversation_id,
            summary=summary,
            covered_turn_count=covered_turn_count,
            covered_prefix_digest=covered_prefix_digest,
            expected_epoch=expected_epoch,
            history_epoch=expected_epoch + 1,
        )
        return checkpoint is not None
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "Prompt history checkpoint background update failed: error_type=%s",
            type(exc).__name__,
            exc_info=True,
        )
        return False


def _history_checkpoint_task_done(
    task: asyncio.Task,
    *,
    key: tuple[int, str],
    failed_target: tuple[int, str, str],
) -> None:
    _PENDING_HISTORY_CHECKPOINT_TASKS.pop(key, None)
    try:
        succeeded = not task.cancelled() and task.result()
    except Exception:  # noqa: BLE001
        succeeded = False
    if not succeeded:
        _FAILED_HISTORY_CHECKPOINT_TARGETS[key] = failed_target
