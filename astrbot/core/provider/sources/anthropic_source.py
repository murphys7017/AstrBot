import base64
import copy
import json
from collections.abc import AsyncGenerator
from typing import Any, Literal

import httpx
from anthropic import AsyncAnthropic
from anthropic.types import Message
from anthropic.types.message_delta_usage import MessageDeltaUsage
from anthropic.types.usage import Usage

from astrbot import logger
from astrbot.api.provider import Provider
from astrbot.core.agent.message import (
    AudioURLPart,
    ContentPart,
    ImageURLPart,
    TextPart,
    is_checkpoint_message,
)
from astrbot.core.exceptions import EmptyModelOutputError, ToolCallArgumentError
from astrbot.core.output_contract import CompiledOutputContract, OutputContract
from astrbot.core.provider.cache_diagnostics import log_prompt_request_shape
from astrbot.core.provider.entities import (
    LLMResponse,
    ProviderCompletionStatus,
    TokenUsage,
    parse_tool_call_arguments,
)
from astrbot.core.provider.func_tool_manager import ToolSet
from astrbot.core.provider.output_contract_tools import (
    resolve_output_contract_binding,
)
from astrbot.core.utils.image_materializer import (
    ImageMaterializationError,
    materialize_image_ref,
)
from astrbot.core.utils.network_utils import (
    create_proxy_client,
    is_connection_error,
    log_connection_failure,
)
from astrbot.core.utils.runtime_diagnostics import log_provider_controls

from ..headers import build_conversation_headers, build_provider_headers
from ..register import register_provider_adapter


@register_provider_adapter(
    "anthropic_chat_completion",
    "Anthropic Claude API 提供商适配器",
    prompt_renderer_family="anthropic",
)
class ProviderAnthropic(Provider):
    def supports_output_contract_strategy(self, strategy: str) -> bool:
        return strategy in {"prompt_only", "protocol_tool_call"}

    @staticmethod
    def _completion_status(stop_reason: str | None) -> ProviderCompletionStatus:
        if stop_reason in {"end_turn", "stop_sequence", "tool_use"}:
            return ProviderCompletionStatus.COMPLETED
        if stop_reason in {"max_tokens", "pause_turn"}:
            return ProviderCompletionStatus.INCOMPLETE
        return ProviderCompletionStatus.UNKNOWN

    def _ensure_message_to_dicts(
        self,
        messages: list[dict] | list[Any] | None,
    ) -> list[dict]:
        """Retain Anthropic continuation blocks that generic providers discard."""
        if not messages:
            return []
        return [
            message.model_dump() if hasattr(message, "model_dump") else dict(message)
            for message in messages
            if not is_checkpoint_message(message)
        ]

    @staticmethod
    def _resolve_output_contract(
        output_contract: OutputContract | None,
        compiled_output_contract: CompiledOutputContract | None,
        func_tool: ToolSet | None,
        tool_choice: Literal["auto", "any", "tool", "none", "required"] | dict[str, str],
    ) -> tuple[ToolSet | None, Literal["auto", "any", "tool", "none", "required"] | dict[str, str]]:
        return resolve_output_contract_binding(
            output_contract, compiled_output_contract, func_tool, tool_choice,
        )

    @staticmethod
    def _ensure_usable_response(
        llm_response: LLMResponse,
        *,
        completion_id: str | None = None,
        stop_reason: str | None = None,
    ) -> None:
        has_text_output = bool((llm_response.completion_text or "").strip())
        has_reasoning_output = bool((llm_response.reasoning_content or "").strip())
        has_tool_output = bool(llm_response.tools_call_args)
        if has_text_output or has_reasoning_output or has_tool_output:
            return
        raise EmptyModelOutputError(
            "Anthropic completion has no usable output. "
            f"completion_id={completion_id}, stop_reason={stop_reason}"
        )

    @staticmethod
    def _normalize_custom_headers(provider_config: dict) -> dict[str, str] | None:
        custom_headers = provider_config.get("custom_headers", {})
        if not isinstance(custom_headers, dict) or not custom_headers:
            return None
        normalized_headers: dict[str, str] = {}
        for key, value in custom_headers.items():
            normalized_headers[str(key)] = str(value)
        return normalized_headers or None

    @classmethod
    def _resolve_custom_headers(
        cls,
        provider_config: dict,
        *,
        required_headers: dict[str, str] | None = None,
    ) -> dict[str, str] | None:
        merged_headers = build_provider_headers(
            cls._normalize_custom_headers(provider_config)
        )
        if required_headers:
            for header_name, header_value in required_headers.items():
                if not merged_headers.get(header_name, "").strip():
                    merged_headers[header_name] = header_value
        return merged_headers

    def __init__(
        self,
        provider_config,
        provider_settings,
        *,
        use_api_key: bool = True,
    ) -> None:
        super().__init__(
            provider_config,
            provider_settings,
        )

        api_base = str(provider_config.get("api_base", "") or "").strip()
        self.base_url = (api_base or "https://api.anthropic.com").rstrip("/")
        self.base_url = self.base_url.removesuffix("/v1")
        self.timeout = provider_config.get("timeout", 120)
        if isinstance(self.timeout, str):
            self.timeout = int(self.timeout)
        self.thinking_config = provider_config.get("anth_thinking_config", {})
        self.custom_headers = self._resolve_custom_headers(provider_config)

        if use_api_key:
            self._init_api_key(provider_config)

        self.set_model(provider_config.get("model", "unknown"))

    def _get_replay_endpoint(self) -> str:
        base_url = getattr(self, "base_url", None)
        if isinstance(base_url, str) and base_url.strip():
            return base_url.strip()
        return str(
            (getattr(self, "provider_config", None) or {}).get("api_base")
            or "https://api.anthropic.com"
        )

    def _init_api_key(self, provider_config: dict) -> None:
        self.chosen_api_key: str = ""
        self.api_keys: list = super().get_keys()
        self.chosen_api_key = self.api_keys[0] if len(self.api_keys) > 0 else ""
        default_headers = {"X-Api-Key": self.chosen_api_key}
        for name, value in (self.custom_headers or {}).items():
            normalized_name = (
                "X-Api-Key" if name.lower() == "x-api-key" else name
            )
            default_headers[normalized_name] = value
        self.client = AsyncAnthropic(
            api_key=self.chosen_api_key,
            timeout=self.timeout,
            base_url=self.base_url,
            default_headers=default_headers,
            http_client=self._create_http_client(provider_config),
        )

    def _create_http_client(self, provider_config: dict) -> httpx.AsyncClient | None:
        """Create an HTTP client with optional proxy and system SSL trust store.

        The Anthropic SDK validates ``http_client`` with
        ``isinstance(..., httpx.AsyncClient)`` against its own HTTP module.
        When multiple ``httpx`` installations are present on ``sys.path``
        (e.g. bundled Python + system Python), constructing the client from a
        different ``httpx`` module makes that check fail. We therefore prefer
        the SDK's own module when available. Anthropic 1.0 renamed that
        module from ``httpx`` to ``httpx2``.
        """
        proxy = provider_config.get("proxy", "")
        if not proxy:
            return None
        httpx_module: Any = httpx
        try:
            from anthropic import _base_client as anthropic_base_client

            httpx_module = getattr(
                anthropic_base_client,
                "httpx",
                getattr(anthropic_base_client, "httpx2", httpx),
            )
        except ImportError:
            pass
        return create_proxy_client(
            "Anthropic",
            proxy,
            headers=self.custom_headers,
            httpx_module=httpx_module,
        )

    def _apply_thinking_config(self, payloads: dict) -> None:
        # An explicit per-model disable overrides inherited source defaults.
        reasoning = self.provider_config.get("reasoning")
        if isinstance(reasoning, str):
            reasoning = reasoning.strip().lower()
        if reasoning is False or (
            isinstance(reasoning, str)
            and reasoning in {"false", "disabled", "off", "none"}
        ):
            payloads["thinking"] = {"type": "disabled"}
            return

        thinking_type = self.thinking_config.get("type", "")
        if thinking_type == "adaptive":
            payloads["thinking"] = {"type": "adaptive"}
            effort = self.thinking_config.get("effort", "")
            output_cfg = dict(payloads.get("output_config", {}))
            if effort:
                output_cfg["effort"] = effort
            if output_cfg:
                payloads["output_config"] = output_cfg
        elif not thinking_type and self.thinking_config.get("budget"):
            payloads["thinking"] = {
                "budget_tokens": self.thinking_config.get("budget"),
                "type": "enabled",
            }

    async def _prepare_payload(
        self,
        messages: list[dict],
        *,
        replay_origin: str | None = None,
    ):
        """准备 Anthropic API 的请求 payload

        Args:
            messages: OpenAI 格式的消息列表，包含用户输入和系统提示等信息
        Returns:
            system_prompt: 系统提示内容
            new_messages: 处理后的消息列表，去除系统提示

        """
        expected_origin = replay_origin or self.get_replay_origin()
        system_blocks = []
        new_messages = []
        for message in messages:
            if message["role"] == "system":
                content = message.get("content") or "<empty system prompt>"
                if isinstance(content, list):
                    system_blocks.extend(copy.deepcopy(content))
                else:
                    system_blocks.append({"type": "text", "text": str(content)})
            elif message["role"] == "assistant":
                original_blocks = message.get("anthropic_content_blocks")
                if (
                    isinstance(original_blocks, list)
                    and message.get("anthropic_content_blocks_origin")
                    == expected_origin
                ):
                    # MiniMax M3 requires every thinking/text/tool_use block
                    # from its previous assistant response to be round-tripped
                    # unchanged when submitting tool results.
                    new_messages.append(
                        {
                            "role": "assistant",
                            "content": copy.deepcopy(original_blocks),
                        },
                    )
                    continue

                blocks = []
                reasoning_content = ""
                thinking_signature = ""
                if isinstance(message["content"], str) and message["content"].strip():
                    blocks.append({"type": "text", "text": message["content"]})
                elif isinstance(message["content"], list):
                    for part in message["content"]:
                        if part.get("type") == "think":
                            # only pick the last think part for now
                            if part.get("replay_origin") == expected_origin:
                                reasoning_content = part.get("think")
                                thinking_signature = part.get("encrypted")
                        else:
                            blocks.append(part)

                if reasoning_content is not None and thinking_signature:
                    blocks.insert(
                        0,
                        {
                            "type": "thinking",
                            "thinking": reasoning_content,
                            "signature": thinking_signature,
                        },
                    )

                if "tool_calls" in message and isinstance(message["tool_calls"], list):
                    for tool_call in message["tool_calls"]:
                        blocks.append(  # noqa: PERF401
                            {
                                "type": "tool_use",
                                "name": tool_call["function"]["name"],
                                "input": (
                                    json.loads(tool_call["function"]["arguments"])
                                    if isinstance(
                                        tool_call["function"]["arguments"],
                                        str,
                                    )
                                    else tool_call["function"]["arguments"]
                                ),
                                "id": tool_call["id"],
                            },
                        )
                new_messages.append(
                    {
                        "role": "assistant",
                        "content": blocks,
                    },
                )
            elif message["role"] == "tool":
                tool_result_block = {
                    "type": "tool_result",
                    "tool_use_id": message["tool_call_id"],
                    "content": message["content"] or "<empty response>",
                }
                last_message = new_messages[-1] if new_messages else None
                last_content = (
                    last_message.get("content")
                    if isinstance(last_message, dict)
                    else None
                )
                can_append_to_previous_tool_results = (
                    last_message is not None
                    and last_message.get("role") == "user"
                    and isinstance(last_content, list)
                    and len(last_content) > 0
                    and all(
                        isinstance(block, dict) and block.get("type") == "tool_result"
                        for block in last_content
                    )
                )

                if can_append_to_previous_tool_results:
                    last_content.append(tool_result_block)
                else:
                    new_messages.append(
                        {
                            "role": "user",
                            "content": [tool_result_block],
                        },
                    )
            elif message["role"] == "user":
                if isinstance(message.get("content"), list):
                    converted_content = []
                    for part in message["content"]:
                        if part.get("type") == "image":
                            converted_content.append(part)
                        elif part.get("type") == "image_url":
                            # Convert OpenAI image_url format to Anthropic image format
                            image_url_data = part.get("image_url", {})
                            url = image_url_data.get("url", "")
                            image_block = await self._convert_context_image_url(url)
                            if image_block is not None:
                                converted_content.append(image_block)
                        elif part.get("type") == "audio_url":
                            converted_content.append(
                                {
                                    "type": "text",
                                    "text": "[Audio Attachment]",
                                }
                            )
                        else:
                            converted_content.append(part)
                    new_messages.append(
                        {
                            "role": "user",
                            "content": converted_content,
                        }
                    )
                else:
                    new_messages.append(message)
            else:
                new_messages.append(message)

        return system_blocks, new_messages

    def _cacheable_system_blocks(self, system_prompt):
        if not system_prompt:
            return system_prompt
        blocks = copy.deepcopy(system_prompt)
        provider_config = getattr(self, "provider_config", {})
        if not isinstance(provider_config, dict):
            provider_config = {}
        provider_type = str(
            provider_config.get("type", "") or ""
        ).strip()
        explicit_compatible_cache = bool(
            provider_config.get(
                "anthropic_prompt_cache",
                False,
            )
        )
        if provider_type != "anthropic_chat_completion" and not explicit_compatible_cache:
            return blocks
        if isinstance(blocks, str):
            blocks = [{"type": "text", "text": blocks}]
        if not isinstance(blocks, list):
            return blocks
        for block in reversed(blocks):
            if isinstance(block, dict) and block.get("type") == "text":
                block.setdefault("cache_control", {"type": "ephemeral"})
                break
        return blocks

    def _mark_history_cache_boundary(self, messages: list[dict]) -> None:
        provider_config = getattr(self, "provider_config", {})
        if not isinstance(provider_config, dict):
            return
        if (
            str(provider_config.get("type", "") or "").strip()
            != "anthropic_chat_completion"
            and not provider_config.get("anthropic_prompt_cache", False)
        ):
            return

        first_dynamic_index = next(
            (
                index
                for index, message in enumerate(messages)
                if isinstance(message, dict)
                and (message.get("_no_save") or message.get("_prompt_transient"))
                and not message.get("_prompt_cacheable")
            ),
            None,
        )
        if first_dynamic_index is None:
            if (
                not messages
                or not isinstance(messages[-1], dict)
                or messages[-1].get("role") != "user"
            ):
                return
            boundary_index = len(messages) - 2
        else:
            boundary_index = first_dynamic_index - 1

        if boundary_index < 0:
            return
        boundary_message = messages[boundary_index]
        if not isinstance(boundary_message, dict) or boundary_message.get("role") == "system":
            return
        content = boundary_message.get("content")
        if isinstance(content, str):
            if not content.strip():
                return
            content = [{"type": "text", "text": content}]
            boundary_message["content"] = content
        if not isinstance(content, list):
            return
        for block in reversed(content):
            if isinstance(block, dict) and block.get("type") == "text":
                block.setdefault("cache_control", {"type": "ephemeral"})
                break

    @staticmethod
    def _merge_consecutive_anthropic_messages(messages: list[Any]) -> list[Any]:
        merged: list[Any] = []
        for msg in messages:
            if not isinstance(msg, dict):
                merged.append(msg)
                continue

            if (
                msg.get("role")
                and merged
                and isinstance(merged[-1], dict)
                and merged[-1].get("role") == msg.get("role")
            ):
                prev = merged[-1]
                prev_content = prev.get("content") or []
                if isinstance(prev_content, str):
                    prev_content = [{"type": "text", "text": prev_content}]
                elif isinstance(prev_content, list):
                    prev_content = list(prev_content)
                else:
                    prev_content = [prev_content]

                cur_content = msg.get("content") or []
                if isinstance(cur_content, str):
                    cur_content = [{"type": "text", "text": cur_content}]
                elif isinstance(cur_content, list):
                    cur_content = list(cur_content)
                else:
                    cur_content = [cur_content]

                combined_content = prev_content + cur_content
                if msg.get("role") == "user":
                    tool_results = [
                        block
                        for block in combined_content
                        if isinstance(block, dict)
                        and block.get("type") == "tool_result"
                    ]
                    if tool_results:
                        combined_content = tool_results + [
                            block
                            for block in combined_content
                            if not (
                                isinstance(block, dict)
                                and block.get("type") == "tool_result"
                            )
                        ]

                merged[-1] = {**prev, "content": combined_content}
            else:
                merged.append(msg)

        return merged

    @staticmethod
    def _sanitize_assistant_messages(payloads: dict) -> None:
        messages = payloads.get("messages")
        if not isinstance(messages, list):
            return

        merged = ProviderAnthropic._merge_consecutive_anthropic_messages(messages)
        sanitized: list[Any] = []
        pending_tool_use_ids: set[str] = set()
        for msg in merged:
            if not isinstance(msg, dict):
                sanitized.append(msg)
                pending_tool_use_ids = set()
                continue

            role = msg.get("role")
            content = msg.get("content")
            if role == "assistant":
                pending_tool_use_ids = set()
                seen_ids: set[str] = set()
                if isinstance(content, list):
                    for block in content:
                        if isinstance(block, dict) and block.get("type") == "tool_use":
                            tool_use_id = block.get("id")
                            if isinstance(tool_use_id, str) and tool_use_id:
                                if tool_use_id in seen_ids:
                                    pending_tool_use_ids.discard(tool_use_id)
                                else:
                                    seen_ids.add(tool_use_id)
                                    pending_tool_use_ids.add(tool_use_id)
                sanitized.append(msg)
                continue

            if role == "user" and content == "":
                pending_tool_use_ids = set()
                continue

            if role == "user" and isinstance(content, list):
                tool_results: list[Any] = []
                other_blocks: list[Any] = []
                for block in content:
                    if (
                        isinstance(block, dict)
                        and block.get("type") == "text"
                        and block.get("text") == ""
                    ):
                        continue
                    if isinstance(block, dict) and block.get("type") == "tool_result":
                        tool_use_id = block.get("tool_use_id")
                        if (
                            isinstance(tool_use_id, str)
                            and tool_use_id in pending_tool_use_ids
                        ):
                            tool_results.append(block)
                            pending_tool_use_ids.remove(tool_use_id)
                        continue
                    other_blocks.append(block)

                cleaned_content = tool_results + other_blocks
                if cleaned_content:
                    sanitized.append({**msg, "content": cleaned_content})
                pending_tool_use_ids = set()
                continue

            sanitized.append(msg)
            pending_tool_use_ids = set()

        cleaned: list[Any] = []
        for index, msg in enumerate(sanitized):
            if (
                isinstance(msg, dict)
                and msg.get("role") == "assistant"
                and isinstance(msg.get("content"), list)
            ):
                next_msg = sanitized[index + 1] if index + 1 < len(sanitized) else None
                matched_ids = (
                    {
                        block["tool_use_id"]
                        for block in next_msg["content"]
                        if isinstance(block, dict)
                        and block.get("type") == "tool_result"
                        and isinstance(block.get("tool_use_id"), str)
                    }
                    if isinstance(next_msg, dict)
                    and next_msg.get("role") == "user"
                    and isinstance(next_msg.get("content"), list)
                    else set()
                )
                blocks = [
                    block
                    for block in msg["content"]
                    if not (
                        isinstance(block, dict) and block.get("type") == "tool_use"
                    )
                    or (
                        isinstance(block.get("id"), str)
                        and block["id"] in matched_ids
                    )
                ]
                if not blocks:
                    continue
                msg = {**msg, "content": blocks}
            cleaned.append(msg)

        payloads["messages"] = ProviderAnthropic._merge_consecutive_anthropic_messages(
            cleaned
        )

    async def _convert_context_image_url(self, url: str) -> dict | None:
        """Convert an OpenAI image_url context block to Anthropic base64 format."""
        try:
            image = await materialize_image_ref(url)
        except ImageMaterializationError as exc:
            logger.warning(
                "Failed to load Anthropic context image: error_type=%s",
                type(exc).__name__,
            )
            return None

        return {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": image.mime_type,
                "data": base64.b64encode(image.data).decode("ascii"),
            },
        }

    def _extract_usage(self, usage: Usage | None) -> TokenUsage:
        if usage is None:
            return TokenUsage()
        # https://docs.claude.com/en/docs/build-with-claude/prompt-caching#tracking-cache-performance
        # Anthropic's input_tokens excludes cache served reads AND writes, so
        # cache_creation_input_tokens must be added back into input_other to
        # keep total input (and context-occupancy stats) accurate.
        return TokenUsage(
            input_other=(usage.input_tokens or 0)
            + (usage.cache_creation_input_tokens or 0),
            input_cached=usage.cache_read_input_tokens or 0,
            output=usage.output_tokens or 0,
        )

    def _log_prompt_cache_usage(
        self,
        usage: Usage | MessageDeltaUsage | None,
        *,
        mode: str,
    ) -> None:
        def value(name: str) -> int | None:
            raw = getattr(usage, name, None) if usage is not None else None
            return raw if isinstance(raw, int) and not isinstance(raw, bool) else None

        input_tokens = value("input_tokens")
        cache_read_tokens = value("cache_read_input_tokens")
        cache_write_tokens = value("cache_creation_input_tokens")
        fields_reported = cache_read_tokens is not None or cache_write_tokens is not None
        total_input = (
            input_tokens + (cache_read_tokens or 0) + (cache_write_tokens or 0)
            if input_tokens is not None
            else None
        )
        hit_rate = (
            f"{cache_read_tokens / total_input * 100:.1f}%"
            if fields_reported
            and total_input
            and cache_read_tokens is not None
            else "unavailable"
        )
        logger.info(
            "DIAG prompt.cache provider_type=%s model=%s mode=%s "
            "total_input_tokens=%s cache_read_tokens=%s cache_write_tokens=%s "
            "hit_rate=%s usage_source=%s",
            str(self.provider_config.get("type", "anthropic")),
            self.get_model(),
            mode,
            total_input if total_input is not None else "unavailable",
            cache_read_tokens if cache_read_tokens is not None else "unavailable",
            cache_write_tokens if cache_write_tokens is not None else "unavailable",
            hit_rate,
            "anthropic_usage" if fields_reported else "unavailable",
        )

    def _update_usage(self, token_usage: TokenUsage, usage: MessageDeltaUsage) -> None:
        if usage.input_tokens is not None:
            token_usage.input_other = usage.input_tokens + (
                usage.cache_creation_input_tokens or 0
            )
        if usage.cache_read_input_tokens is not None:
            token_usage.input_cached = usage.cache_read_input_tokens
        if usage.output_tokens is not None:
            token_usage.output = usage.output_tokens

    @staticmethod
    def _normalize_tool_choice(tool_choice: Any) -> dict[str, str]:
        if isinstance(tool_choice, dict):
            return tool_choice
        if tool_choice == "required":
            return {"type": "any"}
        if tool_choice in {"auto", "any", "none"}:
            return {"type": tool_choice}
        if tool_choice == "tool":
            logger.warning("tool_choice='tool' requires a tool name; falling back to auto.")
            return {"type": "auto"}
        logger.warning("Unknown Anthropic tool_choice %r; falling back to auto.", tool_choice)
        return {"type": "auto"}

    def _prepare_custom_extra_body(self, payloads: dict) -> dict:
        extra_body = self.provider_config.get("custom_extra_body") or {}
        if not isinstance(extra_body, dict):
            return {}

        extra_body = dict(extra_body)
        self._drop_provider_only_request_keys(extra_body)
        custom_tools = extra_body.get("tools")
        registered_tools = payloads.get("tools")
        if isinstance(custom_tools, list) and isinstance(registered_tools, list):
            merged_tools = []
            named_tool_positions = {}
            for tool in [*registered_tools, *custom_tools]:
                name = tool.get("name") if isinstance(tool, dict) else None
                if not isinstance(name, str) or not name:
                    merged_tools.append(tool)
                    continue

                position = named_tool_positions.get(name)
                if position is None:
                    named_tool_positions[name] = len(merged_tools)
                    merged_tools.append(tool)
                else:
                    merged_tools[position] = tool

            payloads["tools"] = merged_tools
            extra_body.pop("tools", None)

        return extra_body

    async def _query(
        self,
        payloads: dict,
        tools: ToolSet | None,
        *,
        conversation_id: str | None = None,
    ) -> LLMResponse:
        self._drop_provider_only_request_keys(payloads)
        if tools:
            if tool_list := tools.get_func_desc_anthropic_style():
                payloads["tools"] = tool_list
                payloads["tool_choice"] = self._normalize_tool_choice(
                    payloads.get("tool_choice", "auto")
                )

        extra_body = self._prepare_custom_extra_body(payloads)
        replay_origin = self.get_replay_origin(
            model=payloads.get("model"),
            extra_body=extra_body,
        )

        if "max_tokens" not in payloads:
            payloads["max_tokens"] = 65536
        self._apply_thinking_config(payloads)
        self._sanitize_assistant_messages(payloads)
        log_provider_controls(self, payloads, extra_body, stream=False)
        diagnostic_request_id = log_prompt_request_shape(
            self,
            payloads,
            conversation_id=conversation_id,
            extra_body=extra_body,
            stream=False,
        )

        try:
            completion = await self.client.messages.create(
                **payloads,
                stream=False,
                extra_body=extra_body,
                extra_headers=build_conversation_headers(conversation_id),
            )
        except httpx.RequestError as e:
            proxy = self.provider_config.get("proxy", "")
            log_connection_failure("Anthropic", e, proxy)
            raise
        except Exception as e:
            if is_connection_error(e):
                proxy = self.provider_config.get("proxy", "")
                log_connection_failure("Anthropic", e, proxy)
            raise

        assert isinstance(completion, Message)
        logger.debug(
            "Anthropic completion received: id=%s content_blocks=%s stop_reason=%s",
            getattr(completion, "id", None),
            len(getattr(completion, "content", None) or []),
            getattr(completion, "stop_reason", None),
        )

        if not completion.content:
            raise EmptyModelOutputError(
                f"Anthropic completion is empty. completion_id={completion.id}"
            )

        llm_response = LLMResponse(
            role="assistant",
            raw_completion=completion,
            anthropic_content_blocks=[
                content_block.model_dump(mode="json")
                for content_block in completion.content
            ],
            anthropic_content_blocks_origin=replay_origin,
            completion_status=self._completion_status(completion.stop_reason),
            finish_reason=(
                "length"
                if completion.stop_reason == "max_tokens"
                else completion.stop_reason
            ),
        )

        seen_call_ids: set[str] = set()
        has_ambiguous_call_ids = False
        for index, content_block in enumerate(completion.content):
            if content_block.type == "text":
                completion_text = str(content_block.text).strip()
                llm_response.completion_text = completion_text

            if content_block.type == "thinking":
                reasoning_content = str(content_block.thinking).strip()
                llm_response.reasoning_content = reasoning_content
                llm_response.reasoning_signature = content_block.signature
                llm_response.replay_origin = (
                    replay_origin if content_block.signature else None
                )

            if content_block.type == "tool_use":
                raw_id = content_block.id
                call_id = raw_id if isinstance(raw_id, str) else ""
                args, arg_error = parse_tool_call_arguments(content_block.input)
                normalized_id = call_id.strip()
                if not normalized_id:
                    has_ambiguous_call_ids = True
                    arg_error = arg_error or "Tool call ID must not be empty."
                elif normalized_id in seen_call_ids:
                    has_ambiguous_call_ids = True
                    arg_error = arg_error or "Tool call ID is duplicated."
                else:
                    seen_call_ids.add(normalized_id)
                if arg_error:
                    llm_response.tools_call_errors[call_id] = arg_error
                llm_response.tools_call_args.append(args)
                llm_response.tools_call_name.append(content_block.name)
                llm_response.tools_call_ids.append(call_id)
                if index < len(llm_response.anthropic_content_blocks or []):
                    llm_response.anthropic_content_blocks[index]["input"] = args

        if llm_response.tools_call_errors and has_ambiguous_call_ids:
            raise ToolCallArgumentError(
                "Anthropic returned invalid tool calls with empty or duplicate "
                "tool call IDs; tool execution was skipped."
            )

        llm_response.id = completion.id
        llm_response.usage = self._extract_usage(completion.usage)
        self._log_prompt_cache_usage(completion.usage, mode="non_stream")

        # Handle cases where completion only contains ThinkingBlock (e.g., MiniMax max_tokens)
        # When stop_reason='max_tokens', the model may return only thinking content
        # This is valid and should not raise an exception
        if not llm_response.completion_text and not llm_response.tools_call_args:
            # Guard clause: raise early if no valid content at all
            if not llm_response.reasoning_content:
                raise EmptyModelOutputError(
                    "Anthropic completion has no usable output. "
                    f"completion_id={completion.id}, stop_reason={completion.stop_reason}"
                )

            # We have reasoning content (ThinkingBlock) - this is valid
            stop_reason = getattr(completion, "stop_reason", "unknown")
            logger.debug(
                f"Completion contains only ThinkingBlock (stop_reason={stop_reason})"
            )
            llm_response.completion_text = ""  # Ensure empty string, not None

        self._ensure_usable_response(
            llm_response,
            completion_id=completion.id,
            stop_reason=completion.stop_reason,
        )
        if diagnostic_request_id:
            llm_response._prompt_cache_diagnostic_request_id = diagnostic_request_id
        return llm_response

    async def _query_stream(
        self,
        payloads: dict,
        tools: ToolSet | None,
        *,
        conversation_id: str | None = None,
    ) -> AsyncGenerator[LLMResponse, None]:
        self._drop_provider_only_request_keys(payloads)
        if tools:
            if tool_list := tools.get_func_desc_anthropic_style():
                payloads["tools"] = tool_list
                payloads["tool_choice"] = self._normalize_tool_choice(
                    payloads.get("tool_choice", "auto")
                )

        # Keep the SDK's original block shape so provider-specific blocks are
        # not lost while the stream is being consumed.
        content_blocks: dict[int, dict[str, Any]] = {}
        # 用于累积工具调用信息
        tool_use_buffer: dict[int, dict[str, Any]] = {}
        completed_tool_blocks: dict[int, dict[str, Any]] = {}
        # 用于累积最终结果
        final_text = ""
        final_tool_calls: list[dict[str, Any]] = []
        id = None
        usage = TokenUsage()
        raw_usage = None
        extra_body = self._prepare_custom_extra_body(payloads)
        replay_origin = self.get_replay_origin(
            model=payloads.get("model"),
            extra_body=extra_body,
        )
        reasoning_content = ""
        reasoning_signature = ""
        stop_reason = None
        saw_message_stop = False

        if "max_tokens" not in payloads:
            payloads["max_tokens"] = 65536
        self._apply_thinking_config(payloads)
        self._sanitize_assistant_messages(payloads)
        log_provider_controls(self, payloads, extra_body, stream=True)
        diagnostic_request_id = log_prompt_request_shape(
            self,
            payloads,
            conversation_id=conversation_id,
            extra_body=extra_body,
            stream=True,
        )

        stream = await self.client.messages.create(
            **payloads,
            stream=True,
            extra_body=extra_body,
            extra_headers=build_conversation_headers(conversation_id),
        )
        async with stream:
            async for event in stream:
                if event.type == "message_start":
                    # the usage contains input token usage
                    id = event.message.id
                    raw_usage = event.message.usage
                    usage = self._extract_usage(event.message.usage)
                if event.type == "content_block_start":
                    content_blocks[event.index] = event.content_block.model_dump(
                        mode="json"
                    )
                    if event.content_block.type == "text":
                        # 文本块开始
                        yield LLMResponse(
                            role="assistant",
                            completion_text="",
                            is_chunk=True,
                            usage=usage,
                            id=id,
                        )
                    elif event.content_block.type == "tool_use":
                        tool_use_buffer[event.index] = {
                            "id": event.content_block.id,
                            "name": event.content_block.name,
                            "start_input": event.content_block.input,
                            "input_json": "",
                        }

                elif event.type == "content_block_delta":
                    if event.delta.type == "text_delta":
                        # 文本增量
                        final_text += event.delta.text
                        content_blocks.setdefault(
                            event.index, {"type": "text", "text": ""}
                        )["text"] += event.delta.text
                        yield LLMResponse(
                            role="assistant",
                            completion_text=event.delta.text,
                            is_chunk=True,
                            usage=usage,
                            id=id,
                        )
                    elif event.delta.type == "thinking_delta":
                        # 思考增量
                        reasoning = event.delta.thinking
                        if reasoning:
                            block = content_blocks.setdefault(
                                event.index,
                                {"type": "thinking", "thinking": ""},
                            )
                            block["thinking"] = block.get("thinking", "") + reasoning
                            yield LLMResponse(
                                role="assistant",
                                reasoning_content=reasoning,
                                is_chunk=True,
                                usage=usage,
                                id=id,
                                reasoning_signature=reasoning_signature or None,
                                replay_origin=(
                                    replay_origin if reasoning_signature else None
                                ),
                            )
                            reasoning_content += reasoning
                    elif event.delta.type == "signature_delta":
                        reasoning_signature = event.delta.signature
                        if event.index in content_blocks:
                            content_blocks[event.index]["signature"] = event.delta.signature
                    elif event.delta.type == "citations_delta":
                        block = content_blocks.setdefault(event.index, {})
                        block.setdefault("citations", []).append(
                            event.delta.citation.model_dump(mode="json")
                        )
                    elif event.delta.type == "input_json_delta":
                        # 工具调用参数增量
                        if event.index in tool_use_buffer:
                            # 累积 JSON 输入
                            if "input_json" not in tool_use_buffer[event.index]:
                                tool_use_buffer[event.index]["input_json"] = ""
                            tool_use_buffer[event.index]["input_json"] += (
                                event.delta.partial_json
                            )

                elif event.type == "content_block_stop":
                    if event.index in tool_use_buffer:
                        completed_tool_blocks[event.index] = tool_use_buffer.pop(
                            event.index
                        )

                elif event.type == "message_delta":
                    stop_reason = getattr(event.delta, "stop_reason", None) or stop_reason
                    if event.usage:
                        self._update_usage(usage, event.usage)

                elif event.type == "message_stop":
                    saw_message_stop = True

        unfinished_tool_indexes = set(tool_use_buffer)
        completed_tool_blocks.update(tool_use_buffer)
        tool_use_buffer.clear()

        tool_call_errors: dict[str, str] = {}
        seen_call_ids: set[str] = set()
        has_ambiguous_call_ids = False
        for block_index in sorted(completed_tool_blocks):
            tool_info = completed_tool_blocks[block_index]
            partial_json = tool_info["input_json"]
            raw_input = (
                partial_json if partial_json.strip() else tool_info["start_input"]
            )
            tool_input, arg_error = parse_tool_call_arguments(raw_input)
            if block_index in unfinished_tool_indexes:
                arg_error = (
                    arg_error
                    or "Tool call block did not finish before the provider stream ended."
                )

            raw_id = tool_info["id"]
            call_id = raw_id if isinstance(raw_id, str) else ""
            normalized_id = call_id.strip()
            if not normalized_id:
                has_ambiguous_call_ids = True
                arg_error = arg_error or "Tool call ID must not be empty."
            elif normalized_id in seen_call_ids:
                has_ambiguous_call_ids = True
                arg_error = arg_error or "Tool call ID is duplicated."
            else:
                seen_call_ids.add(normalized_id)
            if arg_error:
                tool_call_errors[call_id] = arg_error

            if block_index in content_blocks:
                content_blocks[block_index]["input"] = tool_input
            final_tool_calls.append(
                {
                    "id": call_id,
                    "name": tool_info["name"],
                    "input": tool_input,
                }
            )

        stream_incomplete = stop_reason in {"max_tokens", "pause_turn"} or (
            bool(final_tool_calls)
            and (not saw_message_stop or stop_reason is None)
        )
        if (tool_call_errors or stream_incomplete) and has_ambiguous_call_ids:
            raise ToolCallArgumentError(
                "Anthropic returned incomplete or invalid tool calls with empty or "
                "duplicate tool call IDs; tool execution was skipped."
            )
        if stream_incomplete:
            logger.warning(
                "Anthropic tool response was incomplete: stop_reason=%s "
                "message_stop=%s unfinished_tool_calls=%s",
                stop_reason,
                saw_message_stop,
                len(unfinished_tool_indexes),
            )

        if not stream_incomplete:
            for tool_call in final_tool_calls:
                if tool_call["id"] in tool_call_errors:
                    continue
                yield LLMResponse(
                    role="tool",
                    completion_text="",
                    tools_call_args=[tool_call["input"]],
                    tools_call_name=[tool_call["name"]],
                    tools_call_ids=[tool_call["id"]],
                    is_chunk=True,
                    usage=usage,
                    id=id,
                )

        self._log_prompt_cache_usage(raw_usage, mode="stream")
        # 返回最终的完整结果
        final_response = LLMResponse(
            role="assistant",
            completion_text=final_text,
            is_chunk=False,
            usage=usage,
            id=id,
            reasoning_content=reasoning_content,
            reasoning_signature=reasoning_signature or None,
            replay_origin=replay_origin if reasoning_signature else None,
            completion_status=(
                ProviderCompletionStatus.INCOMPLETE
                if stream_incomplete
                else self._completion_status(stop_reason)
            ),
            finish_reason=(
                "length"
                if stop_reason == "max_tokens"
                else (
                    stop_reason
                    or ("incomplete_tool_call" if stream_incomplete else None)
                )
            ),
            anthropic_content_blocks=[
                content_blocks[index] for index in sorted(content_blocks)
            ],
            anthropic_content_blocks_origin=replay_origin,
            tools_call_errors=tool_call_errors,
        )

        if final_tool_calls:
            final_response.tools_call_args = [
                call["input"] for call in final_tool_calls
            ]
            final_response.tools_call_name = [call["name"] for call in final_tool_calls]
            final_response.tools_call_ids = [call["id"] for call in final_tool_calls]

        self._ensure_usable_response(
            final_response,
            completion_id=id,
            stop_reason=stop_reason,
        )
        if diagnostic_request_id:
            final_response._prompt_cache_diagnostic_request_id = diagnostic_request_id
        yield final_response

    async def text_chat(
        self,
        prompt=None,
        session_id=None,
        image_urls=None,
        audio_urls=None,
        func_tool=None,
        contexts=None,
        system_prompt=None,
        tool_calls_result=None,
        model=None,
        extra_user_content_parts=None,
        tool_choice: Literal["auto", "any", "tool", "none", "required"] | dict[str, str] = "auto",
        output_contract: OutputContract | None = None,
        compiled_output_contract: CompiledOutputContract | None = None,
        **kwargs,
    ) -> LLMResponse:
        conversation_id = kwargs.pop("conversation_id", None)
        if contexts is None:
            contexts = []
        new_record = None
        if prompt is not None:
            new_record = await self.assemble_context(
                prompt or "",
                image_urls,
                audio_urls,
                extra_user_content_parts,
            )
        context_query = self._ensure_message_to_dicts(contexts)
        if new_record:
            context_query.append(new_record)

        if system_prompt:
            context_query.insert(0, {"role": "system", "content": system_prompt})

        self._mark_history_cache_boundary(context_query)
        for part in context_query:
            for internal_key in (
                "_no_save",
                "_prompt_transient",
                "_prompt_cacheable",
            ):
                part.pop(internal_key, None)

        # tool calls result
        if tool_calls_result:
            if not isinstance(tool_calls_result, list):
                context_query.extend(tool_calls_result.to_openai_messages())
            else:
                for tool_call_result in tool_calls_result:
                    context_query.extend(tool_call_result.to_openai_messages())

        model = model or self.get_model()
        replay_origin = self.get_replay_origin(model=model)
        system_prompt, new_messages = await self._prepare_payload(
            context_query,
            replay_origin=replay_origin,
        )

        self.ensure_output_contract_supported(
            output_contract=output_contract,
            compiled_output_contract=compiled_output_contract,
        )
        func_tool, tool_choice = self._resolve_output_contract(
            output_contract,
            compiled_output_contract,
            func_tool,
            tool_choice,
        )
        payloads = {"messages": new_messages, "model": model}
        if func_tool and not func_tool.empty():
            payloads["tool_choice"] = tool_choice

        # Anthropic has a different way of handling system prompts
        if system_prompt:
            payloads["system"] = self._cacheable_system_blocks(system_prompt)

        llm_response = None
        try:
            llm_response = await self._query(
                payloads,
                func_tool,
                conversation_id=conversation_id,
            )
        except Exception as e:
            raise e

        return llm_response

    async def text_chat_stream(
        self,
        prompt=None,
        session_id=None,
        image_urls=None,
        audio_urls=None,
        func_tool=None,
        contexts=None,
        system_prompt=None,
        tool_calls_result=None,
        model=None,
        extra_user_content_parts=None,
        tool_choice: Literal["auto", "any", "tool", "none", "required"] | dict[str, str] = "auto",
        output_contract: OutputContract | None = None,
        compiled_output_contract: CompiledOutputContract | None = None,
        **kwargs,
    ):
        conversation_id = kwargs.pop("conversation_id", None)
        if contexts is None:
            contexts = []
        new_record = None
        if prompt is not None:
            new_record = await self.assemble_context(
                prompt or "",
                image_urls,
                audio_urls,
                extra_user_content_parts,
            )
        context_query = self._ensure_message_to_dicts(contexts)
        if new_record:
            context_query.append(new_record)
        if system_prompt:
            context_query.insert(0, {"role": "system", "content": system_prompt})

        self._mark_history_cache_boundary(context_query)
        for part in context_query:
            for internal_key in (
                "_no_save",
                "_prompt_transient",
                "_prompt_cacheable",
            ):
                part.pop(internal_key, None)

        # tool calls result
        if tool_calls_result:
            if not isinstance(tool_calls_result, list):
                context_query.extend(tool_calls_result.to_openai_messages())
            else:
                for tool_call_result in tool_calls_result:
                    context_query.extend(tool_call_result.to_openai_messages())

        model = model or self.get_model()
        replay_origin = self.get_replay_origin(model=model)
        system_prompt, new_messages = await self._prepare_payload(
            context_query,
            replay_origin=replay_origin,
        )

        self.ensure_output_contract_supported(
            output_contract=output_contract,
            compiled_output_contract=compiled_output_contract,
        )
        func_tool, tool_choice = self._resolve_output_contract(
            output_contract,
            compiled_output_contract,
            func_tool,
            tool_choice,
        )
        payloads = {"messages": new_messages, "model": model}
        if func_tool and not func_tool.empty():
            payloads["tool_choice"] = tool_choice

        # Anthropic has a different way of handling system prompts
        if system_prompt:
            payloads["system"] = self._cacheable_system_blocks(system_prompt)

        async for llm_response in self._query_stream(
            payloads,
            func_tool,
            conversation_id=conversation_id,
        ):
            yield llm_response

    async def assemble_context(
        self,
        text: str,
        image_urls: list[str] | None = None,
        audio_urls: list[str] | None = None,
        extra_user_content_parts: list[ContentPart] | None = None,
    ):
        """组装上下文，支持文本和图片"""

        async def resolve_image_url(image_url: str) -> dict | None:
            return await self._convert_context_image_url(image_url)

        content = []

        # 1. 用户原始发言（OpenAI 建议：用户发言在前）
        if text:
            content.append({"type": "text", "text": text})
        elif image_urls:
            # 如果没有文本但有图片，添加占位文本
            content.append({"type": "text", "text": "[Image]"})
        elif audio_urls:
            content.append({"type": "text", "text": "[Audio]"})
        elif extra_user_content_parts:
            # 如果只有额外内容块，也需要添加占位文本
            content.append({"type": "text", "text": " "})

        # 2. 额外的内容块（系统提醒、指令等）
        if extra_user_content_parts:
            for block in extra_user_content_parts:
                if isinstance(block, TextPart):
                    content.append({"type": "text", "text": block.text})
                elif isinstance(block, ImageURLPart):
                    image_dict = await resolve_image_url(block.image_url.url)
                    if image_dict:
                        content.append(image_dict)
                elif isinstance(block, AudioURLPart):
                    content.append({"type": "text", "text": "[Audio]"})
                else:
                    raise ValueError(f"不支持的额外内容块类型: {type(block)}")

        # 3. 图片内容
        if image_urls:
            for image_url in image_urls:
                image_dict = await resolve_image_url(image_url)
                if image_dict:
                    content.append(image_dict)
        if audio_urls:
            for _audio_path in audio_urls:
                content.append({"type": "text", "text": "[Audio]"})

        # 如果只有主文本且没有额外内容块和图片，返回简单格式以保持向后兼容
        if (
            text
            and not extra_user_content_parts
            and not image_urls
            and not audio_urls
            and len(content) == 1
            and content[0]["type"] == "text"
        ):
            return {"role": "user", "content": content[0]["text"]}

        # 否则返回多模态格式
        return {"role": "user", "content": content}

    def get_current_key(self) -> str:
        return self.chosen_api_key

    async def get_models(self) -> list[str]:
        models_str = []
        models = await self.client.models.list()
        models = sorted(models.data, key=lambda x: x.id)
        for model in models:
            models_str.append(model.id)
        return models_str

    def set_key(self, key: str) -> None:
        self.chosen_api_key = key

    async def terminate(self):
        if self.client:
            await self.client.close()
