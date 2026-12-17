import uuid
from urllib.parse import urlsplit, urlunsplit

import httpx

from ..headers import CONVERSATION_ID_HEADER
from ..register import register_provider_adapter
from .openai_source import ProviderOpenAIOfficial

OPENCODE_GO_CHAT_API_BASE = "https://opencode.ai/inference/go/openai/v1"
OPENCODE_GO_SESSION_HEADER = "x-opencode-session"


@register_provider_adapter(
    "opencode_go_chat_completion",
    "OpenCode Go Provider Adapter",
    prompt_renderer_family="openai",
)
class ProviderOpenCodeGo(ProviderOpenAIOfficial):
    """OpenCode Go chat provider using its OpenAI-compatible endpoint."""

    def __init__(self, provider_config: dict, provider_settings: dict) -> None:
        merged_config = dict(provider_config)
        merged_config["api_base"] = (
            merged_config.get("api_base") or ""
        ).strip() or OPENCODE_GO_CHAT_API_BASE
        raw_keys = merged_config.get("key")
        if isinstance(raw_keys, list):
            merged_config["key"] = [
                key.strip()
                for key in raw_keys
                if isinstance(key, str) and key.strip()
            ]
        merged_config.setdefault("model", "")
        self._fallback_session_id = uuid.uuid4().hex
        super().__init__(merged_config, provider_settings)

    def _create_http_client(self, provider_config: dict) -> httpx.AsyncClient:
        client = super()._create_http_client(provider_config)
        fallback_session_id = self._fallback_session_id

        async def add_session_header(request: httpx.Request) -> None:
            if OPENCODE_GO_SESSION_HEADER not in request.headers:
                conversation_id = request.headers.get(CONVERSATION_ID_HEADER) or ""
                request.headers[OPENCODE_GO_SESSION_HEADER] = (
                    conversation_id
                    if conversation_id.isascii() and conversation_id
                    else fallback_session_id
                )

        client.event_hooks.setdefault("request", []).append(add_session_header)
        return client

    def _resolve_models_url(self) -> str:
        parts = urlsplit(str(self.client.base_url))
        path = parts.path.rstrip("/")
        if path.endswith("/openai/v1"):
            models_path = f"{path[:-len('/openai/v1')]}/v1/models"
        else:
            models_path = f"{path}/models"
        return urlunsplit((parts.scheme, parts.netloc, models_path, "", ""))

    async def get_models(self) -> list[str]:
        headers = dict(self.custom_headers)
        key = next(
            (value.strip() for value in self.api_keys if isinstance(value, str) and value.strip()),
            "",
        )
        if key and not any(name.lower() == "authorization" for name in headers):
            headers["Authorization"] = f"Bearer {key}"
        response = await self.client._client.get(
            self._resolve_models_url(),
            headers=headers,
            timeout=15,
        )
        response.raise_for_status()
        data = response.json()
        raw_models = data.get("data") if isinstance(data, dict) else None
        if not isinstance(raw_models, list):
            return []
        return sorted(
            {
                model_id.strip()
                for model in raw_models
                if isinstance(model, dict)
                and isinstance(model_id := model.get("id"), str)
                and model_id.strip()
                and model.get("type") in (None, "chat")
            }
        )
