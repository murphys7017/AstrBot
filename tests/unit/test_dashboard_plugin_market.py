from types import SimpleNamespace

import pytest

from astrbot.dashboard.services import plugin_service
from astrbot.dashboard.services.plugin_service import PluginService, RegistrySource


@pytest.mark.asyncio
async def test_market_cache_is_read_once_when_remote_digest_matches(monkeypatch):
    service = object.__new__(PluginService)
    source = RegistrySource(
        urls=["https://market.example/plugins.json"],
        cache_file="plugins.json",
        md5_url="https://market.example/plugins-md5.json",
    )
    cache_entry = {
        "data": [{"name": "cached-plugin"}],
        "timestamp": "2026-12-17T00:00:00",
        "md5": "digest",
    }
    reads = []

    monkeypatch.setattr(
        plugin_service,
        "request",
        SimpleNamespace(args={"custom_registry": None, "force_refresh": "false"}),
    )
    monkeypatch.setattr(service, "_build_registry_source", lambda _custom: source)
    monkeypatch.setattr(
        service,
        "_read_plugin_cache",
        lambda path: reads.append(path) or cache_entry,
    )

    async def fetch_digest(_url):
        return "digest"

    monkeypatch.setattr(service, "_fetch_remote_md5", fetch_digest)

    result = await service.get_online_plugins()

    assert result["data"] == cache_entry["data"]
    assert reads == ["plugins.json"]
