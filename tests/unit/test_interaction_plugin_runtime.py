import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from astrbot.core.agent.handoff import HandoffTool
from astrbot.core.agent.tool import FunctionTool, ToolSet
from astrbot.core.astr_main_agent import MainAgentBuildConfig
from astrbot.core.capabilities import (
    CAPABILITY_REASON_EXECUTION_POLICY,
    CAPABILITY_REASON_PLUGIN_NOT_SELECTED,
    CAPABILITY_REASON_SUBAGENT_CORE_ONLY,
    CapabilityResolver,
    CapabilitySnapshot,
)
from astrbot.core.interaction.config import (
    is_middleware_enabled,
    load_interaction_agent_config,
)
from astrbot.core.interaction.contributors import (
    InteractionResultContribution,
    merge_result_contributions,
)
from astrbot.core.interaction.effects import PersonaEffectCall
from astrbot.core.interaction.expression_agent import (
    PersonaExpressionResult,
    PersonaExpressionSegment,
)
from astrbot.core.interaction.middleware import InteractionMiddleware
from astrbot.core.interaction.output_adapter import InteractionEventOutputAdapter
from astrbot.core.interaction.output_controller import InteractionOutputController
from astrbot.core.interaction.output_modes import OUTPUT_ORIGIN_EXTRA_KEY, OutputOrigin
from astrbot.core.interaction.turn_state import (
    InteractionSpeculativePersonaStatus,
    InteractionTurnStatus,
    append_interaction_turn_assistant_artifacts,
    ensure_interaction_turn_state,
    get_interaction_turn_assistant_artifacts,
    get_interaction_turn_config,
    get_interaction_turn_delivery_receipts,
    get_interaction_turn_immediate_persona_state,
    get_interaction_turn_immediate_reply,
    get_interaction_turn_runtime_config,
    get_interaction_turn_state,
    get_interaction_turn_visible_message_fingerprints,
    get_interaction_turn_visible_outputs,
    is_interaction_turn_emitting_immediate_reply,
    is_interaction_turn_pipeline_output_suppressed,
    is_interaction_turn_pipeline_route_handled,
    mark_interaction_turn_pipeline_route_handled,
    reserve_interaction_turn_final_output,
    set_interaction_turn_config,
    set_interaction_turn_emitting_immediate_reply,
    set_interaction_turn_immediate_persona_state,
    set_interaction_turn_immediate_reply,
    set_interaction_turn_pipeline_output_suppressed,
    set_interaction_turn_plugin_output_transaction,
    set_interaction_turn_runtime_config,
    transition_interaction_turn_status,
)
from astrbot.core.interaction.types import (
    InteractionRouteDecision,
    InteractionRouteMode,
    PersonalResponseAction,
)
from astrbot.core.message.components import Image, Plain, Record
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.pipeline.context_utils import call_event_hook
from astrbot.core.pipeline.process_stage.method.agent_sub_stages.internal import (
    InternalAgentSubStage,
)
from astrbot.core.pipeline.process_stage.stage import ProcessStage
from astrbot.core.pipeline.respond.stage import RespondStage
from astrbot.core.platform.message_type import MessageType
from astrbot.core.plugin_runtime import (
    PLUGIN_RUNTIME_TARGET_CORE,
    PLUGIN_RUNTIME_TARGET_PERSONAL_EXPRESSION,
    plugin_owner_module_path,
    tool_supports_runtime_target,
)
from astrbot.core.star.base import Star
from astrbot.core.star.star import StarMetadata, star_map, star_registry
from astrbot.core.star.star_handler import EventType, star_handlers_registry


def test_result_contribution_preserves_positional_priority_argument():
    contribution = InteractionResultContribution("plugin", {}, [], None, {}, 7)

    assert contribution.priority == 7
    assert contribution.post_materialization == []


def test_result_contribution_merges_post_materialization_timeout_requests():
    merged = merge_result_contributions(
        [
            InteractionResultContribution(
                plugin_id="first",
                post_materialization_timeout_seconds=12,
            ),
            InteractionResultContribution(
                plugin_id="second",
                post_materialization_timeout_seconds=18,
            ),
            InteractionResultContribution(
                plugin_id="invalid",
                post_materialization_timeout_seconds=float("inf"),
            ),
            InteractionResultContribution(
                plugin_id="boolean",
                post_materialization_timeout_seconds=True,
            ),
        ]
    )

    assert merged.post_materialization_timeout_seconds == 18
    bounded = merge_result_contributions(
        [
            InteractionResultContribution(
                plugin_id="large",
                post_materialization_timeout_seconds=10**1000,
            )
        ]
    )
    assert bounded.post_materialization_timeout_seconds == 30.0


@pytest.mark.asyncio
async def test_post_materialization_contribution_merges_materialized_output():
    event = SimpleNamespace(get_extra=lambda key, default=None: "turn-1")
    controller = object.__new__(InteractionOutputController)
    controller.plugin_context = object()
    controller._get_interaction_config = lambda _event: SimpleNamespace(
        contributor_timeout=1.0
    )
    observed = []

    async def finalize(_event, _plugin_context, **kwargs):
        observed.append(kwargs)
        return InteractionResultContribution(
            plugin_id="persona-output-test",
            platform_extras={"tts_result": "ready"},
            client_objects=[{"type": "persona-audio", "state": "ready"}],
            metadata={"materialized": True},
        )

    contribution = InteractionResultContribution(
        plugin_id="persona-output-test",
        post_materialization=[finalize],
    )
    platform_extras = {"metadata": {"existing": True}}

    await controller._apply_post_materialization_contributions(
        event,
        contribution,
        platform_extras,
        phase="final",
        parent_message_id="message-1",
        persona_result_id="persona-result-1",
        materialization={"tts": [{"status": "succeeded"}]},
    )

    assert observed == [
        {
            "turn_id": "turn-1",
            "phase": "final",
            "parent_message_id": "message-1",
            "persona_result_id": "persona-result-1",
            "materialization": {"tts": [{"status": "succeeded"}]},
        }
    ]
    assert platform_extras["tts_result"] == "ready"
    assert platform_extras["client_objects"] == [
        {"type": "persona-audio", "state": "ready"}
    ]
    assert platform_extras["metadata"] == {
        "existing": True,
        "materialized": True,
    }


@pytest.mark.asyncio
async def test_post_materialization_callbacks_receive_isolated_materialization():
    event = SimpleNamespace(get_extra=lambda key, default=None: "turn-1")
    controller = object.__new__(InteractionOutputController)
    controller.plugin_context = object()
    controller._get_interaction_config = lambda _event: SimpleNamespace(
        contributor_timeout=1.0
    )
    materialization = {"tts": [{"status": "succeeded"}]}
    second_callback_materialization = None

    async def mutate_materialization(_event, _plugin_context, **kwargs):
        kwargs["materialization"]["tts"][0]["status"] = "modified"

    async def observe_materialization(_event, _plugin_context, **kwargs):
        nonlocal second_callback_materialization
        second_callback_materialization = kwargs["materialization"]

    contribution = InteractionResultContribution(
        plugin_id="persona-output-test",
        post_materialization=[
            mutate_materialization,
            observe_materialization,
        ],
    )

    await controller._apply_post_materialization_contributions(
        event,
        contribution,
        {},
        phase="final",
        parent_message_id="message-1",
        persona_result_id="persona-result-1",
        materialization=materialization,
    )

    assert materialization == {"tts": [{"status": "succeeded"}]}
    assert second_callback_materialization == {
        "tts": [{"status": "succeeded"}]
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("contributor_timeout", "requested_timeout"),
    [(0.001, 0.25), (0.1, 0.001)],
)
async def test_post_materialization_uses_larger_timeout(
    contributor_timeout,
    requested_timeout,
):
    event = SimpleNamespace(get_extra=lambda key, default=None: "turn-1")
    controller = object.__new__(InteractionOutputController)
    controller.plugin_context = object()
    controller._get_interaction_config = lambda _event: SimpleNamespace(
        contributor_timeout=contributor_timeout
    )
    callback_completed = False

    async def finalize(_event, _plugin_context, **_kwargs):
        nonlocal callback_completed
        await asyncio.sleep(0.02)
        callback_completed = True
        return InteractionResultContribution(
            plugin_id="persona-output-test",
            platform_extras={"callback_completed": True},
        )

    contribution = InteractionResultContribution(
        plugin_id="persona-output-test",
        post_materialization=[finalize],
        post_materialization_timeout_seconds=requested_timeout,
    )
    platform_extras = {}

    await controller._apply_post_materialization_contributions(
        event,
        contribution,
        platform_extras,
        phase="final",
        parent_message_id="message-1",
        persona_result_id="persona-result-1",
        materialization={},
    )

    assert callback_completed is True
    assert platform_extras["callback_completed"] is True


def test_personal_runtime_is_enabled_by_default_but_respects_explicit_disable():
    assert is_middleware_enabled({}) is True
    default_config = load_interaction_agent_config({})
    assert default_config.enabled is True
    assert default_config.persona_history_window_size == 300
    assert default_config.router_provider_id == ""
    assert default_config.router_temperature == 0.1
    assert default_config.router_timeout == 8.0
    assert default_config.parallel_plugin_runtime_enabled is False
    assert default_config.plugin_parallel_window_seconds == 3.0
    assert default_config.persona_plugin_context_mode == "wait_complete"
    assert default_config.expression_output_format == "json"
    assert default_config.expression_output_mode == "prompt_only"
    assert (
        load_interaction_agent_config(
            {
                "interaction_middleware": {
                    "persona_plugin_context_mode": "best_effort"
                }
            }
        ).persona_plugin_context_mode
        == "best_effort"
    )
    assert is_middleware_enabled({"interaction_middleware": {"enabled": False}}) is False


def test_personal_runtime_follow_up_mode_defaults_and_validation():
    assert (
        load_interaction_agent_config({}).personal_runtime_follow_up_mode == "steer"
    )
    assert (
        load_interaction_agent_config(
            {
                "interaction_middleware": {
                    "personal_runtime_follow_up_mode": "queue"
                }
            }
        ).personal_runtime_follow_up_mode
        == "queue"
    )
    assert (
        load_interaction_agent_config(
            {
                "interaction_middleware": {
                    "personal_runtime_follow_up_mode": "invalid"
                }
            }
        ).personal_runtime_follow_up_mode
        == "steer"
    )


def test_router_model_settings_are_loaded():
    config = load_interaction_agent_config(
        {
            "interaction_middleware": {
                "expression_provider_id": "persona",
                "router_provider_id": "router",
                "router_temperature": 0.0,
                "router_timeout": 2,
            }
        }
    )

    assert config.router_provider_id == "router"
    assert config.router_temperature == 0.0
    assert config.router_timeout == 2.0


def test_runtime_timezone_applies_without_quiet_hours():
    from astrbot.core.interaction.personal_gate import ObservationGateSettings

    config = load_interaction_agent_config(
        {
            "timezone": "UTC",
            "interaction_middleware": {"personal_runtime_quiet_hours_enabled": False},
        }
    )
    assert config.personal_runtime_timezone == "UTC"
    settings = ObservationGateSettings(timezone_name=config.personal_runtime_timezone)
    assert settings.local_datetime(0).isoformat() == "1970-01-01T00:00:00+00:00"


def test_expression_output_mode_is_only_native_for_json():
    config = load_interaction_agent_config(
        {
            "interaction_middleware": {
                "expression_output_format": "xml",
                "expression_output_mode": "provider_native_json_schema",
            }
        }
    )
    assert config.expression_output_format == "xml"
    assert config.expression_output_mode == "prompt_only"


def test_tool_stage_observer_classifies_research_tools_without_user_arguments():
    tool = FunctionTool(
        name="web_search",
        description="Search current web sources.",
        parameters={"type": "object", "properties": {}},
    )

    assert InteractionOutputController._describe_tool_stage(tool, {"query": ""}) == "资料检索"
    assert (
        InteractionOutputController._describe_tool_stage(
            FunctionTool(
                name="send_message_to_user",
                description="Send a visible message.",
                parameters={"type": "object", "properties": {}},
            ),
            None,
        )
        is None
    )


def test_plugin_owner_module_path_normalizes_handler_submodule_for_draining(
    monkeypatch,
):
    plugin_module = "data.plugins.lifecycle_plugin.main"
    monkeypatch.setitem(
        star_map,
        plugin_module,
        StarMetadata(
            name="lifecycle",
            module_path=plugin_module,
            root_dir_name="lifecycle_plugin",
        ),
    )

    assert (
        plugin_owner_module_path("data.plugins.lifecycle_plugin.services.handlers")
        == plugin_module
    )
    assert plugin_owner_module_path("astrbot.core.builtin") is None


@pytest.mark.asyncio
async def test_tool_stage_observer_coalesces_same_stage_within_one_turn():
    class Event:
        def __init__(self):
            self._extras = {}

        def get_extra(self, key, default=None):
            return self._extras.get(key, default)

        def set_extra(self, key, value):
            self._extras[key] = value

        def get_platform_id(self):
            return "test"

        def is_stopped(self):
            return False

    event = Event()
    turn_state = ensure_interaction_turn_state(event)
    controller = InteractionOutputController()
    controller._observe_tool_stage = AsyncMock(return_value=True)
    first_tool = FunctionTool(
        name="web_search",
        description="Search current web sources.",
        parameters={"type": "object", "properties": {}},
    )
    second_tool = FunctionTool(
        name="web_search",
        description="Search current web sources.",
        parameters={"type": "object", "properties": {}},
    )

    try:
        await controller.observe_core_tool_start(event, first_tool, {"query": "one"})
        await controller.observe_core_tool_start(event, second_tool, {"query": "two"})
        await controller.observe_core_tool_end(event, first_tool, {"query": "one"})
        controller._observe_tool_stage.assert_not_awaited()

        await controller.observe_core_tool_end(event, second_tool, {"query": "two"})
        controller._observe_tool_stage.assert_awaited_once_with(
            event,
            descriptor="资料检索",
            phase="completed",
            tool_name="web_search",
            tool_result=None,
            batch_index=None,
            batch_size=None,
        )
    finally:
        await turn_state.execution_scope.close()


@pytest.mark.asyncio
async def test_tool_stage_observer_defers_intermediate_serial_batch_result():
    class Event:
        def __init__(self):
            self._extras = {}

        def get_extra(self, key, default=None):
            return self._extras.get(key, default)

        def set_extra(self, key, value):
            self._extras[key] = value

        def get_platform_id(self):
            return "test"

        def is_stopped(self):
            return False

    event = Event()
    turn_state = ensure_interaction_turn_state(event)
    controller = InteractionOutputController()
    controller._observe_tool_stage = AsyncMock(return_value=True)
    first_tool = FunctionTool(
        name="web_search",
        description="Search current web sources.",
        parameters={"type": "object", "properties": {}},
    )
    second_tool = FunctionTool(
        name="web_search_tavily",
        description="Search current web sources.",
        parameters={"type": "object", "properties": {}},
    )

    try:
        event.set_extra("_interaction_tool_batch_index", 0)
        event.set_extra("_interaction_tool_batch_size", 2)
        await controller.observe_core_tool_start(event, first_tool, {})
        await controller.observe_core_tool_end(event, first_tool, {}, None)
        controller._observe_tool_stage.assert_not_awaited()

        event.set_extra("_interaction_tool_batch_index", 1)
        await controller.observe_core_tool_start(event, second_tool, {})
        await controller.observe_core_tool_end(event, second_tool, {}, None)
        controller._observe_tool_stage.assert_awaited_once()
        assert controller._observe_tool_stage.await_args.kwargs["batch_index"] == 1
        assert controller._observe_tool_stage.await_args.kwargs["batch_size"] == 2
    finally:
        await turn_state.execution_scope.close()


@pytest.mark.asyncio
async def test_tool_stage_observer_skips_when_final_output_is_reserved():
    class Event:
        def __init__(self):
            self._extras = {}

        def get_extra(self, key, default=None):
            return self._extras.get(key, default)

        def set_extra(self, key, value):
            self._extras[key] = value

        def is_stopped(self):
            return False

    event = Event()
    ensure_interaction_turn_state(event)
    assert await reserve_interaction_turn_final_output(event) is True
    controller = InteractionOutputController(
        visible_reply_renderer=AsyncMock(),
    )

    assert await controller._observe_tool_stage(
        event,
        descriptor="资料检索",
        phase="completed",
    ) is False
    controller.visible_reply_renderer.assert_not_awaited()


@pytest.mark.asyncio
async def test_event_output_adapter_owns_event_send_routing():
    class Event:
        def __init__(self):
            self._extras = {}
            self._has_send_oper = False
            self.send = AsyncMock()
            self.send_streaming = AsyncMock()
            self.complete_visible_turn = AsyncMock()

        def get_extra(self, key, default=None):
            return self._extras.get(key, default)

        def set_extra(self, key, value):
            self._extras[key] = value

        def install_interaction_output_hooks(
            self,
            *,
            original_send,
            original_send_streaming,
            original_complete_visible_turn,
        ):
            self.set_extra("_interaction_original_send", original_send)
            self.set_extra("_interaction_original_send_streaming", original_send_streaming)
            self.set_extra(
                "_interaction_original_complete_visible_turn",
                original_complete_visible_turn,
            )
            self.set_extra("_interaction_output_interceptor_installed", True)

    event = Event()
    platform_send = event.send
    controller = SimpleNamespace(
        capture_message_chain=AsyncMock(return_value=True),
        capture_plugin_output=AsyncMock(return_value=True),
        capture_streaming=AsyncMock(),
        capture_plugin_streaming=AsyncMock(return_value=True),
        capture_visible_completion=AsyncMock(),
    )
    InteractionEventOutputAdapter.install(event, controller)

    message = MessageChain([Plain("core reply")])
    event.set_extra(OUTPUT_ORIGIN_EXTRA_KEY, OutputOrigin.CORE.value)
    await event.send(message)

    controller.capture_message_chain.assert_awaited_once_with(message, event)
    platform_send.assert_not_awaited()
    assert event._has_send_oper is True

    event.set_extra(OUTPUT_ORIGIN_EXTRA_KEY, "plugin")
    event.set_extra("_interaction_plugin_output_mode", "persona")
    await event.send(message)
    controller.capture_plugin_output.assert_awaited_once_with(
        message,
        event,
        mode="persona",
    )

    async def chunks():
        yield MessageChain([Plain("chunk")])

    stream = chunks()
    event.set_extra(OUTPUT_ORIGIN_EXTRA_KEY, OutputOrigin.CORE.value)
    await event.send_streaming(stream, use_fallback=True)
    controller.capture_streaming.assert_awaited_once_with(
        stream,
        event,
        use_fallback=True,
    )

    event._has_send_oper = False
    event.set_extra(OUTPUT_ORIGIN_EXTRA_KEY, "plugin")
    controller.capture_plugin_streaming.return_value = False
    suppressed_stream = chunks()
    await event.send_streaming(suppressed_stream)
    assert event._has_send_oper is False

    await event.complete_visible_turn()
    controller.capture_visible_completion.assert_awaited_once_with(event)


def test_interaction_turn_config_is_frozen_on_first_admission():
    class Event:
        def __init__(self):
            self._extras = {}

        def get_extra(self, key, default=None):
            return self._extras.get(key, default)

        def set_extra(self, key, value):
            self._extras[key] = value

    event = Event()
    admitted_config = load_interaction_agent_config(
        {"interaction_middleware": {"turn_timeout": 15}}
    )
    later_config = load_interaction_agent_config(
        {"interaction_middleware": {"turn_timeout": 90}}
    )

    assert set_interaction_turn_config(event, admitted_config) is admitted_config
    assert set_interaction_turn_config(event, later_config) is admitted_config
    assert get_interaction_turn_config(event) is admitted_config

    admitted_runtime_config = {
        "reply_prefix": "admitted",
        "interaction_middleware": {"turn_timeout": 15},
    }
    event.set_extra("_astrbot_config", admitted_runtime_config)
    admitted_runtime_config = set_interaction_turn_runtime_config(
        event,
        admitted_runtime_config,
    )
    controller = InteractionOutputController(
        interaction_config=later_config,
        plugin_context=SimpleNamespace(
            get_config=lambda **_kwargs: {"reply_prefix": "reloaded"}
        ),
    )
    assert controller._get_interaction_config(event) is admitted_config
    assert controller._get_runtime_config(event) is admitted_runtime_config


def test_interaction_turn_runtime_config_is_deeply_frozen_on_admission():
    class Event:
        def __init__(self):
            self._extras = {}

        def get_extra(self, key, default=None):
            return self._extras.get(key, default)

        def set_extra(self, key, value):
            self._extras[key] = value

    event = Event()
    runtime_config = {
        "reply_prefix": "before",
        "provider_tts_settings": {"trigger_probability": 0.25},
    }

    snapshot = set_interaction_turn_runtime_config(event, runtime_config)
    runtime_config["reply_prefix"] = "after"
    runtime_config["provider_tts_settings"]["trigger_probability"] = 0.75

    assert snapshot["reply_prefix"] == "before"
    assert snapshot["provider_tts_settings"]["trigger_probability"] == 0.25
    assert get_interaction_turn_runtime_config(event) is snapshot


def test_core_config_uses_admitted_interaction_runtime_snapshot():
    class Event:
        def __init__(self):
            self._extras = {}

        def get_extra(self, key, default=None):
            return self._extras.get(key, default)

        def set_extra(self, key, value):
            self._extras[key] = value

    stage = object.__new__(InternalAgentSubStage)
    stage.main_agent_cfg = MainAgentBuildConfig(
        tool_call_timeout=60,
        streaming_response=True,
        computer_use_runtime="local",
        provider_settings={"web_search": False},
    )
    event = Event()
    set_interaction_turn_runtime_config(
        event,
        {
            "kb_agentic_mode": True,
            "timezone": "Asia/Shanghai",
            "provider_settings": {
                "tool_call_timeout": 12,
                "streaming_response": False,
                "computer_use_runtime": "sandbox",
                "web_search": True,
            },
        },
    )

    config, settings = stage._build_turn_main_agent_config(
        event,
        provider_wake_prefix="/ask",
        streaming_response=False,
    )

    assert config.tool_call_timeout == 12
    assert config.streaming_response is False
    assert config.computer_use_runtime == "sandbox"
    assert config.kb_agentic_mode is True
    assert config.timezone == "Asia/Shanghai"
    assert config.provider_settings["web_search"] is True
    assert settings["web_search"] is True


def test_interaction_turn_state_owns_assistant_artifacts():
    class Event:
        def __init__(self):
            self._extras = {}

        def get_extra(self, key, default=None):
            return self._extras.get(key, default)

        def set_extra(self, key, value):
            self._extras[key] = value

    event = Event()
    artifact = {"type": "image", "url": "https://example.invalid/image.png"}

    append_interaction_turn_assistant_artifacts(event, [artifact])
    artifact["url"] = "mutated"

    assert get_interaction_turn_assistant_artifacts(event) == [
        {"type": "image", "url": "https://example.invalid/image.png"}
    ]
    assert event.get_extra("_interaction_assistant_artifacts") is None


def test_interaction_turn_status_is_terminal_and_monotonic():
    class Event:
        def __init__(self):
            self._extras = {}

        def get_extra(self, key, default=None):
            return self._extras.get(key, default)

        def set_extra(self, key, value):
            self._extras[key] = value

    event = Event()

    assert transition_interaction_turn_status(
        event,
        InteractionTurnStatus.COMPLETED,
    ) is True
    assert transition_interaction_turn_status(
        event,
        InteractionTurnStatus.COMPLETED,
    ) is True
    assert transition_interaction_turn_status(
        event,
        InteractionTurnStatus.FAILED,
        reason="late_failure",
    ) is False

    state = get_interaction_turn_state(event)
    assert state is not None
    assert state.completion_state.status is InteractionTurnStatus.COMPLETED
    assert state.completion_state.failure_reason is None


def test_visible_output_records_structured_transaction_trace():
    class Event:
        def __init__(self):
            self._extras = {}
            self.trace = Mock()

        def get_extra(self, key, default=None):
            return self._extras.get(key, default)

        def set_extra(self, key, value):
            self._extras[key] = value

    event = Event()
    state = ensure_interaction_turn_state(event, turn_id="output-trace")
    event.set_extra("_interaction_output_origin", "core")

    InteractionOutputController._record_visible_output(
        event,
        message_kind="core_reply",
        text="not included in trace",
        message_id="output-trace::segment::core_reply::0001",
        delivered_message_ids=["platform-message-1"],
    )

    event.trace.record.assert_called_once_with(
        "interaction_output_segment",
        turn_id="output-trace",
        origin="core",
        message_kind="core_reply",
        output_segment_id="output-trace::segment::core_reply::0001",
        delivered_message_ids=["platform-message-1"],
        final_output_status=state.final_output_status.value,
        completion_status=state.completion_state.status.value,
    )


def test_interaction_turn_state_owns_pipeline_route_guard():
    class Event:
        def __init__(self):
            self._extras = {}

        def get_extra(self, key, default=None):
            return self._extras.get(key, default)

        def set_extra(self, key, value):
            self._extras[key] = value

    event = Event()

    assert not is_interaction_turn_pipeline_route_handled(event)
    mark_interaction_turn_pipeline_route_handled(event)

    assert is_interaction_turn_pipeline_route_handled(event)
    assert event.get_extra("_interaction_route_handled") is None


def test_interaction_turn_state_owns_pipeline_output_suppression():
    class Event:
        def __init__(self):
            self._extras = {}

        def get_extra(self, key, default=None):
            return self._extras.get(key, default)

        def set_extra(self, key, value):
            self._extras[key] = value

    event = Event()

    assert not is_interaction_turn_pipeline_output_suppressed(event)
    set_interaction_turn_pipeline_output_suppressed(event)

    state = get_interaction_turn_state(event)
    assert state is not None
    assert state.pipeline_output_suppressed is True
    assert is_interaction_turn_pipeline_output_suppressed(event) is True
    assert event.get_extra("_interaction_pipeline_output_suppressed") is True

    set_interaction_turn_pipeline_output_suppressed(event, False)
    assert state.pipeline_output_suppressed is False
    assert event.get_extra("_interaction_pipeline_output_suppressed") is False


def test_interaction_turn_state_owns_immediate_reply_emitting_flag():
    class Event:
        def __init__(self):
            self._extras = {}

        def get_extra(self, key, default=None):
            return self._extras.get(key, default)

        def set_extra(self, key, value):
            self._extras[key] = value

    event = Event()

    assert not is_interaction_turn_emitting_immediate_reply(event)
    set_interaction_turn_emitting_immediate_reply(event)

    state = get_interaction_turn_state(event)
    assert state is not None
    assert state.emitting_immediate_reply is True
    assert is_interaction_turn_emitting_immediate_reply(event) is True
    assert event.get_extra("_interaction_emitting_immediate_reply") is True

    set_interaction_turn_emitting_immediate_reply(event, False)
    assert state.emitting_immediate_reply is False
    assert event.get_extra("_interaction_emitting_immediate_reply") is False


def test_coordinated_plugin_path_uses_admitted_turn_config_snapshot():
    class Event:
        def __init__(self):
            self._extras = {
                "_astrbot_config": {
                    "interaction_middleware": {
                        "enabled": True,
                        "parallel_plugin_runtime_enabled": False,
                    }
                }
            }

        def get_extra(self, key, default=None):
            return self._extras.get(key, default)

        def set_extra(self, key, value):
            self._extras[key] = value

    event = Event()
    set_interaction_turn_config(
        event,
        load_interaction_agent_config(
            {
                "interaction_middleware": {
                    "enabled": True,
                    "parallel_plugin_runtime_enabled": True,
                }
            }
        ),
    )
    middleware = SimpleNamespace(
        is_parallel_plugin_runtime_eligible=Mock(return_value=True)
    )
    stage = ProcessStage()
    stage.ctx = SimpleNamespace(
        astrbot_config={"provider_settings": {"enable": True}},
        interaction_middleware=middleware,
    )
    stage.interaction_turn_coordinator = object()
    stage.plugin_artifact_delivery = object()
    stage.delayed_plugin_delivery = object()
    stage.personal_runtime_manager = object()

    assert stage._should_use_coordinated_interaction_runtime(
        event,
        is_group_candidate=False,
    )
    middleware.is_parallel_plugin_runtime_eligible.assert_called_once_with(
        event,
        is_group_candidate=False,
    )


@pytest.mark.asyncio
async def test_llm_hook_dispatch_uses_configured_and_event_targets(monkeypatch):
    calls = []

    async def persona_handler(event, request):
        del event, request
        calls.append("persona")

    async def core_handler(event, request):
        del event, request
        calls.append("core")

    async def ag99_handler(event, request):
        del event, request
        calls.append("ag99")

    persona_module = "test_plugins.persona"
    core_module = "test_plugins.core"
    ag99_module = "test_plugins.ag99"
    handlers = [
        SimpleNamespace(
            handler_module_path=persona_module,
            handler_name="persona_handler",
            handler=persona_handler,
        ),
        SimpleNamespace(
            handler_module_path=core_module,
            handler_name="core_handler",
            handler=core_handler,
        ),
        SimpleNamespace(
            handler_module_path=ag99_module,
            handler_name="ag99_handler",
            handler=ag99_handler,
        ),
    ]
    monkeypatch.setitem(
        star_map,
        persona_module,
        StarMetadata(name="persona", root_dir_name="persona_plugin"),
    )
    monkeypatch.setitem(
        star_map,
        core_module,
        StarMetadata(name="core", root_dir_name="core_plugin"),
    )
    monkeypatch.setitem(
        star_map,
        ag99_module,
        StarMetadata(name="astrbot_plugin_ag99live_adapter", root_dir_name="ag99"),
    )
    monkeypatch.setattr(
        star_handlers_registry,
        "get_handlers_by_event_type",
        lambda *args, **kwargs: handlers,
    )

    class Event:
        # This test covers target routing, not the plugin whitelist. ``None``
        # means "no whitelist restriction"; an empty list would instead mean
        # "no plugins allowed" and correctly deny every handler.
        plugins_name = None

        def __init__(self):
            self._extras = {
                "_interaction_enabled": True,
                "_astrbot_config": {
                    "interaction_middleware": {
                        "plugin_capability_targets": {
                            "core": {"llm_hooks": "core"},
                            "astrbot_plugin_ag99live_adapter": {
                                "llm_hooks": "personal_expression"
                            },
                        }
                    }
                },
                "_interaction_plugin_runtime_target_overrides": {
                    "astrbot_plugin_ag99live_adapter": "core"
                },
            }

        def get_extra(self, key, default=None):
            return self._extras.get(key, default)

        def is_stopped(self):
            return False

    event = Event()
    event.set_extra = lambda key, value: event._extras.__setitem__(key, value)

    await call_event_hook(
        event,
        EventType.OnLLMRequestEvent,
        object(),
        execution_surface=PLUGIN_RUNTIME_TARGET_PERSONAL_EXPRESSION,
    )
    assert calls == ["persona"]

    calls.clear()
    await call_event_hook(
        event,
        EventType.OnLLMRequestEvent,
        object(),
        execution_surface=PLUGIN_RUNTIME_TARGET_CORE,
    )
    assert calls == ["core", "ag99"]


@pytest.mark.asyncio
async def test_hook_dispatch_preserves_frozen_admission(monkeypatch):
    from astrbot.core.plugin_admission import (
        PLUGIN_ADMISSION_SNAPSHOT_EXTRA_KEY,
        build_plugin_admission_snapshot,
    )
    from astrbot.core.star.star_handler import StarHandlerMetadata

    module = "data.plugins.snapshot_test.main"
    metadata = StarMetadata(name="snapshot_test", activated=True)
    monkeypatch.setitem(star_map, module, metadata)
    callback = AsyncMock()
    handler = StarHandlerMetadata(
        event_type=EventType.OnLLMRequestEvent,
        handler_full_name=f"{module}.on_request",
        handler_name="on_request",
        handler_module_path=module,
        handler=callback,
        event_filters=[],
    )
    monkeypatch.setattr(star_handlers_registry, "_handlers", [handler])
    extras = {"_interaction_enabled": True}
    event = SimpleNamespace(
        plugins_name=None,
        get_extra=lambda key, default=None: extras.get(key, default),
        set_extra=lambda key, value: extras.__setitem__(key, value),
        is_stopped=lambda: False,
    )
    await build_plugin_admission_snapshot(event=event)
    metadata.activated = False
    await call_event_hook(
        event, EventType.OnLLMRequestEvent,
        execution_surface=PLUGIN_RUNTIME_TARGET_PERSONAL_EXPRESSION,
    )
    callback.assert_awaited_once()

    callback.reset_mock()
    handler.enabled = False
    await call_event_hook(
        event, EventType.OnLLMRequestEvent,
        execution_surface=PLUGIN_RUNTIME_TARGET_PERSONAL_EXPRESSION,
    )
    callback.assert_not_awaited()

    handler.enabled = True
    extras.pop(PLUGIN_ADMISSION_SNAPSHOT_EXTRA_KEY)
    await call_event_hook(
        event, EventType.OnLLMRequestEvent,
        execution_surface=PLUGIN_RUNTIME_TARGET_PERSONAL_EXPRESSION,
    )
    callback.assert_not_awaited()


def test_plugin_tool_runtime_target_defaults_to_core_in_interaction_turn(
    monkeypatch,
):
    plugin_module = "test_plugins.persona_tools"
    monkeypatch.setitem(
        star_map,
        plugin_module,
        StarMetadata(name="persona tools", root_dir_name="persona_tools"),
    )
    tool = FunctionTool(
        name="persona_tool",
        description="A plugin-owned interaction tool.",
        parameters={"type": "object", "properties": {}},
        handler_module_path=plugin_module,
    )

    class Event:
        def __init__(self, *, interaction_enabled, tool_targets=None):
            self._extras = {
                "_interaction_enabled": interaction_enabled,
                "_astrbot_config": {
                    "interaction_middleware": {
                        "plugin_capability_targets": {"persona tools": {"tools": tool_targets or {}}},
                    }
                },
            }

        def get_extra(self, key, default=None):
            return self._extras.get(key, default)

    interaction_event = Event(interaction_enabled=True)
    assert not tool_supports_runtime_target(
        interaction_event, tool, PLUGIN_RUNTIME_TARGET_PERSONAL_EXPRESSION
    )
    assert tool_supports_runtime_target(interaction_event, tool, PLUGIN_RUNTIME_TARGET_CORE)

    declared_persona_tool = FunctionTool(
        name="declared_persona_tool",
        description="A plugin tool explicitly declared for Persona.",
        parameters={"type": "object", "properties": {}},
        handler_module_path=plugin_module,
        execution_targets={PLUGIN_RUNTIME_TARGET_PERSONAL_EXPRESSION},
    )
    assert tool_supports_runtime_target(
        interaction_event,
        declared_persona_tool,
        PLUGIN_RUNTIME_TARGET_PERSONAL_EXPRESSION,
    )
    assert not tool_supports_runtime_target(
        interaction_event,
        declared_persona_tool,
        PLUGIN_RUNTIME_TARGET_CORE,
    )

    persona_event = Event(
        interaction_enabled=True,
        tool_targets={
            "*": "core",
            "persona_tool": "personal_expression",
        },
    )
    assert tool_supports_runtime_target(
        persona_event, tool, PLUGIN_RUNTIME_TARGET_PERSONAL_EXPRESSION
    )
    assert not tool_supports_runtime_target(persona_event, tool, PLUGIN_RUNTIME_TARGET_CORE)

    legacy_event = Event(interaction_enabled=False)
    assert tool_supports_runtime_target(legacy_event, tool, PLUGIN_RUNTIME_TARGET_CORE)
    assert not tool_supports_runtime_target(
        legacy_event, tool, PLUGIN_RUNTIME_TARGET_PERSONAL_EXPRESSION
    )


def test_capability_snapshot_derives_detached_schema_from_execution_handles():
    tool = FunctionTool(
        name="persona_lookup",
        description="Look up persona-facing data.",
        parameters={"type": "object", "properties": {}},
        execution_targets={PLUGIN_RUNTIME_TARGET_PERSONAL_EXPRESSION},
    )
    snapshot = CapabilitySnapshot(
        target=PLUGIN_RUNTIME_TARGET_PERSONAL_EXPRESSION,
        persona_id="persona-a",
        selection_mode="test",
        tools=(tool,),
    )

    serialized = snapshot.serialized_tools()
    serialized[0]["name"] = "mutated"

    assert snapshot.names() == ["persona_lookup"]
    assert snapshot.serialized_tools()[0]["name"] == "persona_lookup"


@pytest.mark.asyncio
async def test_capability_resolver_applies_exact_override_and_rejects_persona_subagent(
    monkeypatch,
):
    plugin_module = "test_plugins.capability_tools"
    unselected_plugin_module = "test_plugins.unselected_tools"
    monkeypatch.setitem(
        star_map,
        plugin_module,
        StarMetadata(name="capability tools", root_dir_name="capability_tools"),
    )
    monkeypatch.setitem(
        star_map,
        unselected_plugin_module,
        StarMetadata(name="unselected tools", root_dir_name="unselected_tools"),
    )
    plugin_tool = FunctionTool(
        name="persona_lookup",
        description="Look up persona-facing data.",
        parameters={"type": "object", "properties": {}},
        handler_module_path=f"{plugin_module}.services",
    )
    unselected_tool = FunctionTool(
        name="hidden_lookup",
        description="A tool from a plugin disabled for this session.",
        parameters={"type": "object", "properties": {}},
        handler_module_path=f"{unselected_plugin_module}.services",
        execution_targets={PLUGIN_RUNTIME_TARGET_PERSONAL_EXPRESSION},
    )
    handoff_tool = HandoffTool(
        agent=SimpleNamespace(name="worker"),
        execution_targets={PLUGIN_RUNTIME_TARGET_PERSONAL_EXPRESSION},
    )

    class Event:
        unified_msg_origin = "test:FriendMessage:user"
        plugins_name = ["capability tools"]

        def __init__(self):
            self._extras = {
                "_interaction_enabled": True,
                "_astrbot_config": {
                    "interaction_middleware": {
                        "plugin_capability_targets": {
                            "capability tools": {"tools": {
                                "*": "core",
                                "persona_lookup": "personal_expression",
                            }},
                        }
                    }
                },
            }

        def get_extra(self, key, default=None):
            return self._extras.get(key, default)

        def get_platform_name(self):
            return "test"

    context = SimpleNamespace(
        persona_manager=SimpleNamespace(
            resolve_selected_persona=AsyncMock(
                return_value=("persona-a", None, None, False)
            )
        ),
        get_llm_tool_manager=lambda: SimpleNamespace(
            func_list=[plugin_tool, unselected_tool, handoff_tool]
        ),
    )
    snapshot = await CapabilityResolver().resolve(
        event=Event(),
        plugin_context=context,
        config=SimpleNamespace(provider_settings={}),
        target=PLUGIN_RUNTIME_TARGET_PERSONAL_EXPRESSION,
    )

    assert snapshot.names() == ["persona_lookup"]
    assert any(
        decision.tool_name == unselected_tool.name
        and decision.reason == CAPABILITY_REASON_PLUGIN_NOT_SELECTED
        for decision in snapshot.decisions
    )
    assert any(
        decision.tool_name == handoff_tool.name
        and decision.reason == CAPABILITY_REASON_SUBAGENT_CORE_ONLY
        for decision in snapshot.decisions
    )


def test_capability_resolver_can_exclude_handoff_tools_by_execution_policy():
    direct_tool = FunctionTool(
        name="web_search",
        description="Search the web.",
        parameters={"type": "object", "properties": {}},
    )
    handoff_tool = HandoffTool(agent=SimpleNamespace(name="worker"))

    snapshot = CapabilityResolver().resolve_explicit_toolset(
        event=SimpleNamespace(get_platform_name=lambda: "test", get_extra=lambda *_: None),
        target=PLUGIN_RUNTIME_TARGET_CORE,
        toolset=ToolSet([direct_tool, handoff_tool]),
        exclude_handoff_tools=True,
    )

    assert snapshot.names() == ["web_search"]
    assert any(
        decision.tool_name == handoff_tool.name
        and decision.reason == CAPABILITY_REASON_EXECUTION_POLICY
        for decision in snapshot.decisions
    )


@pytest.mark.asyncio
async def test_core_result_returns_through_unified_persona_expression():
    class Event:
        def __init__(self):
            self._extras = {}

        def get_extra(self, _key, default=None):
            return self._extras.get(_key, default)

        def set_extra(self, _key, _value):
            self._extras[_key] = _value

    rendered_requests = []

    async def render_visible_reply(_event, request):
        rendered_requests.append(request)
        return PersonaExpressionResult(speech="人格化后的执行结果")

    controller = InteractionOutputController(
        visible_reply_renderer=render_visible_reply,
    )
    controller.deliver_prepared_core_reply = AsyncMock()
    event = Event()
    ensure_interaction_turn_state(event)
    set_interaction_turn_immediate_reply(event, "我先看看。")
    source_message = MessageChain([Plain("Core execution completed")])

    await controller._deliver_core_reply(source_message, event)

    assert rendered_requests[0].intent.kind == "reply"
    assert rendered_requests[0].intent.source == "core_result"
    assert rendered_requests[0].intent.phase == "final"
    assert rendered_requests[0].immediate_reply == "我先看看。"
    controller.deliver_prepared_core_reply.assert_awaited_once_with(
        source_message,
        PersonaExpressionResult(speech="人格化后的执行结果"),
        event,
    )


@pytest.mark.asyncio
async def test_ag99_independent_motion_core_result_still_uses_persona_rewrite():
    class Event:
        def get_extra(self, key, default=None):
            extras = {
                "_interaction_protocol_core_bypass_reason": (
                    "ag99live_independent_motion"
                ),
                "_turn_id": "turn-ag99-independent-motion",
            }
            return extras.get(key, default)

    renderer = AsyncMock(
        return_value=PersonaExpressionResult(speech="人格化后的执行结果")
    )
    controller = InteractionOutputController(visible_reply_renderer=renderer)
    controller.deliver_prepared_core_reply = AsyncMock()
    event = Event()
    source_message = MessageChain([Plain("Core execution completed")])

    await controller._deliver_core_reply(source_message, event)

    renderer.assert_awaited_once()
    controller.deliver_prepared_core_reply.assert_awaited_once_with(
        source_message,
        PersonaExpressionResult(speech="人格化后的执行结果"),
        event,
    )


@pytest.mark.asyncio
async def test_exact_duplicate_core_final_reply_closes_turn_without_delivery():
    class Event:
        def __init__(self):
            self._extras = {"_turn_id": "turn-duplicate-final"}
            self.message_str = "提醒我"

        def get_extra(self, key, default=None):
            return self._extras.get(key, default)

        def set_extra(self, key, value):
            self._extras[key] = value

    persisted = AsyncMock()
    event = Event()
    ensure_interaction_turn_state(event)
    result = PersonaExpressionResult(speech="三分钟后提醒你。")
    set_interaction_turn_immediate_reply(event, "三分钟后提醒你。")
    set_interaction_turn_immediate_persona_state(
        event,
        segments=result.segment_mappings,
    )
    controller = InteractionOutputController(persist_callback=persisted)
    controller._deliver_core_final_message = AsyncMock()

    await controller.deliver_prepared_core_reply(
        MessageChain([Plain("Core execution completed")]),
        result,
        event,
    )

    controller._deliver_core_final_message.assert_not_awaited()
    persisted.assert_awaited_once_with(event)


@pytest.mark.parametrize(
    ("immediate_state", "final_result"),
    [
        (
            {"actions": ["lower_head"]},
            PersonaExpressionResult(speech="三分钟后提醒你。", actions=["look_away"]),
        ),
        (
            {"tendency": {"Joy": 2}},
            PersonaExpressionResult(
                speech="三分钟后提醒你。",
                tendency={"Joy": 3},
            ),
        ),
    ],
)
@pytest.mark.asyncio
async def test_duplicate_core_final_with_changed_persona_state_is_delivered(
    immediate_state,
    final_result,
):
    class Event:
        def __init__(self):
            self._extras = {"_turn_id": "turn-duplicate-persona-state"}

        def get_extra(self, key, default=None):
            return self._extras.get(key, default)

        def set_extra(self, key, value):
            self._extras[key] = value

    event = Event()
    ensure_interaction_turn_state(event)
    set_interaction_turn_immediate_reply(event, "三分钟后提醒你。")
    set_interaction_turn_immediate_persona_state(event, **immediate_state)
    controller = InteractionOutputController()
    controller._deliver_core_final_message = AsyncMock()

    await controller.deliver_prepared_core_reply(
        MessageChain([Plain("Core execution completed")]),
        final_result,
        event,
    )

    controller._deliver_core_final_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_immediate_output_records_persona_state_for_duplicate_arbitration():
    class Event:
        def __init__(self):
            self._extras = {"_interaction_emitting_immediate_reply": True}

        def get_extra(self, key, default=None):
            return self._extras.get(key, default)

        def set_extra(self, key, value):
            self._extras[key] = value

    controller = object.__new__(InteractionOutputController)
    controller._collect_result_contributions = AsyncMock(return_value=[])
    controller._next_output_segment_id = lambda _event, _kind: "segment-1"
    controller._prepare_model_expression = AsyncMock(
        side_effect=lambda _event, message, **_kwargs: message
    )
    controller.materialize_immediate_interaction_outbound_message = AsyncMock(
        side_effect=lambda _event, message, **_kwargs: (message, {})
    )
    controller._deliver_visible_message = AsyncMock(return_value=["message-1"])
    controller._record_visible_output = Mock()
    event = Event()
    result = PersonaExpressionResult(
        speech="我先看看。",
        actions=["lower_head"],
        tendency={
            "Joy": 0,
            "Trust": 0,
            "Fear": 0,
            "Surprise": 0,
            "Sadness": 0,
            "Disgust": 0,
            "Anger": 0,
            "Anticipation": 4,
        },
    )

    delivered = await controller.capture_message_chain(
        MessageChain([Plain(result.speech)]),
        event,
        prepared_expression=result,
    )

    assert delivered is True
    assert get_interaction_turn_immediate_persona_state(event) == (
        ("lower_head",),
        {
            "Joy": 0,
            "Trust": 0,
            "Fear": 0,
            "Surprise": 0,
            "Sadness": 0,
            "Disgust": 0,
            "Anger": 0,
            "Anticipation": 4,
        },
    )


@pytest.mark.asyncio
async def test_core_persona_failure_uses_personal_owned_failure_output():
    class Event:
        def __init__(self):
            self._extras = {"_turn_id": "turn-core-fallback"}

        def get_extra(self, key, default=None):
            return self._extras.get(key, default)

        def set_extra(self, key, value):
            self._extras[key] = value

        def get_message_type(self):
            return MessageType.FRIEND_MESSAGE

    controller = InteractionOutputController(
        visible_reply_renderer=AsyncMock(side_effect=RuntimeError("provider unavailable")),
    )
    controller.deliver_prepared_core_reply = AsyncMock()
    event = Event()
    source_message = MessageChain([Plain("Core execution completed")])

    await controller._deliver_core_reply(source_message, event)

    controller.deliver_prepared_core_reply.assert_awaited_once()
    fallback_message, fallback_result, fallback_event = (
        controller.deliver_prepared_core_reply.await_args.args
    )
    assert fallback_message.get_plain_text() == "模型服务暂时不可用，请稍后再试。"
    assert fallback_result.speech == "模型服务暂时不可用，请稍后再试。"
    assert fallback_result.metadata["persona_fallback"] is True
    assert fallback_event is event
    state = get_interaction_turn_state(event)
    assert state is not None
    assert state.failures[-1].stage == "core_persona_render"
    assert state.failures[-1].user_visible_action == "persona_failure_reply_pending"


@pytest.mark.asyncio
async def test_persona_route_allows_explicitly_targeted_function_tools():
    class Event:
        def __init__(self):
            self._extras = {}

        def get_extra(self, key, default=None):
            return self._extras.get(key, default)

        def set_extra(self, key, value):
            self._extras[key] = value

    middleware = object.__new__(InteractionMiddleware)
    middleware.plugin_context = object()
    requests = []

    async def generate_expression(
        _event,
        _config,
        *,
        request,
        fallback_on_error=False,
    ):
        del fallback_on_error
        requests.append(request)
        return PersonaExpressionResult(
            speech="ok",
            turn_action=PersonalResponseAction.REPLY,
        )

    middleware._generate_expression = generate_expression
    event = Event()
    turn_state = ensure_interaction_turn_state(event)
    turn_state.route_decision = InteractionRouteDecision(
        route_mode=InteractionRouteMode.PERSONA,
    )

    result = await middleware._generate_and_emit_persona(event, object())

    assert result is None
    assert requests[0].intent.kind == "reply"
    assert requests[0].intent.source == "user_message"
    assert requests[0].intent.phase == "immediate"
    assert requests[0].progress_stage is None


@pytest.mark.asyncio
async def test_olv_persona_segment_stream_request_selects_core_stream_path():
    middleware = object.__new__(InteractionMiddleware)
    streamed_result = PersonaExpressionResult(
        speech="hello",
        turn_action=PersonalResponseAction.REPLY,
    )
    middleware._generate_and_stream_persona = AsyncMock(return_value=streamed_result)
    event_extras = {}
    event = SimpleNamespace(
        get_platform_name=lambda: "olv_pet_adapter",
        get_extra=lambda key, default=None: (
            True
            if key == "_interaction_persona_segment_stream_requested"
            else default
        ),
        set_extra=lambda key, value: event_extras.__setitem__(key, value),
    )
    interaction_config = SimpleNamespace(persona_segment_stream_enabled=True)

    result = await middleware._generate_and_emit_persona(
        event,
        interaction_config,
    )

    assert result is streamed_result
    middleware._generate_and_stream_persona.assert_awaited_once_with(
        event,
        interaction_config,
        request=None,
        before_reply=None,
    )
    # Active is invocation-local; the requested OLV scope remains on the turn
    # for delegated Core-final and interjection hook isolation.
    assert event_extras["_interaction_persona_segment_stream_active"] is False


@pytest.mark.asyncio
async def test_olv_persona_segment_stream_request_respects_core_config(monkeypatch):
    middleware = object.__new__(InteractionMiddleware)
    middleware.plugin_context = None
    middleware._generate_and_stream_persona = AsyncMock()
    middleware._set_speculative_persona_status = lambda *_args: None
    event_extras = {}
    event = SimpleNamespace(
        get_platform_name=lambda: "olv_pet_adapter",
        get_extra=lambda key, default=None: (
            True
            if key == "_interaction_persona_segment_stream_requested"
            else default
        ),
        set_extra=lambda key, value: event_extras.__setitem__(key, value),
    )
    monkeypatch.setattr(
        "astrbot.core.interaction.middleware.record_interaction_turn_expression_failure",
        lambda *_args: None,
    )

    result = await middleware._generate_and_emit_persona(
        event,
        SimpleNamespace(persona_segment_stream_enabled=False),
    )

    assert result is None
    middleware._generate_and_stream_persona.assert_not_awaited()
    assert event_extras["_interaction_persona_segment_stream_active"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("action", "expected_publish", "expected_status"),
    [
        (
            PersonalResponseAction.REPLY,
            True,
            InteractionSpeculativePersonaStatus.EMITTED,
        ),
        (
            PersonalResponseAction.SILENT,
            False,
            InteractionSpeculativePersonaStatus.SUPPRESSED,
        ),
    ],
)
async def test_segment_stream_header_does_not_set_core_route(
    monkeypatch,
    action,
    expected_publish,
    expected_status,
):
    class Event:
        session_id = "session-1"

        def __init__(self):
            self._extras = {"_turn_id": "turn-1"}

        def get_extra(self, key, default=None):
            return self._extras.get(key, default)

        def set_extra(self, key, value):
            self._extras[key] = value

        def get_platform_id(self):
            return "webchat"

        def get_platform_name(self):
            return "webchat"

    event = Event()
    turn_state = ensure_interaction_turn_state(event)
    turn_state.speculative_persona_status = (
        InteractionSpeculativePersonaStatus.PENDING
    )
    middleware = object.__new__(InteractionMiddleware)
    middleware.plugin_context = object()
    middleware.expression_agent = SimpleNamespace(
        generate_segment_stream_expression=AsyncMock()
    )
    middleware.output_controller = SimpleNamespace()
    middleware.attach_event_context = Mock()
    published = []
    result = PersonaExpressionResult(
        speech="reply" if action is not PersonalResponseAction.SILENT else "",
        turn_action=action,
    )

    async def emit_persona_segment_stream(_event, *, producer, on_header):
        publish_stream = await on_header({"turn_action": action.value})
        published.append(publish_stream)
        await producer(AsyncMock(), "message-1")
        return SimpleNamespace(
            expression=result,
            emitted=publish_stream,
            status="completed",
            failure_reason=None,
        )

    middleware.output_controller.emit_persona_segment_stream = (
        emit_persona_segment_stream
    )
    monkeypatch.setattr(
        "astrbot.core.interaction.middleware.group_conversation_allows_silent",
        lambda _event: True,
    )
    monkeypatch.setattr(
        "astrbot.core.interaction.middleware.reserve_interaction_turn_immediate_output",
        AsyncMock(return_value=True),
    )

    returned = await middleware._generate_and_stream_persona(
        event,
        SimpleNamespace(persona_segment_stream_enabled=True),
    )

    assert returned is result
    assert published == [expected_publish]
    generate_expression = middleware.expression_agent.generate_segment_stream_expression
    assert generate_expression.await_args.kwargs["message_id"] == "message-1"
    assert turn_state.route_decision is None
    assert turn_state.speculative_persona_status is expected_status


@pytest.mark.asyncio
async def test_persona_stream_cancellation_completes_cancelled_lifecycle(monkeypatch):
    class Event:
        session_id = "session-1"

        def __init__(self):
            self._extras = {"_turn_id": "turn-1"}

        def get_extra(self, key, default=None):
            return self._extras.get(key, default)

        def set_extra(self, key, value):
            self._extras[key] = value

        def get_platform_id(self):
            return "webchat"

        def get_platform_name(self):
            return "webchat"

    event = Event()
    turn_state = ensure_interaction_turn_state(event)
    turn_state.speculative_persona_status = (
        InteractionSpeculativePersonaStatus.PENDING
    )
    middleware = object.__new__(InteractionMiddleware)
    middleware.plugin_context = object()
    middleware.expression_agent = SimpleNamespace()
    middleware.output_controller = SimpleNamespace(
        emit_persona_segment_stream=AsyncMock(side_effect=asyncio.CancelledError)
    )
    middleware._complete_incomplete_persona_stream_turn = AsyncMock()
    monkeypatch.setattr(
        "astrbot.core.interaction.middleware.group_conversation_allows_silent",
        lambda _event: False,
    )

    with pytest.raises(asyncio.CancelledError):
        await middleware._generate_and_stream_persona(
            event,
            SimpleNamespace(persona_segment_stream_enabled=True),
        )

    assert event.get_extra("_interaction_persona_segment_stream_status") == (
        "cancelled"
    )
    assert turn_state.speculative_persona_status is (
        InteractionSpeculativePersonaStatus.FAILED
    )
    middleware._complete_incomplete_persona_stream_turn.assert_awaited_once_with(
        event,
        "cancelled",
    )


@pytest.mark.asyncio
async def test_persona_completion_delegates_to_interaction_delivery_boundary():
    class Controller:
        def __init__(self):
            self.complete = AsyncMock(return_value=True)

        async def complete_visible_delivery(self, event):
            return await self.complete(event)

    class Event:
        def __init__(self, controller):
            self.controller = controller
            self.complete_visible_turn = AsyncMock()

        def get_extra(self, key, default=None):
            if key == "_interaction_output_controller":
                return self.controller
            return default

    controller = Controller()
    event = Event(controller)
    middleware = object.__new__(InteractionMiddleware)

    completed = await middleware._complete_visible_turn_or_record_failure(event)

    assert completed is True
    controller.complete.assert_awaited_once_with(event)
    event.complete_visible_turn.assert_not_awaited()


@pytest.mark.asyncio
async def test_persona_materializes_turn_before_delivery_completion():
    class Event:
        def __init__(self):
            self._extras = {}
            self.stop_event = Mock()

        def get_extra(self, key, default=None):
            return self._extras.get(key, default)

        def set_extra(self, key, value):
            self._extras[key] = value

    order = []
    middleware = object.__new__(InteractionMiddleware)
    middleware._materialize_persona_reply_turn = Mock(
        side_effect=lambda *_args, **_kwargs: order.append("materialize")
    )
    middleware._complete_visible_turn_or_record_failure = AsyncMock(
        side_effect=lambda _event: order.append("complete") or True
    )
    middleware._finalize_turn = AsyncMock(
        side_effect=lambda _event: order.append("finalize")
    )
    event = Event()
    set_interaction_turn_immediate_reply(event, "persona reply")

    await middleware._complete_persona_only_turn(
        event,
        PersonaExpressionResult(speech="persona reply"),
    )

    assert order == ["materialize", "complete", "finalize"]
    event.stop_event.assert_called_once_with()


@pytest.mark.asyncio
async def test_suppressed_persona_reply_does_not_materialize_raw_expression():
    class Event:
        def __init__(self):
            self._extras = {}

        def get_extra(self, key, default=None):
            return self._extras.get(key, default)

        def set_extra(self, key, value):
            self._extras[key] = value

    async def suppressed_expression():
        return PersonaExpressionResult(speech="must not enter history")

    event = Event()
    turn_state = ensure_interaction_turn_state(event)
    turn_state.speculative_persona_status = (
        InteractionSpeculativePersonaStatus.SUPPRESSED
    )
    middleware = object.__new__(InteractionMiddleware)
    middleware.interaction_config = SimpleNamespace()
    middleware._complete_silent_or_committed_persona_turn = AsyncMock()
    middleware._complete_persona_only_turn = AsyncMock()

    await middleware.complete_routed_turn(
        event,
        interaction_config=None,
        persona_task=asyncio.create_task(suppressed_expression()),
        route=InteractionRouteDecision(route_mode=InteractionRouteMode.PERSONA),
    )

    middleware._complete_silent_or_committed_persona_turn.assert_awaited_once()
    middleware._complete_persona_only_turn.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_empty_persona_stream_is_not_completed_as_silent():
    class Event:
        def __init__(self):
            self._extras = {"_interaction_persona_segment_stream_status": "incomplete"}

        def get_extra(self, key, default=None):
            return self._extras.get(key, default)

        def set_extra(self, key, value):
            self._extras[key] = value

    async def suppressed_expression():
        return None

    event = Event()
    turn_state = ensure_interaction_turn_state(event)
    turn_state.speculative_persona_status = (
        InteractionSpeculativePersonaStatus.SUPPRESSED
    )
    middleware = object.__new__(InteractionMiddleware)
    middleware.interaction_config = SimpleNamespace()
    middleware._complete_incomplete_persona_stream_turn = AsyncMock()
    middleware._materialize_silent_turn = Mock()
    middleware._finalize_turn = AsyncMock()

    await middleware.complete_routed_turn(
        event,
        interaction_config=None,
        persona_task=asyncio.create_task(suppressed_expression()),
        route=InteractionRouteDecision(route_mode=InteractionRouteMode.PERSONA),
    )

    middleware._complete_incomplete_persona_stream_turn.assert_awaited_once_with(
        event,
        "incomplete",
    )
    middleware._materialize_silent_turn.assert_not_called()
    middleware._finalize_turn.assert_not_awaited()


@pytest.mark.asyncio
async def test_visible_message_completion_follows_all_physical_deliveries():
    class Event:
        def __init__(self):
            self._extras = {}

        def get_extra(self, _key, default=None):
            return self._extras.get(_key, default)

        def set_extra(self, key, value):
            self._extras[key] = value

        async def complete_visible_message(self, *, message_id):
            order.append(("complete", message_id))

    order = []
    controller = InteractionOutputController()
    controller._notify_lifecycle = AsyncMock()
    controller.build_platform_output_extras = lambda *_args, **_kwargs: {}

    async def send_platform_message(message, _event, **_kwargs):
        order.append(("send", [type(component).__name__ for component in message.chain]))

    controller._send_platform_message = send_platform_message
    event = Event()

    await controller._deliver_visible_message(
        event,
        MessageChain(
            [
                Record(file="reply.wav"),
                Plain("caption"),
                Image("reply.png"),
            ]
        ),
        message_kind="core_reply",
        output_segment_id="logical-message",
    )

    assert order == [
        ("send", ["Record"]),
        ("send", ["Plain", "Image"]),
        ("complete", "logical-message"),
    ]
    assert get_interaction_turn_delivery_receipts(event) == [
        {
            "turn_id": "",
            "message_id": "logical-message",
            "message_kind": "core_reply",
            "status": "delivered",
            "physical_status": "delivered",
            "completion_status": "completed",
            "failure_stage": None,
            "sent_any": True,
            "all_succeeded": True,
            "attempted_count": 2,
            "failed_count": 0,
        }
    ]


@pytest.mark.asyncio
async def test_visible_message_partial_delivery_does_not_complete_logical_message():
    class Event:
        def __init__(self):
            self._extras = {}

        def get_extra(self, key, default=None):
            return self._extras.get(key, default)

        def set_extra(self, key, value):
            self._extras[key] = value

        async def complete_visible_message(self, *, message_id):
            completed.append(message_id)

    completed = []
    controller = InteractionOutputController()
    controller._notify_lifecycle = AsyncMock()
    controller.build_platform_output_extras = lambda *_args, **_kwargs: {}

    async def send_platform_message(message, _event, **_kwargs):
        if any(isinstance(component, Plain) for component in message.chain):
            raise RuntimeError("caption delivery failed")

    controller._send_platform_message = send_platform_message

    event = Event()
    message = MessageChain([Record(file="reply.wav"), Plain("caption")])

    with pytest.raises(RuntimeError, match="partially delivered"):
        await controller._deliver_visible_message(
            event,
            message,
            message_kind="core_reply",
            output_segment_id="logical-message",
        )

    assert completed == []
    assert get_interaction_turn_visible_message_fingerprints(event) == set()
    assert get_interaction_turn_delivery_receipts(event)[0] == {
        "turn_id": "",
        "message_id": "logical-message",
        "message_kind": "core_reply",
        "status": "partial",
        "physical_status": "partial",
        "completion_status": "not_attempted",
        "failure_stage": "physical_send",
        "sent_any": True,
        "all_succeeded": False,
        "attempted_count": 2,
        "failed_count": 1,
    }


@pytest.mark.asyncio
async def test_visible_message_completion_failure_is_not_recorded_as_delivered():
    class Event:
        def __init__(self):
            self._extras = {}

        def get_extra(self, key, default=None):
            return self._extras.get(key, default)

        def set_extra(self, key, value):
            self._extras[key] = value

        async def complete_visible_message(self, *, message_id):
            raise RuntimeError(f"completion failed: {message_id}")

    controller = InteractionOutputController()
    controller._notify_lifecycle = AsyncMock()
    controller.build_platform_output_extras = lambda *_args, **_kwargs: {}
    controller._send_platform_message = AsyncMock()
    event = Event()

    with pytest.raises(RuntimeError, match="completion failed"):
        await controller._deliver_visible_message(
            event,
            MessageChain([Plain("reply")]),
            message_kind="core_reply",
            output_segment_id="logical-message",
        )

    assert get_interaction_turn_delivery_receipts(event)[0] == {
        "turn_id": "",
        "message_id": "logical-message",
        "message_kind": "core_reply",
        "status": "failed",
        "physical_status": "delivered",
        "completion_status": "failed",
        "failure_stage": "message_completion",
        "sent_any": True,
        "all_succeeded": True,
        "attempted_count": 1,
        "failed_count": 0,
    }
    assert get_interaction_turn_visible_message_fingerprints(event) == set()


@pytest.mark.asyncio
async def test_visible_message_completion_cancellation_records_unknown_effect():
    class Event:
        def __init__(self):
            self._extras = {}

        def get_extra(self, key, default=None):
            return self._extras.get(key, default)

        def set_extra(self, key, value):
            self._extras[key] = value

        async def complete_visible_message(self, *, message_id):
            del message_id
            raise asyncio.CancelledError

    controller = InteractionOutputController()
    controller._notify_lifecycle = AsyncMock()
    controller.build_platform_output_extras = lambda *_args, **_kwargs: {}
    controller._send_platform_message = AsyncMock()
    event = Event()

    with pytest.raises(asyncio.CancelledError):
        await controller._deliver_visible_message(
            event,
            MessageChain([Plain("reply")]),
            message_kind="core_reply",
            output_segment_id="logical-message",
        )

    assert get_interaction_turn_delivery_receipts(event)[0] == {
        "turn_id": "",
        "message_id": "logical-message",
        "message_kind": "core_reply",
        "status": "unknown",
        "physical_status": "delivered",
        "completion_status": "unknown",
        "failure_stage": "message_completion",
        "sent_any": True,
        "all_succeeded": True,
        "attempted_count": 1,
        "failed_count": 0,
    }
    assert get_interaction_turn_visible_message_fingerprints(event) == set()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("entry_point", "adapter_outcome", "expected_exception", "expected_status"),
    [
        ("plugin", "consume", None, "delivered"),
        ("plugin", "early_return", RuntimeError, "unknown"),
        ("plugin", "error", ValueError, "unknown"),
        ("plugin", "cancel", asyncio.CancelledError, "unknown"),
        ("core", "consume", None, "delivered"),
        ("core", "early_return", RuntimeError, "unknown"),
    ],
)
async def test_stream_receipt_requires_complete_adapter_consumption(
    entry_point,
    adapter_outcome,
    expected_exception,
    expected_status,
):
    class Event:
        session_id = "session-1"

        def __init__(self):
            self._extras = {}
            self.source_closed = False

        def get_extra(self, key, default=None):
            return self._extras.get(key, default)

        def set_extra(self, key, value):
            self._extras[key] = value

        def get_platform_id(self):
            return "test-platform"

        async def send_interaction_streaming(
            self,
            generator,
            *,
            platform_extras=None,
            use_fallback=False,
        ):
            del platform_extras, use_fallback
            if adapter_outcome == "consume":
                async for _message in generator:
                    pass
                return
            await anext(generator)
            if adapter_outcome == "error":
                raise ValueError("adapter failed")
            if adapter_outcome == "cancel":
                raise asyncio.CancelledError

    event = Event()
    controller = InteractionOutputController(persist_callback=AsyncMock())
    controller._begin_plugin_output_transaction = lambda _event: True
    controller._get_interaction_config = lambda _event: SimpleNamespace(
        stream_interjection_enabled=False
    )
    controller._next_output_segment_id = lambda _event, kind: f"{kind}-1"
    controller.build_platform_output_extras = lambda *_args, **_kwargs: {}
    controller._notify_lifecycle = AsyncMock()

    async def source_stream():
        try:
            yield MessageChain([Plain("first")])
            yield MessageChain([Plain("second")])
        finally:
            event.source_closed = True

    stream = source_stream()

    async def capture_stream():
        if entry_point == "plugin":
            return await controller.capture_plugin_streaming(
                stream,
                event,
                mode="direct",
            )
        return await controller.capture_streaming(stream, event)

    if expected_exception is None:
        await capture_stream()
    else:
        with pytest.raises(expected_exception):
            await capture_stream()

    message_id = f"{'plugin_direct' if entry_point == 'plugin' else 'core_stream'}-1"
    outputs = get_interaction_turn_visible_outputs(event)
    if expected_exception is None:
        assert len(outputs) == 1
        assert outputs[0]["text"] == "firstsecond"
    else:
        assert outputs == []

    receipt = get_interaction_turn_delivery_receipts(event)[0]
    assert receipt["message_id"] == message_id
    assert receipt["status"] == expected_status
    assert receipt["physical_status"] == (
        "delivered" if expected_status == "delivered" else "unknown"
    )
    assert receipt["completion_status"] == (
        "completed" if expected_status == "delivered" else "not_attempted"
    )
    assert receipt["failure_stage"] == (
        None if expected_status == "delivered" else "physical_send"
    )
    assert event.source_closed


@pytest.mark.asyncio
async def test_respond_stage_delegates_interaction_completion_once():
    class Controller:
        def __init__(self):
            self.complete = AsyncMock(return_value=True)

        async def complete_visible_delivery(self, event):
            return await self.complete(event)

    class Event:
        def __init__(self, controller):
            self.controller = controller

        def get_extra(self, key, default=None):
            if key == "_interaction_output_controller":
                return self.controller
            return default

    controller = Controller()
    event = Event(controller)

    completed = await RespondStage()._dispatch_after_message_sent(event)

    assert completed is True
    controller.complete.assert_awaited_once_with(event)


@pytest.mark.asyncio
async def test_immediate_text_override_keeps_persona_tool_rich_output():
    class Event:
        def __init__(self):
            self._extras = {"_interaction_emitting_immediate_reply": True}

        def get_extra(self, key, default=None):
            return self._extras.get(key, default)

        def set_extra(self, key, value):
            self._extras[key] = value

    controller = object.__new__(InteractionOutputController)
    delivered = []
    controller._collect_result_contributions = AsyncMock(
        return_value=[
            InteractionResultContribution(
                plugin_id="reply_override",
                final_text_override="rewritten reply",
            )
        ]
    )
    controller._next_output_segment_id = lambda _event, _kind: "segment-1"
    controller.materialize_immediate_interaction_outbound_message = AsyncMock(
        side_effect=lambda _event, message, **_kwargs: (message, {})
    )
    controller._prepare_model_expression = AsyncMock(
        side_effect=lambda _event, message, **_kwargs: message
    )
    controller._deliver_visible_message = AsyncMock(
        side_effect=lambda _event, message, **_kwargs: delivered.append(message) or []
    )
    controller.build_platform_output_base_extras = (
        lambda _event, **_kwargs: {}
    )
    controller._record_visible_output = Mock()

    await controller.capture_message_chain(
        MessageChain([Plain("original reply"), Image("attachment.png")]),
        Event(),
    )

    assert len(delivered) == 1
    assert delivered[0].get_plain_text() == "rewritten reply"
    assert [type(component) for component in delivered[0].chain] == [Plain, Image]


@pytest.mark.asyncio
async def test_rejected_segmented_text_override_preserves_original_visible_reply():
    class Event:
        unified_msg_origin = "qq:FriendMessage:user-1"

        def __init__(self):
            self._extras = {}

        def get_message_type(self):
            return MessageType.FRIEND_MESSAGE

        def get_extra(self, key, default=None):
            return self._extras.get(key, default)

        def set_extra(self, key, value):
            self._extras[key] = value

    controller = object.__new__(InteractionOutputController)
    delivered = []
    reply_contexts = []
    controller.plugin_context = SimpleNamespace(
        list_interaction_reply_ready_consumers=lambda *, event: [
            SimpleNamespace(enqueue_reply_ready=reply_contexts.append)
        ]
    )
    controller._collect_result_contributions = AsyncMock(
        return_value=[
            InteractionResultContribution(
                plugin_id="rewrite",
                final_text_override="unmappable rewrite",
            )
        ]
    )
    controller._next_output_segment_id = lambda _event, _kind: "segment-1"
    controller._deliver_ready_persona_segments = AsyncMock(return_value=None)
    controller.materialize_immediate_interaction_outbound_message = AsyncMock(
        side_effect=lambda _event, message, **_kwargs: (message, {})
    )
    controller._prepare_model_expression = AsyncMock(
        side_effect=lambda _event, message, **_kwargs: message
    )
    controller._deliver_visible_message = AsyncMock(
        side_effect=lambda _event, message, **_kwargs: delivered.append(message) or []
    )
    controller._apply_post_materialization_contributions = AsyncMock()
    controller.build_platform_output_base_extras = lambda _event, **_kwargs: {}
    controller._record_visible_output = Mock()
    persona = PersonaExpressionResult(
        segments=[
            PersonaExpressionSegment(speech="original ", actions=["look_left"]),
            PersonaExpressionSegment(speech="reply", actions=["look_right"]),
        ],
        metadata={"interaction.persona_result_id": "result-1"},
    )

    event = Event()
    ensure_interaction_turn_state(event, turn_id="turn-persona-reply")
    set_interaction_turn_runtime_config(
        event,
        {
            "platform_settings": {
                "persona_body_reaction_source_sessions": [event.unified_msg_origin]
            }
        },
    )
    controller.confirm_persona_reply_route(event)
    await controller.emit_immediate_spoken_reply(persona, event)

    assert len(delivered) == 1
    assert delivered[0].get_plain_text() == "original reply"
    assert [(item.source_kind, item.assistant_text) for item in reply_contexts] == [
        ("persona_reply", "original reply")
    ]


@pytest.mark.asyncio
async def test_immediate_output_policy_suppression_skips_materialization_and_delivery():
    class Event:
        def __init__(self):
            self._extras = {"_interaction_emitting_immediate_reply": True}

        def get_extra(self, key, default=None):
            return self._extras.get(key, default)

        def set_extra(self, key, value):
            self._extras[key] = value

    controller = object.__new__(InteractionOutputController)
    controller._collect_result_contributions = AsyncMock(return_value=[])
    controller._next_output_segment_id = lambda _event, _kind: "segment-1"
    controller._prepare_model_expression = AsyncMock(return_value=None)
    controller.materialize_immediate_interaction_outbound_message = AsyncMock()
    controller._deliver_visible_message = AsyncMock()
    controller._record_visible_output = Mock()
    event = Event()

    delivered = await controller.capture_message_chain(
        MessageChain([Plain("blocked reply")]),
        event,
    )

    assert delivered is False
    assert get_interaction_turn_immediate_reply(event) is None
    controller.materialize_immediate_interaction_outbound_message.assert_not_awaited()
    controller._deliver_visible_message.assert_not_awaited()
    controller._record_visible_output.assert_not_called()


@pytest.mark.asyncio
async def test_plugin_persona_output_forwards_structured_result_and_components():
    class Event:
        def __init__(self):
            self._extras = {}
            self.message_str = "source reply"
            self.session_id = "session-1"
            self.unified_msg_origin = "test:session-1"

        def get_extra(self, key, default=None):
            return self._extras.get(key, default)

        def set_extra(self, key, value):
            self._extras[key] = value

        def get_platform_id(self):
            return "test"

    controller = object.__new__(InteractionOutputController)
    delivered = []
    observed_views = []
    delivery_extras = []

    class Contributor:
        plugin_id = "persona-output-test"

        async def collect(self, _event, _plugin_context, view):
            observed_views.append(view)
            return InteractionResultContribution(
                plugin_id=self.plugin_id,
                platform_extras={"persona_result_extra": "kept"},
                client_objects=[{"type": "persona-state", "value": "kept"}],
            )

    controller.plugin_context = SimpleNamespace(
        list_interaction_result_contributors=lambda *, event: [Contributor()]
    )
    controller._get_interaction_config = lambda _event: SimpleNamespace(
        contributor_timeout=1.0
    )
    controller._render_visible_reply = AsyncMock(
        return_value=PersonaExpressionResult(
            speech="rewritten reply",
            actions=["lower_head"],
            tendency={"Sadness": 5},
            effect_calls=[
                PersonaEffectCall(
                    name="motion.nod",
                    arguments={"speed": 1},
                    segment_index=0,
                )
            ],
        )
    )
    controller._next_output_segment_id = lambda _event, _kind: "segment-1"
    controller._begin_plugin_output_transaction = lambda _event: False
    controller._record_plugin_assistant_artifacts = Mock()
    controller._prepare_model_expression = AsyncMock(
        side_effect=lambda _event, message, **_kwargs: message
    )
    controller.materialize_interaction_outbound_message = AsyncMock(
        side_effect=lambda _event, message, **_kwargs: (message, {})
    )
    async def deliver_visible_message(_event, message, **kwargs):
        delivered.append(message)
        delivery_extras.append(kwargs.get("platform_extras"))
        return []

    controller._deliver_visible_message = AsyncMock(side_effect=deliver_visible_message)
    controller._record_visible_output = Mock()
    controller._materialize_finalized_turn = Mock()
    controller._persist_interaction_turn = AsyncMock()
    event = Event()
    event._extras["_turn_id"] = "turn-plugin-persona"
    ensure_interaction_turn_state(event)

    await controller.capture_plugin_output(
        MessageChain([Plain("source reply"), Image("attachment.png")]),
        event,
        mode="persona",
    )

    assert len(delivered) == 1
    assert delivered[0].get_plain_text() == "rewritten reply"
    assert [type(component) for component in delivered[0].chain] == [Plain, Image]
    assert len(observed_views) == 1
    assert observed_views[0].purpose == "plugin_reply"
    assert observed_views[0].final_result == "rewritten reply"
    assert observed_views[0].output_draft["source"] == "plugin"
    assert observed_views[0].actions == ("lower_head",)
    assert observed_views[0].tendency == {"Sadness": 5}
    assert observed_views[0].turn_action == "reply"
    assert observed_views[0].segments[0]["speech"] == "rewritten reply"
    assert observed_views[0].segments[0]["actions"] == ("lower_head",)
    assert observed_views[0].segments[0]["tendency"] == {"Sadness": 5}
    assert observed_views[0].effect_calls[0]["name"] == "motion.nod"
    assert observed_views[0].effect_calls[0]["arguments"] == {"speed": 1}
    assert observed_views[0].effect_calls[0]["segment_index"] == 0
    assert delivery_extras[0]["persona_result_extra"] == "kept"
    assert delivery_extras[0]["client_objects"] == [
        {"type": "persona-state", "value": "kept"}
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("delegated_to_core", "expected_publications"),
    [(False, 1), (True, 0)],
)
async def test_plugin_output_transaction_publishes_only_final_persona_reply(
    delegated_to_core,
    expected_publications,
):
    class Event:
        unified_msg_origin = "qq:FriendMessage:user-1"
        message_str = "source question"

        def __init__(self):
            self._extras = {"_turn_id": "turn-plugin-transaction"}

        def get_extra(self, key, default=None):
            return self._extras.get(key, default)

        def set_extra(self, key, value):
            self._extras[key] = value

        def get_message_type(self):
            return MessageType.FRIEND_MESSAGE

        def get_sender_id(self):
            return "user-1"

        def get_sender_name(self):
            return "User"

    class Consumer:
        plugin_id = "body-reaction-test"

        def __init__(self, delivery_order):
            self.contexts = []
            self.delivery_order = delivery_order

        def enqueue_reply_ready(self, context):
            self.contexts.append(context)
            self.delivery_order.append(f"publish:{context.assistant_text}")
            return True

    event = Event()
    turn_state = ensure_interaction_turn_state(event)
    turn_state.persona_id = "persona-1"
    set_interaction_turn_plugin_output_transaction(event, active=True)
    delivery_order = []
    consumer = Consumer(delivery_order)
    controller = object.__new__(InteractionOutputController)
    controller.plugin_context = SimpleNamespace(
        list_interaction_reply_ready_consumers=lambda *, event: [consumer]
    )
    controller._get_runtime_config = lambda _event: {
        "platform_settings": {
            "persona_body_reaction_source_sessions": [
                "qq:FriendMessage:user-1"
            ]
        }
    }
    controller._get_interaction_config = lambda _event: SimpleNamespace()
    controller._render_visible_reply = AsyncMock(
        side_effect=lambda _event, request: PersonaExpressionResult(
            speech=request.source_text
        )
    )
    controller._collect_result_contributions = AsyncMock(return_value=[])
    controller._prepare_model_expression = AsyncMock(
        side_effect=lambda _event, message, **_kwargs: message
    )
    output_sequence = 0

    def next_output_segment_id(_event, _kind):
        nonlocal output_sequence
        output_sequence += 1
        return f"output-{output_sequence}"

    controller._next_output_segment_id = next_output_segment_id
    controller.build_platform_output_base_extras = lambda *_args, **_kwargs: {}
    controller._apply_post_materialization_contributions = AsyncMock()
    controller.materialize_interaction_outbound_message = AsyncMock(
        side_effect=lambda _event, message, **_kwargs: (message, {})
    )

    async def deliver_visible_message(
        _event,
        _message,
        *,
        semantic_text,
        output_segment_id,
        **_kwargs,
    ):
        delivery_order.append(f"deliver:{semantic_text}")
        return [output_segment_id]

    controller._deliver_visible_message = AsyncMock(
        side_effect=deliver_visible_message
    )
    controller._materialize_finalized_turn = Mock()
    controller._persist_interaction_turn = AsyncMock()

    assert await controller.capture_plugin_output(
        MessageChain([Plain("intermediate output")]),
        event,
        mode="persona",
    )
    assert await controller.capture_plugin_output(
        MessageChain([Image("attachment.png")]),
        event,
        mode="direct",
    )
    assert await controller.capture_plugin_output(
        MessageChain([Plain("final output")]),
        event,
        mode="persona",
    )
    assert delivery_order == []
    assert turn_state.visible_outputs == []

    await controller.finalize_plugin_output_transaction(
        event,
        delegated_to_core=delegated_to_core,
    )

    assert len(consumer.contexts) == expected_publications
    if expected_publications:
        assert consumer.contexts[0].assistant_text == "final output"
        assert consumer.contexts[0].source_kind == "plugin_persona"
        assert delivery_order[0] == "publish:final output"
    else:
        assert delivery_order[0] == "deliver:intermediate output"
    assert delivery_order[-3:] == [
        "deliver:intermediate output",
        "deliver:",
        "deliver:final output",
    ]
    assert turn_state.plugin_output_transaction_pending_deliveries == []
    assert [output["text"] for output in turn_state.visible_outputs] == [
        "intermediate output",
        "final output",
    ]
    assert [
        output["memory_relevant"] for output in turn_state.visible_outputs
    ] == ([False, False] if delegated_to_core else [False, True])


@pytest.mark.asyncio
async def test_t2i_keeps_components_after_the_leading_text(monkeypatch):
    controller = object.__new__(InteractionOutputController)
    controller.platform_settings = {}
    controller._get_runtime_config = lambda _event: {
        "t2i_word_threshold": 1,
        "t2i_strategy": "local",
    }
    controller._register_interaction_t2i_file_if_needed = AsyncMock(return_value=None)
    monkeypatch.setattr(
        "astrbot.core.interaction.output_controller.html_renderer.render_t2i",
        AsyncMock(return_value="https://example.invalid/rendered.png"),
    )
    attachment = Image("attachment.png")
    message = MessageChain([Plain("long text " * 8), attachment]).use_t2i(True)

    event = object()
    rendered, metadata = await controller._apply_interaction_t2i(
        event, message, options=controller._resolve_outbound_options(event)
    )

    assert metadata["delivered_as"] == "image"
    assert [type(component) for component in rendered.chain] == [Image, Image]
    assert rendered.chain[1] is attachment


def test_plugin_lifecycle_target_does_not_override_tool_target(monkeypatch):
    plugin_module = "test_plugins.work_tools"
    monkeypatch.setitem(
        star_map,
        plugin_module,
        StarMetadata(
            name="work tools",
            root_dir_name="work_tools",
            interaction_runtime_target="core",
        ),
    )
    tool = FunctionTool(
        name="work_tool",
        description="A work execution tool.",
        parameters={"type": "object", "properties": {}},
        handler_module_path=plugin_module,
    )

    class Event:
        def __init__(self, target=None):
            self._extras = {
                "_interaction_enabled": True,
                "_astrbot_config": {
                    "interaction_middleware": {
                        "plugin_capability_targets": (
                            {"work tools": {"llm_hooks": target}} if target else {}
                        )
                    }
                },
            }

        def get_extra(self, key, default=None):
            return self._extras.get(key, default)

    declared_core_event = Event()
    assert tool_supports_runtime_target(
        declared_core_event, tool, PLUGIN_RUNTIME_TARGET_CORE
    )

    lifecycle_overridden_event = Event("personal_expression")
    assert not tool_supports_runtime_target(
        lifecycle_overridden_event,
        tool,
        PLUGIN_RUNTIME_TARGET_PERSONAL_EXPRESSION,
    )
    assert tool_supports_runtime_target(
        lifecycle_overridden_event,
        tool,
        PLUGIN_RUNTIME_TARGET_CORE,
    )


def test_star_runtime_target_declaration_is_registered():
    plugin_module = "test_plugins.declared_runtime_target"
    declared_plugin = type(
        "DeclaredRuntimeTargetPlugin",
        (Star,),
        {
            "__module__": plugin_module,
            "interaction_runtime_target": "core",
        },
    )

    try:
        assert star_map[declared_plugin.__module__].interaction_runtime_target == "core"
    finally:
        metadata = star_map.pop(plugin_module, None)
        if metadata in star_registry:
            star_registry.remove(metadata)
