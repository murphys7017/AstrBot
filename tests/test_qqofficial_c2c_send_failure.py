from types import SimpleNamespace

import pytest

from astrbot.core.platform.sources.qqofficial.qqofficial_message_event import (
    QQOfficialMessageEvent,
)


class FakeHttp:
    def __init__(self, response):
        self.response = response

    async def request(self, route, json):
        return self.response


@pytest.mark.asyncio
async def test_post_c2c_message_parses_json_string_response():
    event = object.__new__(QQOfficialMessageEvent)
    event.bot = SimpleNamespace(
        api=SimpleNamespace(_http=FakeHttp('{"id":"message-1"}'))
    )

    response = await event.post_c2c_message("user-1")

    assert response["id"] == "message-1"


@pytest.mark.asyncio
async def test_post_c2c_message_raises_for_non_dict_response():
    event = object.__new__(QQOfficialMessageEvent)
    event.bot = SimpleNamespace(api=SimpleNamespace(_http=FakeHttp([])))

    with pytest.raises(RuntimeError, match="unexpected response type: list"):
        await event.post_c2c_message("user-1")
