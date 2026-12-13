from __future__ import annotations

import inspect
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol

from astrbot import logger

from .turn_state import get_interaction_turn_state

MAX_REPLY_READY_CONTEXT_MESSAGES = 8
MAX_REPLY_READY_CONTEXT_MESSAGE_CHARS = 1000
MAX_REPLY_READY_USER_TEXT_CHARS = 2000
MAX_REPLY_READY_ASSISTANT_TEXT_CHARS = 4000

ReplyReadySourceKind = Literal["core_reply", "plugin_persona", "persona_reply"]


@dataclass(frozen=True, slots=True)
class ReplyContextMessage:
    role: Literal["user", "assistant"]
    content: str


@dataclass(frozen=True, slots=True)
class ReplyReadyContext:
    source_umo: str
    source_turn_id: str
    persona_id: str
    sender_id: str
    sender_name: str
    user_text: str
    assistant_text: str
    recent_context: tuple[ReplyContextMessage, ...]
    recent_context_includes_current_user: bool
    recent_context_includes_assistant_reply: bool
    reply_ready_at: float
    source_kind: ReplyReadySourceKind


@dataclass(frozen=True, slots=True)
class BodyReactionDeliveryTarget:
    platform_id: str
    session_id: str


@dataclass(frozen=True, slots=True)
class BodyReactionRequest:
    reply_context: ReplyReadyContext
    delivery_target: BodyReactionDeliveryTarget


class InteractionReplyReadyConsumer(Protocol):
    plugin_id: str

    def enqueue_reply_ready(self, context: ReplyReadyContext) -> bool | None:
        """Accept a reply snapshot without awaiting or performing slow work."""
        ...


def build_reply_ready_context(
    event: Any,
    assistant_text: str,
    *,
    source_kind: ReplyReadySourceKind,
) -> ReplyReadyContext | None:
    resolved_assistant_text = str(assistant_text or "").strip()
    turn_state = get_interaction_turn_state(event)
    source_turn_id = str(
        getattr(turn_state, "turn_id", "") or event.get_extra("_turn_id", "") or ""
    ).strip()
    source_umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
    if not source_turn_id or not source_umo or not resolved_assistant_text:
        return None

    user_text = str(getattr(event, "message_str", "") or "").strip()
    recent_context = _build_recent_context(turn_state)
    return ReplyReadyContext(
        source_umo=source_umo,
        source_turn_id=source_turn_id,
        persona_id=str(getattr(turn_state, "persona_id", "") or "").strip(),
        sender_id=_event_text(event, "get_sender_id"),
        sender_name=_event_text(event, "get_sender_name"),
        user_text=user_text[:MAX_REPLY_READY_USER_TEXT_CHARS],
        assistant_text=resolved_assistant_text[
            :MAX_REPLY_READY_ASSISTANT_TEXT_CHARS
        ],
        recent_context=recent_context,
        recent_context_includes_current_user=False,
        recent_context_includes_assistant_reply=False,
        reply_ready_at=time.time(),
        source_kind=source_kind,
    )


def publish_reply_ready_context(
    *,
    plugin_context: Any,
    event: Any,
    context: ReplyReadyContext,
) -> int:
    list_consumers = getattr(
        plugin_context,
        "list_interaction_reply_ready_consumers",
        None,
    )
    if not callable(list_consumers):
        return 0

    try:
        consumers = list_consumers(event=event)
    except Exception:
        logger.exception(
            "Failed to list reply-ready consumers: turn_id=%s",
            context.source_turn_id,
        )
        return 0
    if not isinstance(consumers, Sequence) or isinstance(
        consumers, str | bytes | dict
    ):
        return 0

    accepted_count = 0
    for consumer in consumers:
        enqueue = getattr(consumer, "enqueue_reply_ready", None)
        if not callable(enqueue):
            continue
        try:
            result = enqueue(context)
        except Exception:
            logger.exception(
                "Reply-ready consumer failed to accept context: plugin_id=%s "
                "turn_id=%s",
                getattr(consumer, "plugin_id", ""),
                context.source_turn_id,
            )
            continue
        if inspect.isawaitable(result):
            if inspect.iscoroutine(result):
                result.close()
            logger.error(
                "Reply-ready consumer must enqueue synchronously: plugin_id=%s "
                "turn_id=%s",
                getattr(consumer, "plugin_id", ""),
                context.source_turn_id,
            )
            continue
        if result is not False:
            accepted_count += 1
    return accepted_count


def _build_recent_context(turn_state: Any) -> tuple[ReplyContextMessage, ...]:
    material = getattr(turn_state, "context_material", None)
    messages = getattr(material, "recent_messages", None)
    if not isinstance(messages, list):
        return ()

    snapshot: list[ReplyContextMessage] = []
    for message in messages[-MAX_REPLY_READY_CONTEXT_MESSAGES:]:
        if not isinstance(message, Mapping):
            continue
        for key, role in (
            ("user_message", "user"),
            ("assistant_message", "assistant"),
        ):
            item = message.get(key)
            if not isinstance(item, Mapping):
                continue
            content = _history_content_text(item.get("content"))
            if content:
                snapshot.append(
                    ReplyContextMessage(
                        role=role,
                        content=content[:MAX_REPLY_READY_CONTEXT_MESSAGE_CHARS],
                    )
                )
    return tuple(snapshot[-MAX_REPLY_READY_CONTEXT_MESSAGES:])


def _history_content_text(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if not isinstance(value, list):
        return ""
    parts = [
        str(part.get("text", "") or "").strip()
        for part in value
        if isinstance(part, Mapping) and part.get("type") == "text"
    ]
    return "\n".join(part for part in parts if part)


def _event_text(event: Any, method_name: str) -> str:
    method = getattr(event, method_name, None)
    if not callable(method):
        return ""
    try:
        return str(method() or "").strip()
    except Exception:
        return ""
