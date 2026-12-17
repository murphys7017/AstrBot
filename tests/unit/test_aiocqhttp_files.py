import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import pytest
from aiocqhttp import Event

import astrbot.api  # noqa: F401
from astrbot.core.message.components import At, File, Image, Reply
from astrbot.core.platform.sources.aiocqhttp import (
    aiocqhttp_platform_adapter as adapter_module,
)
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_platform_adapter import (
    AiocqhttpAdapter,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("message_type", ["group", "private"])
@pytest.mark.parametrize("leading_text", [False, True])
async def test_each_file_segment_resolves_its_own_id(message_type, leading_text):
    segments = [
        {"type": "file", "data": {"file_id": "first", "file": "first.pdf"}},
        {"type": "file", "data": {"file_id": "second", "file": "second.xlsx"}},
    ]
    if leading_text:
        segments.insert(0, {"type": "text", "data": {"text": "Read these"}})
    event = Event.from_payload(
        {
            "post_type": "message",
            "message_type": message_type,
            "self_id": 123,
            "user_id": 456,
            "group_id": 789,
            "sender": {"user_id": 456, "nickname": "Tester"},
            "message_id": 1,
            "message": segments,
        }
    )
    adapter = AiocqhttpAdapter.__new__(AiocqhttpAdapter)
    adapter._schedule_group_member_refresh = lambda _group_id: None
    adapter.bot = SimpleNamespace(
        call_action=AsyncMock(
            side_effect=[
                {"url": "https://example.com/first", "file_name": "first.pdf"},
                {"url": "https://example.com/second", "file_name": "second.xlsx"},
            ]
        )
    )

    result = await adapter._convert_handle_message_event(event)

    extra = {"group_id": 789} if message_type == "group" else {}
    adapter.bot.call_action.assert_has_awaits(
        [
            call(
                action=f"get_{message_type}_file_url",
                file_id=file_id,
                **extra,
            )
            for file_id in ["first", "second"]
        ]
    )
    files = [part for part in result.message if isinstance(part, File)]
    assert [(part.name, part.url) for part in files] == [
        ("first.pdf", "https://example.com/first"),
        ("second.xlsx", "https://example.com/second"),
    ]


@pytest.mark.asyncio
async def test_onebot_image_preserves_sticker_metadata_without_serializing_it():
    event = Event.from_payload(
        {
            "post_type": "message",
            "message_type": "group",
            "self_id": 123,
            "user_id": 456,
            "group_id": 789,
            "sender": {"user_id": 456, "nickname": "Tester"},
            "message_id": 1,
            "message": [
                {
                    "type": "image",
                    "data": {
                        "file": "sticker.jpg",
                        "url": "https://example.com/sticker.jpg",
                        "sub_type": 1,
                        "summary": "[动画表情]",
                    },
                }
            ],
        }
    )
    adapter = AiocqhttpAdapter.__new__(AiocqhttpAdapter)
    adapter._schedule_group_member_refresh = lambda _group_id: None

    result = await adapter._convert_handle_message_event(event)

    image = result.message[0]
    assert isinstance(image, Image)
    assert image.is_animated_sticker() is True
    assert image.toDict()["data"] == {
        "file": "sticker.jpg",
        "path": "",
        "url": "https://example.com/sticker.jpg",
    }


@pytest.mark.asyncio
async def test_reply_fetch_timeout_keeps_original_reply_component(monkeypatch):
    event = Event.from_payload(
        {
            "post_type": "message",
            "message_type": "group",
            "self_id": 123,
            "user_id": 456,
            "group_id": 789,
            "sender": {"user_id": 456, "nickname": "Tester"},
            "message_id": 1,
            "message": [{"type": "reply", "data": {"id": "42"}}],
        }
    )

    async def slow_get_msg(**_kwargs):
        await asyncio.sleep(1)

    adapter = AiocqhttpAdapter.__new__(AiocqhttpAdapter)
    adapter._schedule_group_member_refresh = lambda _group_id: None
    adapter._REPLY_FETCH_TIMEOUT_SECONDS = 0.01
    adapter.bot = SimpleNamespace(call_action=slow_get_msg)

    started = time.monotonic()
    result = await adapter._convert_handle_message_event(event)
    elapsed = time.monotonic() - started

    assert elapsed < 0.5
    assert isinstance(result.message[0], Reply)
    assert result.message[0].id == "42"


@pytest.mark.asyncio
async def test_group_mention_is_preserved_when_member_lookup_fails():
    event = Event.from_payload(
        {
            "post_type": "message",
            "message_type": "group",
            "self_id": 123,
            "user_id": 456,
            "group_id": 789,
            "sender": {"user_id": 456, "nickname": "Tester"},
            "message_id": 2,
            "message": [
                {"type": "at", "data": {"qq": "999999"}},
                {"type": "text", "data": {"text": " hello"}},
            ],
        }
    )
    adapter = AiocqhttpAdapter.__new__(AiocqhttpAdapter)
    adapter._schedule_group_member_refresh = lambda _group_id: None
    adapter._get_cached_group_member_nickname = lambda *_: ""

    result = await adapter._convert_handle_message_event(event)

    mentions = [part for part in result.message if isinstance(part, At)]
    assert len(mentions) == 1
    assert mentions[0].qq == 999999
    assert result.message_str == " @999999(999999) hello"


def test_old_reverse_websocket_disconnect_does_not_remove_reconnected_client(
    monkeypatch,
):
    adapter = AiocqhttpAdapter(
        {"id": "test", "ws_reverse_host": "127.0.0.1", "ws_reverse_port": 6199},
        {},
        asyncio.Queue(),
    )
    old_ws, current_ws = object(), object()
    adapter.bot._wsr_api_clients["123"] = current_ws

    for ws in (old_ws, current_ws):
        monkeypatch.setattr(
            adapter_module,
            "websocket",
            SimpleNamespace(
                _get_current_object=lambda current=ws: current,
                headers={"X-Self-ID": "123"},
            ),
        )
        adapter.bot._remove_wsr_api_client()
        if ws is old_ws:
            assert adapter.bot._wsr_api_clients["123"] is current_ws
        else:
            assert "123" not in adapter.bot._wsr_api_clients
