from types import SimpleNamespace

import pytest

from astrbot.core.utils import plugin_kv_store
from astrbot.core.utils.plugin_kv_store import PluginStorage


@pytest.mark.asyncio
async def test_plugin_storage_scopes_snapshots_and_clears_its_entries(monkeypatch):
    values = {
        ("author-a/plugin-a", "answer"): {"val": 42},
        ("author-a/plugin-a", "label"): {"val": "ready"},
        ("author-b/plugin-b", "answer"): {"val": 7},
    }

    class Preferences:
        async def get_async(self, scope, scope_id, key, default=None):
            row = values.get((scope_id, key))
            return row["val"] if row else default

        async def put_async(self, scope, scope_id, key, value):
            values[(scope_id, key)] = {"val": value}

        async def remove_async(self, scope, scope_id, key):
            values.pop((scope_id, key), None)

        async def range_get_async(self, scope, scope_id, key=None):
            return [
                SimpleNamespace(key=stored_key, value=value)
                for (stored_scope_id, stored_key), value in values.items()
                if stored_scope_id == scope_id and (key is None or stored_key == key)
            ]

        async def clear_async(self, scope, scope_id):
            for storage_key in list(values):
                if storage_key[0] == scope_id:
                    del values[storage_key]

    monkeypatch.setattr(plugin_kv_store, "sp", Preferences())
    storage = PluginStorage("author-a/plugin-a")

    assert await storage.get("answer") == 42
    assert await storage.has("answer")
    assert not await storage.has("missing")
    assert await storage.keys() == ["answer", "label"]
    assert await storage.items() == [("answer", 42), ("label", "ready")]
    assert await storage.count() == 2

    await storage.set("answer", 43)
    assert await storage.get("answer") == 43
    await storage.delete("label")
    assert await storage.keys() == ["answer"]
    await storage.clear()

    assert await storage.count() == 0
    assert ("author-b/plugin-b", "answer") in values


@pytest.mark.asyncio
async def test_plugin_storage_rejects_missing_owner_and_non_json_values():
    with pytest.raises(RuntimeError, match="registered plugin identity"):
        PluginStorage(None)

    storage = PluginStorage("author/plugin")
    with pytest.raises(ValueError):
        await storage.set("invalid", object())
