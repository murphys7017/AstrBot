import asyncio
from typing import Protocol

import pytest

from astrbot.api.star import (
    ServiceRequirement,
    ServiceUnavailableError,
    requires_services,
    service_contract,
)
from astrbot.core.star.context import plugin_owner_scope
from astrbot.core.star.plugin_service import PluginServiceRegistry
from astrbot.core.star.star import StarMetadata


def _owner(author: str, name: str) -> StarMetadata:
    return StarMetadata(
        author=author,
        name=name,
        module_path=f"data.plugins.{name}.main",
    )


@pytest.mark.asyncio
async def test_plugin_service_handle_is_invalidated_on_provider_removal():
    @service_contract("echo")
    class Echo(Protocol):
        async def echo(self, text: str) -> str: ...

    class EchoImpl:
        async def echo(self, text: str) -> str:
            return text.upper()

    registry = PluginServiceRegistry()
    provider = _owner("Example", "provider")
    with registry._lifecycle(provider), plugin_owner_scope(
        provider.module_path,
        plugin_name=provider.name,
        root_dir_name=provider.name,
    ):
        registry.provide((Echo, EchoImpl()))

    handle = await registry.require(provider.plugin_id, "echo", timeout=0)
    assert await handle.echo("hello") == "HELLO"

    registry._remove(provider)
    with pytest.raises(ServiceUnavailableError, match="unloaded"):
        await handle.echo("hello")


@pytest.mark.asyncio
async def test_plugin_service_component_binds_and_rebinds():
    @service_contract("echo")
    class Echo(Protocol):
        async def echo(self, text: str) -> str: ...

    class EchoImpl:
        def __init__(self, suffix: str):
            self.suffix = suffix

        async def echo(self, text: str) -> str:
            return text + self.suffix

    provider = _owner("Example", "provider")
    consumer = _owner("Example", "consumer")
    events: asyncio.Queue[tuple[str, str | None]] = asyncio.Queue()
    lost_started = asyncio.Event()
    allow_lost_to_finish = asyncio.Event()
    lost_finished = asyncio.Event()

    @requires_services(
        [ServiceRequirement("_echo", provider.plugin_id, "echo")]
    )
    class Consumer:
        async def on_services_ready(self):
            await events.put(("ready", await self._echo.echo("value")))

        async def on_services_lost(self):
            lost_started.set()
            await allow_lost_to_finish.wait()
            lost_finished.set()
            await events.put(("lost", None))

    registry = PluginServiceRegistry()
    component = Consumer()
    with registry._lifecycle(consumer), plugin_owner_scope(
        consumer.module_path,
        plugin_name=consumer.name,
        root_dir_name=consumer.name,
    ):
        registry.attach(component)

    with registry._lifecycle(provider), plugin_owner_scope(
        provider.module_path,
        plugin_name=provider.name,
        root_dir_name=provider.name,
    ):
        registry.provide((Echo, EchoImpl("-one")))

    assert await asyncio.wait_for(events.get(), 1) == ("ready", "value-one")

    affected_tasks = registry._remove(provider)
    await asyncio.wait_for(lost_started.wait(), 1)
    drain_task = asyncio.create_task(registry._drain_components(affected_tasks))
    await asyncio.sleep(0)
    assert not drain_task.done()
    allow_lost_to_finish.set()
    await asyncio.wait_for(drain_task, 1)
    assert lost_finished.is_set()
    assert await asyncio.wait_for(events.get(), 1) == ("lost", None)
