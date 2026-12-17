import asyncio
from unittest.mock import AsyncMock

import aiohttp
import botpy.errors
import pytest
import pytest_asyncio

from astrbot.core.platform.platform import PlatformStatus
from astrbot.core.platform.sources.qqofficial import qqofficial_platform_adapter as qq


@pytest_asyncio.fixture
async def adapter(event_queue):
    return qq.QQOfficialPlatformAdapter(
        {
            "id": "qq-test",
            "appid": "123",
            "secret": "dummy",
            "enable_group_c2c": True,
            "enable_guild_direct_message": False,
        },
        {},
        event_queue,
    )


@pytest.mark.asyncio
async def test_login_recovers_after_transient_and_empty_responses(
    adapter, monkeypatch
):
    client = adapter.client
    user = {"id": "123", "username": "test"}
    gateway = {"session_start_limit": {"max_concurrency": 1}}
    monkeypatch.setattr(qq, "LOGIN_RETRY_DELAY", 0)
    monkeypatch.setattr(
        client.http,
        "login",
        AsyncMock(
            side_effect=[
                aiohttp.ClientConnectionError("connection reset"),
                TimeoutError(),
                None,
                user,
                user,
            ]
        ),
    )
    monkeypatch.setattr(
        client.api, "get_ws_url", AsyncMock(side_effect=[None, gateway])
    )

    async def ready(_token):
        assert client.robot.id == 123
        assert adapter.status == PlatformStatus.ERROR
        assert len(adapter.errors) == 1
        await client.on_ready()

    monkeypatch.setattr(client, "_bot_init", ready)
    await asyncio.wait_for(adapter.run(), timeout=1)

    assert adapter.status == PlatformStatus.RUNNING
    assert adapter.last_error is None


@pytest.mark.asyncio
async def test_login_propagates_authentication_and_tls_errors(adapter, monkeypatch):
    errors = (
        botpy.errors.AuthenticationFailedError("Invalid appid or secret"),
        aiohttp.ClientSSLError(None, OSError("certificate verify failed")),
    )
    for error in errors:
        monkeypatch.setattr(
            adapter.client, "start", AsyncMock(side_effect=error)
        )
        with pytest.raises(type(error)):
            await asyncio.wait_for(adapter.run(), timeout=1)


@pytest.mark.asyncio
async def test_terminate_interrupts_login_retry(adapter, monkeypatch):
    attempted = asyncio.Event()

    async def fail_login(**_kwargs):
        attempted.set()
        raise TimeoutError()

    monkeypatch.setattr(adapter.client, "start", fail_login)
    task = asyncio.create_task(adapter.run())
    await asyncio.wait_for(attempted.wait(), timeout=1)

    await adapter.terminate()
    await asyncio.wait_for(task, timeout=1)

    assert adapter.client.shutdown_event.is_set()
