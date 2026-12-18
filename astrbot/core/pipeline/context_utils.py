import inspect
import traceback
import typing as T
from contextlib import aclosing, closing

from astrbot import logger
from astrbot.core.message.message_event_result import CommandResult, MessageEventResult
from astrbot.core.persona_stream_policy import persona_stream_hook_allowed
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.plugin_admission import (
    CapabilityKind,
    build_plugin_admission_snapshot,
    capability_allowed,
    capability_kind_for_event_type,
)
from astrbot.core.plugin_runtime import (
    plugin_owner_module_path,
    plugin_supports_runtime_target,
)
from astrbot.core.star.context import plugin_owner_scope
from astrbot.core.star.star import star_map
from astrbot.core.star.star_handler import EventType, star_handlers_registry

_PLUGIN_EXECUTION_RUNTIME_EXTRA_KEY = "_plugin_execution_runtime"
_REQUEST_PROMPT_MUTATION_FIELDS = (
    "prompt",
    "contexts",
    "system_prompt",
    "extra_user_content_parts",
)


def _snapshot_request_prompt_mutation_fields(request: object) -> dict[str, T.Any]:
    snapshot: dict[str, T.Any] = {}
    for field_name in _REQUEST_PROMPT_MUTATION_FIELDS:
        if not hasattr(request, field_name):
            continue
        value = getattr(request, field_name)
        snapshot[field_name] = list(value) if isinstance(value, list) else value
    return snapshot


async def call_handler(
    event: AstrMessageEvent,
    handler: T.Callable[
        ...,
        T.Awaitable[T.Any]
        | T.AsyncGenerator[T.Any, None]
        | T.Generator[T.Any, None, None],
    ],
    *args,
    **kwargs,
) -> T.AsyncGenerator[T.Any, None]:
    """执行事件处理函数并处理其返回结果

    该方法负责调用处理函数并处理不同类型的返回值。它支持两种类型的处理函数:
    1. 异步生成器: 实现洋葱模型，每次 yield 都会将控制权交回上层
    2. 协程: 执行一次并处理返回值

    Args:
        event (AstrMessageEvent): 事件对象
        handler (Awaitable): 事件处理函数

    Returns:
        AsyncGenerator[None, None]: 异步生成器，用于在管道中传递控制流

    """
    ready_to_call = None  # 一个协程、异步生成器或者同步生成器

    trace_ = None

    try:
        ready_to_call = handler(event, *args, **kwargs)
    except TypeError:
        logger.error("处理函数参数不匹配，请检查 handler 的定义。", exc_info=True)

    if not ready_to_call:
        return

    if inspect.isasyncgen(ready_to_call):
        _has_yielded = False
        try:
            async with aclosing(ready_to_call):
                async for ret in ready_to_call:
                    # 这里逐步执行异步生成器, 对于每个 yield 返回的 ret, 执行下面的代码
                    # 返回值只能是 MessageEventResult 或者 None（无返回值）
                    _has_yielded = True
                    if isinstance(ret, MessageEventResult | CommandResult):
                        # 如果返回值是 MessageEventResult, 设置结果并继续
                        event.set_result(ret)
                        yield
                    else:
                        # 如果返回值是 None, 则不设置结果并继续
                        # 继续执行后续阶段
                        yield ret
            if not _has_yielded:
                # 如果这个异步生成器没有执行到 yield 分支
                yield
        except Exception as e:
            logger.error(f"Previous Error: {trace_}")
            raise e
    elif inspect.isgenerator(ready_to_call):
        _has_yielded = False
        try:
            with closing(ready_to_call):
                for ret in ready_to_call:
                    _has_yielded = True
                    if isinstance(ret, MessageEventResult | CommandResult):
                        event.set_result(ret)
                        yield
                    else:
                        yield ret
            if not _has_yielded:
                yield
        except Exception:
            logger.error("同步生成器 handler 执行失败", exc_info=True)
            raise
    elif inspect.iscoroutine(ready_to_call):
        # 如果只是一个协程, 直接执行
        ret = await ready_to_call
        if isinstance(ret, MessageEventResult | CommandResult):
            event.set_result(ret)
            yield
        else:
            yield ret


async def call_event_hook(
    event: AstrMessageEvent,
    hook_type: EventType,
    *args,
    execution_surface: str | None = None,
    plugin_execution_runtime: T.Any = None,
    _request_mutation_observer: T.Callable[
        [T.Any, dict[str, T.Any], dict[str, T.Any]], None
    ]
    | None = None,
    **kwargs,
) -> bool:
    """调用事件钩子函数

    Returns:
        bool: 如果事件被终止，返回 True
    #

    """
    kind = capability_kind_for_event_type(hook_type)
    if kind is not CapabilityKind.MANAGEMENT_HOOK:
        await build_plugin_admission_snapshot(event=event)
    handlers = star_handlers_registry.get_handlers_by_event_type(
        hook_type,
        only_activated=kind is CapabilityKind.MANAGEMENT_HOOK,
        plugins_name=None,
    )
    runtime = plugin_execution_runtime
    if runtime is None:
        get_extra = getattr(event, "get_extra", None)
        if callable(get_extra):
            runtime = get_extra(_PLUGIN_EXECUTION_RUNTIME_EXTRA_KEY, None)
    for handler in handlers:
        if execution_surface is None and not capability_allowed(
            event,
            kind=kind,
            owner_module_path=handler.handler_module_path,
            item_name=handler.handler_name,
        ):
            continue
        if execution_surface is not None and not plugin_supports_runtime_target(
            event,
            handler.handler_module_path,
            execution_surface,
        ):
            continue
        if not persona_stream_hook_allowed(event, handler):
            continue
        owner_module_path = (
            plugin_owner_module_path(handler.handler_module_path)
            or handler.handler_module_path
        )
        request = args[0] if hook_type is EventType.OnLLMRequestEvent and args else None
        request_before = (
            _snapshot_request_prompt_mutation_fields(request)
            if _request_mutation_observer is not None and request is not None
            else None
        )
        handler_succeeded = False
        plugin = star_map.get(owner_module_path)
        plugin_name = (
            plugin.name if plugin is not None else handler.handler_module_path
        )
        try:
            assert inspect.iscoroutinefunction(handler.handler)
            logger.debug(
                f"hook({hook_type.name}) -> {plugin_name} - {handler.handler_name}",
            )

            def on_draining(_exc) -> None:
                logger.warning(
                    "DIAG plugin.hook_skipped: event=%s handler=%s "
                    "reason=module_draining module_path=%s",
                    hook_type.name,
                    handler.handler_name,
                    owner_module_path,
                )

            async def invoke_handler():
                with plugin_owner_scope(owner_module_path):
                    return await handler.handler(event, *args, **kwargs)

            if runtime is not None and owner_module_path:
                executed = await runtime.run_foreground_call(
                    (owner_module_path,),
                    invoke_handler,
                    on_draining=on_draining,
                )
                if not executed:
                    continue
            else:
                await invoke_handler()
            handler_succeeded = True
        except Exception:
            logger.error(
                traceback.format_exc(),
                extra={"plugin_name": plugin_name},
            )
        finally:
            if handler_succeeded and request_before is not None:
                try:
                    _request_mutation_observer(
                        handler,
                        request_before,
                        _snapshot_request_prompt_mutation_fields(request),
                    )
                except Exception:
                    logger.exception(
                        "Failed to observe OnLLMRequestEvent prompt mutation: "
                        "handler=%s",
                        handler.handler_name,
                    )

        if event.is_stopped():
            plugin = star_map.get(owner_module_path)
            plugin_name = (
                plugin.name if plugin is not None else handler.handler_module_path
            )
            logger.info(
                f"{plugin_name} - {handler.handler_name} 终止了事件传播。",
            )
            return True

    return event.is_stopped()
