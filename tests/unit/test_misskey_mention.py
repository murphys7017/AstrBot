import asyncio

import pytest

import astrbot.api.message_components as Comp
from astrbot.core.platform.sources.misskey.misskey_adapter import (
    MisskeyPlatformAdapter,
)


def _make_adapter() -> MisskeyPlatformAdapter:
    adapter = MisskeyPlatformAdapter(
        {"misskey_instance_url": "https://misskey.example"},
        {},
        asyncio.Queue(),
    )
    adapter.bot_self_id = "bot-id"
    adapter._bot_username = "astrbot"
    return adapter


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "hello @AstrBot!",
            [("plain", "hello "), ("at", "bot-id"), ("plain", "!")],
        ),
        (
            "https://example.com/@astrbot and `@astrbot`",
            [("plain", "https://example.com/@astrbot and `@astrbot`")],
        ),
        (
            "https://example.com/path;@astrbot",
            [("plain", "https://example.com/path;@astrbot")],
        ),
        (
            "@astrbot@MISSKEY.EXAMPLE help",
            [("at", "bot-id"), ("plain", " help")],
        ),
        (
            "@astrbot@other.example help",
            [("plain", "@astrbot@other.example help")],
        ),
        (
            "hello @astrbot please @astrbot",
            [
                ("plain", "hello "),
                ("at", "bot-id"),
                ("plain", " please "),
                ("at", "bot-id"),
            ],
        ),
    ],
)
async def test_misskey_mentions_follow_mfm_boundaries(text: str, expected: list):
    adapter = _make_adapter()
    message = await adapter.convert_message(
        {
            "id": "note-1",
            "text": text,
            "user": {"id": "user-id", "username": "alice"},
        },
    )

    segments = [
        ("at", str(component.qq))
        if isinstance(component, Comp.At)
        else ("plain", component.text)
        for component in message.message
    ]
    assert segments == expected


@pytest.mark.asyncio
async def test_misskey_room_converts_local_mentions():
    adapter = _make_adapter()

    message = await adapter.convert_room_message(
        {
            "id": "room-message-1",
            "text": "hello @AstrBot",
            "fromUserId": "sender-id",
            "fromUser": {"id": "sender-id", "username": "sender"},
            "toRoomId": "room-id",
            "toRoom": {"id": "room-id", "name": "AstrBot room"},
        }
    )

    assert isinstance(message.message[0], Comp.Plain)
    assert message.message[0].text == "hello "
    assert isinstance(message.message[1], Comp.At)
    assert str(message.message[1].qq) == "bot-id"


def test_misskey_mention_detection_ignores_urls_and_remote_users():
    adapter = _make_adapter()

    assert not adapter._is_bot_mentioned(
        {"text": "https://example.com/@astrbot", "mentions": []}
    )
    assert not adapter._is_bot_mentioned(
        {"text": "https://example.com/path;@astrbot", "mentions": []}
    )
    assert not adapter._is_bot_mentioned(
        {"text": "@astrbot@other.example", "mentions": []}
    )
    assert adapter._is_bot_mentioned({"text": "@AstrBot", "mentions": []})
