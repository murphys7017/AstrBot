from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from astrbot.core.platform.sources.webchat.webchat_queue_mgr import WebChatQueueMgr
from astrbot.dashboard.services.open_api_service import OpenApiService


class CapturingQueueMgr(WebChatQueueMgr):
    def __init__(self) -> None:
        super().__init__()
        self.request_id = None

    def get_or_create_back_queue(self, request_id, conversation_id=None):
        self.request_id = request_id
        return super().get_or_create_back_queue(request_id, conversation_id)

    async def get_back_queue(self, queue, *, timeout=None):
        return True, {
            "type": "end",
            "data": "",
            "message_id": self.request_id,
        }


class FakeWebSocket:
    def __init__(self) -> None:
        self.messages = []

    async def send_json(self, message):
        self.messages.append(message)


@pytest.mark.asyncio
async def test_open_api_websocket_uses_internal_queue_id():
    queue_mgr = CapturingQueueMgr()
    fake_websocket = FakeWebSocket()
    service = object.__new__(OpenApiService)
    service._ensure_chat_session = AsyncMock(return_value=None)
    service._resolve_chat_config_id = lambda _post_data: (None, None)
    service._update_session_config_route = AsyncMock(return_value=None)
    service.chat_route = SimpleNamespace(
        _build_user_message_parts=AsyncMock(
            return_value=[{"type": "plain", "text": "hello"}]
        ),
        platform_history_mgr=SimpleNamespace(insert=AsyncMock(return_value=None)),
    )

    with (
        patch(
            "astrbot.dashboard.services.open_api_service.webchat_queue_mgr",
            queue_mgr,
        ),
        patch(
            "astrbot.dashboard.services.open_api_service.websocket",
            fake_websocket,
        ),
    ):
        await service._handle_chat_ws_send(
            {
                "username": "alice",
                "session_id": "session-1",
                "message_id": "client-message-1",
                "message": "hello",
            }
        )

    assert queue_mgr.request_id != "client-message-1"
    assert fake_websocket.messages[0]["message_id"] == "client-message-1"
    assert fake_websocket.messages[1]["message_id"] == "client-message-1"
    assert queue_mgr.get_existing_back_queue(queue_mgr.request_id) is None
