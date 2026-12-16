from unittest.mock import AsyncMock, MagicMock

import pytest

from astrbot.core.utils.t2i import network_strategy


def test_prepare_template_skips_shiki_runtime_without_code(monkeypatch):
    load_runtime = MagicMock(side_effect=AssertionError("runtime should stay lazy"))
    monkeypatch.setattr(network_strategy, "get_shiki_runtime", load_runtime)
    template = (
        "<html><script>window.AstrBotT2IShiki.highlightAllCodeBlocks()</script>"
        "</html>"
    )

    prepared, data = network_strategy.NetworkRenderStrategy._prepare_template_sync(
        template, {"text": "ordinary paragraph"}
    )

    assert prepared == template
    assert data == {"text": "ordinary paragraph"}
    load_runtime.assert_not_called()


def test_prepare_template_injects_shiki_runtime_for_code(monkeypatch):
    monkeypatch.setattr(network_strategy, "get_shiki_runtime", lambda: "runtime")
    template = (
        "<html><head></head><script>"
        "window.AstrBotT2IShiki.highlightAllCodeBlocks()</script></html>"
    )

    prepared, data = network_strategy.NetworkRenderStrategy._prepare_template_sync(
        template, {"text": "```python\nprint(1)\n```"}
    )

    assert "{{ shiki_runtime | safe }}" in prepared
    assert data["shiki_runtime"] == "runtime"


@pytest.mark.asyncio
async def test_render_rejects_non_image_success_response(monkeypatch):
    response = MagicMock(status=200, content_type="text/html")
    response.read = AsyncMock(return_value=b"<html>upstream error</html>")

    class ResponseContext:
        async def __aenter__(self):
            return response

        async def __aexit__(self, *_):
            return False

    class Session:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        def post(self, *_args, **_kwargs):
            return ResponseContext()

    monkeypatch.setattr(network_strategy.aiohttp, "ClientSession", Session)
    monkeypatch.setattr(network_strategy, "build_tls_connector", lambda: object())
    monkeypatch.setattr(
        network_strategy,
        "save_temp_img",
        MagicMock(side_effect=AssertionError("invalid response must not be saved")),
    )
    strategy = network_strategy.NetworkRenderStrategy("https://example.com")
    strategy.endpoints = ["https://example.com/text2img"]

    with pytest.raises(RuntimeError, match="invalid image"):
        await strategy.render_custom_template("<html></html>", {}, return_url=False)
