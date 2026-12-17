from __future__ import annotations

from collections.abc import AsyncGenerator, Mapping
from typing import TYPE_CHECKING

from astrbot.core import logger
from astrbot.core.config.execution import resolve_agent_runner_configuration
from astrbot.core.config.wake_prefix import resolve_provider_wake_prefix
from astrbot.core.interaction.turn_state import get_interaction_turn_runtime_config
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.star.session_llm_manager import SessionServiceManager

from ...context import PipelineContext
from ...stage import Stage
from .agent_sub_stages.internal import InternalAgentSubStage

if TYPE_CHECKING:
    from .agent_sub_stages.third_party import ThirdPartyAgentSubStage


class AgentRequestSubStage(Stage):
    async def initialize(self, ctx: PipelineContext) -> None:
        self.ctx = ctx
        self.internal_agent_sub_stage = InternalAgentSubStage()
        await self.internal_agent_sub_stage.initialize(ctx)
        self.third_party_agent_sub_stage: ThirdPartyAgentSubStage | None = None

    async def process(self, event: AstrMessageEvent) -> AsyncGenerator[None, None]:
        runtime_config = get_interaction_turn_runtime_config(event)
        if not isinstance(runtime_config, Mapping):
            runtime_config = self.ctx.astrbot_config
        provider_settings = runtime_config.get("provider_settings", {})
        if not isinstance(provider_settings, Mapping) or not provider_settings.get(
            "enable", False
        ):
            logger.debug(
                "This pipeline does not enable AI capability, skip processing."
            )
            return

        if not await SessionServiceManager.should_process_llm_request(event):
            logger.debug(
                f"The session {event.unified_msg_origin} has disabled AI capability, skipping processing."
            )
            return

        runner_type = resolve_agent_runner_configuration(runtime_config).mode
        agent_sub_stage = (
            self.internal_agent_sub_stage
            if runner_type == "local"
            else await self._get_third_party_sub_stage()
        )
        provider_wake_prefix = resolve_provider_wake_prefix(runtime_config)
        async for resp in agent_sub_stage.process(event, provider_wake_prefix):
            yield resp

    async def _get_third_party_sub_stage(self) -> ThirdPartyAgentSubStage:
        if self.third_party_agent_sub_stage is None:
            from .agent_sub_stages.third_party import ThirdPartyAgentSubStage

            self.third_party_agent_sub_stage = ThirdPartyAgentSubStage()
            await self.third_party_agent_sub_stage.initialize(self.ctx)
        return self.third_party_agent_sub_stage
