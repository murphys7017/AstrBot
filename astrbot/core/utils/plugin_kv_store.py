from typing import Any, TypeVar

from pydantic import JsonValue, TypeAdapter

from astrbot.core import sp

SUPPORTED_VALUE_TYPES = int | float | str | bytes | bool | dict | list | None
_VT = TypeVar("_VT")
_JSON_VALUE = TypeAdapter(JsonValue)


class PluginStorage:
    """Persistent key-value storage bound to one plugin instance."""

    def __init__(self, plugin_id: str | None) -> None:
        if not isinstance(plugin_id, str) or not plugin_id.strip():
            raise RuntimeError("Plugin storage requires a registered plugin identity")
        self._plugin_id = plugin_id

    @staticmethod
    def _validate_key(key: str) -> str:
        if not isinstance(key, str):
            raise TypeError("Storage keys must be strings")
        return key

    async def get(self, key: str, default: Any = None) -> Any:
        return await sp.get_async(
            "plugin", self._plugin_id, self._validate_key(key), default
        )

    async def set(self, key: str, value: JsonValue) -> None:
        await sp.put_async(
            "plugin",
            self._plugin_id,
            self._validate_key(key),
            _JSON_VALUE.validate_python(value, strict=True),
        )

    async def delete(self, key: str) -> None:
        await sp.remove_async("plugin", self._plugin_id, self._validate_key(key))

    async def has(self, key: str) -> bool:
        rows = await sp.range_get_async(
            "plugin", self._plugin_id, self._validate_key(key)
        )
        return bool(rows)

    async def clear(self) -> None:
        await sp.clear_async("plugin", self._plugin_id)

    async def keys(self) -> list[str]:
        rows = await sp.range_get_async("plugin", self._plugin_id)
        return sorted(row.key for row in rows)

    async def items(self) -> list[tuple[str, JsonValue]]:
        rows = await sp.range_get_async("plugin", self._plugin_id)
        return sorted((row.key, row.value["val"]) for row in rows)

    async def count(self) -> int:
        rows = await sp.range_get_async("plugin", self._plugin_id)
        return len(rows)


class PluginKVStoreMixin:
    """为插件提供键值存储功能的 Mixin 类"""

    plugin_id: str

    async def put_kv_data(
        self,
        key: str,
        value: SUPPORTED_VALUE_TYPES,
    ) -> None:
        """为指定插件存储一个键值对"""
        await sp.put_async("plugin", self.plugin_id, key, value)

    async def get_kv_data(self, key: str, default: _VT) -> _VT | None:
        """获取指定插件存储的键值对"""
        return await sp.get_async("plugin", self.plugin_id, key, default)

    async def delete_kv_data(self, key: str) -> None:
        """删除指定插件存储的键值对"""
        await sp.remove_async("plugin", self.plugin_id, key)
