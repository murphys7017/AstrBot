from unittest.mock import AsyncMock

import pytest
from aiohttp import web
from fastapi import FastAPI

from astrbot.dashboard.asgi_runtime import FastAPIAppAdapter
from astrbot.dashboard.services.plugin_service import PluginService, RegistrySource


@pytest.mark.asyncio
async def test_marketplace_fallback_uses_session_after_primary_failure(monkeypatch):
    app = web.Application()

    async def primary(request):
        return web.Response(status=503)

    async def fallback(request):
        return web.json_response({"plugin-a": {"name": "plugin-a"}})

    app.router.add_get("/primary", primary)
    app.router.add_get("/fallback", fallback)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    host, port = runner.addresses[0]

    service = PluginService.__new__(PluginService)
    service._build_registry_source = lambda custom: RegistrySource(
        urls=[
            f"http://{host}:{port}/primary",
            f"http://{host}:{port}/fallback",
        ],
        cache_file="unused",
        md5_url=None,
    )
    service._fetch_remote_md5 = AsyncMock(return_value=None)
    service._save_plugin_cache = lambda *args: None

    request_app = FastAPIAppAdapter(FastAPI())
    try:
        async with request_app.test_request_context(
            "/api/plugin/market?force_refresh=true"
        ):
            response = await service.get_online_plugins()
    finally:
        await runner.cleanup()

    assert response["status"] == "ok"
    assert response["data"] == {"plugin-a": {"name": "plugin-a"}}
