import json

import pytest
from anthropic import _base_client as anthropic_base_client
from anthropic.types import Message, MessageDeltaUsage, ToolUseBlock, Usage

from astrbot.core.agent.tool import FunctionTool, ToolSet
from astrbot.core.exceptions import ToolCallArgumentError
from astrbot.core.provider.entities import (
    ProviderCompletionStatus,
    TokenUsage,
)
from astrbot.core.provider.sources.anthropic_source import ProviderAnthropic

sdk_httpx = getattr(
    anthropic_base_client,
    "httpx",
    getattr(anthropic_base_client, "httpx2", None),
)


def _provider() -> ProviderAnthropic:
    return ProviderAnthropic.__new__(ProviderAnthropic)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("custom_headers", "expected_key"),
    [({}, "test-key"), ({"x-api-key": "override-key"}, "override-key")],
)
async def test_anthropic_request_sends_single_api_key_header(
    monkeypatch, custom_headers, expected_key
):
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("ANTHROPIC_CUSTOM_HEADERS", raising=False)

    def handle(request):
        assert request.headers.get_list("x-api-key") == [expected_key]
        return sdk_httpx.Response(200, json={})

    async with sdk_httpx.AsyncClient(
        transport=sdk_httpx.MockTransport(handle)
    ) as http_client:
        monkeypatch.setattr(
            ProviderAnthropic,
            "_create_http_client",
            lambda self, config: http_client,
        )
        provider = ProviderAnthropic(
            provider_config={
                "key": ["test-key"],
                "api_base": "https://opencode.ai/zen/go",
                "custom_headers": custom_headers,
            },
            provider_settings={},
        )
        provider.client.max_retries = 0
        await provider.client.messages.with_raw_response.create(
            model="claude-test",
            max_tokens=16,
            messages=[{"role": "user", "content": "hi"}],
        )


def test_anthropic_extract_usage_counts_cache_creation_input():
    provider = _provider()

    usage = provider._extract_usage(
        Usage(
            input_tokens=10,
            cache_read_input_tokens=100,
            cache_creation_input_tokens=50,
            output_tokens=20,
        )
    )

    # Anthropic's input_tokens excludes cache writes, so cache_creation
    # must be folded into input_other to keep total input accurate.
    assert usage.input_other == 60
    assert usage.input_cached == 100
    assert usage.input == 160
    assert usage.output == 20


def test_anthropic_extract_usage_without_cache_breakpoints():
    provider = _provider()

    usage = provider._extract_usage(Usage(input_tokens=30, output_tokens=10))

    assert usage.input_other == 30
    assert usage.input_cached == 0
    assert usage.input == 30
    assert usage.output == 10


def test_anthropic_extract_usage_none_returns_empty():
    provider = _provider()

    assert provider._extract_usage(None) == TokenUsage()


def test_anthropic_update_usage_counts_cache_creation_input():
    provider = _provider()
    token_usage = TokenUsage(input_other=5, input_cached=0, output=0)

    provider._update_usage(
        token_usage,
        MessageDeltaUsage(
            input_tokens=10,
            cache_read_input_tokens=100,
            cache_creation_input_tokens=50,
            output_tokens=20,
        ),
    )

    assert token_usage.input_other == 60
    assert token_usage.input_cached == 100
    assert token_usage.input == 160
    assert token_usage.output == 20


def test_anthropic_update_usage_omitted_fields_are_preserved():
    provider = _provider()
    token_usage = TokenUsage(input_other=5, input_cached=0, output=0)

    # message_delta usage only carries output tokens in practice.
    provider._update_usage(token_usage, MessageDeltaUsage(output_tokens=7))

    assert token_usage.input_other == 5
    assert token_usage.input_cached == 0
    assert token_usage.output == 7


def _tool_use_stream(
    partial_json: str,
    start_input: dict,
    *,
    stop_reason: str | None = "tool_use",
    include_block_stop: bool = True,
    include_message_stop: bool = True,
) -> bytes:
    events = [
        {
            "type": "message_start",
            "message": {
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "model": "claude-test",
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": 10, "output_tokens": 1},
            },
        },
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {
                "type": "tool_use",
                "id": "toolu_01",
                "name": "get_time",
                "input": start_input,
            },
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "input_json_delta", "partial_json": partial_json},
        },
        *(
            [{"type": "content_block_stop", "index": 0}]
            if include_block_stop
            else []
        ),
        {
            "type": "message_delta",
            "delta": {"stop_reason": stop_reason, "stop_sequence": None},
            "usage": {"output_tokens": 5},
        },
        *([{"type": "message_stop"}] if include_message_stop else []),
    ]
    return "".join(
        f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events
    ).encode()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("partial_json", "start_input", "expected_args"),
    [
        ("", {}, {}),
        ("", {"tz": "UTC"}, {"tz": "UTC"}),
        ('{"tz": "UTC"}', {}, {"tz": "UTC"}),
    ],
)
async def test_anthropic_stream_preserves_empty_and_started_tool_input(
    monkeypatch, partial_json, start_input, expected_args
):
    body = _tool_use_stream(partial_json, start_input)
    transport = sdk_httpx.MockTransport(
        lambda request: sdk_httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=body,
        )
    )
    monkeypatch.setattr(
        ProviderAnthropic,
        "_create_http_client",
        lambda self, provider_config: sdk_httpx.AsyncClient(transport=transport),
    )
    provider = ProviderAnthropic(
        {
            "id": "test",
            "type": "anthropic_chat_completion",
            "key": ["sk-test"],
            "model": "claude-test",
            "api_base": "https://api.anthropic.test",
        },
        {},
    )
    tools = ToolSet(
        [
            FunctionTool(
                name="get_time",
                description="Return the current time.",
                parameters={"type": "object", "properties": {}},
            )
        ]
    )

    try:
        responses = [
            response
            async for response in provider.text_chat_stream(
                prompt="What time is it?",
                func_tool=tools,
            )
        ]
    finally:
        await provider.terminate()

    tool_chunks = [response for response in responses if response.role == "tool"]
    assert len(tool_chunks) == 1
    for response in (tool_chunks[0], responses[-1]):
        assert response.tools_call_name == ["get_time"]
        assert response.tools_call_args == [expected_args]
        assert response.tools_call_ids == ["toolu_01"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    (
        "partial_json",
        "stop_reason",
        "include_block_stop",
        "include_message_stop",
        "expected_status",
        "expected_error",
    ),
    [
        (
            '{"unfinished":',
            "tool_use",
            True,
            True,
            ProviderCompletionStatus.COMPLETED,
            "Invalid JSON arguments",
        ),
        (
            "[1, 2]",
            "tool_use",
            True,
            True,
            ProviderCompletionStatus.COMPLETED,
            "JSON object",
        ),
        (
            '{"value": 1}',
            "max_tokens",
            True,
            True,
            ProviderCompletionStatus.INCOMPLETE,
            None,
        ),
        (
            '{"unfinished":',
            "max_tokens",
            False,
            True,
            ProviderCompletionStatus.INCOMPLETE,
            "Invalid JSON arguments",
        ),
        (
            '{"value": 1}',
            "tool_use",
            True,
            False,
            ProviderCompletionStatus.INCOMPLETE,
            None,
        ),
    ],
)
async def test_anthropic_stream_rejects_malformed_or_incomplete_tool_calls(
    monkeypatch,
    partial_json,
    stop_reason,
    include_block_stop,
    include_message_stop,
    expected_status,
    expected_error,
):
    body = _tool_use_stream(
        partial_json,
        {},
        stop_reason=stop_reason,
        include_block_stop=include_block_stop,
        include_message_stop=include_message_stop,
    )
    transport = sdk_httpx.MockTransport(
        lambda request: sdk_httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=body,
        )
    )
    monkeypatch.setattr(
        ProviderAnthropic,
        "_create_http_client",
        lambda self, provider_config: sdk_httpx.AsyncClient(transport=transport),
    )
    provider = ProviderAnthropic(
        {
            "id": "test",
            "type": "anthropic_chat_completion",
            "key": ["sk-test"],
            "model": "claude-test",
            "api_base": "https://api.anthropic.test",
        },
        {},
    )

    try:
        responses = [
            response
            async for response in provider._query_stream(
                {
                    "messages": [{"role": "user", "content": "Run the tool."}],
                    "model": "claude-test",
                },
                None,
            )
        ]
    finally:
        await provider.terminate()

    tool_chunks = [response for response in responses if response.role == "tool"]
    final = responses[-1]
    assert tool_chunks == []
    assert final.tools_call_ids == ["toolu_01"]
    assert final.completion_status is expected_status
    if expected_error:
        assert expected_error in final.tools_call_errors["toolu_01"]
    else:
        assert final.tools_call_errors == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool_input", "expected_error"),
    [
        ({"query": "weather"}, None),
        (["weather"], "JSON object"),
        ("{unfinished", "Invalid JSON arguments"),
    ],
)
async def test_anthropic_query_validates_tool_use_input(
    monkeypatch, tool_input, expected_error
):
    block = ToolUseBlock.model_construct(
        type="tool_use",
        id="toolu_01",
        name="lookup",
        input=tool_input,
    )
    completion = Message.model_construct(
        id="msg_tool",
        content=[block],
        model="claude-test",
        role="assistant",
        stop_reason="tool_use",
        stop_sequence=None,
        type="message",
        usage=Usage(input_tokens=1, output_tokens=1),
    )
    provider = ProviderAnthropic(
        {
            "id": "anthropic-test",
            "type": "anthropic_chat_completion",
            "key": ["sk-test"],
            "model": "claude-test",
        },
        {},
    )

    async def fake_create(**kwargs):
        return completion

    monkeypatch.setattr(provider.client.messages, "create", fake_create)
    try:
        response = await provider._query(
            {"model": "claude-test", "messages": []},
            None,
        )
    finally:
        await provider.terminate()

    assert response.tools_call_ids == ["toolu_01"]
    if expected_error:
        assert response.tools_call_args == [{}]
        assert expected_error in response.tools_call_errors["toolu_01"]
    else:
        assert response.tools_call_args == [{"query": "weather"}]
        assert response.tools_call_errors == {}


@pytest.mark.asyncio
async def test_anthropic_query_rejects_invalid_calls_with_duplicate_ids(monkeypatch):
    blocks = [
        ToolUseBlock.model_construct(
            type="tool_use",
            id="toolu_duplicate",
            name="lookup",
            input="{unfinished",
        ),
        ToolUseBlock.model_construct(
            type="tool_use",
            id="toolu_duplicate",
            name="lookup",
            input={"query": "weather"},
        ),
    ]
    completion = Message.model_construct(
        id="msg_duplicate",
        content=blocks,
        model="claude-test",
        role="assistant",
        stop_reason="tool_use",
        stop_sequence=None,
        type="message",
        usage=Usage(input_tokens=1, output_tokens=1),
    )
    provider = ProviderAnthropic(
        {
            "id": "anthropic-test",
            "type": "anthropic_chat_completion",
            "key": ["sk-test"],
            "model": "claude-test",
        },
        {},
    )

    async def fake_create(**kwargs):
        return completion

    monkeypatch.setattr(provider.client.messages, "create", fake_create)
    try:
        with pytest.raises(ToolCallArgumentError, match="duplicate"):
            await provider._query({"model": "claude-test", "messages": []}, None)
    finally:
        await provider.terminate()


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True], ids=["standard", "stream"])
async def test_anthropic_requests_merge_custom_server_tools(monkeypatch, streaming):
    custom_tools = [
        {"type": "web_search_20250305", "name": "web_search"},
        {"type": "custom_server_tool", "name": "get_time"},
    ]
    captured_requests = []

    def handle_request(request):
        captured_requests.append(json.loads(request.content))
        if streaming:
            events = [
                {
                    "type": "message_start",
                    "message": {
                        "id": "msg_1",
                        "type": "message",
                        "role": "assistant",
                        "model": "claude-test",
                        "content": [],
                        "stop_reason": None,
                        "stop_sequence": None,
                        "usage": {"input_tokens": 1, "output_tokens": 1},
                    },
                },
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "text", "text": ""},
                },
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": "ok"},
                },
                {"type": "content_block_stop", "index": 0},
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                    "usage": {"output_tokens": 1},
                },
                {"type": "message_stop"},
            ]
            body = "".join(
                f"event: {event['type']}\ndata: {json.dumps(event)}\n\n"
                for event in events
            )
            return sdk_httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=body.encode(),
            )

        return sdk_httpx.Response(
            200,
            json={
                "id": "msg_1",
                "content": [{"type": "text", "text": "ok"}],
                "model": "claude-test",
                "role": "assistant",
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "type": "message",
                "usage": {"input_tokens": 1, "output_tokens": 1},
            },
        )

    transport = sdk_httpx.MockTransport(handle_request)
    monkeypatch.setattr(
        ProviderAnthropic,
        "_create_http_client",
        lambda self, provider_config: sdk_httpx.AsyncClient(transport=transport),
    )
    provider = ProviderAnthropic(
        {
            "id": "test",
            "type": "anthropic_chat_completion",
            "key": ["sk-test"],
            "model": "claude-test",
            "api_base": "https://api.anthropic.test",
            "custom_extra_body": {"tools": custom_tools, "custom_flag": True},
        },
        {},
    )
    tools = ToolSet(
        [
            FunctionTool(
                name="get_time",
                description="Client-side time tool.",
                parameters={"type": "object", "properties": {}},
            ),
            FunctionTool(
                name="get_weather",
                description="Client-side weather tool.",
                parameters={"type": "object", "properties": {}},
            ),
        ]
    )

    try:
        if streaming:
            responses = [
                response
                async for response in provider.text_chat_stream(
                    prompt="hi",
                    func_tool=tools,
                )
            ]
            assert responses[-1].completion_text == "ok"
        else:
            response = await provider.text_chat(prompt="hi", func_tool=tools)
            assert response.completion_text == "ok"
    finally:
        await provider.terminate()

    assert len(captured_requests) == 1
    request_body = captured_requests[0]
    assert [tool["name"] for tool in request_body["tools"]] == [
        "get_time",
        "get_weather",
        "web_search",
    ]
    assert request_body["tools"][0] == custom_tools[1]
    assert request_body["custom_flag"] is True
    assert provider.provider_config["custom_extra_body"]["tools"] == custom_tools


@pytest.mark.asyncio
async def test_anthropic_replay_state_is_scoped_to_provider_origin():
    provider = ProviderAnthropic.__new__(ProviderAnthropic)
    provider.provider_config = {
        "id": "anthropic-main",
        "type": "anthropic_chat_completion",
    }
    provider.base_url = "https://api.anthropic.com"
    provider.model_name = "claude-test"
    origin = provider.get_replay_origin(model="claude-test")
    foreign_origin = provider.get_replay_origin(model="claude-other")
    raw_blocks = [
        {
            "type": "thinking",
            "thinking": "provider-native state",
            "signature": "sig-raw",
        },
        {"type": "text", "text": "raw reply"},
    ]

    _, messages = await provider._prepare_payload(
        [
            {
                "role": "assistant",
                "content": [
                    {
                        "type": "think",
                        "think": "matching thought",
                        "encrypted": "sig-match",
                        "replay_origin": origin,
                    },
                    {"type": "text", "text": "matching reply"},
                ],
            },
            {
                "role": "assistant",
                "content": [
                    {
                        "type": "think",
                        "think": "foreign thought",
                        "encrypted": "sig-foreign",
                        "replay_origin": foreign_origin,
                    },
                    {"type": "text", "text": "foreign reply"},
                ],
            },
            {
                "role": "assistant",
                "content": [{"type": "text", "text": "raw reply"}],
                "anthropic_content_blocks": raw_blocks,
                "anthropic_content_blocks_origin": origin,
            },
            {
                "role": "assistant",
                "content": [{"type": "text", "text": "reconstructed reply"}],
                "anthropic_content_blocks": raw_blocks,
                "anthropic_content_blocks_origin": foreign_origin,
                "tool_calls": [
                    {
                        "id": "call_1",
                        "function": {"name": "lookup", "arguments": "{}"},
                    }
                ],
            },
        ],
        replay_origin=origin,
    )

    assert messages[0]["content"][0] == {
        "type": "thinking",
        "thinking": "matching thought",
        "signature": "sig-match",
    }
    assert messages[1]["content"] == [
        {"type": "text", "text": "foreign reply"}
    ]
    assert messages[2]["content"] == raw_blocks
    assert messages[3]["content"] == [
        {"type": "text", "text": "reconstructed reply"},
        {
            "type": "tool_use",
            "name": "lookup",
            "input": {},
            "id": "call_1",
        },
    ]


@pytest.mark.asyncio
async def test_anthropic_replay_origin_uses_custom_extra_body_model():
    provider = ProviderAnthropic.__new__(ProviderAnthropic)
    provider.provider_config = {
        "id": "anthropic-main",
        "type": "anthropic_chat_completion",
        "custom_extra_body": {"model": "wire-model"},
    }
    provider.base_url = "https://api.anthropic.com"
    provider.model_name = "configured-model"
    wire_origin = provider.get_replay_origin(model="wire-model")

    _, messages = await provider._prepare_payload(
        [
            {
                "role": "assistant",
                "content": [
                    {
                        "type": "think",
                        "think": "provider-native state",
                        "encrypted": "wire-signature",
                        "replay_origin": wire_origin,
                    },
                    {"type": "text", "text": "reply"},
                ],
            }
        ],
        replay_origin=provider.get_replay_origin(model="configured-model"),
    )

    assert messages[0]["content"] == [
        {
            "type": "thinking",
            "thinking": "provider-native state",
            "signature": "wire-signature",
        },
        {"type": "text", "text": "reply"},
    ]
