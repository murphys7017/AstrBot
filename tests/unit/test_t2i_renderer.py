import asyncio
from unittest.mock import AsyncMock

import pytest

from astrbot.core.utils.t2i.renderer import HtmlRenderer


@pytest.mark.asyncio
async def test_network_render_cancellation_is_not_retried_locally():
    renderer = HtmlRenderer()
    renderer.network_strategy.render = AsyncMock(side_effect=asyncio.CancelledError())
    renderer.local_strategy.render = AsyncMock()

    with pytest.raises(asyncio.CancelledError):
        await renderer.render_t2i("hello", use_network=True)

    renderer.local_strategy.render.assert_not_awaited()


@pytest.mark.asyncio
async def test_system_exit_is_not_retried_locally():
    renderer = HtmlRenderer()
    renderer.network_strategy.render = AsyncMock(side_effect=KeyboardInterrupt())
    renderer.local_strategy.render = AsyncMock()

    with pytest.raises(KeyboardInterrupt):
        await renderer.render_t2i("hello", use_network=True)

    renderer.local_strategy.render.assert_not_awaited()
