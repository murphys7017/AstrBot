from __future__ import annotations

import asyncio
import inspect
import math
from collections.abc import Awaitable, Callable, Collection, Iterator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

from astrbot.core.star.context import (
    current_plugin_owner_scope,
    plugin_owner_scope,
)

from .service_contract import component_requirements, declared_service_id
from .star import StarMetadata

ServiceMethod = Callable[..., Awaitable[Any]]
ComponentHook = Callable[[], Awaitable[None]]


class ServiceUnavailableError(RuntimeError):
    """Raised when a service is unavailable or its provider was unloaded."""


@dataclass(slots=True)
class _ServiceHandle:
    service_id: str
    provider: StarMetadata
    methods: dict[str, ServiceMethod | None]

    def __getattr__(self, name: str) -> ServiceMethod:
        if name.startswith("_") or name not in self.methods:
            raise AttributeError(name)

        async def call(*args: Any, **kwargs: Any) -> Any:
            method = self.methods[name]
            if method is None:
                raise ServiceUnavailableError(
                    f"Plugin service {self.service_id!r} was unloaded"
                )
            with plugin_owner_scope(
                self.provider.module_path,
                plugin_name=self.provider.name,
                root_dir_name=self.provider.root_dir_name,
            ):
                return await method(*args, **kwargs)

        return call


@dataclass(slots=True)
class _AttachedComponent:
    owner: StarMetadata
    instance: object
    requirements: dict[str, str]
    ready: ComponentHook | None
    lost: ComponentHook | None
    handles: dict[str, _ServiceHandle] = field(default_factory=dict)
    attached: bool = True
    task: asyncio.Task[None] | None = None


@dataclass(slots=True)
class _LifecycleScope:
    owner: StarMetadata | None
    pending: dict[str, _ServiceHandle] | None = field(default_factory=dict)
    components: dict[int, _AttachedComponent] = field(default_factory=dict)


class PluginServiceRegistry:
    """Manage typed in-process services for one AstrBot Context."""

    def __init__(self) -> None:
        self._services: dict[str, _ServiceHandle] = {}
        self._components: dict[int, _AttachedComponent] = {}
        self._changed = asyncio.Event()
        self._scope: ContextVar[_LifecycleScope | None] = ContextVar(
            "astrbot_plugin_service_lifecycle",
            default=None,
        )

    @contextmanager
    def _lifecycle(self, owner: StarMetadata | None = None) -> Iterator[None]:
        scope = _LifecycleScope(owner)
        token = self._scope.set(scope)
        try:
            yield
            if owner is not None and scope.pending is not None:
                duplicates = self._services.keys() & scope.pending.keys()
                if duplicates:
                    raise RuntimeError(
                        f"Plugin service {min(duplicates)!r} is already registered"
                    )
                if self._components.keys() & scope.components.keys():
                    raise RuntimeError("Service component is already attached")
                self._services.update(scope.pending)
                self._components.update(scope.components)
                if scope.pending:
                    self._changed.set()
                    self._changed = asyncio.Event()
                self._schedule_components(
                    scope.pending.keys(),
                    scope.components.keys(),
                )
        finally:
            scope.pending = None
            scope.components.clear()
            scope.owner = None
            self._scope.reset(token)

    def _remove(self, owner: StarMetadata) -> tuple[asyncio.Task[None], ...]:
        removed: set[str] = set()
        for service_id, handle in list(self._services.items()):
            if handle.provider is owner:
                handle.methods = dict.fromkeys(handle.methods)
                del self._services[service_id]
                removed.add(service_id)
        detached: set[int] = set()
        for key, component in self._components.items():
            if component.owner is owner and component.attached:
                component.attached = False
                detached.add(key)
        return self._schedule_components(removed, detached)

    def provide(self, *registrations: tuple[type, object]) -> None:
        """Stage protocol and implementation pairs during plugin initialization."""
        scope = self._scope.get()
        owner_scope = current_plugin_owner_scope()
        if scope is None or scope.owner is None or scope.pending is None:
            raise RuntimeError("Plugin services must be provided during initialize()")
        if owner_scope is None or owner_scope.module_path != scope.owner.module_path:
            raise ValueError("Only the initializing plugin may register services")

        pending: dict[str, _ServiceHandle] = {}
        for registration in registrations:
            if not isinstance(registration, tuple) or len(registration) != 2:
                raise ValueError("Pass each registration as (contract, implementation)")
            contract, implementation = registration
            service_id = f"{scope.owner.plugin_id}:{declared_service_id(contract)}"
            if (
                service_id in self._services
                or service_id in scope.pending
                or service_id in pending
            ):
                raise RuntimeError(
                    f"Plugin service {service_id!r} is already registered"
                )

            methods: dict[str, ServiceMethod | None] = {}
            for name, declaration in vars(contract).items():
                if name.startswith("_") or not inspect.iscoroutinefunction(declaration):
                    continue
                method = getattr(implementation, name, None)
                if (
                    not inspect.iscoroutinefunction(method)
                    or getattr(method, "__func__", method) is declaration
                ):
                    raise ValueError(
                        f"Service {service_id!r} must implement async method {name!r}"
                    )
                methods[name] = method

            pending[service_id] = _ServiceHandle(
                service_id,
                scope.owner,
                methods,
            )
        scope.pending.update(pending)

    def attach(self, component: object) -> None:
        """Attach a component declared with ``@requires_services``."""
        scope = self._scope.get()
        owner_scope = current_plugin_owner_scope()
        if (
            scope is None
            or scope.owner is None
            or scope.pending is None
            or owner_scope is None
            or owner_scope.module_path != scope.owner.module_path
        ):
            raise RuntimeError("Service components must be attached during initialize()")

        key = id(component)
        if key in scope.components:
            return
        if mounted := self._components.get(key):
            if mounted.owner is scope.owner and mounted.attached:
                return
            raise RuntimeError("Service component is already attached")

        requirements = component_requirements(type(component))
        if not requirements:
            raise ValueError("Attach an instance with @requires_services declarations")
        ready = getattr(component, "on_services_ready", None)
        lost = getattr(component, "on_services_lost", None)
        for name, hook in (("on_services_ready", ready), ("on_services_lost", lost)):
            if hook is not None and not inspect.iscoroutinefunction(hook):
                raise ValueError(f"{name} must be async")

        scope.components[key] = _AttachedComponent(
            owner=scope.owner,
            instance=component,
            requirements={
                item.field: f"{item.plugin_id}:{item.service_id}"
                for item in requirements
            },
            ready=ready,
            lost=lost,
        )

    def _schedule_components(
        self,
        changed: Collection[str],
        affected: Collection[int],
    ) -> tuple[asyncio.Task[None], ...]:
        if not changed and not affected:
            return ()
        tasks: list[asyncio.Task[None]] = []
        for key, component in self._components.items():
            if key not in affected and not any(
                service in changed for service in component.requirements.values()
            ):
                continue
            if component.task is None or component.task.done():
                component.task = asyncio.create_task(
                    self._reconcile_component(component),
                    name=f"plugin-services:{component.owner.plugin_id}",
                )
            tasks.append(component.task)
        return tuple(tasks)

    async def _reconcile_component(self, component: _AttachedComponent) -> None:
        while True:
            available = {
                field: handle
                for field, service_id in component.requirements.items()
                if component.attached and (handle := self._services.get(service_id))
            }
            if component.handles and any(
                available.get(field) is not handle
                for field, handle in component.handles.items()
            ):
                for field in component.handles:
                    with suppress(AttributeError):
                        delattr(component.instance, field)
                component.handles.clear()
                hook = component.lost
                hook_name = "on_services_lost"
            elif not component.handles and len(available) == len(component.requirements):
                try:
                    for field, handle in available.items():
                        setattr(component.instance, field, handle)
                        component.handles[field] = handle
                except Exception:
                    for field in component.handles:
                        with suppress(AttributeError):
                            delattr(component.instance, field)
                    component.handles.clear()
                    return
                hook = component.ready
                hook_name = "on_services_ready"
            else:
                if not component.attached:
                    self._components.pop(id(component.instance), None)
                return

            if hook is not None:
                try:
                    await hook()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    import logging

                    logging.getLogger("astrbot").exception(
                        "Plugin service hook %s failed for %s",
                        hook_name,
                        component.owner.plugin_id,
                    )

    async def _drain_components(
        self,
        tasks: Collection[asyncio.Task[None]],
    ) -> None:
        current = asyncio.current_task()
        pending = [task for task in tasks if task is not current]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    async def require(
        self,
        plugin_id: str,
        service_id: str,
        *,
        timeout: float = 5,
    ) -> _ServiceHandle:
        if not math.isfinite(timeout) or timeout < 0:
            raise ValueError("Service timeout must be finite and non-negative")
        qualified_id = f"{plugin_id}:{service_id}"
        unavailable = f"Plugin service {qualified_id!r} is unavailable"
        try:
            async with asyncio.timeout(timeout):
                while True:
                    if handle := self._services.get(qualified_id):
                        return handle
                    if self._scope.get() is not None:
                        raise ServiceUnavailableError(
                            f"{unavailable} during a lifecycle callback"
                        )
                    if timeout == 0:
                        raise ServiceUnavailableError(unavailable)
                    await self._changed.wait()
        except TimeoutError as exc:
            raise ServiceUnavailableError(
                f"{unavailable} after {timeout:g} seconds"
            ) from exc

    def probe(self, plugin_id: str, service_id: str) -> bool:
        return f"{plugin_id}:{service_id}" in self._services
