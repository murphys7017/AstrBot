import asyncio
import base64
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from google.genai import types
from google.genai.errors import APIError
from PIL import Image

import astrbot.core.provider.sources.gemini_source as gemini_source
from astrbot.core.exceptions import EmptyModelOutputError
from astrbot.core.provider.entities import LLMResponse
from astrbot.core.provider.sources.gemini_source import ProviderGoogleGenAI
from astrbot.core.utils.image_materializer import MaterializedImage


def _valid_png_bytes() -> bytes:
    buffer = BytesIO()
    Image.new("RGB", (1, 1), "white").save(buffer, format="PNG")
    return buffer.getvalue()


@pytest.mark.asyncio
async def test_gemini_json_output_test_mode_sets_response_mime_type_and_uses_one_request():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.provider_config = {"type": "googlegenai_chat_completion"}
    provider.provider_settings = {}
    provider.model_name = "gemini-test"
    provider.api_keys = []
    provider.assemble_context = AsyncMock(
        return_value={"role": "user", "content": "test"}
    )
    provider._query = AsyncMock(side_effect=APIError(400, {"error": {"message": "bad"}}))

    with pytest.raises(APIError):
        await provider.text_chat(
            prompt="test",
            _json_output_test_mode="provider_native_json",
        )

    assert provider._query.await_count == 1
    payloads = provider._query.await_args.args[0]
    assert payloads["response_mime_type"] == "application/json"
    assert payloads["_output_format_test_mode"] == "provider_native_json"


@pytest.mark.asyncio
async def test_gemini_native_json_mode_is_available_only_for_diagnostic_calls():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.provider_config = {}
    provider.provider_settings = {}
    provider.model_name = "gemini-test"
    provider.safety_settings = []

    config = await provider._prepare_query_config(
        {"model": "gemini-test", "response_mime_type": "application/json"}
    )

    assert provider.supports_json_output_test_mode("prompt_only")
    assert provider.supports_json_output_test_mode("provider_native_json")
    assert not provider.supports_json_output_test_mode("provider_json_schema")
    assert config.response_mime_type == "application/json"


@pytest.mark.asyncio
async def test_gemini_custom_extra_body_maps_parameters_and_preserves_zero():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.provider_config = {
        "custom_extra_body": {"temperature": 0, "topP": 0, "max_tokens": 64}
    }
    provider.provider_settings = {}
    provider.model_name = "gemini-test"
    provider.safety_settings = []

    config = await provider._prepare_query_config(
        {"model": "gemini-test", "temperature": 0.2}
    )

    assert config.temperature == 0.2
    assert config.top_p == 0
    assert config.max_output_tokens == 64


@pytest.mark.asyncio
async def test_gemini_custom_extra_body_rejects_unknown_parameters():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.provider_config = {"custom_extra_body": {"unknown": True}}
    provider.provider_settings = {}
    provider.model_name = "gemini-test"
    provider.safety_settings = []

    with pytest.raises(ValueError, match="Unsupported Gemini custom_extra_body"):
        await provider._prepare_query_config({"model": "gemini-test"})


@pytest.mark.asyncio
async def test_gemini_image_response_keeps_image_modality_for_non_streaming_requests():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.provider_config = {"gm_resp_image_modal": True}
    provider.provider_settings = {"streaming_response": True}
    provider.model_name = "gemini-test"
    provider.safety_settings = []

    config = await provider._prepare_query_config(
        {"model": "gemini-test"},
        modalities=["TEXT", "IMAGE"],
        streaming=False,
    )

    assert config.response_modalities == ["TEXT", "IMAGE"]
    assert provider.supports_streaming_request() is False
    with pytest.raises(ValueError, match="IMAGE modality"):
        await provider._prepare_query_config(
            {"model": "gemini-test"},
            modalities=["TEXT", "IMAGE"],
            streaming=True,
        )


@pytest.mark.asyncio
async def test_gemini_native_json_probe_does_not_retry_inside_query():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.provider_config = {}
    provider.provider_settings = {}
    provider.model_name = "gemini-test"
    provider.safety_settings = []
    provider._prepare_conversation = AsyncMock(return_value=[])
    provider._prepare_query_config = AsyncMock(return_value=None)
    api_error = APIError(400, {"error": {"message": "response_mime_type rejected"}})
    generate_content = AsyncMock(side_effect=api_error)
    provider.client = SimpleNamespace(
        models=SimpleNamespace(generate_content=generate_content),
        _api_client=SimpleNamespace(
            _http_options=SimpleNamespace(headers={}),
        ),
    )

    with pytest.raises(APIError):
        await provider._query(
            {
                "messages": [{"role": "user", "content": "test"}],
                "model": "gemini-test",
                "_json_output_test_mode": "provider_native_json",
            },
            tools=None,
        )

    assert generate_content.await_count == 1


@pytest.mark.asyncio
async def test_gemini_thinking_level_is_serialized_on_every_request():
    model = "gemini-3.7-flash"
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.provider_config = {"gm_thinking_config": {"level": "HIGH"}}
    provider.provider_settings = {}
    provider.model_name = model
    provider.safety_settings = []

    first_config = await provider._prepare_query_config({"model": model})
    second_config = await provider._prepare_query_config({"model": model})

    assert first_config.thinking_config is not None
    assert second_config.thinking_config is not None
    assert first_config.thinking_config.model_dump(exclude_none=True) == {
        "thinking_level": types.ThinkingLevel.HIGH,
    }
    assert second_config.thinking_config.model_dump(exclude_none=True) == {
        "thinking_level": types.ThinkingLevel.HIGH,
    }


@pytest.mark.asyncio
async def test_gemini_37_minimal_thinking_level_falls_back_to_medium():
    model = "gemini-3.7-flash"
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.provider_config = {"gm_thinking_config": {"level": "MINIMAL"}}
    provider.provider_settings = {}
    provider.model_name = model
    provider.safety_settings = []

    config = await provider._prepare_query_config({"model": model})

    assert config.thinking_config is not None
    assert config.thinking_config.model_dump(exclude_none=True) == {
        "thinking_level": types.ThinkingLevel.MEDIUM,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["gemini-helium", "gemini-4-helium"])
async def test_gemini_helium_supports_minimal_and_xhigh_thinking(model):
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.provider_config = {"gm_thinking_config": {"level": "MINIMAL"}}
    provider.provider_settings = {}
    provider.model_name = model
    provider.safety_settings = []

    minimal = await provider._prepare_query_config({"model": model})
    provider.provider_config["gm_thinking_config"]["level"] = "XHIGH"
    xhigh = await provider._prepare_query_config({"model": model})

    assert minimal.thinking_config.thinking_level == types.ThinkingLevel.MINIMAL
    expected_xhigh = getattr(types.ThinkingLevel, "XHIGH", types.ThinkingLevel.HIGH)
    assert xhigh.thinking_config.thinking_level == expected_xhigh


@pytest.mark.asyncio
async def test_gemini_prepare_conversation_removes_leading_model_content():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.provider_config = {}

    contents = await provider._prepare_conversation(
        {
            "messages": [
                {"role": "assistant", "content": "stale assistant turn"},
                {"role": "user", "content": "current user turn"},
            ]
        }
    )

    assert len(contents) == 1
    assert isinstance(contents[0], types.UserContent)
    assert contents[0].parts is not None
    assert contents[0].parts[-1].text == "current user turn"


@pytest.mark.asyncio
async def test_gemini_prepare_conversation_keeps_normal_user_first_history():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.provider_config = {}

    contents = await provider._prepare_conversation(
        {
            "messages": [
                {"role": "user", "content": "first user turn"},
                {"role": "assistant", "content": "assistant turn"},
                {"role": "user", "content": "current user turn"},
            ]
        }
    )

    assert [type(content) for content in contents] == [
        types.UserContent,
        types.ModelContent,
        types.UserContent,
    ]
    assert contents[-1].parts is not None
    assert contents[-1].parts[-1].text == "current user turn"


@pytest.mark.asyncio
async def test_gemini_prepare_conversation_preserves_user_model_history():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.provider_config = {}

    contents = await provider._prepare_conversation(
        {
            "messages": [
                {"role": "user", "content": "user turn"},
                {"role": "assistant", "content": "assistant turn"},
            ]
        }
    )

    assert [type(content) for content in contents] == [
        types.UserContent,
        types.ModelContent,
    ]
    assert contents[-1].parts is not None
    assert contents[-1].parts[-1].text == "assistant turn"


def test_gemini_empty_output_raises_empty_model_output_error():
    llm_response = LLMResponse(role="assistant")

    with pytest.raises(EmptyModelOutputError):
        ProviderGoogleGenAI._ensure_usable_response(
            llm_response,
            response_id="resp_empty",
            finish_reason="STOP",
        )


def test_gemini_reasoning_only_output_is_allowed():
    llm_response = LLMResponse(
        role="assistant",
        reasoning_content="chain of thought placeholder",
    )

    ProviderGoogleGenAI._ensure_usable_response(
        llm_response,
        response_id="resp_reasoning",
        finish_reason="STOP",
    )


def test_gemini_extract_usage_excludes_cached_tokens_from_input_other():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)

    usage_metadata = SimpleNamespace(
        prompt_token_count=100,
        cached_content_token_count=30,
        candidates_token_count=50,
    )

    usage = provider._extract_usage(usage_metadata)

    # prompt_token_count already includes cached tokens; input_other must
    # exclude them so input (input_other + input_cached) is not inflated.
    assert usage.input_other == 70
    assert usage.input_cached == 30
    assert usage.input == 100
    assert usage.output == 50


def test_gemini_extract_usage_without_cache_keeps_full_prompt_tokens():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)

    usage_metadata = SimpleNamespace(
        prompt_token_count=100,
        cached_content_token_count=0,
        candidates_token_count=20,
    )

    usage = provider._extract_usage(usage_metadata)

    assert usage.input_other == 100
    assert usage.input_cached == 0
    assert usage.input == 100
    assert usage.output == 20


@pytest.mark.asyncio
async def test_gemini_encode_image_uses_detected_png_mime(monkeypatch, tmp_path):
    temp_root = tmp_path / "temp"
    temp_root.mkdir()
    monkeypatch.setattr(
        "astrbot.core.utils.image_materializer.get_astrbot_temp_path",
        lambda: str(temp_root),
    )
    image_path = temp_root / "sample.png"
    image_bytes = _valid_png_bytes()
    image_path.write_bytes(image_bytes)
    provider = object.__new__(ProviderGoogleGenAI)

    encoded = await provider.encode_image_bs64(str(image_path))

    assert encoded == (
        "data:image/png;base64," + base64.b64encode(image_bytes).decode("utf-8")
    )


@pytest.mark.asyncio
async def test_prepare_conversation_preserves_tool_calls_with_assistant_text():
    provider = object.__new__(ProviderGoogleGenAI)
    provider.provider_config = {}

    conversation = await provider._prepare_conversation(
        {
            "messages": [
                {"role": "user", "content": "Hi"},
                {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "Need to call a tool."}],
                    "tool_calls": [
                        {
                            "function": {
                                "name": "weather",
                                "arguments": '{"city":"Shanghai"}',
                            }
                        }
                    ],
                }
            ]
        }
    )

    assert len(conversation) == 2
    assert conversation[1].role == "model"
    parts = conversation[1].parts
    assert parts is not None
    assert parts[0].text == "Need to call a tool."
    assert parts[1].function_call is not None
    assert parts[1].function_call.name == "weather"


@pytest.mark.asyncio
async def test_prepare_conversation_materializes_https_context_image(monkeypatch):
    provider = object.__new__(ProviderGoogleGenAI)
    provider.provider_config = {}
    materialize = AsyncMock(
        return_value=MaterializedImage(b"image-data", "image/png", "image-sha")
    )
    monkeypatch.setattr(gemini_source, "materialize_image_ref", materialize)

    conversation = await provider._prepare_conversation(
        {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "look"},
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": "https://multimedia.nt.qq.com.cn/download?file=qq"
                            },
                        },
                    ],
                }
            ]
        }
    )

    assert len(conversation[0].parts) == 2
    materialize.assert_awaited_once()


@pytest.mark.asyncio
async def test_prepare_conversation_skips_duplicate_empty_thought_part_when_tool_signature_exists():
    provider = object.__new__(ProviderGoogleGenAI)
    provider.provider_config = {
        "id": "gemini-main",
        "type": "googlegenai_chat_completion",
    }
    provider.model_name = "gemini-test"
    replay_origin = provider.get_replay_origin(model="gemini-test")
    thought_signature = base64.b64encode(b"signature").decode("utf-8")

    conversation = await provider._prepare_conversation(
        {
            "model": "gemini-test",
            "messages": [
                {"role": "user", "content": "Hi"},
                {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "think",
                            "encrypted": thought_signature,
                            "replay_origin": replay_origin,
                        }
                    ],
                    "tool_calls": [
                        {
                            "function": {
                                "name": "weather",
                                "arguments": '{"city":"Shanghai"}',
                            },
                            "extra_content": {
                                "google": {
                                    "thought_signature": thought_signature,
                                    "replay_origin": replay_origin,
                                }
                            },
                        }
                    ],
                }
            ]
        }
    )

    assert len(conversation) == 2
    parts = conversation[1].parts
    assert parts is not None
    assert len(parts) == 1
    assert parts[0].function_call is not None
    assert parts[0].function_call.name == "weather"


@pytest.mark.asyncio
async def test_prepare_conversation_drops_foreign_thought_signature():
    provider = object.__new__(ProviderGoogleGenAI)
    provider.provider_config = {
        "id": "gemini-main",
        "type": "googlegenai_chat_completion",
    }
    provider.model_name = "gemini-test"
    expected_origin = provider.get_replay_origin(model="gemini-test")
    foreign_origin = provider.get_replay_origin(model="gemini-other")
    thought_signature = base64.b64encode(b"foreign-signature").decode("utf-8")

    conversation = await provider._prepare_conversation(
        {
            "model": "gemini-test",
            "messages": [
                {"role": "user", "content": "Hi"},
                {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "think",
                            "think": "foreign thought",
                            "encrypted": thought_signature,
                            "replay_origin": foreign_origin,
                        },
                        {"type": "text", "text": "reply"},
                    ],
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "function": {
                                "name": "weather",
                                "arguments": "{}",
                            },
                            "extra_content": {
                                "google": {
                                    "thought_signature": thought_signature,
                                    "replay_origin": foreign_origin,
                                }
                            },
                        }
                    ],
                },
            ],
        }
    )

    parts = conversation[1].parts
    assert parts is not None
    assert parts[0].thought_signature is None
    assert parts[0].text == "reply"
    assert parts[1].thought_signature is None
    assert expected_origin != foreign_origin


@pytest.mark.asyncio
async def test_prepare_conversation_ignores_malformed_matching_signature():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.provider_config = {
        "id": "gemini-main",
        "type": "googlegenai_chat_completion",
    }
    provider.model_name = "gemini-test"
    origin = provider.get_replay_origin(model="gemini-test")

    conversation = await provider._prepare_conversation(
        {
            "model": "gemini-test",
            "messages": [
                {"role": "user", "content": "Hi"},
                {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "think",
                            "think": "old reasoning",
                            "encrypted": "not-base64!",
                            "replay_origin": origin,
                        }
                    ],
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "function": {
                                "name": "weather",
                                "arguments": "{}",
                            },
                            "extra_content": {
                                "google": {
                                    "thought_signature": "not-base64!",
                                    "replay_origin": origin,
                                }
                            },
                        }
                    ],
                },
            ],
        }
    )

    parts = conversation[1].parts
    assert parts is not None
    assert len(parts) == 2
    assert all(part.thought_signature is None for part in parts)


@pytest.mark.asyncio
async def test_gemini_replays_only_same_origin_server_tool_parts():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.provider_config = {
        "id": "gemini-main",
        "type": "googlegenai_chat_completion",
    }
    provider.model_name = "gemini-test"
    origin = provider.get_replay_origin(model="gemini-test")
    foreign_origin = provider.get_replay_origin(model="gemini-other")
    response = types.Candidate(
        content=types.Content(
            role="model",
            parts=[
                types.Part(
                    executable_code=types.ExecutableCode(
                        language=types.Language.PYTHON,
                        code="print(1)",
                    )
                ),
                types.Part(
                    function_call=types.FunctionCall(
                        id="call_1",
                        name="weather",
                        args={},
                    )
                ),
            ],
        ),
        finish_reason=types.FinishReason.STOP,
    )
    llm_response = LLMResponse(role="assistant")

    provider._process_content_parts(
        response,
        llm_response,
        replay_origin=origin,
    )
    google_extra = llm_response.tools_call_extra_content["call_1"]["google"]
    assert google_extra["replay_origin"] == origin
    assert google_extra["server_parts"][0]["executable_code"]["code"] == "print(1)"

    conversation = await provider._prepare_conversation(
        {
            "model": "gemini-test",
            "messages": [
                {"role": "user", "content": "Hi"},
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "function": {"name": "weather", "arguments": "{}"},
                            "extra_content": {"google": google_extra},
                        },
                        {
                            "id": "call_2",
                            "function": {"name": "lookup", "arguments": "{}"},
                            "extra_content": {
                                "google": {
                                    **google_extra,
                                    "replay_origin": foreign_origin,
                                }
                            },
                        },
                    ],
                },
            ],
        }
    )

    parts = conversation[1].parts
    assert parts is not None
    assert parts[0].executable_code is not None
    assert parts[1].function_call.name == "weather"
    assert parts[2].function_call.name == "lookup"
    assert parts[2].executable_code is None


@pytest.mark.asyncio
async def test_gemini_stream_keeps_narration_before_tool_call():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.provider_config = {}
    provider.provider_settings = {}
    provider.model_name = "gemini-test"
    provider.safety_settings = []
    provider._prepare_conversation = AsyncMock(return_value=[])
    provider._prepare_query_config = AsyncMock(return_value=None)

    def part(*, text=None, thought=False, function_call=None):
        return SimpleNamespace(
            text=text,
            thought=thought,
            function_call=function_call,
            inline_data=None,
            thought_signature=None,
        )

    chunks = [
        SimpleNamespace(
            candidates=[
                SimpleNamespace(
                    content=SimpleNamespace(
                        parts=[
                            part(text="I'll check that."),
                            part(text="earlier thought", thought=True),
                        ]
                    ),
                    finish_reason=None,
                )
            ],
            text="I'll check that.",
            response_id="response-1",
            usage_metadata=None,
        ),
        SimpleNamespace(
            candidates=[
                SimpleNamespace(
                    content=SimpleNamespace(
                        parts=[
                            part(text="tool reasoning", thought=True),
                            part(
                                function_call=SimpleNamespace(
                                    name="get_weather",
                                    args={"city": "Shenyang"},
                                    id="call-1",
                                )
                            ),
                        ]
                    ),
                    finish_reason=None,
                )
            ],
            text=None,
            response_id="response-2",
            usage_metadata=None,
        ),
    ]

    async def generate_content_stream(**_kwargs):
        async def stream():
            for chunk in chunks:
                yield chunk

        return stream()

    provider.client = SimpleNamespace(
        models=SimpleNamespace(generate_content_stream=generate_content_stream)
    )
    responses = [
        response
        async for response in provider._query_stream(
            payloads={
                "messages": [{"role": "user", "content": "What's the weather?"}],
                "model": "gemini-test",
            },
            tools=None,
        )
    ]

    final = responses[-1]
    assert final.is_chunk is False
    assert final.tools_call_name == ["get_weather"]
    assert final.reasoning_content == "earlier thoughttool reasoning"
    assert final.result_chain.chain[0].text == "I'll check that."


@pytest.mark.asyncio
async def test_gemini_stream_keeps_conversation_header_until_consumed():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.provider_config = {}
    provider.provider_settings = {}
    provider.model_name = "gemini-test"
    provider.safety_settings = []
    provider._prepare_conversation = AsyncMock(return_value=[])
    provider._prepare_query_config = AsyncMock(return_value=None)

    headers: dict[str, str] = {}
    observed_headers: list[str | None] = []

    chunk = SimpleNamespace(
        candidates=[
            SimpleNamespace(
                content=SimpleNamespace(
                    parts=[
                        SimpleNamespace(
                            text="ok",
                            thought=False,
                            function_call=None,
                            inline_data=None,
                            thought_signature=None,
                        )
                    ]
                ),
                finish_reason=None,
            )
        ],
        text="ok",
        response_id="response-1",
        usage_metadata=None,
    )

    async def generate_content_stream(**_kwargs):
        async def stream():
            observed_headers.append(headers.get("x-astrbot-conversation-id"))
            yield chunk

        return stream()

    provider.client = SimpleNamespace(
        models=SimpleNamespace(generate_content_stream=generate_content_stream),
        _api_client=SimpleNamespace(_http_options=SimpleNamespace(headers=headers)),
    )

    responses = [
        response
        async for response in provider._query_stream(
            payloads={
                "messages": [{"role": "user", "content": "hello"}],
                "model": "gemini-test",
            },
            tools=None,
            conversation_id="conversation-1",
        )
    ]

    assert responses[-1].completion_text == "ok"
    assert observed_headers == ["conversation-1"]
    assert "x-astrbot-conversation-id" not in headers


@pytest.mark.asyncio
async def test_gemini_conversation_header_does_not_leak_to_parallel_request():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    headers: dict[str, str] = {}
    provider.client = SimpleNamespace(
        _api_client=SimpleNamespace(_http_options=SimpleNamespace(headers=headers))
    )
    provider._request_lock = asyncio.Lock()
    conversation_started = asyncio.Event()
    release_conversation = asyncio.Event()
    observed_headers: list[tuple[str, str | None]] = []

    async def request_with_conversation():
        async with provider._conversation_header("conversation-1"):
            conversation_started.set()
            observed_headers.append(
                ("conversation", headers.get("x-astrbot-conversation-id"))
            )
            await release_conversation.wait()

    async def request_without_conversation():
        await conversation_started.wait()
        async with provider._conversation_header(None):
            observed_headers.append(
                ("plain", headers.get("x-astrbot-conversation-id"))
            )

    conversation_task = asyncio.create_task(request_with_conversation())
    plain_task = asyncio.create_task(request_without_conversation())
    await conversation_started.wait()
    await asyncio.sleep(0)
    release_conversation.set()
    await asyncio.gather(conversation_task, plain_task)

    assert observed_headers == [("conversation", "conversation-1"), ("plain", None)]
    assert "x-astrbot-conversation-id" not in headers
