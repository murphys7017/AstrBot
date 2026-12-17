import httpx
import pytest

from astrbot.core.provider.sources.opencode_go_source import ProviderOpenCodeGo


async def _provider(transport: httpx.AsyncBaseTransport, **overrides):
    config = {
        "id": "opencode-go-test",
        "type": "opencode_go_chat_completion",
        "model": "model-one",
        "key": ["", " key-one "],
        **overrides,
    }
    provider = ProviderOpenCodeGo(config, {})
    old_client = provider.client._client
    provider.client._client = httpx.AsyncClient(
        transport=transport,
        headers=old_client.headers,
        event_hooks=old_client.event_hooks,
    )
    await old_client.aclose()
    return provider


@pytest.mark.asyncio
async def test_chat_uses_conversation_id_as_opencode_session():
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "id": "response-one",
                "object": "chat.completion",
                "created": 0,
                "model": "model-one",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "ok"},
                        "finish_reason": "stop",
                    }
                ],
            },
        )

    provider = await _provider(httpx.MockTransport(handler), api_base=" ")
    try:
        response = await provider.text_chat(prompt="hello", conversation_id="conv-1")
    finally:
        await provider.terminate()

    assert response.completion_text == "ok"
    assert str(requests[0].url) == (
        "https://opencode.ai/inference/go/openai/v1/chat/completions"
    )
    assert requests[0].headers["authorization"] == "Bearer key-one"
    assert requests[0].headers["x-opencode-session"] == "conv-1"


@pytest.mark.asyncio
async def test_model_discovery_uses_gateway_base_and_filters_models():
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "data": [
                    {"id": "model-two", "type": "chat"},
                    {"id": "embedding-one", "type": "embedding"},
                    {"id": "model-one"},
                ]
            },
        )

    provider = await _provider(
        httpx.MockTransport(handler),
        api_base="https://gateway.example/prefix/openai/v1",
    )
    try:
        models = await provider.get_models()
    finally:
        await provider.terminate()

    assert models == ["model-one", "model-two"]
    assert str(requests[0].url) == "https://gateway.example/prefix/v1/models"
    assert requests[0].headers["authorization"] == "Bearer key-one"
