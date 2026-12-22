import asyncio
from collections.abc import AsyncGenerator
from contextlib import aclosing, nullcontext
from time import perf_counter

from astrbot.core import logger
from astrbot.core.interaction.plugin_commentary import (
    plugin_commentary_for,
    run_plugin_commentary,
)
from astrbot.core.interaction.turn_state import get_interaction_turn_runtime_config
from astrbot.core.platform import AstrMessageEvent
from astrbot.core.platform.astr_message_event import INTERACTION_ENABLED_EXTRA_KEY
from astrbot.core.utils.active_event_registry import active_event_registry

from .bootstrap import ensure_builtin_stages_registered
from .context import PipelineContext
from .runtime_config import (
    get_pipeline_turn_config_id,
    get_pipeline_turn_runtime_config,
)
from .stage import registered_stages
from .stage_order import STAGES_ORDER

_VISIBLE_TURN_CLOSE_TIMEOUT = 2.0


class PipelineScheduler:
    """管道调度器，负责调度各个阶段的执行"""

    def __init__(self, context: PipelineContext) -> None:
        ensure_builtin_stages_registered()
        registered_stages.sort(
            key=lambda x: STAGES_ORDER.index(x.__name__),
        )  # 按照顺序排序
        self.ctx = context  # 上下文对象
        self.stages = []  # 存储阶段实例

    async def initialize(self) -> None:
        """初始化管道调度器时, 初始化所有阶段"""
        for stage_cls in registered_stages:
            stage_instance = stage_cls()  # 创建实例
            await stage_instance.initialize(self.ctx)
            self.stages.append(stage_instance)

    def _activate_personal_turn(self, event: AstrMessageEvent):
        manager = getattr(self.ctx, "personal_runtime_manager", None)
        activate = getattr(manager, "activate_event_turn", None)
        return activate(event) if callable(activate) else nullcontext()

    @staticmethod
    def _log_stopped_event(event: AstrMessageEvent, stage_name: str) -> None:
        if event.get_extra(INTERACTION_ENABLED_EXTRA_KEY):
            logger.debug(
                "当前交互轮已完成，跳过剩余 Pipeline 阶段。stage=%s",
                stage_name,
            )
            return
        logger.debug("阶段 %s 已终止事件传播。", stage_name)

    async def _process_stages(self, event: AstrMessageEvent, from_stage=0) -> None:
        """依次执行各个阶段

        Args:
            event (AstrMessageEvent): 事件对象
            from_stage (int): 从第几个阶段开始执行, 默认从0开始

        """
        for i in range(from_stage, len(self.stages)):
            stage = self.stages[i]  # 获取当前要执行的阶段
            # logger.debug(f"执行阶段 {stage.__class__.__name__}")
            coroutine = stage.process(
                event,
            )  # 调用阶段的process方法, 返回协程或者异步生成器

            if isinstance(coroutine, AsyncGenerator):
                # 如果返回的是异步生成器, 实现洋葱模型的核心
                async with aclosing(coroutine):
                    async for _ in coroutine:
                        # 此处是前置处理完成后的暂停点(yield), 下面开始执行后续阶段
                        if event.is_stopped():
                            self._log_stopped_event(event, stage.__class__.__name__)
                            break

                        # 递归调用, 处理所有后续阶段
                        with self._activate_personal_turn(event):
                            await self._process_stages(event, i + 1)

                        # 此处是后续所有阶段处理完毕后返回的点, 执行后置处理
                        if event.is_stopped():
                            self._log_stopped_event(event, stage.__class__.__name__)
                            break
            else:
                # 如果返回的是普通协程(不含yield的async函数), 则不进入下一层(基线条件)
                # 简单地等待它执行完成, 然后继续执行下一个阶段
                await coroutine

                if event.is_stopped():
                    self._log_stopped_event(event, stage.__class__.__name__)
                    break

    async def execute(self, event: AstrMessageEvent) -> None:
        """执行 pipeline

        Args:
            event (AstrMessageEvent): 事件对象

        """
        # EventBus freezes a selected configuration before Pipeline dispatch.
        # Preserve its compatibility projections for consumers still reading
        # event extras; direct legacy scheduler callers retain the old fallback.
        if get_interaction_turn_runtime_config(event) is None:
            event.set_extra("_astrbot_config", self.ctx.astrbot_config)
            event.set_extra("_astrbot_config_id", self.ctx.astrbot_config_id)
        if self.ctx.plugin_execution_runtime is not None:
            event.set_extra(
                "_plugin_execution_runtime",
                self.ctx.plugin_execution_runtime,
            )
        pipeline_started_at = perf_counter()
        completed = False
        active_event_registry.register(event)
        try:
            if (commentary := plugin_commentary_for(event)) is not None:
                await run_plugin_commentary(
                    commentary,
                    self.ctx,
                    config_id=get_pipeline_turn_config_id(event, self.ctx.astrbot_config_id),
                    runtime_config=get_pipeline_turn_runtime_config(event, self.ctx.astrbot_config),
                )
                completed = True
                return
            await self._process_stages(event)

            if event.requires_visible_turn_completion() and not event.get_extra(
                "_visible_turn_completion_sent", False
            ):
                await event.complete_visible_turn()

            logger.debug("pipeline 执行完毕。")
            completed = True
        finally:
            if (
                event.requires_visible_turn_completion()
                and not event.get_extra("_visible_turn_completion_sent", False)
            ):
                try:
                    async with asyncio.timeout(_VISIBLE_TURN_CLOSE_TIMEOUT):
                        await asyncio.shield(event.complete_visible_turn())
                except TimeoutError:
                    logger.warning(
                        "Timed out while closing visible turn for %s.",
                        event.unified_msg_origin,
                    )
                except Exception:
                    logger.exception(
                        "Failed to close visible turn for %s.",
                        event.unified_msg_origin,
                    )
            pipeline_duration_ms = (perf_counter() - pipeline_started_at) * 1000
            event.cleanup_temporary_local_files()
            active_event_registry.unregister(event)
            trace = getattr(event, "trace", None)
            record_trace = getattr(trace, "record", None)
            if callable(record_trace):
                event_elapsed_ms = None
                elapsed_ms = getattr(trace, "elapsed_ms", None)
                if callable(elapsed_ms):
                    try:
                        elapsed_value = elapsed_ms()
                        if isinstance(elapsed_value, (int, float)):
                            event_elapsed_ms = round(elapsed_value, 3)
                    except (TypeError, ValueError):
                        pass
                record_trace(
                    "pipeline_complete",
                    status="completed" if completed else "failed",
                    pipeline_duration_ms=round(pipeline_duration_ms, 3),
                    event_elapsed_ms=event_elapsed_ms,
                )
