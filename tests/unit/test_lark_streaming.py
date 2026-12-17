import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot.api.event import MessageChain
from astrbot.api.message_components import Image, Plain
from astrbot.core.platform.sources.lark.lark_event import LarkMessageEvent


@pytest.mark.asyncio
async def test_streaming_sends_media_between_text_segments(monkeypatch):
    event = object.__new__(LarkMessageEvent)
    event.message_obj = SimpleNamespace(message_id="message-1")
    event.platform_meta = SimpleNamespace(name="lark", id="lark-1")
    event._create_streaming_card = AsyncMock(side_effect=["card-1", "card-2"])
    event._send_card_message = AsyncMock(return_value=True)
    event._update_streaming_text = AsyncMock(return_value=True)
    event._close_streaming_mode = AsyncMock()
    event._send_reply = AsyncMock()
    event._has_send_oper = False
    metric_upload = AsyncMock()
    monkeypatch.setattr(
        "astrbot.core.platform.sources.lark.lark_event.Metric.upload",
        metric_upload,
    )

    async def stream():
        yield MessageChain([Plain("before")])
        yield MessageChain([Image.fromURL("https://example.com/image.png")])
        yield MessageChain([Plain("after")])

    await event.send_streaming(stream())
    await asyncio.sleep(0)

    sent_media = event._send_reply.await_args.args[0]
    assert len(event._send_reply.await_args_list) == 1
    assert isinstance(sent_media.chain[0], Image)
    assert event._close_streaming_mode.await_count == 2
    assert event._has_send_oper is True
    metric_upload.assert_awaited_once()
