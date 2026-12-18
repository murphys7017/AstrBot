from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class InteractionRouteMode(str, Enum):
    """Execution scheduling mode; Personal remains the visible output owner."""

    SILENT = "silent"
    PERSONA = "persona"
    HYBRID = "hybrid"  # Personal dialogue alongside a delegated Core task.


class PersonalResponseAction(str, Enum):
    """Whether Personal contributes a visible response to this turn."""

    REPLY = "reply"
    SILENT = "silent"


class CoreRouterAction(str, Enum):
    ROUTE_TO_CORE = "route_to_core"
    PERSONAL_ONLY = "personal_only"


class CoreRouterReason(str, Enum):
    CONVERSATION = "conversation"
    DIRECT_ANSWER = "direct_answer"
    EXTERNAL_INFORMATION = "external_information"
    EXTERNAL_ACTION = "external_action"
    WORKSPACE_OPERATION = "workspace_operation"
    COMPLEX_COMPUTATION = "complex_computation"
    CONTINUED_TASK = "continued_task"
    CLARIFICATION = "clarification"


_CORE_ROUTER_REASONS = {
    CoreRouterAction.ROUTE_TO_CORE: frozenset(
        {
            CoreRouterReason.EXTERNAL_INFORMATION,
            CoreRouterReason.EXTERNAL_ACTION,
            CoreRouterReason.WORKSPACE_OPERATION,
            CoreRouterReason.COMPLEX_COMPUTATION,
            CoreRouterReason.CONTINUED_TASK,
        }
    ),
    CoreRouterAction.PERSONAL_ONLY: frozenset(
        {
            CoreRouterReason.CONVERSATION,
            CoreRouterReason.DIRECT_ANSWER,
            CoreRouterReason.CLARIFICATION,
        }
    ),
}


@dataclass(frozen=True, slots=True)
class CoreRouterDecision:
    action: CoreRouterAction
    reason_code: CoreRouterReason

    @property
    def should_route_to_core(self) -> bool:
        return self.action is CoreRouterAction.ROUTE_TO_CORE

    @classmethod
    def from_mapping(cls, payload: object) -> CoreRouterDecision | None:
        if not isinstance(payload, dict) or set(payload) != {
            "action",
            "reason_code",
        }:
            return None
        try:
            action = CoreRouterAction(str(payload["action"]).strip().lower())
            reason_code = CoreRouterReason(
                str(payload["reason_code"]).strip().lower()
            )
        except (TypeError, ValueError):
            return None
        if reason_code not in _CORE_ROUTER_REASONS[action]:
            return None
        return cls(action=action, reason_code=reason_code)

    def to_dict(self) -> dict[str, str]:
        return {
            "action": self.action.value,
            "reason_code": self.reason_code.value,
        }


@dataclass(slots=True)
class CoreTaskSpec:
    task_intent: str = "general"
    task_summary: str = ""
    execution_prompt: str = ""
    suggested_capabilities: list[str] = field(default_factory=list)
    requires_visual_understanding: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_intent": self.task_intent,
            "task_summary": self.task_summary,
            "execution_prompt": self.execution_prompt,
            "suggested_capabilities": list(self.suggested_capabilities),
            "requires_visual_understanding": self.requires_visual_understanding,
            "metadata": dict(self.metadata),
        }

    def requires_direct_web_research(self) -> bool:
        """Whether this turn must use in-turn research instead of a handoff.

        Capability labels are advisory. The execution boundary also recognizes
        an unambiguous web-research task description so the handoff policy does
        not depend on a second model deciding which label to emit.
        """
        normalized_capabilities = {
            item.strip().lower().replace("-", "_").replace(" ", "_")
            for item in self.suggested_capabilities
        }
        if normalized_capabilities & {
            "web_research",
            "web_search",
            "online_research",
            "internet_research",
            "internet_search",
            "联网搜索",
            "网络搜索",
            "网上搜索",
            "联网检索",
            "网络检索",
            "网上检索",
        }:
            return True

        task_text = " ".join(
            (self.task_intent, self.task_summary, self.execution_prompt)
        ).lower()
        has_web_scope = any(
            marker in task_text
            for marker in (
                "联网",
                "网络",
                "网上",
                "互联网",
                "网站",
                "web",
                "online",
                "internet",
            )
        )
        has_research_action = any(
            marker in task_text
            for marker in ("搜索", "检索", "查询", "search", "research", "lookup")
        )
        return has_web_scope and has_research_action


@dataclass(slots=True)
class InteractionRouteDecision:
    route_mode: InteractionRouteMode = InteractionRouteMode.HYBRID
    reason: str = "fast_route"

    @classmethod
    def from_core_router_decision(
        cls,
        decision: CoreRouterDecision,
    ) -> InteractionRouteDecision:
        """Map Router's task admission to scheduling, not output ownership."""
        route_mode = (
            InteractionRouteMode.HYBRID
            if decision.should_route_to_core
            else InteractionRouteMode.PERSONA
        )
        return cls(
            route_mode=route_mode,
            reason=f"core_router:{decision.reason_code.value}",
        )

    @classmethod
    def from_mapping(cls, payload: object) -> InteractionRouteDecision | None:
        if not isinstance(payload, dict):
            return None
        raw_mode = str(payload.get("mode", "") or payload.get("route_mode", ""))
        if raw_mode not in {
            InteractionRouteMode.SILENT.value,
            InteractionRouteMode.PERSONA.value,
            InteractionRouteMode.HYBRID.value,
        }:
            return None
        try:
            route_mode = InteractionRouteMode(raw_mode)
        except ValueError:
            return None
        return cls(route_mode=route_mode)

    def to_dict(self) -> dict[str, str]:
        return {
            "route_mode": self.route_mode.value,
            "reason": self.reason,
        }


@dataclass(slots=True)
class InteractionAgentConfig:
    enabled: bool = True
    turn_timeout: float = 120.0
    personal_runtime_follow_up_mode: str = "steer"
    parallel_plugin_runtime_enabled: bool = False
    plugin_parallel_window_seconds: float = 3.0
    persona_plugin_context_mode: str = "wait_complete"
    expression_provider_id: str = ""
    expression_output_format: str = "json"
    expression_output_mode: str = "prompt_only"
    persona_segment_stream_enabled: bool = False
    expression_temperature: float = 0.6
    expression_timeout: float = 8.0
    personal_policy_enabled: bool = False
    personal_policy_provider_id: str = ""
    personal_policy_temperature: float = 0.1
    personal_policy_timeout: float = 8.0
    personal_policy_daily_call_limit: int = 200
    personal_runtime_muted: bool = False
    personal_runtime_quiet_hours_enabled: bool = False
    personal_runtime_quiet_hours_start: int = 23
    personal_runtime_quiet_hours_end: int = 8
    personal_runtime_timezone: str | None = None
    personal_runtime_reply_cooldown_seconds: float = 1800.0
    personal_runtime_no_action_cooldown_seconds: float = 300.0
    personal_runtime_daily_proactive_output_limit: int = 6
    personal_runtime_direct_continuation_seconds: float = 10.0
    personal_runtime_conversation_continuation_seconds: float = 120.0
    personal_conversation_activity_enabled: bool = False
    memory_window_size: int = 8
    persona_history_window_size: int = 100
    router_history_window_size: int = 6
    router_history_max_tokens: int = 1200
    personal_policy_history_window_size: int = 6
    personal_policy_history_max_tokens: int = 3000
    core_execution_history_window_size: int = 12
    core_execution_history_max_tokens: int = 6000
    core_execution_ledger_record_limit: int = 4
    core_execution_ledger_max_tokens: int = 6000
    stream_observation_min_chars: int = 200
    stream_interjection_enabled: bool = True
    stream_interjection_max_per_turn: int = 1
    tool_stage_observation_delay_seconds: float = 8.0
    contributor_timeout: float = 1.0
    #: Shared upper bound for the whole plugin enrichment group. One cap for all
    #: Prompt Extension collectors, not a per-plugin timeout; it can only shorten
    #: the turn's own deadline budget.
    plugin_enrichment_timeout: float = 3.0
    router_provider_id: str = ""
    router_temperature: float = 0.1
    router_timeout: float = 8.0


@dataclass(slots=True)
class InteractionPromptBuildConfig:
    provider_settings: dict[str, Any] = field(default_factory=dict)
    timezone: str | None = None
    provider_wake_prefix: str = ""
    file_extract_enabled: bool = False
    file_extract_msh_api_key: str = ""
    max_quoted_fallback_images: int = 20
    prompt_pipeline_strict_mode: bool = True
    contributor_timeout: float = 1.0
    plugin_enrichment_timeout: float = 3.0
    router_history_window_size: int = 6
    router_history_max_tokens: int = 1200
    personal_policy_history_window_size: int = 6
    personal_policy_history_max_tokens: int = 3000
    core_execution_history_window_size: int = 12
    core_execution_history_max_tokens: int = 6000
    core_execution_ledger_record_limit: int = 4
    core_execution_ledger_max_tokens: int = 6000
