from __future__ import annotations

import asyncio
from typing import Any

from astrbot import logger
from astrbot.core.deadline import TurnDeadlineExceeded
from astrbot.core.output_contract import CompiledOutputContract, OutputContract
from astrbot.core.prompt.render import (
    PromptRenderEngine,
    PromptRenderProfile,
    PromptTarget,
)
from astrbot.core.prompt.structured_json import extract_json_object
from astrbot.core.provider import Provider
from astrbot.core.provider.cache_diagnostics import log_prompt_cache_cohort
from astrbot.core.star.context import Context

from .context_builder import (
    build_prompt_render_provider_request,
    get_or_build_interaction_context_material,
)
from .prompt_support import (
    build_interaction_prompt_build_config,
    build_model_context_messages,
)
from .provider_resolution import resolve_interaction_chat_provider
from .turn_state import get_interaction_turn_deadline, get_interaction_turn_state
from .types import (
    CoreRouterAction,
    CoreRouterDecision,
    CoreRouterReason,
    InteractionAgentConfig,
)


class CoreRouterError(RuntimeError):
    def __init__(self, reason: str, message: str | None = None) -> None:
        self.reason = reason
        super().__init__(message or reason)


def build_core_router_system_prompt() -> str:
    return (
        "你是独立的 Core Router，默认返回 personal_only。"
        "Personal 同时负责自然对话和最终用户表达；Router 只提供结构化分流结果。\n"
        "只有当前用户明确要求完成一项任务，且达成该目标需要超出 Personal 的执行能力，"
        "才返回 route_to_core。例如修改工作区、运行程序、复杂计算、多步骤调查、"
        "明确指定的外部操作，或明确要求继续一个已有的 Core 任务。\n"
        "用当前材料回答、描述或解释已附图片、简单追问，"
        "以及 Personal 已授权的基础工具可以完成的单步核实，都返回 personal_only。"
        "附件摘要说明本轮已有的材料，仅要求看这些材料时不另行委派。"
        "例如，带截图问「你看我桌面上都有啥」「这张图是什么时候截的」都留给 Personal。"
        "如果用户明确要求检查工作区日志并定位故障，即使说「看看日志」也可委派。\n"
        "当前用户消息必须提供新的任务授权；历史上下文只用于理解指代、话题和已有任务续接，"
        "不能单独授权新的执行任务。"
        "单独的「看看」、随口提到某个工具、询问能不能做某件事，都不构成执行请求。"
        "基础工具的可用性不明时，先交给 Personal。"
        "任务目标、范围或是否需要 Core 不明确时，返回 personal_only，让 Personal 澄清。"
        "Core executor 已由当前 Profile 固定选择，Router 只返回 action 与 reason_code。"
    )


def build_core_router_prompt() -> str:
    return "判断当前请求是否需要 Core 执行，并返回对应的 action 和 reason_code。"


def build_core_router_output_contract() -> OutputContract:
    route_reasons = [
        reason.value
        for reason in (
            CoreRouterReason.EXTERNAL_INFORMATION,
            CoreRouterReason.EXTERNAL_ACTION,
            CoreRouterReason.WORKSPACE_OPERATION,
            CoreRouterReason.COMPLEX_COMPUTATION,
            CoreRouterReason.CONTINUED_TASK,
        )
    ]
    personal_reasons = [
        reason.value
        for reason in (
            CoreRouterReason.CONVERSATION,
            CoreRouterReason.DIRECT_ANSWER,
            CoreRouterReason.CLARIFICATION,
        )
    ]

    def branch(action: CoreRouterAction, reasons: list[str]) -> dict[str, Any]:
        return {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "action": {"type": "string", "enum": [action.value]},
                "reason_code": {"type": "string", "enum": reasons},
            },
            "required": ["action", "reason_code"],
        }

    return OutputContract(
        mode="json_object",
        strict=True,
        # Keep action/reason pairs coupled at the provider boundary. A flat
        # schema would admit combinations that the typed parser must reject.
        # ``anyOf`` is used instead of ``oneOf`` because some providers cannot
        # represent oneOf in their native JSON-schema dialect.
        schema={
            "anyOf": [
                branch(CoreRouterAction.ROUTE_TO_CORE, route_reasons),
                branch(CoreRouterAction.PERSONAL_ONLY, personal_reasons),
            ]
        },
        allow_text_fallback=True,
    )


def extract_core_router_decision(text: object) -> CoreRouterDecision:
    payload = text if isinstance(text, dict) else extract_json_object(text)
    decision = CoreRouterDecision.from_mapping(payload)
    if decision is None:
        raise CoreRouterError(
            "invalid_router_payload",
            "Core Router returned an invalid structured decision",
        )
    return decision


class CoreRouterAgent:
    """Classify whether the current request should enter Core execution."""

    async def route(
        self,
        event,
        plugin_context: Context,
        interaction_config: InteractionAgentConfig,
    ) -> CoreRouterDecision:
        provider, provider_id = await resolve_interaction_chat_provider(
            event,
            plugin_context,
            interaction_config.router_provider_id,
        )
        if not isinstance(provider, Provider):
            raise CoreRouterError(
                "provider_unavailable",
                f"provider unavailable: provider_id={provider_id}",
            )

        render_result = await self._prepare_render_result(
            event,
            plugin_context,
            interaction_config,
            provider,
        )
        contract = render_result.output_contract
        compiled = render_result.compiled_output_contract
        if not isinstance(contract, OutputContract) or not isinstance(
            compiled,
            CompiledOutputContract,
        ):
            raise CoreRouterError("unsupported_output_contract")

        deadline = get_interaction_turn_deadline(event)
        try:
            timeout_context = (
                deadline.enforce(
                    "core_router",
                    interaction_config.router_timeout,
                )
                if deadline is not None
                else asyncio.timeout(interaction_config.router_timeout)
            )
            async with timeout_context:
                response = await provider.text_chat(
                    prompt=render_result.request_prompt or "",
                    contexts=build_model_context_messages(
                        render_result.messages,
                        provider=provider,
                    ),
                    system_prompt=render_result.system_prompt or "",
                    temperature=interaction_config.router_temperature,
                    output_contract=contract,
                    compiled_output_contract=compiled,
                )
                log_prompt_cache_cohort(
                    provider,
                    response,
                    origin=str(
                        render_result.metadata.get("prompt_origin", "unknown")
                    ),
                    target=PromptTarget.CORE_ROUTER.value,
                    phase=str(
                        render_result.metadata.get(
                            "render_profile",
                            render_result.metadata.get(
                                "context_view", "interaction_core_router"
                            ),
                        )
                    ),
                    stream=False,
                )
        except TurnDeadlineExceeded:
            raise
        except TimeoutError:
            raise CoreRouterError("timeout") from None
        except Exception as exc:  # noqa: BLE001
            raise CoreRouterError("model_error", str(exc)) from exc

        decision = extract_core_router_decision(response.completion_text)
        logger.info(
            "Core Router parsed: turn_id=%s platform_id=%s session_id=%s "
            "action=%s reason_code=%s",
            str(event.get_extra("_turn_id", "") or ""),
            event.get_platform_id(),
            event.session_id,
            decision.action.value,
            decision.reason_code.value,
        )
        return decision

    async def _prepare_render_result(
        self,
        event,
        plugin_context: Context,
        interaction_config: InteractionAgentConfig,
        provider: Provider,
    ):
        build_config = build_interaction_prompt_build_config(plugin_context, event)
        turn_state = get_interaction_turn_state(event)
        if turn_state is not None:
            async with turn_state.lock:
                material = await get_or_build_interaction_context_material(
                    event=event,
                    plugin_context=plugin_context,
                    interaction_config=interaction_config,
                    build_config=build_config,
                )
        else:
            material = await get_or_build_interaction_context_material(
                event=event,
                plugin_context=plugin_context,
                interaction_config=interaction_config,
                build_config=build_config,
            )
        source_pack = material.prompt_context_pack
        if source_pack is None:
            raise CoreRouterError("interaction_context_unavailable")

        return PromptRenderEngine().render(
            source_pack,
            target=PromptTarget.CORE_ROUTER,
            event=event,
            plugin_context=plugin_context,
            config=build_config,
            provider_request=build_prompt_render_provider_request(event, provider),
            profile=PromptRenderProfile(
                name="interaction_core_router",
                system_prompt=build_core_router_system_prompt(),
                request_prompt=build_core_router_prompt(),
                output_contract=build_core_router_output_contract(),
                history_turns=build_config.router_history_window_size,
                history_max_estimated_tokens=build_config.router_history_max_tokens,
            ),
        )


__all__ = [
    "CoreRouterAgent",
    "CoreRouterError",
    "build_core_router_output_contract",
    "build_core_router_prompt",
    "build_core_router_system_prompt",
    "extract_core_router_decision",
]
