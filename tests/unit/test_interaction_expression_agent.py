import json
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot.api.event.filter import (
    on_persona_expression_segment_ready,
    on_persona_expression_stream_finished,
)
from astrbot.core.agent.tool import FunctionTool, ToolSet
from astrbot.core.astr_agent_context import AstrAgentContext
from astrbot.core.capabilities import CapabilitySnapshot
from astrbot.core.interaction.collectors import PersonaVisibleReplyCollector
from astrbot.core.interaction.effects import PersonaEffectCall, PersonaEffectSpec
from astrbot.core.interaction.expression_agent import (
    PERSONA_TENDENCY_DIMENSIONS,
    InteractionExpressionAgent,
    InteractionExpressionError,
    PersonaExpressionIntent,
    PersonaExpressionRequest,
    PersonaExpressionResult,
    PersonaExpressionSegment,
    PersonaSegmentStreamParser,
    _build_expression_prompt,
    build_persona_effect_batch_tool_parameters,
    build_persona_expression_output_contract,
    build_persona_expression_tool_parameters,
    build_persona_runtime_system_prompt,
    extract_persona_effect_calls,
    extract_persona_expression_result,
    resolve_deepseek_first_turn_reasoning_marker,
    validate_persona_expression_result,
)
from astrbot.core.interaction.turn_state import set_interaction_turn_immediate_reply
from astrbot.core.interaction.types import (
    InteractionAgentConfig,
    PersonalResponseAction,
)
from astrbot.core.message.components import Image
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.output_contract import CompiledOutputContract
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.prompt.context_types import ContextPack, ContextSlot
from astrbot.core.prompt.render import (
    PROMPT_APPLY_RESULT_EXTRA_KEY,
    PromptRenderEngine,
    PromptRenderProfile,
    PromptTarget,
)
from astrbot.core.prompt.render.interfaces import RenderResult
from astrbot.core.provider.entities import LLMResponse, ProviderRequest
from astrbot.core.star.star_handler import (
    PERSONA_SEGMENT_STREAM_SAFE_KEY,
    EventType,
)


def _provider_context_text(call: dict) -> str:
    return "\n".join(str(message) for message in call.get("contexts", []))


def _persona_payload(speech: str = "", **overrides):
    payload = {
        "turn_action": "reply",
        "segments": [
            {
                "speech": speech,
                "actions": [],
                "tendency": dict.fromkeys(PERSONA_TENDENCY_DIMENSIONS, 0),
            }
        ],
    }
    payload.update(overrides)
    return payload


@pytest.mark.parametrize("record,reason", [
    ({"turn_action": "reply", "segments": []}, "persona_stream_nonstream_expression"),
    ({"v": "1", "record": "header", "turn_action": "reply"}, "persona_stream_invalid_version_type"),
    ({"v": True, "record": "header", "turn_action": "reply"}, "persona_stream_invalid_version_type"),
    ({"v": 2, "record": "header", "turn_action": "reply"}, "persona_stream_unsupported_version"),
])
def test_segment_stream_reports_wrong_wire_format(record, reason):
    parser = PersonaSegmentStreamParser(PersonaExpressionRequest(require_turn_action=True))
    parser.feed(json.dumps(record))
    with pytest.raises(InteractionExpressionError) as failure:
        parser.finish()
    assert failure.value.reason == reason
    assert parser.diagnostics["header_seen"] is False
    assert "response_tail" not in parser.diagnostics


@pytest.mark.parametrize(("separator", "with_version"), [("\n", False), ("\r\n \t\r\n\r\n", True)])
def test_persona_segment_stream_parser_handles_fragmented_records(separator, with_version):
    tendency = dict.fromkeys(PERSONA_TENDENCY_DIMENSIONS, 0)
    records = [
        {"record": "header", "turn_action": "reply"},
        {
            "record": "segment_start",
            "actions": [],
            "tendency": tendency,
        },
        {"record": "speech_delta", "text": "你好"},
        {"record": "speech_delta", "text": "，世界。"},
        {"record": "segment_end"},
        {"record": "finish", "effect_calls": []},
    ]
    if with_version:
        records = [{"v": 1, **record} for record in records]
    wire = separator.join(json.dumps(record, ensure_ascii=False) for record in records)
    wire += separator
    parser = PersonaSegmentStreamParser(
        PersonaExpressionRequest(require_turn_action=True)
    )

    emitted = []
    for chunk in (wire[:37], wire[37:119], wire[119:]):
        emitted.extend(parser.feed(chunk))
    emitted.extend(parser.feed("\r\n \t\r\n"))
    result = parser.finish()

    assert [item["type"] for item in emitted] == [
        "header",
        "segment_start",
        "speech_delta",
        "speech_delta",
        "segment_end",
    ]
    assert [item["text"] for item in emitted if item["type"] == "speech_delta"] == [
        "你好",
        "，世界。",
    ]
    assert result.speech == "你好，世界。"
    assert result.segment_mappings == (
        {
            "speech": "你好，世界。",
            "actions": [],
            "tendency": tendency,
        },
    )


def test_persona_segment_stream_accepts_missing_or_partial_tendency():
    records = [
        {"record": "header", "turn_action": "reply"},
        {
            "record": "segment_start",
            "actions": [],
            "tendency": {"Joy": "4", "Unknown": 9},
        },
        {"record": "speech_delta", "text": "可以。"},
        {"record": "segment_end"},
        {"record": "finish", "effect_calls": []},
    ]
    parser = PersonaSegmentStreamParser(
        PersonaExpressionRequest(require_turn_action=True)
    )
    for record in records:
        parser.feed(json.dumps(record) + "\n")
    result = parser.finish()

    assert result.speech == "可以。"
    assert result.tendency["Joy"] == 4
    assert result.tendency["Trust"] == 0

    missing_parser = PersonaSegmentStreamParser(
        PersonaExpressionRequest(require_turn_action=True)
    )
    for record in (
        {"record": "header", "turn_action": "reply"},
        {"record": "segment_start", "actions": []},
        {"record": "speech_delta", "text": "也可以。"},
        {"record": "segment_end"},
        {"record": "finish", "effect_calls": []},
    ):
        missing_parser.feed(json.dumps(record) + "\n")
    assert missing_parser.finish().tendency == dict.fromkeys(
        PERSONA_TENDENCY_DIMENSIONS,
        0,
    )


def test_repaired_stream_preserves_speech_and_dispatches_eof_tail():
    import asyncio

    from astrbot.core.prompt.json_recovery import parse_json_record

    assert parse_json_record('{"a":{},"b":[],}') == {"a": {}, "b": []}

    async def run():
        parser = PersonaSegmentStreamParser(PersonaExpressionRequest(require_turn_action=True))
        records = [
            "{'record':'header','turn_action':'reply',}",
            json.dumps({"record": "segment_start", "actions": [],
                        "tendency": dict.fromkeys(PERSONA_TENDENCY_DIMENSIONS, 0)}),
            json.dumps({"record": "speech_delta", "text": "已有的回复。"}),
        ]
        wire = "\n".join(records)
        events = [record async for record in parser.feed_async(
            wire, plugin_context=None, event=None,
        )]
        assert not any(record["type"] == "speech_delta" for record in events)
        events.extend([record async for record in parser.feed_async(
            "", plugin_context=None, event=None, final=True,
        )])
        events.extend(parser.recover_normal_end())
        result = parser.finish()
        assert result.speech == "已有的回复。"
        assert [record["type"] for record in events] == [
            "header", "segment_start", "speech_delta", "segment_end",
        ]
        assert parser.wire_text == wire

    asyncio.run(run())


def test_repaired_stream_rejects_duplicate_fields_and_missing_speech_content():
    import asyncio

    async def run():
        for wire, reason in (
            ('{"v":1,"v":2,"record":"header","turn_action":"reply"}\n',
             "persona_stream_duplicate_field"),
            ('{"record":"speech_delta","text":"未完成',
             "persona_stream_invalid_json"),
        ):
            parser = PersonaSegmentStreamParser(PersonaExpressionRequest(require_turn_action=True))
            with pytest.raises(InteractionExpressionError) as failure:
                _ = [record async for record in parser.feed_async(
                    wire, plugin_context=None, event=None, final=True,
                )]
            assert failure.value.reason == reason

    asyncio.run(run())


def test_persona_segment_stream_accepts_identical_redundant_fields():
    import asyncio

    async def run():
        parser = PersonaSegmentStreamParser(
            PersonaExpressionRequest(require_turn_action=True)
        )
        wire = (
            '{"record":"header","record":"header","turn_action":"reply"}\n'
            '{"record":"segment_start","actions":[],"actions":[],"tendency":'
            + json.dumps(dict.fromkeys(PERSONA_TENDENCY_DIMENSIONS, 0), ensure_ascii=False)
            + '}\n'
            '{"record":"speech_delta","text":"可以。"}\n'
            '{"record":"segment_end"}\n'
            '{"record":"finish","effect_calls":[]}\n'
        )
        _ = [record async for record in parser.feed_async(
            wire, plugin_context=None, event=None, final=True,
        )]

        result = parser.finish()

        assert result.speech == "可以。"

    asyncio.run(run())


def test_persona_segment_stream_parser_rejects_empty_reply():
    parser = PersonaSegmentStreamParser(
        PersonaExpressionRequest(require_turn_action=True)
    )
    parser.feed(
        '{"record":"header","turn_action":"reply"}\n'
        '{"record":"finish","effect_calls":[]}\n'
    )

    with pytest.raises(InteractionExpressionError):
        parser.finish()


def test_persona_segment_stream_discards_empty_segments_before_emitting_intent():
    tendency = dict.fromkeys(PERSONA_TENDENCY_DIMENSIONS, 0)
    parser = PersonaSegmentStreamParser(
        PersonaExpressionRequest(require_turn_action=True)
    )
    records = [
        {"record": "header", "turn_action": "reply"},
        {"record": "segment_start", "actions": ["上下点头"], "tendency": tendency},
        {"record": "speech_delta", "text": " \n"},
        {"record": "segment_end"},
        {"record": "segment_start", "actions": [], "tendency": tendency},
        {"record": "speech_delta", "text": "你好。"},
        {"record": "segment_end"},
        {"record": "finish", "effect_calls": []},
    ]

    emitted = []
    for record in records:
        emitted.extend(parser.feed(json.dumps(record, ensure_ascii=False) + "\n"))

    result = parser.finish()

    assert [event["type"] for event in emitted] == [
        "header", "segment_start", "speech_delta", "segment_end",
    ]
    assert emitted[1]["actions"] == []
    assert result.segment_mappings == (
        {
            "speech": "你好。",
            "actions": [],
            "tendency": tendency,
        },
    )


def test_persona_segment_stream_parser_rejects_core_route_action():
    parser = PersonaSegmentStreamParser(
        PersonaExpressionRequest(require_turn_action=True)
    )
    with pytest.raises(InteractionExpressionError, match="invalid_turn_action"):
        parser.feed('{"record":"header","turn_action":"delegate"}\n')


def test_persona_segment_stream_parser_accepts_silent_without_segments():
    parser = PersonaSegmentStreamParser(
        PersonaExpressionRequest(require_turn_action=True, allow_silent=True)
    )
    parser.feed(
        '{"record":"header","turn_action":"silent"}\n'
        '{"record":"finish","effect_calls":[]}\n'
    )

    result = parser.finish()

    assert result.turn_action is PersonalResponseAction.SILENT
    assert result.segments == []


def test_persona_segment_ready_hook_is_registered_as_public_event(monkeypatch):
    registrations = []

    monkeypatch.setattr(
        "astrbot.core.star.register.star_handler.get_handler_or_create",
        lambda handler, event_type, **kwargs: registrations.append(
            (handler, event_type, kwargs)
        ),
    )

    async def handler(_event, **_kwargs):
        return None

    decorated = on_persona_expression_segment_ready(priority=42)(handler)
    on_persona_expression_stream_finished(priority=17)(handler)

    assert decorated is handler
    assert registrations == [
        (handler, EventType.OnPersonaExpressionSegmentReadyEvent, {"priority": 42}),
        (
            handler,
            EventType.OnPersonaExpressionStreamFinishedEvent,
            {"priority": 17},
        ),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream_safe", [False, True])
async def test_olv_segment_stream_skips_incompatible_hooks(
    monkeypatch,
    stream_safe,
):
    class Provider:
        @staticmethod
        def support_stream():
            return True

        @staticmethod
        async def text_chat_stream(**_kwargs):
            if False:
                yield None

    event = SimpleNamespace(
        get_platform_name=lambda: "olv_pet_adapter",
        get_extra=lambda key, default=None: (
            True
            if key == "_interaction_persona_segment_stream_requested"
            else default
        ),
    )
    provider = Provider()
    monkeypatch.setattr(
        "astrbot.core.interaction.expression_agent.star_handlers_registry.get_handlers_by_event_type",
        lambda event_type, **_kwargs: (
            [
                SimpleNamespace(
                        handler_module_path="test.plugin",
                        extras_configs={PERSONA_SEGMENT_STREAM_SAFE_KEY: stream_safe},
                )
            ]
            if event_type is EventType.OnLLMRequestEvent
            else []
        ),
    )
    monkeypatch.setattr(
        "astrbot.core.interaction.expression_agent.plugin_supports_runtime_target",
        lambda *_args: True,
    )
    resolve_provider = AsyncMock(return_value=(provider, "provider-1"))
    monkeypatch.setattr(
        "astrbot.core.interaction.expression_agent.resolve_interaction_chat_provider",
        resolve_provider,
    )
    agent = InteractionExpressionAgent()
    agent._list_persona_effects = lambda *_args: []
    generate_expression = AsyncMock(
        return_value=PersonaExpressionResult(speech="hello")
    )
    agent._generate_expression_with_provider = generate_expression
    config = InteractionAgentConfig(
        expression_output_format="json",
        expression_output_mode="prompt_only",
    )

    result = await agent.generate_segment_stream_expression(
        event,
        object(),
        config,
        PersonaExpressionRequest(),
        emit_record=AsyncMock(),
        message_id="message-1",
    )
    assert result.speech == "hello"
    resolve_provider.assert_awaited_once()
    generate_expression.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("hook_stopped", [False, True])
async def test_persona_segment_ready_hook_receives_validated_segment_identity(
    monkeypatch,
    hook_stopped,
):
    tendency = dict.fromkeys(PERSONA_TENDENCY_DIMENSIONS, 0)
    wire = "\n".join(
        json.dumps(record)
        for record in (
            {"record": "header", "turn_action": "reply"},
            {
                "record": "segment_start",
                "actions": ["look_left"],
                "tendency": tendency,
            },
            {"record": "speech_delta", "text": "hello"},
            {"record": "segment_end"},
            {"record": "finish", "effect_calls": []},
        )
    ) + "\n"

    class Chain:
        type = "normal"

        @staticmethod
        def get_plain_text():
            return wire

    class Runner:
        async def reset(self, **_kwargs):
            return None

        async def step_until_done(self, _limit):
            yield SimpleNamespace(
                type="streaming_delta",
                data={"chain": Chain()},
            )

        @staticmethod
        def get_final_llm_resp():
            return SimpleNamespace(
                role="assistant",
                tools_call_name=[],
                completion_text=wire,
                raw_completion=None,
            )

    class RunnerFactory:
        def __class_getitem__(cls, _context):
            return lambda: runner

    event = SimpleNamespace(
        session_id="session-1",
        get_extra=lambda key, default=None: {"_turn_id": "turn-1"}.get(
            key,
            default,
        ),
        get_platform_id=lambda: "webchat",
    )
    lifecycle = SimpleNamespace(
        lifecycle_id="persona-result-1",
        tool_execution_count=0,
        expose_request=nullcontext,
    )
    prepared = SimpleNamespace(
        req=PersonaExpressionRequest(require_turn_action=True),
        render_result=SimpleNamespace(
            metadata={
                "persona_effect_specs": [],
                "expression_output_format": "json",
                "expression_output_mode": "prompt_only",
            }
        ),
        provider_request=SimpleNamespace(
            output_contract=None,
            compiled_output_contract=None,
            func_tool=ToolSet(),
        ),
        run_context=SimpleNamespace(context=SimpleNamespace(context=SimpleNamespace())),
        lifecycle=lifecycle,
    )
    runner = Runner()
    monkeypatch.setattr(
        "astrbot.core.interaction.expression_agent.ToolLoopAgentRunner",
        RunnerFactory,
    )

    observed = []

    async def observe_hook(_event, hook_type, **kwargs):
        if hook_type is EventType.OnPersonaExpressionSegmentIntentReadyEvent:
            observed.append(("intent_hook", kwargs))
            return False
        assert hook_type is EventType.OnPersonaExpressionSegmentReadyEvent
        kwargs["segment"]["speech"] = "sanitized"
        observed.append(("hook", kwargs))
        return hook_stopped

    monkeypatch.setattr(
        "astrbot.core.interaction.expression_agent.call_event_hook",
        observe_hook,
    )

    async def capture_record(record):
        observed.append(("record", record["type"], record.get("segment")))

    run = InteractionExpressionAgent()._run_persona_agent(
        event,
        InteractionAgentConfig(),
        object(),
        prepared,
        segment_stream_callback=capture_record,
        segment_message_id="message-1",
    )
    if hook_stopped:
        with pytest.raises(InteractionExpressionError) as exc_info:
            await run
        assert exc_info.value.reason == "persona_segment_ready_hook_stopped"
    else:
        _, _, result = await run
        assert result.speech == "hello"
    assert [item[1] for item in observed if item[0] == "record"] == [
        "header",
        "segment_start",
        "speech_delta",
        "segment_end",
    ]
    intent_hook = next(item[1] for item in observed if item[0] == "intent_hook")
    assert intent_hook == {
        "turn_id": "turn-1",
        "persona_result_id": "persona-result-1",
        "segment_index": 0,
        "message_id": "message-1",
        "actions": ["look_left"],
        "tendency": tendency,
        "turn_action": PersonalResponseAction.REPLY,
        "execution_surface": "personal_expression",
    }
    assert observed[-2][0] == "hook"
    assert observed[-1][1] == "segment_end"
    assert observed[-1][2]["speech"] == "sanitized"
    assert observed[-2][1] == {
        "turn_id": "turn-1",
        "persona_result_id": "persona-result-1",
        "segment_index": 0,
        "message_id": "message-1",
        "segment": {
            "speech": "sanitized",
            "actions": ["look_left"],
            "tendency": tendency,
        },
        "turn_action": PersonalResponseAction.REPLY,
        "execution_surface": "personal_expression",
    }


@pytest.mark.asyncio
async def test_local_expression_notifies_consumers_with_fresh_identity(monkeypatch):
    class Event:
        session_id = "local-fallback"

        def __init__(self):
            self._extras = {"provider_request": "original"}

        def get_extra(self, key, default=None):
            return self._extras.get(key, default)

        def set_extra(self, key, value):
            self._extras[key] = value

    observed = []

    async def consume_result(event, hook_type, result, **kwargs):
        assert hook_type.name == "OnPersonaExpressionResultEvent"
        assert kwargs["execution_surface"] == "personal_expression"
        active_request = event.get_extra("provider_request")
        assert active_request.metadata["interaction.local_fallback"] is True
        assert active_request.metadata["interaction.persona_expression_intent"] == {
            "kind": "reply",
            "source": "user_message",
            "phase": "immediate",
        }
        observed.append(result)
        return False

    monkeypatch.setattr(
        "astrbot.core.interaction.expression_agent.call_event_hook", consume_result
    )
    event = Event()
    agent = InteractionExpressionAgent()
    request = PersonaExpressionRequest(
        intent=PersonaExpressionIntent(source="user_message", phase="immediate")
    )
    first = await agent.publish_local_expression(
        event, speech="服务暂不可用", request=request
    )
    second = await agent.publish_local_expression(
        event, speech="服务暂不可用", request=request
    )
    assert observed == [first, second]
    assert first.speech_segments == ("服务暂不可用",)
    assert first.metadata["interaction.persona_result_id"]
    assert (
        first.metadata["interaction.persona_result_id"]
        != second.metadata["interaction.persona_result_id"]
    )
    assert event.get_extra("provider_request") == "original"


def _persona_capabilities(tools: ToolSet) -> CapabilitySnapshot:
    return CapabilitySnapshot(
        target="personal_expression",
        persona_id=None,
        selection_mode="test",
        tools=tuple(tools),
    )


def test_persona_expression_empty_result_without_effects_is_rejected():
    with pytest.raises(InteractionExpressionError) as exc_info:
        validate_persona_expression_result(
            PersonaExpressionRequest(),
            PersonaExpressionResult(speech=""),
        )

    assert exc_info.value.reason == "empty_output"


def test_persona_speech_truncation_preserves_segment_boundaries():
    result = PersonaExpressionResult(
        segments=[
            PersonaExpressionSegment(speech="AB"),
            PersonaExpressionSegment(speech="CDE"),
            PersonaExpressionSegment(speech="FGHI"),
        ],
    )

    result.truncate_speech(5)

    assert result.speech == "ABCDE"
    assert result.speech_segments == ("AB", "CDE", "")


def test_personal_response_plan_requires_an_allowed_action_and_reply():
    request = PersonaExpressionRequest(require_turn_action=True)

    with pytest.raises(InteractionExpressionError) as exc_info:
        validate_persona_expression_result(
            request,
            PersonaExpressionResult(
                speech="我来处理。",
                turn_action=None,
            ),
        )

    assert exc_info.value.reason == "missing_personal_response_action"

    with pytest.raises(ValueError):
        PersonalResponseAction("delegate")


def test_personal_response_plan_allows_empty_silent_only_for_group_candidate():
    silent = PersonaExpressionResult(turn_action=PersonalResponseAction.SILENT)

    with pytest.raises(InteractionExpressionError) as exc_info:
        validate_persona_expression_result(
            PersonaExpressionRequest(require_turn_action=True),
            silent,
        )

    assert exc_info.value.reason == "disallowed_personal_response_action"

    validate_persona_expression_result(
        PersonaExpressionRequest(require_turn_action=True, allow_silent=True),
        silent,
    )


def test_personal_response_plan_schema_requires_turn_action():
    schema = build_persona_expression_tool_parameters(
        allowed_turn_actions=(
            PersonalResponseAction.REPLY,
            PersonalResponseAction.SILENT,
        ),
    )

    assert schema["required"] == [
        "turn_action",
        "segments",
    ]
    assert schema["properties"]["turn_action"]["enum"] == [
        "reply",
        "silent",
    ]
    description = schema["properties"]["turn_action"]["description"]
    assert "complete the visible response in Personal" in description
    assert "delegate" not in description
    assert "emit no visible response" in description


def test_persona_response_schema_describes_reply_only_calls_accurately():
    schema = build_persona_expression_tool_parameters(
        allowed_turn_actions=(PersonalResponseAction.REPLY,)
    )

    description = schema["properties"]["turn_action"]["description"]
    assert description == (
        "Allowed turn_action values: complete the visible response in Personal"
    )


def test_persona_expression_schema_contains_canonical_structured_fields():
    schema = build_persona_expression_tool_parameters(
        allowed_turn_actions=(
            PersonalResponseAction.REPLY,
            PersonalResponseAction.SILENT,
        ),
    )

    assert set(schema["properties"]) == {
        "turn_action",
        "segments",
    }
    assert schema["additionalProperties"] is False
    assert schema["properties"]["turn_action"]["type"] == "string"
    assert schema["properties"]["turn_action"]["enum"] == [
        "reply",
        "silent",
    ]
    assert schema["properties"]["turn_action"]["description"] == (
        "Allowed turn_action values: complete the visible response in Personal; "
        "emit no visible response; segments must be empty"
    )
    segment_schema = schema["properties"]["segments"]["items"]
    assert segment_schema["additionalProperties"] is False
    assert segment_schema["required"] == [
        "speech",
        "actions",
    ]
    tendency = segment_schema["properties"]["tendency"]
    assert "type" not in tendency
    assert "description" in tendency


def test_persona_expression_accepts_inclusive_tendency_boundaries():
    result = PersonaExpressionResult(
        segments=[
            PersonaExpressionSegment(
                speech="hello",
                tendency={
                    dimension: 0 if index % 2 == 0 else 10
                    for index, dimension in enumerate(PERSONA_TENDENCY_DIMENSIONS)
                },
            )
        ],
    )

    validate_persona_expression_result(PersonaExpressionRequest(), result)


def test_persona_expression_clamps_out_of_range_tendency_values():
    result = PersonaExpressionResult(
        speech="hello",
        tendency={
            **dict.fromkeys(PERSONA_TENDENCY_DIMENSIONS, 5),
            "Joy": -3,
            "Anger": 17,
        },
    )

    validate_persona_expression_result(PersonaExpressionRequest(), result)

    assert result.tendency["Joy"] == 0
    assert result.tendency["Anger"] == 10


def test_persona_expression_parser_clamps_out_of_range_tendency_values():
    payload = _persona_payload("hello")
    payload["segments"][0]["tendency"]["Joy"] = -2
    payload["segments"][0]["tendency"]["Anger"] = 12
    response = LLMResponse(
        role="assistant",
        completion_text="",
        tools_call_name=["persona_expression"],
        tools_call_args=[payload],
    )

    result = extract_persona_expression_result(
        "",
        llm_response=response,
        output_contract=build_persona_expression_output_contract(),
    )

    assert result.tendency["Joy"] == 0
    assert result.tendency["Anger"] == 10


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("actions", [{"name": "lower_head"}]),
        ("actions", json.dumps(["lower_head"])),
        ("spoken_reply", "legacy"),
        ("speech_cues", []),
        ("effect_calls", []),
    ],
)
def test_persona_expression_rejects_invalid_or_legacy_tool_fields(field, value):
    payload = _persona_payload("hello")
    if field in {"actions", "tendency"}:
        payload["segments"][0][field] = value
    else:
        payload[field] = value
    response = LLMResponse(
        role="assistant",
        completion_text="",
        tools_call_name=["persona_expression"],
        tools_call_args=[payload],
    )

    with pytest.raises(InteractionExpressionError):
        extract_persona_expression_result(
            "",
            llm_response=response,
            output_contract=build_persona_expression_output_contract(),
        )


def test_persona_expression_normalizes_incomplete_tendency_without_rejecting_reply():
    payload = _persona_payload("hello")
    payload["segments"][0]["tendency"] = {
        "Joy": "3",
        "Trust": 2.6,
        "Fear": True,
        "Unexpected": 10,
    }
    response = LLMResponse(
        role="assistant",
        completion_text="",
        tools_call_name=["persona_expression"],
        tools_call_args=[payload],
    )

    result = extract_persona_expression_result(
        "",
        llm_response=response,
        output_contract=build_persona_expression_output_contract(),
    )

    assert result.speech == "hello"
    assert result.tendency == {
        "Joy": 3,
        "Trust": 3,
        "Fear": 0,
        "Surprise": 0,
        "Sadness": 0,
        "Disgust": 0,
        "Anger": 0,
        "Anticipation": 0,
    }


def test_persona_expression_accepts_missing_tendency():
    payload = _persona_payload("hello")
    payload["segments"][0]["tendency"] = "not-an-object"

    response = LLMResponse(
        role="assistant",
        completion_text="",
        tools_call_name=["persona_expression"],
        tools_call_args=[payload],
    )

    result = extract_persona_expression_result(
        "",
        llm_response=response,
        output_contract=build_persona_expression_output_contract(),
    )

    assert result.speech == "hello"
    assert result.tendency == dict.fromkeys(PERSONA_TENDENCY_DIMENSIONS, 0)

    missing_payload = _persona_payload("hello again")
    del missing_payload["segments"][0]["tendency"]
    missing_response = LLMResponse(
        role="assistant",
        completion_text="",
        tools_call_name=["persona_expression"],
        tools_call_args=[missing_payload],
    )
    missing_result = extract_persona_expression_result(
        "",
        llm_response=missing_response,
        output_contract=build_persona_expression_output_contract(),
    )
    assert missing_result.speech == "hello again"
    assert missing_result.tendency == dict.fromkeys(
        PERSONA_TENDENCY_DIMENSIONS,
        0,
    )


def test_persona_expression_tool_call_rejects_extra_top_level_fields():
    response = LLMResponse(
        role="assistant",
        completion_text="",
        tools_call_name=["persona_expression"],
        tools_call_args=[{**_persona_payload("hello"), "unexpected": True}],
    )

    with pytest.raises(InteractionExpressionError) as failure:
        extract_persona_expression_result(
            "",
            llm_response=response,
            output_contract=build_persona_expression_output_contract(),
        )

    assert failure.value.reason == "invalid_persona_expression_fields"


def test_persona_expression_allows_effect_only_reply_when_request_explicitly_allows_empty():
    validate_persona_expression_result(
        PersonaExpressionRequest(allow_empty=True),
        PersonaExpressionResult(
            speech="",
            effect_calls=[
                PersonaEffectCall(
                    name="ag99live.motion",
                    arguments={"axes": {"head_yaw": 40}},
                )
            ],
        ),
    )


def test_persona_expression_still_requires_reply_for_first_response_even_with_effect():
    with pytest.raises(InteractionExpressionError):
        validate_persona_expression_result(
            PersonaExpressionRequest(),
            PersonaExpressionResult(
                speech="",
                effect_calls=[
                    PersonaEffectCall(
                        name="ag99live.motion",
                        arguments={"axes": {"head_yaw": 40}},
                    )
                ],
            ),
        )


def test_persona_expression_rejects_missing_required_effect():
    effect = PersonaEffectSpec(
        plugin_id="plugin_a",
        name="ag99live.motion",
        description="Live2D motion",
        parameters={"type": "object", "properties": {}},
        metadata={"required_per_segment": True},
    )

    with pytest.raises(InteractionExpressionError) as exc_info:
        validate_persona_expression_result(
            PersonaExpressionRequest(),
            PersonaExpressionResult(speech="嗯。"),
            effects=[effect],
        )

    assert exc_info.value.reason == "missing_required_persona_effect"


def test_persona_expression_rejects_invalid_required_effect():
    effect = PersonaEffectSpec(
        plugin_id="plugin_a",
        name="ag99live.motion",
        description="Live2D motion",
        parameters={"type": "object", "properties": {}},
        metadata={"required_per_segment": True},
    )
    result = PersonaExpressionResult(
        speech="嗯。",
        metadata={
            "effect_parse_issues": [
                {"name": "ag99live.motion", "reason": "arguments_invalid"}
            ]
        },
    )

    with pytest.raises(InteractionExpressionError) as exc_info:
        validate_persona_expression_result(
            PersonaExpressionRequest(),
            result,
            effects=[effect],
        )

    assert exc_info.value.reason == "invalid_required_persona_effect"


def test_silent_persona_expression_rejects_effect_parse_issues():
    result = PersonaExpressionResult(
        turn_action=PersonalResponseAction.SILENT,
        metadata={
            "effect_parse_issues": [
                {"name": "ag99live.motion", "reason": "arguments_invalid"}
            ]
        },
    )

    with pytest.raises(InteractionExpressionError) as exc_info:
        validate_persona_expression_result(
            PersonaExpressionRequest(require_turn_action=True, allow_silent=True),
            result,
        )

    assert exc_info.value.reason == "invalid_silent_personal_response"


def test_persona_expression_rejects_duplicate_exactly_one_required_effect():
    effect = PersonaEffectSpec(
        plugin_id="plugin_a",
        name="ag99live.motion",
        description="Live2D motion",
        parameters={"type": "object", "properties": {}},
        metadata={
            "required_per_segment": True,
            "exactly_one_per_segment": True,
        },
    )
    result = PersonaExpressionResult(
        speech="嗯。",
        effect_calls=[
            PersonaEffectCall(
                name="ag99live.motion",
                arguments={},
                segment_index=0,
            ),
            PersonaEffectCall(
                name="ag99live.motion",
                arguments={},
                segment_index=0,
            ),
        ],
    )

    with pytest.raises(InteractionExpressionError) as exc_info:
        validate_persona_expression_result(
            PersonaExpressionRequest(),
            result,
            effects=[effect],
        )

    assert exc_info.value.reason == "required_persona_effect_count"


def test_persona_expression_repairs_truncated_json_from_provider():
    text = json.dumps(
        _persona_payload("……你倒是说句话啊，发个问号是什么意思。"),
        ensure_ascii=False,
    )
    text = text[:-1]

    result = extract_persona_expression_result(text)

    assert result.speech == "……你倒是说句话啊，发个问号是什么意思。"


def test_persona_effect_batch_requires_exactly_one_registered_terminal_call():
    effect = PersonaEffectSpec(
        plugin_id="plugin_a",
        name="ag99live.motion",
        description="Live2D motion",
        parameters={
            "type": "object",
            "properties": {"axes": {"type": "object"}},
            "required": ["axes"],
        },
    )
    expression_payload = _persona_payload("嗯。")
    valid_effect_payload = {"effect_calls": []}

    for names, args, expected_reason in (
        (
            ["persona_expression"],
            [expression_payload],
            "missing_persona_effect_batch_tool_call",
        ),
        (
            ["persona_expression", "persona_effect_batch", "persona_effect_batch"],
            [expression_payload, valid_effect_payload, valid_effect_payload],
            "duplicate_persona_effect_batch_tool_call",
        ),
    ):
        response = LLMResponse(
            role="assistant",
            completion_text="",
            tools_call_name=names,
            tools_call_args=args,
        )
        with pytest.raises(InteractionExpressionError) as exc_info:
            extract_persona_effect_calls(response, [effect], segment_count=1)
        assert exc_info.value.reason == expected_reason

    unexpected_response = LLMResponse(
        role="assistant",
        completion_text="",
        tools_call_name=["persona_effect_batch"],
        tools_call_args=[valid_effect_payload],
    )
    with pytest.raises(InteractionExpressionError) as exc_info:
        extract_persona_effect_calls(unexpected_response, [], segment_count=1)
    assert exc_info.value.reason == "unexpected_persona_effect_batch_tool_call"


def test_persona_expression_parses_tool_args_from_string_payload():
    effect = PersonaEffectSpec(
        plugin_id="plugin_a",
        name="ag99live.motion",
        description="Live2D motion",
        parameters={
            "type": "object",
            "properties": {
                "axes": {
                    "type": "object",
                    "properties": {"head_yaw": {"type": "number"}},
                }
            },
            "required": ["axes"],
        },
    )
    response = LLMResponse(
        role="assistant",
        completion_text="",
        tools_call_name=["persona_expression", "persona_effect_batch"],
        tools_call_args=[
            _persona_payload("嗯。"),
            json.dumps(
                {
                    "effect_calls": json.dumps(
                        [
                            {
                                "name": "ag99live.motion",
                                "arguments": {"axes": {"head_yaw": "55"}},
                            }
                        ]
                    )
                }
            ),
        ],
    )

    result = extract_persona_expression_result(
        "",
        llm_response=response,
        output_contract=build_persona_expression_output_contract(),
    )
    calls, metadata = extract_persona_effect_calls(
        response,
        [effect],
        segment_count=len(result.segments),
    )

    assert result.speech == "嗯。"
    assert result.effect_calls == []
    assert metadata == {}
    assert calls == [
        PersonaEffectCall(
            name="ag99live.motion",
            arguments={"axes": {"head_yaw": 55.0}},
            plugin_id="plugin_a",
            source="persona",
        )
    ]


def test_persona_effect_batch_records_parse_issues_in_metadata():
    effect = PersonaEffectSpec(
        plugin_id="plugin_a",
        name="ag99live.motion",
        description="Live2D motion",
        parameters={
            "type": "object",
            "properties": {"axes": {"type": "object"}},
            "required": ["axes"],
        },
    )

    response = LLMResponse(
        role="assistant",
        completion_text="",
        tools_call_name=["persona_effect_batch"],
        tools_call_args=[
            {
                "effect_calls": [
                    {"name": "ag99live.motion", "arguments": {}},
                    {"name": "unknown.effect", "arguments": {}},
                ]
            }
        ],
    )
    calls, metadata = extract_persona_effect_calls(
        response,
        [effect],
        segment_count=1,
    )

    assert calls == []
    assert metadata["effect_parse_issues"] == [
        {
            "index": 0,
            "name": "ag99live.motion",
            "reason": "missing required argument: axes",
        },
        {"index": 1, "name": "unknown.effect", "reason": "unknown_effect_name"},
    ]


def test_persona_expression_rejects_plain_text_when_protocol_tool_call_required():
    with pytest.raises(InteractionExpressionError) as exc_info:
        extract_persona_expression_result(
            "嗯，我直接说一句。",
            output_contract=build_persona_expression_output_contract(),
        )

    assert exc_info.value.reason == "missing_persona_expression_tool_call"


def test_persona_expression_rejects_json_when_protocol_tool_call_is_missing():
    contract = build_persona_expression_output_contract()
    compiled = CompiledOutputContract(
        contract=contract,
        strategy="prompt_only",
        degraded=True,
        degrade_reason="renderer_has_no_protocol_support",
    )

    with pytest.raises(InteractionExpressionError) as exc_info:
        extract_persona_expression_result(
            _persona_payload("嗯。"),
            output_contract=contract,
            compiled_output_contract=compiled,
        )
    assert exc_info.value.reason == "missing_persona_expression_tool_call"


def test_persona_expression_rejects_json_when_protocol_tool_call_is_missing_even_if_truncated():
    contract = build_persona_expression_output_contract()
    compiled = CompiledOutputContract(
        contract=contract,
        strategy="prompt_only",
        degraded=True,
        degrade_reason="renderer_has_no_protocol_support",
    )

    with pytest.raises(InteractionExpressionError) as exc_info:
        extract_persona_expression_result(
            '{"speech":"嗯。"',
            output_contract=contract,
            compiled_output_contract=compiled,
        )
    assert exc_info.value.reason == "missing_persona_expression_tool_call"


def test_persona_expression_rejects_plain_text_when_protocol_tool_call_is_missing():
    contract = build_persona_expression_output_contract()
    compiled = CompiledOutputContract(
        contract=contract,
        strategy="prompt_only",
        degraded=True,
        degrade_reason="renderer_has_no_protocol_support",
    )

    with pytest.raises(InteractionExpressionError) as exc_info:
        extract_persona_expression_result(
            "少熬夜，对脑子不好。",
            output_contract=contract,
            compiled_output_contract=compiled,
        )

    assert exc_info.value.reason == "missing_persona_expression_tool_call"


def test_persona_expression_tool_call_contract_is_strict():
    schema = build_persona_expression_tool_parameters()
    contract = build_persona_expression_output_contract()

    assert contract.mode == "tool_call"
    assert contract.strict is True
    assert contract.allow_text_fallback is False
    assert contract.preferred_tool_name == "persona_expression"
    assert "effect_calls" not in schema["properties"]
    assert schema["required"] == [
        "turn_action",
        "segments",
    ]


def test_persona_expression_tool_requires_exactly_one_required_effect_per_segment():
    effect = PersonaEffectSpec(
        plugin_id="plugin_a",
        name="ag99live.motion",
        description="Live2D motion",
        parameters={
            "type": "object",
            "properties": {"intent_tags": {"type": "array"}},
            "required": ["intent_tags"],
        },
        metadata={
            "required_per_segment": True,
            "exactly_one_per_segment": True,
        },
    )

    schema = build_persona_effect_batch_tool_parameters([effect])

    effect_call_schema = schema["properties"]["effect_calls"]
    assert effect_call_schema["items"]["oneOf"][0]["required"] == [
        "name",
        "arguments",
        "segment_index",
    ]
    assert "minItems" not in effect_call_schema
    assert "maxItems" not in effect_call_schema


def test_required_effect_guidance_requires_schema_execution_shape_without_defaults():
    effect = PersonaEffectSpec(
        plugin_id="plugin_a",
        name="ag99live.motion",
        description="Live2D motion",
        parameters={
            "type": "object",
            "properties": {
                "intent_tags": {"type": "array"},
                "axis_levels": {"type": "object"},
            },
            "required": ["intent_tags"],
            "oneOf": [{"required": ["axis_levels"]}],
        },
        metadata={"required_per_segment": True},
    )

    prompt = build_persona_runtime_system_prompt([effect])
    schema = build_persona_effect_batch_tool_parameters([effect])
    effect_calls_description = schema["properties"]["effect_calls"]["description"]

    assert "语义标签或注释字段不能代替 schema 要求的执行形态" not in prompt
    assert "自行编造默认值" not in prompt
    assert "Semantic labels or annotations do not replace an execution shape" in (
        effect_calls_description
    )
    assert "neutral values" not in effect_calls_description


def test_required_effect_schema_explains_silent_exception():
    effect = PersonaEffectSpec(
        plugin_id="plugin_a",
        name="ag99live.motion",
        description="Live2D motion",
        parameters={"type": "object", "properties": {}},
        metadata={"required_per_segment": True},
    )

    schema = build_persona_effect_batch_tool_parameters(
        [effect],
        allow_silent=True,
    )

    assert "Required Persona Effects apply to non-silent replies" in schema[
        "properties"
    ]["effect_calls"]["description"]
    assert "For silent, return an empty effect_calls array" in schema[
        "properties"
    ]["effect_calls"]["description"]


def test_persona_runtime_slots_are_native_system_base_not_extensions():
    pack = ContextPack()
    result = PromptRenderEngine().render(
        pack,
        profile=PromptRenderProfile(
            name="interaction_persona_runtime",
            system_prompt=build_persona_runtime_system_prompt(output_format="tool_call"),
            output_contract=build_persona_expression_output_contract(),
        ),
    )

    assert pack.get_slot("system.base") is None
    assert "system.base" in result.metadata["selected_slot_names"]
    assert "extension.system" not in result.metadata["selected_slot_names"]
    assert "<base" in result.system_prompt
    assert "<extensions>" not in result.system_prompt


@pytest.mark.asyncio
async def test_visible_reply_material_renders_as_native_input_message_with_stream_text():
    slots = await PersonaVisibleReplyCollector(
        PersonaExpressionRequest(
            observed_text="核心已经流出",
            total_text="核心累计内容",
            pending_text="待完成内容",
            short_reply=True,
        )
    ).collect(None, None, None)
    pack = ContextPack(slots={slot.name: slot for slot in slots})

    assert pack.get_slot("input.visible_reply_material") is not None
    assert pack.get_slot("extension.context") is None
    result = PromptRenderEngine().render(pack, target=PromptTarget.PERSONA)
    assert "input.visible_reply_material" in result.metadata["selected_slot_names"]
    assert "extension.context" not in result.metadata["selected_slot_names"]
    assert len(result.messages) == 1
    material_text = result.messages[0]["content"][0]["text"]
    assert "<visible_reply_material>" in material_text
    assert "核心已经流出" in material_text
    assert "核心累计内容" in material_text
    assert "待完成内容" in material_text
    assert "extensions" not in material_text


@pytest.mark.asyncio
async def test_progress_visible_reply_material_includes_only_turn_acknowledgement():
    event = AstrMessageEvent.__new__(AstrMessageEvent)
    event._extras = {}
    set_interaction_turn_immediate_reply(event, "I am checking that now.")
    slots = await PersonaVisibleReplyCollector(
        PersonaExpressionRequest(
            observed_text="The tool is still running.",
            intent=PersonaExpressionIntent(kind="interjection"),
        )
    ).collect(event, None, None)
    pack = ContextPack(slots={slot.name: slot for slot in slots})

    acknowledgement = pack.get_slot("input.previous_persona_acknowledgement")
    assert acknowledgement is not None
    assert acknowledgement.value == {"text": "I am checking that now."}


@pytest.mark.asyncio
async def test_progress_visible_reply_material_excludes_old_results_and_bounds_stream_text():
    event = AstrMessageEvent.__new__(AstrMessageEvent)
    event._extras = {}
    slots = await PersonaVisibleReplyCollector(
        PersonaExpressionRequest(
            source_text="old final result that must not reach progress",
            immediate_reply="old acknowledgement",
            observed_text="o" * 600,
            total_text="t" * 600,
            pending_text="p" * 600,
            progress_stage="stream_text",
            intent=PersonaExpressionIntent(kind="interjection"),
        )
    ).collect(event, None, None)

    material = next(
        slot for slot in slots if slot.name == "input.visible_reply_material"
    )

    assert "source_text" not in material.value
    assert "immediate_reply" not in material.value
    assert "total_text" not in material.value
    assert len(material.value["observed_text"]) == 483
    assert len(material.value["pending_text"]) == 483


@pytest.mark.asyncio
async def test_progress_visible_reply_material_includes_current_tool_material():
    event = AstrMessageEvent.__new__(AstrMessageEvent)
    event._extras = {}
    slots = await PersonaVisibleReplyCollector(
        PersonaExpressionRequest(
            progress_context="工具名称：web_search\n当前工具回执：石家庄 20/11℃",
            progress_stage="tool_completed",
            intent=PersonaExpressionIntent(kind="interjection"),
        )
    ).collect(event, None, None)

    material = next(
        slot for slot in slots if slot.name == "input.visible_reply_material"
    )
    assert material.value["progress_context"] == (
        "工具名称：web_search\n当前工具回执：石家庄 20/11℃"
    )
    result = PromptRenderEngine().render(
        ContextPack(slots={slot.name: slot for slot in slots}),
        target=PromptTarget.PERSONA,
    )
    rendered = json.dumps(result.messages, ensure_ascii=False)
    assert rendered.count("石家庄 20/11℃") == 1


@pytest.mark.asyncio
async def test_core_visible_reply_material_preserves_immediate_reply_context():
    request = PersonaExpressionRequest.core_final(
        "核心天气结果",
        immediate_reply="我没有联网能力",
    )
    request.observed_text = request.source_text
    request.total_text = request.source_text
    request.pending_text = request.source_text
    slots = await PersonaVisibleReplyCollector(request).collect(None, None, None)

    # Identical temporary material is represented once; already-spoken text
    # keeps its distinct continuity role, and the source request is untouched.
    assert request.total_text == "核心天气结果"
    assert request.intent == PersonaExpressionIntent(
        source="core_result",
        phase="final",
    )
    assert slots[0].value == {
        "phase": "final",
        "source": "core_result",
        "source_text": "核心天气结果",
        "immediate_reply": "我没有联网能力",
        "preserve_facts": True,
        "short_reply": True,
    }


def test_persona_expression_prompt_keeps_unverified_operations_grounded():
    prompt = _build_expression_prompt(
        PersonaExpressionRequest(
            require_turn_action=True,
            intent=PersonaExpressionIntent(source="user_message", phase="immediate"),
        )
    )

    assert "不得编造结果或声称它们已经发生" in prompt
    assert "当前请求需要外部检索、业务操作或持久状态变更" not in prompt
    assert "Core" not in prompt
    assert "直接回应当前用户输入" not in prompt
    assert "用户可见内容只能放在输出契约允许的字段中" in prompt
    assert "请按输出契约生成当前人格的用户可见回应" not in prompt

    result_prompt = _build_expression_prompt(
        PersonaExpressionRequest(
            require_turn_action=True,
            source_text="已确认的执行结果",
            preserve_facts=True,
            intent=PersonaExpressionIntent(source="core_result", phase="final"),
        )
    )
    assert "不得编造结果或声称操作已完成" not in result_prompt


def test_persona_system_prompt_keeps_expression_role_and_fact_boundaries():
    prompt = build_persona_runtime_system_prompt(require_turn_action=True)

    assert "唯一的对外人格交流窗口" not in prompt
    assert "只能从 reply 中选择 turn_action" not in prompt
    assert "Core" not in prompt
    assert "conversation.history" not in prompt
    assert "当前输入与近期对话共同构成交流上下文" not in prompt
    assert "根据当前请求和已提供材料生成当前人格的用户可见表达" not in prompt
    assert "用户可见表达应体现当前人格，并只使用本轮允许的材料" not in prompt
    assert "memory 是被选择或检索的结构化摘要" not in prompt
    assert "不能据此推断当前执行结果、状态、数字或能力结论" not in prompt


def test_persona_system_prompt_describes_reply_only_calls():
    prompt = build_persona_runtime_system_prompt()

    assert "当前调用只允许使用 turn_action=reply" not in prompt
    assert "Core" not in prompt


def test_persona_progress_prompt_keeps_single_tool_completion_local():
    prompt = _build_expression_prompt(
        PersonaExpressionRequest(
            progress_stage="tool_completed",
            intent=PersonaExpressionIntent(kind="interjection"),
        )
    )

    assert "收到工具回执" not in prompt
    assert "第一步完成" not in prompt
    assert "所有来源、所有检索或整个任务已经完成" not in prompt


def test_persona_expression_prompt_separates_history_continuity_from_facts():
    prompt = build_persona_runtime_system_prompt()

    assert "用于保持话题、关系和表达连续性" not in prompt
    assert "包括实际附带的图片" not in prompt


def test_persona_system_prompt_does_not_include_concrete_motion_example():
    prompt = build_persona_runtime_system_prompt()

    assert "turn_head_left" not in prompt
    assert "turn_head_right" not in prompt


def test_short_reply_prompt_guides_daily_dialogue_without_blocking_detail():
    prompt = _build_expression_prompt(PersonaExpressionRequest(short_reply=True))

    assert "【日常对话长度】" in prompt
    assert "不设固定字数或句数" in prompt
    assert "多部分请求应逐项回应" in prompt

    direct_prompt = _build_expression_prompt(
        PersonaExpressionRequest(
            short_reply=True,
            require_turn_action=True,
            intent=PersonaExpressionIntent(source="user_message", phase="immediate"),
        )
    )
    assert "【日常对话长度】" in direct_prompt
    system_prompt = build_persona_runtime_system_prompt(require_turn_action=True)
    assert "【人格与关系】" not in system_prompt
    assert "像熟悉的人持续交谈" in system_prompt
    assert "参考牧濑红莉栖" not in system_prompt


def test_visible_reply_material_profile_hides_redundant_media_slots():
    pack = ContextPack(
        slots={
            "input.images": ContextSlot(
                name="input.images",
                value=[{"ref": "https://example.com/image.png"}],
                category="input",
                source="event_input",
            ),
            "input.image_captions": ContextSlot(
                name="input.image_captions",
                value=[{"caption": "already described"}],
                category="input",
                source="image_caption_provider",
            ),
        }
    )

    result = PromptRenderEngine().render(
        pack,
        profile=PromptRenderProfile(
            name="interaction_persona_runtime",
            hidden_slot_names=frozenset({"input.images", "input.image_captions"}),
        ),
    )

    assert pack.get_slot("input.images") is not None
    assert pack.get_slot("input.image_captions") is not None
    assert "input.images" not in result.metadata["selected_slot_names"]
    assert "input.image_captions" not in result.metadata["selected_slot_names"]


def test_direct_reply_keeps_media_slots():
    pack = ContextPack(
        slots={
            "input.images": ContextSlot(
                name="input.images",
                value=[{"ref": "https://example.com/image.png"}],
                category="input",
                source="event_input",
            )
        }
    )

    result = PromptRenderEngine().render(pack)

    assert pack.get_slot("input.images") is not None
    assert "input.images" in result.metadata["selected_slot_names"]


@pytest.mark.asyncio
@pytest.mark.parametrize("output_protocol,configured_format", [
    ("expression", "json"),
    ("segment_stream_v1", "json"),
    ("segment_stream_v1", "tool_call"),
    ("segment_stream_v1", "xml"),
])
async def test_persona_turn_plan_keeps_identity_recent_memory_without_waiting(
    monkeypatch,
    output_protocol,
    configured_format,
):
    """Persona planning keeps bounded recent history and defers plugin context.

    ``compact_context`` no longer selects the context pack: the configured
    ``persona_plugin_context_mode`` is the only wait policy, so every expression
    routes through ``get_or_build_interaction_persona_context_pack``.
    """

    class Event:
        session_id = "fast-persona"
        unified_msg_origin = "webchat:FriendMessage:fast-persona"

        def __init__(self):
            self._extras = {}

        def get_extra(self, key, default=None):
            return self._extras.get(key, default)

        def set_extra(self, key, value):
            self._extras[key] = value

        def get_platform_id(self):
            return "webchat"

    class PluginContext:
        @staticmethod
        def get_proactive_schedule(_session):
            return None

        @staticmethod
        def get_config(**kwargs):
            del kwargs
            return {}

        @staticmethod
        def list_persona_effects(**kwargs):
            del kwargs
            return []

    class Provider:
        provider_config = {}

    pack = ContextPack(
        slots={
            "persona.segments": ContextSlot(
                name="persona.segments",
                value={"identity": ["Yakumo"]},
                category="persona",
                source="test",
            ),
            "persona.summary": ContextSlot(
                name="persona.summary",
                value={"identity": ["Yakumo"]},
                category="persona",
                source="test",
            ),
            "conversation.history": ContextSlot(
                name="conversation.history",
                value={"turns": []},
                category="memory",
                source="test",
            ),
            "memory.short_term": ContextSlot(
                name="memory.short_term",
                value={"active_focus": "当前任务"},
                category="memory",
                source="test",
            ),
            "memory.long_term_memories": ContextSlot(
                name="memory.long_term_memories",
                value={"items": ["长期记忆"]},
                category="memory",
                source="test",
            ),
            "extension.system": ContextSlot(
                name="extension.system",
                value={
                    "format": "prompt_extensions_v1",
                    "mount": "system",
                    "items": [
                        {
                            "plugin_id": "ag99live",
                            "title": "Motion Capability",
                            "value": {"axes": ["head_roll"]},
                            "meta": {"targets": ["persona", "core"]},
                        }
                    ],
                },
                category="extension",
                source="test",
                render_mode="structured",
                meta={"targets": ["persona", "core"]},
            ),
            "extension.context": ContextSlot(
                name="extension.context",
                value={"items": [{"value": "dynamic reference"}]},
                category="extension",
                source="test",
                render_mode="structured",
                meta={"targets": ["persona", "core"]},
            ),
        }
    )

    class Builder:
        def __init__(self, *args):
            del args

        async def build(self, **kwargs):
            builder_calls.append(kwargs)
            return kwargs["base"]

    base_pack = ContextPack(
        slots={
            name: slot
            for name, slot in pack.slots.items()
            if not name.startswith("extension.")
        }
    )

    agent = InteractionExpressionAgent()
    builder_calls = []
    material = SimpleNamespace(
        effective_persona_context=None,
        persona_definition=None,
        persona_payload={},
        prompt_context_pack=base_pack,
        target_context_packs={},
    )
    agent._build_or_reuse_context_material = AsyncMock(return_value=material)
    get_persona_context_pack = AsyncMock(return_value=pack)
    monkeypatch.setattr(
        "astrbot.core.interaction.expression_agent.PromptContextBuilder",
        Builder,
    )
    monkeypatch.setattr(
        "astrbot.core.interaction.expression_agent.get_or_build_interaction_persona_context_pack",
        get_persona_context_pack,
    )

    result = await agent._prepare_render_result(
        Event(),
        PluginContext(),
        InteractionAgentConfig(expression_output_format=configured_format),
        Provider(),
        req=PersonaExpressionRequest(),
        output_protocol=output_protocol,
    )

    if output_protocol == "segment_stream_v1":
        assert result.output_contract is None
        assert result.compiled_output_contract is None
        assert "只输出一个完整 JSON 对象" not in result.system_prompt
        assert "完整 JSON 表达" not in result.request_prompt
        assert "&quot;segments&quot;" not in result.system_prompt
        assert "segments[].speech" not in result.system_prompt
        assert "只有 segments 中的 speech 会展示" not in result.system_prompt
        assert '"required"' not in result.system_prompt
        assert result.request_prompt.count("【本轮输出协议：segment_stream】") == 1
        assert "segment_stream_v1" not in result.system_prompt
        records = [
            json.loads(line) for line in result.request_prompt.splitlines()
            if line.strip().startswith('{"record":')
        ]
        assert [record["record"] for record in records] == [
            "header", "segment_start", "speech_delta", "segment_end", "finish",
        ]
        parser = PersonaSegmentStreamParser(PersonaExpressionRequest())
        events = []
        for record in records:
            events.extend(parser.feed(json.dumps(record) + "\n"))
        assert events[0]["type"] == "header"
        assert any(event["type"] == "speech_delta" for event in events)
        assert parser.finish().speech == "本段要说的话。"
    else:
        assert result.output_contract is not None
        assert "只输出一个完整 JSON 对象" in result.system_prompt
        assert "【本轮输出】" not in result.request_prompt
        assert "segment_stream_v1" not in result.system_prompt

    selected_slots = set(result.metadata["selected_slot_names"])
    assert {
        "persona.summary",
        "conversation.history",
    } <= selected_slots
    assert "memory.short_term" not in selected_slots
    assert "memory.long_term_memories" not in selected_slots
    assert "persona.segments" in selected_slots
    assert "persona.begin_dialogs" not in selected_slots
    assert "extension.system" in selected_slots
    assert "extension.context" not in selected_slots
    assert builder_calls[0]["include_prompt_extensions"] is True
    assert builder_calls[0]["prompt_extension_collector_scope"] == "plugin"
    get_persona_context_pack.assert_awaited()

    material.target_context_packs["plugin"] = pack
    ready_result = await agent._prepare_render_result(
        Event(),
        PluginContext(),
        InteractionAgentConfig(expression_output_format=configured_format),
        Provider(),
        req=PersonaExpressionRequest(),
        output_protocol=output_protocol,
    )

    ready_slots = set(ready_result.metadata["selected_slot_names"])
    assert "persona.segments" in ready_slots
    assert "extension.system" in ready_slots
    assert "extension.context" not in ready_slots
    assert builder_calls[1]["include_prompt_extensions"] is False
    # The cached plugin pack is reused without rebuilding.
    assert get_persona_context_pack.await_count == 2


def test_deepseek_first_turn_reasoning_marker_injects_once_for_v4_provider():
    class Provider:
        provider_config = {"type": "deepseek_chat_completion"}

        @staticmethod
        def get_model():
            return "deepseek-v4-flash"

    class Event:
        def __init__(self):
            self._extras = {}

        def get_extra(self, key, default=None):
            return self._extras.get(key, default)

        def set_extra(self, key, value):
            self._extras[key] = value

    pack = ContextPack(
        slots={
            "input.text": ContextSlot(
                name="input.text",
                value="你好",
                category="input",
                source="test",
            ),
            "conversation.history": ContextSlot(
                name="conversation.history",
                value={"turns": []},
                category="memory",
                source="test",
            ),
        }
    )
    event = Event()

    marker = resolve_deepseek_first_turn_reasoning_marker(
        event,
        pack,
        Provider(),
    )
    assert "【角色沉浸】" in marker
    assert "第一人称视角" in marker
    assert "内心独白" not in marker
    assert pack.get_slot("input.text").value == "你好"
    result = PromptRenderEngine().render(
        pack,
        profile=PromptRenderProfile(
            name="persona",
            input_text_suffix=marker,
        ),
    )
    assert "【角色沉浸】" in result.messages[-1]["content"]
    assert not resolve_deepseek_first_turn_reasoning_marker(
        event,
        pack,
        Provider(),
    )


def test_deepseek_first_turn_reasoning_marker_skips_nonfirst_turn_history():
    class Provider:
        provider_config = {"type": "deepseek_chat_completion"}

        @staticmethod
        def get_model():
            return "deepseek-v4-pro"

    class Event:
        def __init__(self):
            self._extras = {}

        def get_extra(self, key, default=None):
            return self._extras.get(key, default)

        def set_extra(self, key, value):
            self._extras[key] = value

    pack = ContextPack(
        slots={
            "input.text": ContextSlot(
                name="input.text",
                value="你好",
                category="input",
                source="test",
            ),
            "conversation.history": ContextSlot(
                name="conversation.history",
                value={"turns": [{"user": "上轮", "assistant": "回复"}]},
                category="memory",
                source="test",
            ),
        }
    )

    assert not resolve_deepseek_first_turn_reasoning_marker(
        Event(),
        pack,
        Provider(),
    )
    assert pack.get_slot("input.text").value == "你好"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response_case",
    [
        "complete",
        "required_effect",
        "missing_effect",
        "missing_expression",
        "missing_expression_short_segments",
        "both_missing",
    ],
)
async def test_persona_expression_passes_compiled_contract_and_returns_effect_calls(
    monkeypatch,
    response_case,
):
    effect = PersonaEffectSpec(
        plugin_id="plugin_a",
        name="ag99live.motion",
        description="Live2D motion",
        parameters={
            "type": "object",
            "properties": {"emotion_label": {"type": "string"}},
            "required": ["emotion_label"],
        },
        metadata=(
            {}
            if response_case == "missing_expression_short_segments"
            else {"required_per_segment": True}
        ),
    )

    class Provider:
        def __init__(self):
            self.calls = []

        async def text_chat(self, **kwargs):
            self.calls.append(kwargs)
            call_number = len(self.calls)

            def expression_response(speech):
                return LLMResponse(
                    role="assistant",
                    completion_text="",
                    tools_call_name=["persona_expression"],
                    tools_call_args=[_persona_payload(speech)],
                    tools_call_ids=["call-persona-expression"],
                )

            def effect_response():
                return LLMResponse(
                    role="assistant",
                    completion_text="",
                    tools_call_name=["persona_effect_batch"],
                    tools_call_args=[
                        {
                            "effect_calls": [
                                {
                                    "name": "ag99live.motion",
                                    "arguments": {"emotion_label": "focused"},
                                    "segment_index": 0,
                                }
                            ]
                        }
                    ],
                    tools_call_ids=["call-persona-effect-batch"],
                )

            if response_case == "required_effect" and call_number == 1:
                return LLMResponse(
                    role="assistant",
                    completion_text="",
                    tools_call_name=["persona_expression", "persona_effect_batch"],
                    tools_call_args=[
                        _persona_payload("Original reply"),
                        {"effect_calls": [{"name": "ag99live.motion", "arguments": {}}]},
                    ],
                    tools_call_ids=[
                        "call-persona-expression",
                        "call-persona-effect-batch",
                    ],
                )
            if response_case == "missing_effect" and call_number == 1:
                return expression_response("Expression only")
            if response_case == "missing_expression" and call_number == 1:
                return effect_response()
            if response_case == "missing_expression_short_segments":
                if call_number == 1:
                    return LLMResponse(
                        role="assistant",
                        completion_text="",
                        tools_call_name=["persona_effect_batch"],
                        tools_call_args=[
                            {
                                "effect_calls": [
                                    {
                                        "name": "ag99live.motion",
                                        "arguments": {"emotion_label": "focused"},
                                        "segment_index": 1,
                                    }
                                ]
                            }
                        ],
                        tools_call_ids=["call-persona-effect-batch"],
                    )
                return expression_response("只补出了一段")
            if response_case == "both_missing":
                if call_number == 1:
                    return LLMResponse(role="assistant", completion_text="")
                if call_number == 2:
                    return expression_response("Recovered expression")
                return effect_response()
            if response_case == "missing_effect":
                return effect_response()
            if response_case == "missing_expression":
                return expression_response("Recovered expression")
            if response_case == "required_effect":
                return effect_response()
            return LLMResponse(
                role="assistant",
                completion_text="",
                tools_call_name=["persona_expression", "persona_effect_batch"],
                tools_call_args=[
                    _persona_payload("嗯，我来看看。"),
                    {
                        "effect_calls": [
                            {
                                "name": "ag99live.motion",
                                "arguments": {"emotion_label": "focused"},
                                "segment_index": 0,
                            }
                        ]
                    },
                ],
                tools_call_ids=[
                    "call-persona-expression",
                    "call-persona-effect-batch",
                ],
            )

    class Event:
        session_id = "session-1"
        unified_msg_origin = "webchat:friend:session-1"

        def __init__(self):
            self._extras = {}

        def get_extra(self, key, default=None):
            return self._extras.get(key, default)

        def set_extra(self, key, value):
            self._extras[key] = value

        def get_platform_id(self):
            return "webchat"

    provider = Provider()
    provider.provider_config = {
        "id": "persona",
        "type": "test",
        "modalities": ["text", "tool_use"],
    }
    plugin_context = type(
        "PluginContext",
        (),
        {
            "get_provider_by_id": lambda self, provider_id: provider,
            "get_config": lambda self, **kwargs: {},
        },
    )()
    event = Event()
    event.plugins_name = []
    event.is_stopped = lambda: False
    agent = InteractionExpressionAgent()
    monkeypatch.setattr(
        "astrbot.core.interaction.expression_agent.Provider",
        Provider,
    )
    contract = build_persona_expression_output_contract()
    compiled = CompiledOutputContract(
        contract=contract,
        strategy="protocol_tool_call",
        tool_name="persona_expression",
        tool_schema=contract.schema,
    )
    agent._prepare_render_result = AsyncMock(
        return_value=RenderResult(
            system_prompt="persona",
            request_prompt="请按输出契约生成当前人格的用户可见回应，不要输出额外自由文本。",
            messages=[
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "hello"},
                        {
                            "type": "image_url",
                            "image_url": {"url": "file:///C:/tmp/screen.jpg"},
                        },
                    ],
                }
            ],
            output_contract=contract,
            compiled_output_contract=compiled,
            metadata={
                "persona_effect_specs": [effect],
                "expression_output_format": "tool_call",
            },
        )
    )

    generate_expression = agent.generate_expression(
        event,
        plugin_context,
        InteractionAgentConfig(
            expression_provider_id="persona",
            expression_output_format="tool_call",
        ),
        PersonaExpressionRequest(),
    )
    if response_case == "missing_expression_short_segments":
        with pytest.raises(InteractionExpressionError) as exc_info:
            await generate_expression
        assert (
            exc_info.value.reason
            == "persona_expression_effect_segment_out_of_range"
        )
        assert len(provider.calls) == 2
        correction_context = _provider_context_text(provider.calls[1]) + str(
            provider.calls[1].get("prompt", "")
        )
        assert '"segment_index": 1' in correction_context
        assert '"minimum_segment_count": 2' in correction_context
        return
    result = await generate_expression

    expected_speech = {
        "required_effect": "Original reply",
        "missing_effect": "Expression only",
        "missing_expression": "Recovered expression",
        "both_missing": "Recovered expression",
        "complete": "嗯，我来看看。",
    }[response_case]
    assert result.speech == expected_speech
    assert result.effect_calls == [
        PersonaEffectCall(
            name="ag99live.motion",
            arguments={"emotion_label": "focused"},
            segment_index=0,
            plugin_id="plugin_a",
            source="persona",
        )
    ]
    assert provider.calls[0]["output_contract"] is contract
    assert provider.calls[0]["compiled_output_contract"] is compiled
    assert "persona_effect_batch" in provider.calls[0]["func_tool"].names()
    assert provider.calls[0]["temperature"] == 0.6
    assert "hello" in _provider_context_text(provider.calls[0])
    expected_call_count = {
        "complete": 1,
        "required_effect": 2,
        "missing_effect": 2,
        "missing_expression": 2,
        "both_missing": 3,
    }[response_case]
    assert len(provider.calls) == expected_call_count
    if response_case in {"required_effect", "missing_effect", "both_missing"}:
        effect_call = provider.calls[-1]
        assert effect_call["func_tool"].names() == ["persona_effect_batch"]
        correction_context = _provider_context_text(effect_call)
        assert '"segment_index": 0' in correction_context
        assert f'"speech": "{expected_speech}"' in correction_context
        assert result.metadata["effect_correction_used"] is True
    if response_case in {"missing_expression", "both_missing"}:
        expression_call = provider.calls[1]
        assert expression_call["func_tool"].names() == ["persona_expression"]
        assert (
            "本次是运行时指定的 Persona 表达通道单独补全"
            in _provider_context_text(expression_call)
        )
        assert "已接收的 effect_calls 保持不变" in _provider_context_text(expression_call)
        assert result.metadata["expression_correction_used"] is True


@pytest.mark.asyncio
async def test_persona_expression_rejects_unsupported_explicit_tool_call_before_model_call(
    monkeypatch,
):
    class Provider:
        def __init__(self):
            self.calls = []

        async def text_chat(self, **kwargs):
            self.calls.append(kwargs)
            return LLMResponse(
                role="assistant",
                completion_text=json.dumps(_persona_payload("嗯。"), ensure_ascii=False),
            )

    class Event:
        session_id = "session-1"
        unified_msg_origin = "webchat:friend:session-1"

        def __init__(self):
            self._extras = {}
            self.plugins_name = []
            self._stopped = False

        def get_extra(self, key, default=None):
            return self._extras.get(key, default)

        def set_extra(self, key, value):
            self._extras[key] = value

        def get_platform_id(self):
            return "webchat"

        def is_stopped(self):
            return self._stopped

    provider = Provider()
    provider.provider_config = {"id": "persona", "type": "test"}
    plugin_context = type(
        "PluginContext",
        (),
        {
            "get_provider_by_id": lambda self, provider_id: provider,
            "get_config": lambda self, **kwargs: {},
        },
    )()
    event = Event()
    agent = InteractionExpressionAgent()
    monkeypatch.setattr(
        "astrbot.core.interaction.expression_agent.Provider",
        Provider,
    )
    contract = build_persona_expression_output_contract()
    compiled = CompiledOutputContract(
        contract=contract,
        strategy="prompt_only",
        degraded=True,
        degrade_reason="renderer_has_no_protocol_support",
        fallback_prompt_text="必须只输出一个 JSON object。",
    )
    agent._prepare_render_result = AsyncMock(
        return_value=RenderResult(
            system_prompt="persona",
            request_prompt="请按输出契约生成当前人格的用户可见回应，不要输出额外自由文本。",
            messages=[{"role": "user", "content": "hello"}],
            output_contract=contract,
            compiled_output_contract=compiled,
            metadata={"persona_effect_specs": []},
        )
    )

    with pytest.raises(InteractionExpressionError) as exc_info:
        await agent.generate_expression(
            event,
            plugin_context,
            InteractionAgentConfig(
                expression_provider_id="persona",
                expression_output_format="tool_call",
            ),
            PersonaExpressionRequest(),
        )

    assert exc_info.value.reason == "unsupported_output_contract"
    assert provider.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("initial_text", "output_mode", "expected_calls"),
    [
        ("这是一条没有 JSON 包装的回复。", "prompt_only", 2),
        (
            json.dumps(
                {**_persona_payload("字段不符合协议。"), "unexpected": True},
                ensure_ascii=False,
            ),
            "provider_native_json",
            1,
        ),
    ],
)
async def test_persona_repairs_prompt_only_format_and_ignores_native_json_extra_fields(
    monkeypatch, initial_text, output_mode, expected_calls
):
    from astrbot.core.interaction.persona_expression_contract import (
        _build_persona_expression_output_contract,
    )

    class Provider:
        provider_config = {"id": "persona", "type": "test"}

        def __init__(self, first_response):
            self.calls = []
            self.first_response = first_response

        @staticmethod
        def supports_output_format_test_mode(output_format, mode):
            return output_format == "json" and mode in {
                "prompt_only",
                "provider_native_json",
            }

        async def text_chat(self, **kwargs):
            self.calls.append(kwargs)
            return LLMResponse(
                role="assistant",
                completion_text=(
                    self.first_response
                    if len(self.calls) == 1
                    else json.dumps(_persona_payload("格式已纠正。"), ensure_ascii=False)
                ),
            )

    extras = {}
    event = SimpleNamespace(
        session_id="session-1",
        unified_msg_origin="webchat:FriendMessage:session-1",
        plugins_name=[],
        get_extra=extras.get,
        set_extra=extras.__setitem__,
        get_platform_id=lambda: "webchat",
        is_stopped=lambda: False,
    )
    provider = Provider(initial_text)
    plugin_context = SimpleNamespace(
        get_provider_by_id=lambda _provider_id: provider,
        get_config=lambda **_kwargs: {},
        get_proactive_schedule=lambda _session: None,
    )
    monkeypatch.setattr("astrbot.core.interaction.expression_agent.Provider", Provider)
    contract = _build_persona_expression_output_contract("json")
    agent = InteractionExpressionAgent()
    agent._prepare_render_result = AsyncMock(
        return_value=RenderResult(
            system_prompt="persona",
            request_prompt="只输出符合协议的 JSON 对象。",
            messages=[{"role": "user", "content": "hello"}],
            output_contract=contract,
            compiled_output_contract=CompiledOutputContract(
                contract=contract, strategy=output_mode
            ),
            metadata={
                "persona_effect_specs": [],
                "expression_output_format": "json",
                "expression_output_mode": output_mode,
            },
        )
    )

    result = await agent.generate_expression(
        event,
        plugin_context,
        InteractionAgentConfig(
            expression_provider_id="persona",
            expression_output_format="json",
            expression_output_mode=output_mode,
        ),
        PersonaExpressionRequest(),
    )

    assert len(provider.calls) == expected_calls
    if expected_calls == 2:
        assert result.speech == "格式已纠正。"
        assert result.metadata["expression_correction_used"] is True
        correction = provider.calls[1]
        assert not correction["func_tool"] or not correction["func_tool"].names()
        assert "上一次回答未遵循 Persona JSON 输出协议" in (
            _provider_context_text(correction) + str(correction.get("prompt", ""))
        )
    else:
        assert result.speech == "字段不符合协议。"
        assert result.metadata["ignored_payload_fields"] == ["unexpected"]


def test_persona_json_ignores_extra_fields_but_requires_contract_fields():
    result = extract_persona_expression_result(
        json.dumps(
            {**_persona_payload("正常回复。"), "version": 1},
            ensure_ascii=False,
        ),
        output_format="json",
    )

    assert result.speech == "正常回复。"
    assert result.metadata["ignored_payload_fields"] == ["version"]

    with pytest.raises(InteractionExpressionError) as failure:
        extract_persona_expression_result(
            json.dumps({"turn_action": "reply"}, ensure_ascii=False),
            output_format="json",
        )
    assert failure.value.reason == "invalid_persona_expression_fields"


def test_minimax_token_plan_excludes_m3_family_from_persona_strict_contract():
    from astrbot.core.provider.sources.minimax_token_plan_source import (
        ProviderMiniMaxTokenPlan,
    )

    provider = ProviderMiniMaxTokenPlan(
        provider_config={
            "id": "minimax-test",
            "type": "minimax_token_plan",
            "key": ["test-key"],
            "model": "MiniMax-M2.7",
        },
        provider_settings={},
    )

    assert provider.supports_output_contract_strategy("protocol_tool_call")
    for model_name in (
        "MiniMax-M3",
        " minimax-m3.1 ",
        "MiniMax-M3.1-Flash-Preview",
        "MiniMax-M3-highspeed",
    ):
        provider.set_model(model_name)
        assert not provider.supports_output_contract_strategy("protocol_tool_call")

    for model_name in ("MiniMax-M2.7", "MiniMax-M2.7-highspeed"):
        provider.set_model(model_name)
        assert provider.supports_output_contract_strategy("protocol_tool_call")


@pytest.mark.asyncio
async def test_persona_expression_skips_protocol_incompatible_primary_provider(monkeypatch):
    class Provider:
        def __init__(self, provider_id, *, protocol_tool_call):
            self.provider_config = {
                "id": provider_id,
                "type": "test",
                "modalities": ["text", "tool_use"],
            }
            self.protocol_tool_call = protocol_tool_call
            self.calls = []

        def supports_output_contract_strategy(self, strategy):
            return strategy == "prompt_only" or (
                strategy == "protocol_tool_call" and self.protocol_tool_call
            )

        async def text_chat(self, **kwargs):
            self.calls.append(kwargs)
            return LLMResponse(
                role="assistant",
                completion_text="",
                tools_call_name=["persona_expression"],
                tools_call_args=[_persona_payload("由兼容回退完成")],
                tools_call_ids=["call-persona-expression"],
            )

    class Event:
        session_id = "session-1"
        unified_msg_origin = "webchat:friend:session-1"
        plugins_name = []

        def __init__(self):
            self._extras = {}

        def get_extra(self, key, default=None):
            return self._extras.get(key, default)

        def set_extra(self, key, value):
            self._extras[key] = value

        def get_platform_id(self):
            return "webchat"

        def is_stopped(self):
            return False

    primary = Provider("primary", protocol_tool_call=False)
    fallback = Provider("fallback", protocol_tool_call=True)
    contract = build_persona_expression_output_contract()
    compiled = CompiledOutputContract(
        contract=contract,
        strategy="protocol_tool_call",
        tool_name="persona_expression",
        tool_schema=contract.schema,
    )
    agent = InteractionExpressionAgent()
    agent._prepare_render_result = AsyncMock(
        return_value=RenderResult(
            system_prompt="persona",
            messages=[{"role": "user", "content": "hello"}],
            output_contract=contract,
            compiled_output_contract=compiled,
            metadata={
                "persona_effect_specs": [],
                "expression_output_format": "tool_call",
            },
        )
    )
    monkeypatch.setattr("astrbot.core.interaction.expression_agent.Provider", Provider)
    monkeypatch.setattr(
        "astrbot.core.interaction.expression_agent.resolve_interaction_chat_provider",
        AsyncMock(return_value=(primary, "primary")),
    )
    monkeypatch.setattr(
        "astrbot.core.interaction.expression_agent.resolve_fallback_chat_providers",
        lambda *_args: [fallback],
    )

    event = Event()
    result = await agent.generate_expression(
        event,
        SimpleNamespace(
            get_provider_by_id=lambda _provider_id: primary,
            get_config=lambda **_kwargs: {},
        ),
        InteractionAgentConfig(
            expression_provider_id="primary",
            expression_output_format="tool_call",
        ),
        PersonaExpressionRequest(),
    )

    assert primary.calls == []
    assert len(fallback.calls) == 1
    assert result.speech == "由兼容回退完成"
    assert not event.get_extra("_interaction_expression_fallback_used", False)


@pytest.mark.asyncio
async def test_invalid_turn_plan_result_never_reaches_persona_result_hook(monkeypatch):
    class Provider:
        provider_config = {"id": "persona", "type": "test"}

        async def text_chat(self, **_kwargs):
            return LLMResponse(
                role="assistant",
                completion_text="",
                tools_call_name=["persona_expression"],
                tools_call_args=[
                    {
                        **_persona_payload("我来处理。"),
                        "turn_action": "invalid",
                    }
                ],
                tools_call_ids=["call-persona-expression"],
            )

    class Event:
        session_id = "session-1"
        unified_msg_origin = "webchat:friend:session-1"
        plugins_name = []

        def __init__(self):
            self._extras = {}

        def get_extra(self, key, default=None):
            return self._extras.get(key, default)

        def set_extra(self, key, value):
            self._extras[key] = value

        def get_platform_id(self):
            return "webchat"

        def is_stopped(self):
            return False

    provider = Provider()
    allowed_turn_actions = (PersonalResponseAction.REPLY,)
    contract = build_persona_expression_output_contract(
        allowed_turn_actions=allowed_turn_actions,
    )
    compiled = CompiledOutputContract(
        contract=contract,
        strategy="protocol_tool_call",
        tool_name="persona_expression",
        tool_schema=contract.schema,
    )
    agent = InteractionExpressionAgent()
    agent._prepare_render_result = AsyncMock(
        return_value=RenderResult(
            system_prompt="persona",
            messages=[{"role": "user", "content": "hello"}],
            output_contract=contract,
            compiled_output_contract=compiled,
            metadata={
                "persona_effect_specs": [],
                "expression_output_format": "tool_call",
            },
        )
    )
    result_hook_calls = []

    async def call_hook(_event, hook_type, *args, **_kwargs):
        if hook_type.name == "OnPersonaExpressionResultEvent":
            result_hook_calls.append(args[0])
        return False

    monkeypatch.setattr("astrbot.core.interaction.expression_agent.Provider", Provider)
    monkeypatch.setattr(
        "astrbot.core.interaction.expression_agent.resolve_interaction_chat_provider",
        AsyncMock(return_value=(provider, "persona")),
    )
    monkeypatch.setattr(
        "astrbot.core.interaction.expression_agent.resolve_fallback_chat_providers",
        lambda *_args: [],
    )
    monkeypatch.setattr(
        "astrbot.core.interaction.expression_agent.call_event_hook",
        call_hook,
    )

    with pytest.raises(InteractionExpressionError) as exc_info:
        await agent.generate_expression(
            Event(),
            SimpleNamespace(
                get_provider_by_id=lambda _provider_id: provider,
                get_config=lambda **_kwargs: {},
            ),
            InteractionAgentConfig(expression_provider_id="persona"),
            PersonaExpressionRequest(require_turn_action=True),
        )

    assert exc_info.value.reason == "missing_personal_response_action"
    assert result_hook_calls == []


@pytest.mark.asyncio
async def test_persona_expression_reuses_official_request_and_response_hooks(
    monkeypatch,
):
    class Provider:
        provider_config = {"id": "persona", "type": "test"}

        def __init__(self):
            self.calls = []

        async def text_chat(self, **kwargs):
            self.calls.append(kwargs)
            return LLMResponse(
                role="assistant",
                completion_text="",
                result_chain=MessageChain(),
                tools_call_name=["persona_expression"],
                tools_call_args=[_persona_payload("初始回复")],
                tools_call_ids=["call-persona-expression"],
            )

    class Event:
        session_id = "session-1"
        unified_msg_origin = "webchat:friend:session-1"
        plugins_name = []

        def __init__(self):
            self._extras = {}

        def get_extra(self, key, default=None):
            return self._extras.get(key, default)

        def set_extra(self, key, value):
            self._extras[key] = value

        def get_platform_id(self):
            return "webchat"

        def is_stopped(self):
            return False

    provider = Provider()
    plugin_context = type(
        "PluginContext",
        (),
        {
            "get_provider_by_id": lambda self, provider_id: provider,
            "get_config": lambda self, **kwargs: {},
        },
    )()
    contract = build_persona_expression_output_contract()
    compiled = CompiledOutputContract(
        contract=contract,
        strategy="protocol_tool_call",
        tool_name="persona_expression",
        tool_schema=contract.schema,
    )
    agent = InteractionExpressionAgent()
    monkeypatch.setattr(
        "astrbot.core.interaction.expression_agent.Provider",
        Provider,
    )
    agent._prepare_render_result = AsyncMock(
        return_value=RenderResult(
            system_prompt="persona",
            request_prompt="reply naturally",
            messages=[{"role": "user", "content": "hello"}],
            output_contract=contract,
            compiled_output_contract=compiled,
            metadata={"persona_effect_specs": []},
        )
    )
    observed_hooks = []
    observed_events = []
    hooked_request = None

    async def call_hook(event, hook_type, *args, **kwargs):
        nonlocal hooked_request
        assert kwargs["execution_surface"] == "personal_expression"
        observed_hooks.append(hook_type.name)
        observed_events.append(event)
        if hook_type.name in {
            "OnWaitingLLMRequestEvent",
            "OnLLMRequestEvent",
        }:
            assert event.get_extra(PROMPT_APPLY_RESULT_EXTRA_KEY) is not None
        if hook_type.name == "OnLLMRequestEvent":
            request = args[0]
            hooked_request = request
            request.system_prompt += "\nplugin context"
            request.output_contract = None
            request.compiled_output_contract = None
        elif hook_type.name == "OnAgentBeginEvent":
            assert isinstance(args[0].context, AstrAgentContext)
            assert args[0].context.event.get_extra("provider_request") is hooked_request
        elif hook_type.name == "OnLLMResponseEvent":
            assert args[0].completion_text == "初始回复"
            assert args[0].result_chain.get_plain_text() == "初始回复"
            args[0].completion_text = "初始"
        return False

    monkeypatch.setattr(
        "astrbot.core.interaction.expression_agent.call_event_hook",
        call_hook,
    )

    original_event = Event()
    result = await agent.generate_expression(
        original_event,
        plugin_context,
        InteractionAgentConfig(expression_provider_id="persona"),
        PersonaExpressionRequest(),
    )

    assert observed_hooks == [
        "OnWaitingLLMRequestEvent",
        "OnLLMRequestEvent",
        "OnAgentBeginEvent",
        "OnLLMResponseEvent",
        "OnAgentDoneEvent",
        "OnPersonaExpressionResultEvent",
    ]
    context_text = _provider_context_text(provider.calls[0])
    assert "persona" in context_text
    assert "plugin context" not in context_text
    assert provider.calls[0]["output_contract"] is contract
    assert provider.calls[0]["compiled_output_contract"] is compiled
    assert result.speech == "初始"
    assert observed_events == [original_event] * len(observed_hooks)
    assert original_event.get_extra("provider_request") is None
    assert original_event.get_extra(PROMPT_APPLY_RESULT_EXTRA_KEY) is None


@pytest.mark.asyncio
async def test_persona_expression_dispatches_official_tool_hooks_once(
    monkeypatch,
):
    class Provider:
        provider_config = {
            "id": "persona",
            "type": "test",
            "modalities": ["text", "tool_use"],
        }

        def __init__(self):
            self.calls = []

        async def text_chat(self, **kwargs):
            self.calls.append(kwargs)
            if len(self.calls) == 1:
                return LLMResponse(
                    role="assistant",
                    completion_text="",
                    tools_call_name=["read_context"],
                    tools_call_args=[{}],
                    tools_call_ids=["call-read-context"],
                )
            return LLMResponse(
                role="assistant",
                completion_text="",
                tools_call_name=["persona_expression"],
                tools_call_args=[_persona_payload("完成了")],
                tools_call_ids=["call-persona-expression"],
            )

    class Event:
        session_id = "session-1"
        unified_msg_origin = "webchat:friend:session-1"
        plugins_name = []

        def __init__(self):
            self._extras = {}
            self._result = None
            self._force_stopped = False

        def get_extra(self, key, default=None):
            return self._extras.get(key, default)

        def set_extra(self, key, value):
            self._extras[key] = value

        def get_platform_id(self):
            return "webchat"

        def is_stopped(self):
            return False

        def clear_result(self):
            self._result = None

        def get_result(self):
            return self._result

    async def read_context(_event):
        return "工具事实"

    tool = FunctionTool(
        name="read_context",
        description="Read additional context.",
        parameters={"type": "object", "properties": {}},
        handler=read_context,
        execution_targets={"personal_expression"},
    )
    tools = ToolSet([tool])
    provider = Provider()

    class PluginContext:
        def get_provider_by_id(self, provider_id):
            return provider

        def get_config(self, **kwargs):
            return {}

    contract = build_persona_expression_output_contract()
    compiled = CompiledOutputContract(
        contract=contract,
        strategy="protocol_tool_call",
        tool_name="persona_expression",
        tool_schema=contract.schema,
    )
    agent = InteractionExpressionAgent()
    monkeypatch.setattr(
        "astrbot.core.interaction.expression_agent.Provider",
        Provider,
    )
    agent._prepare_render_result = AsyncMock(
        return_value=RenderResult(
            system_prompt="persona",
            request_prompt="reply naturally",
            messages=[{"role": "user", "content": "hello"}],
            output_contract=contract,
            compiled_output_contract=compiled,
            metadata={"persona_effect_specs": []},
        )
    )
    agent._resolve_personal_expression_capabilities = AsyncMock(
        return_value=_persona_capabilities(tools)
    )
    observed_hooks = []

    expected_intent = {
        "kind": "reply",
        "source": "core_result",
        "phase": "final",
    }

    async def call_hook(event, hook_type, *args, **kwargs):
        assert kwargs["execution_surface"] == "personal_expression"
        if hook_type.name != "OnPersonaExpressionResultEvent":
            request = event.get_extra("provider_request")
            assert (
                request.metadata["interaction.persona_expression_intent"]
                == expected_intent
            )
            if hook_type.name == "OnLLMRequestEvent":
                assert (
                    args[0].metadata["interaction.persona_expression_intent"]
                    == expected_intent
                )
        observed_hooks.append(hook_type.name)
        return False

    monkeypatch.setattr(
        "astrbot.core.interaction.expression_agent.call_event_hook",
        call_hook,
    )
    event = Event()

    result = await agent.generate_expression(
        event,
        PluginContext(),
        InteractionAgentConfig(expression_provider_id="persona"),
        PersonaExpressionRequest(
            intent=PersonaExpressionIntent(
                source="core_result",
                phase="final",
            )
        ),
    )

    assert observed_hooks == [
        "OnWaitingLLMRequestEvent",
        "OnLLMRequestEvent",
        "OnAgentBeginEvent",
        "OnUsingLLMToolEvent",
        "OnLLMToolRespondEvent",
        "OnLLMResponseEvent",
        "OnAgentDoneEvent",
        "OnPersonaExpressionResultEvent",
    ]
    assert len(provider.calls) == 2
    assert "工具事实" in _provider_context_text(provider.calls[1])
    assert result.speech == "完成了"


@pytest.mark.asyncio
async def test_persona_request_hook_cannot_inject_core_tools_into_persona(monkeypatch):
    class Provider:
        provider_config = {"id": "persona", "type": "test"}

        def __init__(self):
            self.calls = []

        async def text_chat(self, **kwargs):
            self.calls.append(kwargs)
            return LLMResponse(
                role="assistant",
                completion_text="",
                tools_call_name=["persona_expression"],
                tools_call_args=[_persona_payload("无需工具")],
                tools_call_ids=["call-persona-expression"],
            )

    class Event:
        session_id = "session-1"
        unified_msg_origin = "webchat:friend:session-1"
        plugins_name = []

        def __init__(self):
            self._extras = {}

        def get_extra(self, key, default=None):
            return self._extras.get(key, default)

        def set_extra(self, key, value):
            self._extras[key] = value

        def get_platform_id(self):
            return "webchat"

        def is_stopped(self):
            return False

    tool = FunctionTool(
        name="legacy_tool",
        description="A removable Persona tool.",
        parameters={"type": "object", "properties": {}},
        execution_targets={"personal_expression"},
    )
    core_tool = FunctionTool(
        name="core_tool",
        description="A Core-only tool injected by a request hook.",
        parameters={"type": "object", "properties": {}},
    )
    tools = ToolSet([tool])
    contract = build_persona_expression_output_contract()
    compiled = CompiledOutputContract(
        contract=contract,
        strategy="protocol_tool_call",
        tool_name="persona_expression",
        tool_schema=contract.schema,
    )
    agent = InteractionExpressionAgent()
    agent._prepare_render_result = AsyncMock(
        return_value=RenderResult(
            system_prompt="persona",
            request_prompt="reply naturally",
            messages=[{"role": "user", "content": "hello"}],
            output_contract=contract,
            compiled_output_contract=compiled,
            metadata={"persona_effect_specs": []},
        )
    )
    agent._resolve_personal_expression_capabilities = AsyncMock(
        return_value=_persona_capabilities(tools)
    )

    async def call_hook(_event, hook_type, *args, **_kwargs):
        if hook_type.name == "OnLLMRequestEvent":
            args[0].func_tool = ToolSet([core_tool])
        return False

    monkeypatch.setattr(
        "astrbot.core.interaction.expression_agent.call_event_hook",
        call_hook,
    )
    provider = Provider()
    monkeypatch.setattr(
        "astrbot.core.interaction.expression_agent.resolve_interaction_chat_provider",
        AsyncMock(return_value=(provider, "persona")),
    )

    result = await agent.generate_expression(
        Event(),
        SimpleNamespace(
            get_provider_by_id=lambda _provider_id: Provider(),
            get_config=lambda **_kwargs: {},
        ),
        InteractionAgentConfig(expression_provider_id="persona"),
        PersonaExpressionRequest(),
    )

    assert provider.calls[0]["func_tool"] is None
    assert result.speech == "无需工具"


@pytest.mark.asyncio
async def test_persona_tools_available_but_unused_need_one_model_call(
    monkeypatch,
):
    class Provider:
        provider_config = {
            "id": "persona",
            "type": "test",
            "modalities": ["text", "tool_use"],
        }

        def __init__(self):
            self.calls = []

        async def text_chat(self, **kwargs):
            self.calls.append(kwargs)
            return LLMResponse(
                role="assistant",
                completion_text="",
                tools_call_name=["persona_expression"],
                tools_call_args=[_persona_payload("直接人格回复")],
                tools_call_ids=["call-persona-expression"],
            )

    class Event:
        session_id = "session-1"
        unified_msg_origin = "test:FriendMessage:session-1"

        def __init__(self):
            self._extras = {}

        def get_extra(self, key, default=None):
            return self._extras.get(key, default)

        def set_extra(self, key, value):
            self._extras[key] = value

        def get_platform_id(self):
            return "test"

    contract = build_persona_expression_output_contract()
    compiled = CompiledOutputContract(
        contract=contract,
        strategy="protocol_tool_call",
        tool_name="persona_expression",
        tool_schema=contract.schema,
    )
    agent = InteractionExpressionAgent()
    agent._prepare_render_result = AsyncMock(
        return_value=RenderResult(
            system_prompt="persona",
            request_prompt="reply naturally",
            messages=[{"role": "user", "content": "hello"}],
            output_contract=contract,
            compiled_output_contract=compiled,
            metadata={"persona_effect_specs": []},
        )
    )
    agent._resolve_personal_expression_capabilities = AsyncMock(
        return_value=_persona_capabilities(
            ToolSet(
                [
                    FunctionTool(
                        name="optional_tool",
                        description="Optional Persona tool.",
                        parameters={"type": "object", "properties": {}},
                        execution_targets={"personal_expression"},
                    )
                ]
            )
        )
    )
    monkeypatch.setattr(
        "astrbot.core.interaction.expression_agent.call_event_hook",
        AsyncMock(return_value=False),
    )
    provider = Provider()
    monkeypatch.setattr(
        "astrbot.core.interaction.expression_agent.resolve_interaction_chat_provider",
        AsyncMock(return_value=(provider, "persona")),
    )

    result = await agent.generate_expression(
        Event(),
        SimpleNamespace(
            get_config=lambda **_kwargs: {},
            get_provider_by_id=lambda _provider_id: Provider(),
        ),
        InteractionAgentConfig(expression_provider_id="persona"),
        PersonaExpressionRequest(),
    )

    assert len(provider.calls) == 1
    assert "persona_effect_batch" not in provider.calls[0]["func_tool"].names()
    agent._resolve_personal_expression_capabilities.assert_awaited_once()
    assert result.speech == "直接人格回复"


@pytest.mark.asyncio
async def test_persona_tool_failure_does_not_restart_the_tool_loop(monkeypatch):
    class Provider:
        def __init__(self, provider_id, *, fallback=False):
            self.provider_config = {
                "id": provider_id,
                "type": "test",
                "modalities": ["text", "tool_use"],
            }
            self.fallback = fallback
            self.calls = []

        async def text_chat(self, **kwargs):
            self.calls.append(kwargs)
            if self.fallback:
                return LLMResponse(
                    role="assistant",
                    completion_text="",
                    tools_call_name=["persona_expression"],
                    tools_call_args=[_persona_payload("不应回退")],
                    tools_call_ids=["call-persona-expression"],
                )
            if len(self.calls) == 1:
                return LLMResponse(
                    role="assistant",
                    completion_text="",
                    tools_call_name=["legacy_tool"],
                    tools_call_args=[{}],
                    tools_call_ids=["call-legacy-tool"],
                )
            else:
                raise RuntimeError("primary unavailable")

    class Event:
        session_id = "session-1"
        unified_msg_origin = "webchat:FriendMessage:session-1"
        plugins_name = []

        def __init__(self):
            self._extras = {}
            self._result = None
            self._force_stopped = False

        def get_extra(self, key, default=None):
            return self._extras.get(key, default)

        def set_extra(self, key, value):
            self._extras[key] = value

        def get_platform_id(self):
            return "webchat"

        def is_stopped(self):
            return False

        def get_result(self):
            return self._result

        def clear_result(self):
            self._result = None

    execution_count = 0

    async def legacy_tool(_event):
        nonlocal execution_count
        execution_count += 1
        return "side effect completed"

    primary = Provider("primary")
    fallback = Provider("fallback", fallback=True)
    tool = FunctionTool(
        name="legacy_tool",
        description="Can fail after side effects.",
        parameters={"type": "object", "properties": {}},
        handler=legacy_tool,
        execution_targets={"personal_expression"},
    )
    tools = ToolSet([tool])
    contract = build_persona_expression_output_contract()
    compiled = CompiledOutputContract(
        contract=contract,
        strategy="protocol_tool_call",
        tool_name="persona_expression",
        tool_schema=contract.schema,
    )
    agent = InteractionExpressionAgent()
    agent._prepare_render_result = AsyncMock(
        return_value=RenderResult(
            system_prompt="persona",
            request_prompt="reply naturally",
            messages=[{"role": "user", "content": "hello"}],
            output_contract=contract,
            compiled_output_contract=compiled,
            metadata={"persona_effect_specs": []},
        )
    )
    agent._resolve_personal_expression_capabilities = AsyncMock(
        return_value=_persona_capabilities(tools)
    )
    monkeypatch.setattr(
        "astrbot.core.interaction.expression_agent.resolve_interaction_chat_provider",
        AsyncMock(return_value=(primary, "primary")),
    )
    monkeypatch.setattr(
        "astrbot.core.interaction.expression_agent.resolve_fallback_chat_providers",
        lambda *args: [fallback],
    )

    with pytest.raises(InteractionExpressionError):
        await agent.generate_expression(
            Event(),
            SimpleNamespace(
                get_provider_by_id=lambda _provider_id: primary,
                get_config=lambda **_kwargs: {},
            ),
            InteractionAgentConfig(expression_provider_id="primary"),
            PersonaExpressionRequest(),
        )

    assert execution_count == 1
    assert fallback.calls == []


@pytest.mark.asyncio
async def test_persona_request_hook_context_mutation_survives_business_tool_loop(
    monkeypatch,
):
    class Provider:
        provider_config = {
            "id": "persona",
            "type": "test",
            "modalities": ["text", "tool_use"],
        }

        def __init__(self):
            self.calls = []

        async def text_chat(self, **kwargs):
            self.calls.append(kwargs)
            if len(self.calls) == 1:
                return LLMResponse(
                    role="assistant",
                    completion_text="",
                    tools_call_name=["legacy_tool"],
                    tools_call_args=[{}],
                    tools_call_ids=["call-legacy-tool"],
                )
            return LLMResponse(
                role="assistant",
                completion_text="",
                tools_call_name=["persona_expression"],
                tools_call_args=[_persona_payload("完成了")],
                tools_call_ids=["call-persona-expression"],
            )

    class Event:
        session_id = "session-1"
        unified_msg_origin = "webchat:FriendMessage:session-1"
        plugins_name = []

        def __init__(self):
            self._extras = {}
            self._result = None
            self._force_stopped = False

        def get_extra(self, key, default=None):
            return self._extras.get(key, default)

        def set_extra(self, key, value):
            self._extras[key] = value

        def get_platform_id(self):
            return "webchat"

        def is_stopped(self):
            return False

        def get_result(self):
            return self._result

        def clear_result(self):
            self._result = None

    async def legacy_tool(_event):
        return "工具结果"

    provider = Provider()
    tool = FunctionTool(
        name="legacy_tool",
        description="Returns a fact.",
        parameters={"type": "object", "properties": {}},
        handler=legacy_tool,
        execution_targets={"personal_expression"},
    )
    tools = ToolSet([tool])
    contract = build_persona_expression_output_contract()
    compiled = CompiledOutputContract(
        contract=contract,
        strategy="protocol_tool_call",
        tool_name="persona_expression",
        tool_schema=contract.schema,
    )
    agent = InteractionExpressionAgent()
    agent._prepare_render_result = AsyncMock(
        return_value=RenderResult(
            system_prompt="persona",
            request_prompt="initial prompt",
            messages=[{"role": "user", "content": "initial context"}],
            output_contract=contract,
            compiled_output_contract=compiled,
            metadata={"persona_effect_specs": []},
        )
    )
    agent._resolve_personal_expression_capabilities = AsyncMock(
        return_value=_persona_capabilities(tools)
    )

    async def call_hook(_event, hook_type, *args, **_kwargs):
        if hook_type.name == "OnLLMRequestEvent":
            args[0].prompt = ""
            args[0].contexts.append({"role": "system", "content": "plugin context"})
        return False

    monkeypatch.setattr(
        "astrbot.core.interaction.expression_agent.call_event_hook",
        call_hook,
    )
    monkeypatch.setattr(
        "astrbot.core.interaction.expression_agent.resolve_interaction_chat_provider",
        AsyncMock(return_value=(provider, "persona")),
    )

    await agent.generate_expression(
        Event(),
        SimpleNamespace(
            get_provider_by_id=lambda _provider_id: provider,
            get_config=lambda **_kwargs: {},
        ),
        InteractionAgentConfig(expression_provider_id="persona"),
        PersonaExpressionRequest(),
    )

    assert len(provider.calls) == 2
    assert "plugin context" not in _provider_context_text(provider.calls[1])
    assert "工具结果" in _provider_context_text(provider.calls[1])


@pytest.mark.asyncio
async def test_persona_expression_fallback_does_not_repeat_request_hooks(monkeypatch):
    class Provider:
        def __init__(
            self, provider_id, *, fails=False, modalities=None, renderer_family=None
        ):
            self.provider_config = {
                "id": provider_id,
                "type": "test",
                "modalities": modalities or ["text", "tool_use"],
                "prompt_renderer_family": renderer_family,
            }
            self.fails = fails
            self.calls = []

        def supports_output_contract_strategy(self, strategy):
            return strategy == "protocol_tool_call"

        async def text_chat(self, **kwargs):
            self.calls.append(kwargs)
            if self.fails:
                raise RuntimeError("primary unavailable")
            return LLMResponse(
                role="assistant",
                completion_text="",
                tools_call_name=["persona_expression"],
                tools_call_args=[
                    _persona_payload("由回退模型完成")
                ],
                tools_call_ids=["call-persona-expression"],
            )

    class CaptionProvider:
        async def text_chat(self, **_kwargs):
            return LLMResponse(role="assistant", completion_text="A test image.")

    class Event:
        session_id = "session-1"
        unified_msg_origin = "webchat:friend:session-1"
        plugins_name = []

        def __init__(self):
            self._extras = {
                "provider_request": ProviderRequest(
                    model="primary-model",
                    conversation=SimpleNamespace(cid="conversation-1", token_usage=0),
                )
            }
            self.message_str = "What is this image?"
            self.message_obj = SimpleNamespace(
                message=[Image(file="https://example.com/image.png")]
            )

        def get_extra(self, key, default=None):
            return self._extras.get(key, default)

        def set_extra(self, key, value):
            self._extras[key] = value

        def get_platform_id(self):
            return "webchat"

        def is_stopped(self):
            return False

    primary = Provider(
        "primary",
        fails=True,
        modalities=["text", "image", "tool_use"],
        renderer_family="minimax",
    )
    fallback = Provider("fallback", renderer_family="openai")
    caption_provider = CaptionProvider()
    plugin_context = type(
        "PluginContext",
        (),
        {
            "get_provider_by_id": lambda self, provider_id: (
                caption_provider if provider_id == "caption" else primary
            ),
            "get_config": lambda self, **kwargs: {
                "provider_settings": {
                    "default_image_caption_provider_id": "caption",
                }
            },
        },
    )()
    contract = build_persona_expression_output_contract()
    agent = InteractionExpressionAgent()
    monkeypatch.setattr(
        "astrbot.core.interaction.expression_agent.Provider",
        Provider,
    )
    monkeypatch.setattr(
        "astrbot.core.interaction.expression_agent.resolve_fallback_chat_providers",
        lambda *args: [fallback],
    )
    monkeypatch.setattr(
        "astrbot.core.prompt.collectors.input_collector.InputCollector._request_image_caption",
        AsyncMock(return_value="A test image."),
    )
    agent._prepare_render_result = AsyncMock(
        return_value=PromptRenderEngine().render(
            ContextPack(
                slots={
                    "conversation.history": ContextSlot(
                        name="conversation.history",
                        value={
                            "format": "turn_pairs",
                            "turns": [
                                {
                                    "user_message": {
                                        "role": "user",
                                        "content": "earlier question",
                                    },
                                    "assistant_message": {
                                        "role": "assistant",
                                        "content": "earlier answer",
                                    },
                                }
                            ],
                        },
                        category="conversation",
                        source="test",
                    ),
                    "input.text": ContextSlot(
                        name="input.text",
                        value="hello",
                        category="input",
                        source="test",
                    ),
                    "input.images": ContextSlot(
                        name="input.images",
                        value=[{"ref": "https://example.com/image.png"}],
                        category="input",
                        source="test",
                    ),
                }
            ),
            target=PromptTarget.PERSONA,
            provider_request=SimpleNamespace(provider=primary),
            profile=PromptRenderProfile(
                name="test_persona",
                system_prompt="persona",
                output_contract=contract,
            ),
        )
    )
    hooks = []
    response_provider_ids = []

    async def call_hook(event, hook_type, *args, **kwargs):
        if hook_type.name == "OnLLMRequestEvent":
            args[0].system_prompt += "\nplugin context"
        if hook_type.name == "OnLLMResponseEvent":
            response_provider_ids.append(
                event.get_extra("provider_request").provider.provider_config["id"]
            )
        hooks.append((hook_type.name, kwargs["execution_surface"]))
        return False

    monkeypatch.setattr(
        "astrbot.core.interaction.expression_agent.call_event_hook",
        call_hook,
    )

    result = await agent.generate_expression(
        Event(),
        plugin_context,
        InteractionAgentConfig(expression_provider_id="primary"),
        PersonaExpressionRequest(),
    )

    assert result.speech == "由回退模型完成"
    fallback_context = _provider_context_text(fallback.calls[0])
    assert "persona" in fallback_context
    assert "earlier question" in fallback_context
    assert "earlier answer" in fallback_context
    assert "astrbot_minimax_system_v1" in _provider_context_text(primary.calls[0])
    assert "astrbot_minimax_system_v1" not in fallback_context
    assert "<base" in fallback_context
    assert "plugin context" not in fallback_context
    assert primary.calls[0]["model"] == "primary-model"
    assert fallback.calls[0]["model"] is None
    assert fallback.calls[0]["conversation_id"] == "conversation-1"
    fallback_extra_parts = fallback.calls[0]["extra_user_content_parts"]
    assert len(fallback_extra_parts) == 1
    assert fallback_extra_parts[0].text == "[Image descriptions]\nA test image."
    assert response_provider_ids == ["fallback"]
    assert hooks == [
        ("OnWaitingLLMRequestEvent", "personal_expression"),
        ("OnLLMRequestEvent", "personal_expression"),
        ("OnAgentBeginEvent", "personal_expression"),
        ("OnLLMResponseEvent", "personal_expression"),
        ("OnAgentDoneEvent", "personal_expression"),
        ("OnPersonaExpressionResultEvent", "personal_expression"),
    ]
