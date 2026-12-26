import copy
import inspect
import json
import random
from collections.abc import AsyncGenerator
from typing import Any, Literal

from openai.types.responses import Response

import astrbot.core.message.components as Comp
from astrbot import logger
from astrbot.core.agent.message import ContentPart, Message
from astrbot.core.agent.tool import ToolSet
from astrbot.core.exceptions import EmptyModelOutputError
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.output_contract import CompiledOutputContract, OutputContract
from astrbot.core.provider.entities import (
    LLMResponse,
    ProviderCompletionStatus,
    TokenUsage,
    ToolCallsResult,
    parse_tool_call_arguments,
)

from ..headers import build_conversation_headers
from ..register import register_provider_adapter
from .openai_source import ProviderOpenAIOfficial


@register_provider_adapter(
    "openai_responses",
    "OpenAI API Responses 提供商适配器",
    prompt_renderer_family="openai",
)
class ProviderOpenAIResponses(ProviderOpenAIOfficial):
    """OpenAI Responses API adapter kept separate from Chat Completions."""

    _MAX_RECOVERY_ATTEMPTS = 3
    _REASONING_STATE_TYPE = "openai_responses_reasoning"

    def __init__(self, provider_config, provider_settings) -> None:
        provider_config = dict(provider_config)
        if not provider_config.get("custom_headers") and isinstance(
            provider_config.get("http_headers"), dict
        ):
            provider_config["custom_headers"] = dict(provider_config["http_headers"])
        super().__init__(provider_config, provider_settings)
        self.default_params = inspect.signature(
            self.client.responses.create
        ).parameters.keys()
        self.store_responses = self._resolve_store_setting(provider_config)

    @staticmethod
    def _resolve_store_setting(provider_config: dict) -> bool | None:
        def as_bool(value: Any) -> bool:
            if isinstance(value, str):
                return value.strip().lower() in {"1", "true", "yes", "on"}
            return bool(value)

        if "store" in provider_config:
            return as_bool(provider_config["store"])
        if "disable_response_storage" in provider_config:
            return not as_bool(provider_config["disable_response_storage"])
        return None

    @staticmethod
    def _content_text(content: Any) -> str:
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return "".join(
                str(part.get("text", ""))
                for part in content
                if isinstance(part, dict)
                and part.get("type")
                in {
                    "text",
                    "input_text",
                    "output_text",
                }
            )
        return "" if content is None else str(content)

    @staticmethod
    def _response_content_parts(content: Any, role: str) -> Any:
        if not isinstance(content, list):
            return content

        parts: list[dict] = []
        for part in content:
            if not isinstance(part, dict):
                continue
            part_type = part.get("type")
            if part_type in {"text", "input_text", "output_text"}:
                # Historical messages are sent as Responses input items. The
                # SDK accepts `input_text` for both user and assistant roles;
                # `output_text` is an output-only content type.
                parts.append({"type": "input_text", "text": str(part.get("text", ""))})
            elif part_type == "image_url":
                image = part.get("image_url")
                if isinstance(image, dict) and image.get("url"):
                    image_part = {
                        "type": "input_image",
                        "image_url": image["url"],
                        "detail": image.get("detail") or "auto",
                    }
                    parts.append(image_part)
            elif part_type in {"input_audio", "audio_url"}:
                raise ValueError("OpenAI Responses API 当前不支持音频输入")
            elif part_type in {"input_image", "input_file"}:
                parts.append(copy.deepcopy(part))
        return parts

    @classmethod
    def _messages_to_response_input(
        cls,
        messages: list[dict],
        *,
        replay_origin: str | None = None,
    ) -> tuple[str, list[dict]]:
        instructions: list[str] = []
        response_input: list[dict] = []
        for message in messages:
            if not isinstance(message, dict):
                continue
            role = message.get("role")
            content = message.get("content")
            reasoning_items: list[dict] = []
            if (
                role == "assistant"
                and replay_origin
                and isinstance(content, list)
            ):
                for part in content:
                    if (
                        not isinstance(part, dict)
                        or part.get("type") != "think"
                        or part.get("replay_origin") != replay_origin
                        or not isinstance(part.get("encrypted"), str)
                    ):
                        continue
                    try:
                        state = json.loads(part["encrypted"])
                    except json.JSONDecodeError:
                        continue
                    if (
                        isinstance(state, dict)
                        and state.get("type") == cls._REASONING_STATE_TYPE
                        and isinstance(state.get("items"), list)
                    ):
                        reasoning_items.extend(
                            item
                            for item in state["items"]
                            if isinstance(item, dict)
                            and item.get("type") == "reasoning"
                        )
            if role in {"system", "developer"}:
                text = cls._content_text(content).strip()
                if text:
                    instructions.append(text)
                continue
            if role == "assistant" and message.get("tool_calls"):
                response_input.extend(reasoning_items)
                response_content = cls._response_content_parts(content, role)
                if response_content not in (None, "", []):
                    response_input.append(
                        {
                            "role": "assistant",
                            "content": response_content,
                        }
                    )
                for tool_call in message["tool_calls"]:
                    if not isinstance(tool_call, dict):
                        continue
                    function = tool_call.get("function", {})
                    response_input.append(
                        {
                            "type": "function_call",
                            "call_id": tool_call.get("id", ""),
                            "name": function.get("name", ""),
                            "arguments": function.get("arguments", "{}"),
                        }
                    )
                continue
            if role == "tool":
                response_input.append(
                    {
                        "type": "function_call_output",
                        "call_id": message.get("tool_call_id", ""),
                        "output": cls._content_text(content),
                    }
                )
                continue
            if role not in {"user", "assistant"}:
                continue
            response_input.extend(reasoning_items)
            response_content = cls._response_content_parts(content, role)
            if role == "assistant" and response_content in (None, "", []):
                continue
            item = {"role": role, "content": response_content}
            response_input.append(item)
        return "\n\n".join(instructions), response_input

    @staticmethod
    def _responses_tools(tools: ToolSet | None) -> list[dict]:
        if not tools:
            return []
        converted: list[dict] = []
        for item in tools.openai_schema():
            function = item.get("function", {})
            tool = {"type": "function", "name": function.get("name", "")}
            for field in ("description", "parameters", "strict"):
                if field in function:
                    tool[field] = function[field]
            converted.append(tool)
        return converted

    async def _prepare_response_payload(
        self,
        prompt: str | None,
        image_urls: list[str] | None = None,
        audio_urls: list[str] | None = None,
        contexts: list[dict] | list[Message] | None = None,
        system_prompt: str | None = None,
        tool_calls_result: ToolCallsResult | list[ToolCallsResult] | None = None,
        model: str | None = None,
        extra_user_content_parts: list[ContentPart] | None = None,
        **kwargs,
    ) -> tuple[dict, list[dict]]:
        payloads, context_query = await super()._prepare_chat_payload(
            prompt,
            image_urls,
            audio_urls,
            contexts,
            system_prompt,
            tool_calls_result,
            model=model,
            extra_user_content_parts=extra_user_content_parts,
            **(
                {"extra_body": kwargs["extra_body"]}
                if isinstance(kwargs.get("extra_body"), dict)
                else {}
            ),
        )
        effective_model = model or self.get_model()
        replay_origin = self.get_replay_origin(
            model=effective_model,
            extra_body=kwargs.get("extra_body"),
        )
        instructions, response_input = self._messages_to_response_input(
            context_query,
            replay_origin=replay_origin,
        )
        payload = {"model": effective_model, "input": response_input}
        if instructions:
            payload["instructions"] = instructions
        payload.update(kwargs)
        return payload, response_input

    @staticmethod
    def _parse_arguments(arguments: Any) -> tuple[dict, str | None]:
        return parse_tool_call_arguments(arguments)

    @staticmethod
    def _extract_usage(response: Any) -> TokenUsage | None:
        usage = getattr(response, "usage", None)
        if usage is None:
            return None
        details = getattr(usage, "input_tokens_details", None)
        cached = getattr(details, "cached_tokens", 0) if details else 0
        return TokenUsage(
            input_other=max(
                (getattr(usage, "input_tokens", 0) or 0) - (cached or 0), 0
            ),
            input_cached=cached or 0,
            output=getattr(usage, "output_tokens", 0) or 0,
        )

    @classmethod
    def _parse_response(
        cls,
        response: Response,
        tools: ToolSet | None,
        *,
        preserve_whitespace: bool = False,
        allow_empty_output: bool = False,
        replay_origin: str | None = None,
    ) -> LLMResponse:
        llm_response = LLMResponse("assistant")
        text_parts: list[str] = []
        reasoning_parts: list[str] = []
        serialized_reasoning_items: list[dict] = []
        tool_args: list[dict] = []
        tool_names: list[str] = []
        tool_ids: list[str] = []
        tool_call_errors: dict[str, str] = {}
        for item in getattr(response, "output", []) or []:
            item_type = getattr(item, "type", None)
            if item_type == "message":
                for content in getattr(item, "content", []) or []:
                    if getattr(content, "type", None) == "output_text":
                        text_parts.append(getattr(content, "text", ""))
                    elif getattr(content, "type", None) == "refusal":
                        text_parts.append(getattr(content, "refusal", ""))
            elif item_type == "reasoning":
                if hasattr(item, "model_dump"):
                    serialized_item = item.model_dump(
                        mode="json",
                        exclude_none=True,
                    )
                elif isinstance(item, dict):
                    serialized_item = copy.deepcopy(item)
                else:
                    serialized_item = {}
                if serialized_item:
                    serialized_reasoning_items.append(serialized_item)
                for summary in getattr(item, "summary", []) or []:
                    if getattr(summary, "type", None) == "summary_text":
                        reasoning_parts.append(getattr(summary, "text", ""))
            elif item_type == "function_call":
                call_id = getattr(item, "call_id", None) or getattr(item, "id", "")
                arguments, arg_error = cls._parse_arguments(
                    getattr(item, "arguments", "{}")
                )
                tool_args.append(arguments)
                if arg_error:
                    tool_call_errors[call_id] = arg_error
                tool_names.append(getattr(item, "name", ""))
                tool_ids.append(call_id)
        text = getattr(response, "output_text", None) or "".join(text_parts)
        if text:
            llm_response.result_chain = MessageChain().message(
                text if preserve_whitespace else text.strip()
            )
        if reasoning_parts:
            llm_response.reasoning_content = "\n".join(reasoning_parts)
        if serialized_reasoning_items:
            llm_response.reasoning_signature = json.dumps(
                {
                    "type": cls._REASONING_STATE_TYPE,
                    "items": serialized_reasoning_items,
                },
                ensure_ascii=False,
            )
            llm_response.replay_origin = replay_origin
        if tool_args:
            llm_response.role = "tool"
            llm_response.tools_call_args = tool_args
            llm_response.tools_call_name = tool_names
            llm_response.tools_call_ids = tool_ids
            llm_response.tools_call_errors = tool_call_errors
        if (
            not text.strip()
            and not reasoning_parts
            and not tool_args
            and not allow_empty_output
        ):
            raise EmptyModelOutputError(
                f"Responses response has no usable output. response_id={getattr(response, 'id', None)}"
            )
        llm_response.raw_completion = response
        llm_response.id = getattr(response, "id", None)
        llm_response.usage = cls._extract_usage(response)
        status = str(getattr(response, "status", "") or "").lower()
        if status == "completed":
            llm_response.completion_status = ProviderCompletionStatus.COMPLETED
        elif status == "incomplete":
            llm_response.completion_status = ProviderCompletionStatus.INCOMPLETE
        elif status in {"failed", "cancelled", "canceled"}:
            llm_response.completion_status = ProviderCompletionStatus.FAILED
        incomplete_details = getattr(response, "incomplete_details", None)
        llm_response.finish_reason = (
            str(getattr(incomplete_details, "reason", "") or "") or None
        )
        return llm_response

    @staticmethod
    def _response_has_text_content(response: Any) -> bool:
        output_text = getattr(response, "output_text", None)
        if isinstance(output_text, str) and output_text.strip():
            return True
        for item in getattr(response, "output", []) or []:
            if getattr(item, "type", None) != "message":
                continue
            for content in getattr(item, "content", []) or []:
                content_type = getattr(content, "type", None)
                if content_type == "output_text" and str(
                    getattr(content, "text", "") or ""
                ).strip():
                    return True
                if content_type == "refusal" and str(
                    getattr(content, "refusal", "") or ""
                ).strip():
                    return True
        return False

    def _request_options(
        self,
        payload: dict,
        tools: ToolSet | None,
        tool_choice: str,
    ) -> dict:
        request = dict(payload)
        self._drop_provider_only_request_keys(request)
        response_tools = self._responses_tools(tools)
        if response_tools:
            request["tools"] = response_tools
            request["tool_choice"] = tool_choice
        if self.store_responses is not None:
            request["store"] = self.store_responses
        custom_extra_body = self.provider_config.get("custom_extra_body", {})
        if isinstance(custom_extra_body, dict):
            request.update(copy.deepcopy(custom_extra_body))
        self._drop_provider_only_request_keys(request)
        # Model entries may use the provider-agnostic ``reasoning`` switch.
        # Responses API expects an object, so translate the explicit disabled
        # form instead of silently ignoring it. Explicit custom_extra_body
        # values remain authoritative for provider-specific tuning.
        if "reasoning" not in request:
            reasoning = self.provider_config.get("reasoning")
            if isinstance(reasoning, bool):
                if reasoning is False:
                    request["reasoning"] = {"effort": "none"}
            elif isinstance(reasoning, str):
                normalized = reasoning.strip().lower()
                if normalized in {"false", "disabled", "off", "none"}:
                    request["reasoning"] = {"effort": "none"}
                elif normalized in {"minimal", "low", "medium", "high", "xhigh"}:
                    request["reasoning"] = {"effort": normalized}
            elif isinstance(reasoning, dict):
                request["reasoning"] = copy.deepcopy(reasoning)
        allowed = set(self.default_params)
        extra_body = {
            key: request.pop(key) for key in list(request) if key not in allowed
        }
        self._drop_provider_only_request_keys(extra_body)
        return {**request, "extra_body": extra_body} if extra_body else request

    async def _query(
        self,
        payload: dict,
        tools: ToolSet | None,
        tool_choice: str,
        *,
        conversation_id: str | None = None,
    ) -> LLMResponse:
        request = self._request_options(payload, tools, tool_choice)
        replay_origin = self.get_replay_origin(
            model=request.get("model"),
            extra_body=request.get("extra_body"),
        )
        response = await self.client.responses.create(
            **request,
            extra_headers=build_conversation_headers(conversation_id),
        )
        if not isinstance(response, Response):
            raise TypeError(f"Responses API 返回类型错误: {type(response)}: {response}")
        return self._parse_response(
            response,
            tools,
            replay_origin=replay_origin,
        )

    async def _query_stream(
        self,
        payload: dict,
        tools: ToolSet | None,
        tool_choice: str,
        *,
        conversation_id: str | None = None,
    ) -> AsyncGenerator[LLMResponse, None]:
        request = self._request_options(payload, tools, tool_choice)
        request["stream"] = True
        replay_origin = self.get_replay_origin(
            model=request.get("model"),
            extra_body=request.get("extra_body"),
        )
        stream = await self.client.responses.create(
            **request,
            extra_headers=build_conversation_headers(conversation_id),
        )
        response_id: str | None = None
        final_response: Response | None = None
        text_parts: list[str] = []
        reasoning_parts: list[str] = []
        tool_calls: dict[str, dict[str, str]] = {}
        async for event in stream:
            event_type = getattr(event, "type", "")
            if event_type in {"response.failed", "response.incomplete", "error"}:
                raise RuntimeError(
                    f"Responses stream terminated with {event_type}"
                )
            if event_type in {"response.created", "response.completed"}:
                response = getattr(event, "response", None)
                response_id = getattr(response, "id", None) or response_id
                if event_type == "response.completed":
                    final_response = response
                    if (
                        str(getattr(response, "status", "") or "").lower()
                        != "completed"
                    ):
                        raise RuntimeError(
                            "Responses stream completed without completed status"
                        )
            elif event_type == "response.output_item.added":
                item = getattr(event, "item", None)
                if getattr(item, "type", None) == "function_call":
                    item_id = getattr(item, "id", "")
                    tool_calls[item_id] = {
                        "id": getattr(item, "call_id", None) or item_id,
                        "name": getattr(item, "name", ""),
                        "arguments": "",
                    }
            if event_type == "response.output_text.delta":
                delta = getattr(event, "delta", "")
                if delta:
                    text_parts.append(delta)
                    yield LLMResponse(
                        "assistant",
                        result_chain=MessageChain(chain=[Comp.Plain(delta)]),
                        is_chunk=True,
                        id=response_id,
                    )
            elif event_type in {
                "response.reasoning_text.delta",
                "response.reasoning_summary_text.delta",
            }:
                delta = getattr(event, "delta", "")
                if delta:
                    reasoning_parts.append(delta)
                    yield LLMResponse(
                        "assistant",
                        reasoning_content=delta,
                        is_chunk=True,
                        id=response_id,
                    )
            elif event_type == "response.function_call_arguments.done":
                item_id = getattr(event, "item_id", "")
                call = tool_calls.setdefault(
                    item_id,
                    {
                        "id": item_id,
                        "name": getattr(event, "name", ""),
                        "arguments": "",
                    },
                )
                call["name"] = getattr(event, "name", "") or call["name"]
                call["arguments"] = getattr(event, "arguments", "")
        if final_response is not None:
            streamed_text = "".join(text_parts)
            has_final_text = self._response_has_text_content(final_response)
            parsed = self._parse_response(
                final_response,
                tools,
                preserve_whitespace=True,
                allow_empty_output=bool(streamed_text.strip()) and not has_final_text,
                replay_origin=replay_origin,
            )
            if streamed_text.strip() and not has_final_text:
                parsed.result_chain = MessageChain().message(streamed_text)
            if reasoning_parts and not parsed.reasoning_content:
                parsed.reasoning_content = "".join(reasoning_parts)
            if tool_calls and not parsed.tools_call_args:
                parsed.role = "tool"
                parsed.tools_call_args = []
                parsed.tools_call_name = []
                parsed.tools_call_ids = []
                for call in tool_calls.values():
                    arguments, arg_error = self._parse_arguments(call["arguments"])
                    parsed.tools_call_args.append(arguments)
                    parsed.tools_call_name.append(call["name"])
                    parsed.tools_call_ids.append(call["id"])
                    if arg_error:
                        parsed.tools_call_errors[call["id"]] = arg_error
            yield parsed
            return
        raise RuntimeError("Responses stream ended without response.completed")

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
        tool_choice: Literal["auto", "required"] = "auto",
        output_contract: OutputContract | None = None,
        compiled_output_contract: CompiledOutputContract | None = None,
        **kwargs,
    ) -> LLMResponse:
        output_test_mode = kwargs.pop(
            "_output_format_test_mode",
            kwargs.pop("_json_output_test_mode", None),
        )
        output_test_schema = kwargs.pop("_output_format_test_schema", None)
        structured_output_mode = kwargs.pop("_structured_output_mode", None)
        structured_output_schema = kwargs.pop("_structured_output_schema", None)
        output_mode = structured_output_mode or output_test_mode
        if output_mode is not None:
            if not self.supports_json_output_test_mode(output_mode):
                raise ValueError(
                    f"unsupported_json_output_mode:{output_mode}"
                )
        conversation_id = kwargs.pop("conversation_id", None)
        payload, _ = await self._prepare_response_payload(
            prompt,
            image_urls,
            audio_urls,
            contexts,
            system_prompt,
            tool_calls_result,
            model,
            extra_user_content_parts,
            **kwargs,
        )
        if output_mode == "provider_native_json":
            payload["text"] = {"format": {"type": "json_object"}}
        elif output_mode == "provider_native_json_schema":
            output_schema = structured_output_schema or output_test_schema
            if not isinstance(output_schema, dict):
                raise ValueError("json_schema_required_for_output")
            payload["text"] = {
                "format": {
                    "type": "json_schema",
                    "name": "persona_expression" if structured_output_mode else "provider_output_test",
                    "strict": True,
                    "schema": output_schema,
                }
            }
        self.ensure_output_contract_supported(
            output_contract=output_contract,
            compiled_output_contract=compiled_output_contract,
        )
        func_tool, tool_choice = self._resolve_output_contract(
            output_contract, compiled_output_contract, func_tool, tool_choice
        )
        max_attempts = (
            1 if output_test_mode is not None else self._MAX_RECOVERY_ATTEMPTS
        )
        for attempt in range(max_attempts):
            try:
                self.client.api_key = self.chosen_api_key
                return await self._query(
                    payload,
                    func_tool,
                    tool_choice,
                    conversation_id=conversation_id,
                )
            except Exception:
                if attempt + 1 >= max_attempts:
                    raise
                if self.api_keys:
                    self.chosen_api_key = random.choice(self.api_keys)
                logger.warning(
                    "Responses API 请求失败，正在重试 (%s/%s)",
                    attempt + 1,
                    self._MAX_RECOVERY_ATTEMPTS,
                )
        raise RuntimeError("Responses recovery loop exited unexpectedly")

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
        tool_choice: Literal["auto", "required"] = "auto",
        output_contract: OutputContract | None = None,
        compiled_output_contract: CompiledOutputContract | None = None,
        **kwargs,
    ) -> AsyncGenerator[LLMResponse, None]:
        conversation_id = kwargs.pop("conversation_id", None)
        payload, _ = await self._prepare_response_payload(
            prompt,
            image_urls,
            audio_urls,
            contexts,
            system_prompt,
            tool_calls_result,
            model,
            extra_user_content_parts,
            **kwargs,
        )
        self.ensure_output_contract_supported(
            output_contract=output_contract,
            compiled_output_contract=compiled_output_contract,
        )
        func_tool, tool_choice = self._resolve_output_contract(
            output_contract, compiled_output_contract, func_tool, tool_choice
        )
        async for response in self._query_stream(
            payload,
            func_tool,
            tool_choice,
            conversation_id=conversation_id,
        ):
            yield response
