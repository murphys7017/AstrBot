import asyncio
import copy
import inspect
import json
import sys
import time
import traceback
import typing as T
import uuid
from collections.abc import AsyncIterator
from contextlib import suppress
from dataclasses import dataclass, field, replace
from pathlib import Path

import jsonschema
from mcp.types import (
    BlobResourceContents,
    CallToolResult,
    EmbeddedResource,
    ImageContent,
    TextContent,
    TextResourceContents,
)
from tenacity import (
    AsyncRetrying,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential,
)

from astrbot import logger
from astrbot.core.agent.message import ImageURLPart, TextPart
from astrbot.core.agent.tool import FunctionTool, ToolSet
from astrbot.core.agent.tool_image_cache import tool_image_cache
from astrbot.core.deadline import (
    TurnDeadlineBudget,
    TurnDeadlineExceeded,
)
from astrbot.core.exceptions import EmptyModelOutputError
from astrbot.core.message.components import Json
from astrbot.core.message.message_event_result import (
    MessageChain,
)
from astrbot.core.persona_error_reply import (
    extract_persona_custom_error_message_from_event,
)
from astrbot.core.provider.cache_diagnostics import log_prompt_cache_cohort
from astrbot.core.provider.entities import (
    LLMResponse,
    ProviderCompletionStatus,
    ProviderRequest,
    ToolCallsResult,
)
from astrbot.core.provider.modalities import (
    log_context_sanitize_stats,
    sanitize_contexts_by_modalities,
)
from astrbot.core.provider.provider import Provider, supports_text_chat_stream
from astrbot.core.utils.async_generator import iterate_in_task

from ..context.compressor import ContextCompressor
from ..context.config import ContextConfig
from ..context.manager import ContextManager
from ..context.token_counter import EstimateTokenCounter, TokenCounter
from ..hooks import BaseAgentRunHooks
from ..message import (
    AssistantMessageSegment,
    Message,
    ToolCallMessageSegment,
    bind_checkpoint_messages,
)
from ..response import AgentResponseData, AgentStats
from ..run_context import ContextWrapper, TContext
from ..tool_executor import BaseFunctionToolExecutor
from .base import (
    REQUEST_NOT_SET_MESSAGE,
    AgentResponse,
    AgentState,
    BaseAgentRunner,
)

if sys.version_info >= (3, 12):
    from typing import override
else:
    from typing_extensions import override


_PROMPT_TRANSIENT_TOKEN_BUDGET = 4_096


@dataclass(slots=True)
class _HandleFunctionToolsResult:
    kind: T.Literal["message_chain", "tool_call_result_blocks", "cached_image"]
    message_chain: MessageChain | None = None
    tool_call_result_blocks: list[ToolCallMessageSegment] | None = None
    cached_image: T.Any = None

    @classmethod
    def from_message_chain(cls, chain: MessageChain) -> "_HandleFunctionToolsResult":
        return cls(kind="message_chain", message_chain=chain)

    @classmethod
    def from_tool_call_result_blocks(
        cls, blocks: list[ToolCallMessageSegment]
    ) -> "_HandleFunctionToolsResult":
        return cls(kind="tool_call_result_blocks", tool_call_result_blocks=blocks)

    @classmethod
    def from_cached_image(cls, image: T.Any) -> "_HandleFunctionToolsResult":
        return cls(kind="cached_image", cached_image=image)


@dataclass(slots=True)
class FollowUpTicket:
    seq: int
    text: str
    consumed: bool = False
    resolved: asyncio.Event = field(default_factory=asyncio.Event)


class _ToolExecutionInterrupted(Exception):
    """Raised when a running tool call is interrupted by a stop request."""


ToolExecutorResultT = T.TypeVar("ToolExecutorResultT")


class ToolLoopAgentRunner(BaseAgentRunner[TContext]):
    TOOL_RESULT_MAX_ESTIMATED_TOKENS = 27_500
    TOOL_RESULT_PREVIEW_MAX_ESTIMATED_TOKENS = 7000
    EMPTY_OUTPUT_RETRY_ATTEMPTS = 3
    EMPTY_OUTPUT_RETRY_WAIT_MIN_S = 1
    EMPTY_OUTPUT_RETRY_WAIT_MAX_S = 4
    MAX_CONSECUTIVE_TOOL_ARG_ERROR_ROUNDS = 2
    USER_INTERRUPTION_MESSAGE = (
        "[SYSTEM: User actively interrupted the response generation. "
        "Partial output before interruption is preserved.]"
    )
    FOLLOW_UP_NOTICE_TEMPLATE = (
        "\n\n[SYSTEM NOTICE] User sent follow-up messages while tool execution "
        "was in progress. Prioritize these follow-up instructions in your next "
        "actions. In your very next action, briefly acknowledge to the user "
        "that their follow-up message(s) were received before continuing.\n"
        "{follow_up_lines}"
    )
    MAX_STEPS_REACHED_PROMPT = (
        "[SYSTEM NOTICE: Agent step budget exhausted] "
        "Remaining steps: 0. Stop using tools; summarize results and unfinished work. "
        "If unfinished, tell the user they can ask you to continue with a fresh "
        "step budget. Report any unverified work honestly."
    )
    SKILLS_LIKE_REQUERY_INSTRUCTION_TEMPLATE = (
        "You have decided to call tool(s): {tool_names}. Now call the tool(s) "
        "with required arguments using the tool schema, and follow the existing "
        "tool-use rules."
    )
    SKILLS_LIKE_REQUERY_REPAIR_INSTRUCTION = (
        "This is the second-stage tool execution step. "
        "You must do exactly one of the following: "
        "1. Call one of the selected tools using the provided tool schema. "
        "2. If calling a tool is no longer possible or appropriate, reply to the user "
        "with a brief explanation of why. "
        "Do not return an empty response. "
        "Do not ignore the selected tools without explanation."
    )
    REPEATED_TOOL_NOTICE_L1_THRESHOLD = 3
    REPEATED_TOOL_NOTICE_L2_THRESHOLD = 4
    REPEATED_TOOL_NOTICE_L3_THRESHOLD = 5
    MALFORMED_TOOL_NAME_PLACEHOLDER = "__malformed_tool_name__"
    REPEATED_TOOL_NOTICE_L1_TEMPLATE = (
        "\n\n[SYSTEM NOTICE] By the way, you have executed the same tool "
        "`{tool_name}` {streak} times consecutively. Double-check whether another "
        "tool, different arguments, or a summary would move the task forward better."
    )
    REPEATED_TOOL_NOTICE_L2_TEMPLATE = (
        "\n\n[SYSTEM NOTICE] Important: you have executed the same tool "
        "`{tool_name}` {streak} times consecutively. Unless this repetition is "
        "clearly necessary, stop repeating the same action and either switch "
        "tools, refine parameters, or summarize what is still missing."
    )
    REPEATED_TOOL_NOTICE_L3_TEMPLATE = (
        "\n\n[SYSTEM NOTICE] Important: you have executed the same tool "
        "`{tool_name}` {streak} times consecutively. Repetition is now very "
        "high. Continue only if each call is clearly producing new information. "
        "Otherwise, change strategy, adjust arguments, or explain the limitation "
        "to the user."
    )
    TOOL_RESULT_OVERFLOW_NOTICE_TEMPLATE = (
        "Truncated tool output preview shown above. "
        "The tool output was too large to include directly and was written to "
        "`{overflow_path}`. Use {read_tool_hint} to inspect it. "
        "Use a narrower window when reading large files."
    )

    def _get_persona_custom_error_message(self) -> str | None:
        """Read persona-level custom error message from event extras when available."""
        event = getattr(self.run_context.context, "event", None)
        return extract_persona_custom_error_message_from_event(event)

    @staticmethod
    def _assistant_history_text(llm_resp: LLMResponse) -> str:
        if llm_resp.result_chain:
            return llm_resp.result_chain.get_plain_text(with_other_comps_mark=True)
        return llm_resp.completion_text or ""

    async def _complete_with_assistant_response(self, llm_resp: LLMResponse) -> None:
        """Finalize the current step as a plain assistant response with no tool calls."""
        parts = []
        if think_part := llm_resp.to_think_part():
            parts.append(think_part)
        history_text = self._assistant_history_text(llm_resp)
        if history_text:
            parts.append(TextPart(text=history_text))
        if len(parts) == 0:
            logger.warning("LLM returned empty assistant message with no tool calls.")
        self.run_context.messages.append(Message(role="assistant", content=parts))

        await self._finish_run(llm_resp)

    async def _complete_with_terminal_tool_response(
        self,
        llm_resp: LLMResponse,
    ) -> None:
        """Finalize without executing a protocol-level terminal tool call."""
        non_terminal_tools = [
            name
            for name in llm_resp.tools_call_name
            if name not in self.terminal_tool_names
        ]
        if non_terminal_tools:
            logger.warning(
                "LLM returned terminal and executable tools together; "
                "finishing without executing side effects: terminal=%s ignored=%s",
                sorted(self.terminal_tool_names),
                non_terminal_tools,
            )
        await self._finish_run(llm_resp)

    def _fail_step(self, llm_resp: LLMResponse) -> AgentResponse:
        self.final_llm_resp = llm_resp
        self.stats.end_time = time.time()
        self._transition_state(AgentState.ERROR)
        self._resolve_unconsumed_follow_ups()
        custom_error_message = self._get_persona_custom_error_message()
        error_text = custom_error_message or (
            f"LLM 响应错误: {llm_resp.completion_text or '未知错误'}"
        )
        return AgentResponse(
            type="err",
            data=AgentResponseData(
                chain=MessageChain().message(error_text),
            ),
        )

    async def _finish_run(self, llm_resp: LLMResponse) -> None:
        self.final_llm_resp = llm_resp
        self._transition_state(AgentState.DONE)
        self.stats.end_time = time.time()

        try:
            await self.agent_hooks.on_agent_done(self.run_context, llm_resp)
        except Exception as e:
            logger.error(f"Error in on_agent_done hook: {e}", exc_info=True)
        self._resolve_unconsumed_follow_ups()

    @override
    async def reset(
        self,
        provider: Provider,
        request: ProviderRequest,
        run_context: ContextWrapper[TContext],
        tool_executor: BaseFunctionToolExecutor[TContext],
        agent_hooks: BaseAgentRunHooks[TContext],
        streaming: bool = False,
        # enforce max turns, will discard older turns when exceeded BEFORE compression
        # -1 means no limit
        enforce_max_turns: int = -1,
        # llm compressor
        llm_compress_instruction: str | None = None,
        llm_compress_keep_recent_ratio: float = 0.15,
        llm_compress_provider: Provider | None = None,
        # truncate by turns compressor
        truncate_turns: int = 1,
        # customize
        custom_token_counter: TokenCounter | None = None,
        custom_compressor: ContextCompressor | None = None,
        tool_schema_mode: str | None = "full",
        fallback_providers: list[Provider] | None = None,
        tool_result_overflow_dir: str | None = None,
        read_tool: FunctionTool | None = None,
        terminal_tool_names: set[str] | frozenset[str] | None = None,
        provider_kwargs: dict[str, T.Any] | None = None,
        deadline: TurnDeadlineBudget | None = None,
        buffer_streaming_tool_steps: bool = False,
        **kwargs: T.Any,
    ) -> None:
        self.req = request
        self.streaming = streaming
        self.enforce_max_turns = enforce_max_turns
        self.llm_compress_instruction = llm_compress_instruction
        self.llm_compress_keep_recent_ratio = llm_compress_keep_recent_ratio
        self.llm_compress_provider = llm_compress_provider
        self.truncate_turns = truncate_turns
        self.custom_token_counter = custom_token_counter
        self.custom_compressor = custom_compressor
        if read_tool is None and request.func_tool is not None:
            read_tool = request.func_tool.get_tool("astrbot_file_read_tool")
        self.read_tool = read_tool
        self.tool_result_overflow_dir = (
            tool_result_overflow_dir if self.read_tool is not None else None
        )
        configured_terminal_names = {
            str(name).strip() for name in terminal_tool_names or () if str(name).strip()
        }
        if request.terminal_tools is not None:
            configured_terminal_names.update(request.terminal_tools.names())
        self.terminal_tool_names = frozenset(configured_terminal_names)
        self.provider_kwargs = dict(provider_kwargs or {})
        self.deadline = deadline
        self.buffer_streaming_tool_steps = bool(buffer_streaming_tool_steps)
        self._tool_result_token_counter = EstimateTokenCounter()
        # we will do compress when:
        # 1. before requesting LLM
        # TODO: 2. after LLM output a tool call
        self.context_config = ContextConfig(
            # <=0 will never do compress
            max_context_tokens=provider.provider_config.get("max_context_tokens", 0),
            # enforce max turns before compression
            enforce_max_turns=self.enforce_max_turns,
            truncate_turns=self.truncate_turns,
            llm_compress_instruction=self.llm_compress_instruction,
            llm_compress_keep_recent_ratio=self.llm_compress_keep_recent_ratio,
            llm_compress_provider=self.llm_compress_provider,
            custom_token_counter=self.custom_token_counter,
            custom_compressor=self.custom_compressor,
        )
        self.context_manager = ContextManager(self.context_config)

        self.provider = provider
        self._primary_provider = provider
        self.fallback_providers: list[Provider] = []
        seen_provider_ids: set[str] = {str(provider.provider_config.get("id", ""))}
        for fallback_provider in fallback_providers or []:
            fallback_id = str(fallback_provider.provider_config.get("id", ""))
            if fallback_provider is provider:
                continue
            if fallback_id and fallback_id in seen_provider_ids:
                continue
            self.fallback_providers.append(fallback_provider)
            if fallback_id:
                seen_provider_ids.add(fallback_id)
        self.final_llm_resp = None
        self._state = AgentState.IDLE
        self.tool_executor = tool_executor
        self.agent_hooks = agent_hooks
        self.run_context = run_context
        self._aborted = False
        self._abort_signal = asyncio.Event()
        self._pending_follow_ups: list[FollowUpTicket] = []
        self._follow_up_seq = 0
        self._last_tool_name: str | None = None
        self._same_tool_streak = 0
        self._consecutive_tool_arg_error_rounds = 0
        self._step_budget_max: int | None = None
        self._step_budget_used = 0
        self._step_budget_notified: set[int] = set()

        # These two are used for tool schema mode handling
        # We now have two modes:
        # - "full": use full tool schema for LLM calls, default.
        # - "skills_like": use light tool schema for LLM calls, and re-query with param-only schema when needed.
        #   Light tool schema does not include tool parameters.
        #   This can reduce token usage when tools have large descriptions.
        # See #4681
        self.tool_schema_mode = tool_schema_mode
        self._tool_schema_param_set = None
        self._skill_like_raw_tool_set = None
        if tool_schema_mode == "skills_like":
            tool_set = self.req.func_tool
            if tool_set:
                self._skill_like_raw_tool_set = tool_set
                light_set = tool_set.get_light_tool_set()
                self._tool_schema_param_set = tool_set.get_param_only_tool_set()
                # MODIFIE the req.func_tool to use light tool schemas
                self.req.func_tool = light_set

        # append existing messages in the run context
        raw_contexts = request.contexts or []
        messages = bind_checkpoint_messages(raw_contexts)
        transient_indices = set(
            request.metadata.get("_prompt_transient_message_indices", [])
            if isinstance(request.metadata, dict)
            else []
        )
        bound_index = 0
        for raw_index, raw_message in enumerate(raw_contexts):
            if (
                isinstance(raw_message, dict)
                and raw_message.get("role") == "_checkpoint"
            ):
                continue
            if bound_index < len(messages) and raw_index in transient_indices:
                messages[bound_index]._prompt_transient = True
            bound_index += 1
        if (
            request.prompt is not None
            or request.image_urls
            or request.audio_urls
            or request.extra_user_content_parts
        ):
            m = await self._assemble_request_context_for_provider(request)
            messages.append(Message.model_validate(m))
        if request.system_prompt:
            messages.insert(
                0,
                Message(role="system", content=request.system_prompt),
            )
        self.run_context.messages = messages

        self.stats = AgentStats()
        self.stats.start_time = time.time()

    def _read_tool_hint(self) -> str:
        if self.read_tool is not None:
            return f"`{self.read_tool.name}`"
        return "the available file-read tool"

    async def _assemble_request_context_for_provider(
        self,
        request: ProviderRequest,
    ) -> dict[str, T.Any]:
        modalities = self.provider.provider_config.get("modalities", None)
        if not isinstance(modalities, list):
            return await request.assemble_context()

        supports_image = "image" in modalities
        supports_audio = "audio" in modalities
        if supports_image and supports_audio:
            return await request.assemble_context()

        adjusted_request = replace(
            request,
            image_urls=request.image_urls if supports_image else [],
            audio_urls=request.audio_urls if supports_audio else [],
            extra_user_content_parts=self._extra_user_content_parts_for_provider(
                request.extra_user_content_parts,
            ),
        )
        context = await adjusted_request.assemble_context()
        content = context.get("content")
        if isinstance(content, str):
            content_blocks: list[dict[str, T.Any]] = [{"type": "text", "text": content}]
        elif isinstance(content, list):
            content_blocks = content
        else:
            content_blocks = []

        if not supports_image:
            for _ in request.image_urls:
                content_blocks.append({"type": "text", "text": "[Image]"})
        if not supports_audio:
            for _ in request.audio_urls:
                content_blocks.append({"type": "text", "text": "[Audio]"})

        return {"role": "user", "content": content_blocks}

    def _extra_user_content_parts_for_provider(self, parts):
        """Keep extra media parts consistent with the concrete Provider modes."""

        if not isinstance(parts, list):
            return []
        modalities = self.provider.provider_config.get("modalities", None)
        if not isinstance(modalities, list):
            return list(parts)

        supports_image = "image" in modalities
        supports_audio = "audio" in modalities
        sanitized = []
        fixed_images = 0
        fixed_audios = 0
        for part in parts:
            part_type = (
                "image_url"
                if isinstance(part, ImageURLPart)
                else getattr(part, "type", None)
            )
            if isinstance(part, dict):
                part_type = part.get("type")
            if part_type in {"image_url", "image"} and not supports_image:
                sanitized.append(TextPart(text="[Image]"))
                fixed_images += 1
                continue
            if part_type in {"audio_url", "input_audio"} and not supports_audio:
                sanitized.append(TextPart(text="[Audio]"))
                fixed_audios += 1
                continue
            sanitized.append(part)

        if fixed_images or fixed_audios:
            logger.debug(
                "extra user content modality fix applied: fixed_image_parts=%s, "
                "fixed_audio_parts=%s",
                fixed_images,
                fixed_audios,
            )
        return sanitized

    async def _write_tool_result_overflow_file(
        self,
        *,
        tool_call_id: str,
        content: str,
    ) -> str:
        if self.tool_result_overflow_dir is None:
            raise ValueError("tool_result_overflow_dir is not configured")

        overflow_dir = Path(self.tool_result_overflow_dir).resolve(strict=False)
        safe_tool_call_id = (
            "".join(
                ch if ch.isalnum() or ch in {"-", "_", "."} else "_"
                for ch in tool_call_id
            ).strip("._")
            or "tool_call"
        )
        file_name = f"{safe_tool_call_id}_{uuid.uuid4().hex[:8]}.txt"
        overflow_path = overflow_dir / file_name

        def _run() -> str:
            overflow_dir.mkdir(parents=True, exist_ok=True)
            overflow_path.write_text(content, encoding="utf-8")
            return str(overflow_path)

        return await asyncio.to_thread(_run)

    async def _materialize_large_tool_result(
        self,
        *,
        tool_call_id: str,
        content: str,
    ) -> str:
        if self.tool_result_overflow_dir is None or self.read_tool is None:
            return content

        estimated_tokens = self._tool_result_token_counter.count_tokens(
            [Message(role="tool", content=content, tool_call_id=tool_call_id)]
        )
        if estimated_tokens <= self.TOOL_RESULT_MAX_ESTIMATED_TOKENS:
            return content

        preview = self._truncate_tool_result_preview(content, tool_call_id=tool_call_id)
        try:
            overflow_path = await self._write_tool_result_overflow_file(
                tool_call_id=tool_call_id,
                content=content,
            )
        except Exception as exc:
            logger.warning(
                "Failed to spill oversized tool result for %s: %s",
                tool_call_id,
                exc,
                exc_info=True,
            )
            error_notice = (
                "Tool output exceeded the inline result limit "
                f"({estimated_tokens} estimated tokens > "
                f"{self.TOOL_RESULT_MAX_ESTIMATED_TOKENS}) and could not be written "
                f"to `{self.tool_result_overflow_dir}`: {exc}"
            )
            if not preview:
                return error_notice
            return f"{preview}\n\n{error_notice}"

        notice = self.TOOL_RESULT_OVERFLOW_NOTICE_TEMPLATE.format(
            overflow_path=overflow_path,
            read_tool_hint=self._read_tool_hint(),
        )
        if not preview:
            return notice
        return f"{preview}\n\n{notice}"

    def _truncate_tool_result_preview(
        self,
        content: str,
        *,
        tool_call_id: str,
    ) -> str:
        preview = content
        while preview:
            estimated_tokens = self._tool_result_token_counter.count_tokens(
                [Message(role="tool", content=preview, tool_call_id=tool_call_id)]
            )
            if estimated_tokens <= self.TOOL_RESULT_PREVIEW_MAX_ESTIMATED_TOKENS:
                return preview
            next_len = len(preview) // 2
            if next_len <= 0:
                break
            preview = preview[:next_len]
        return preview

    async def _iter_llm_responses(
        self,
        *,
        include_model: bool = True,
    ) -> T.AsyncGenerator[LLMResponse, None]:
        """Yields chunks *and* a final LLMResponse."""
        await self._refresh_prompt_before_provider()
        if not self.run_context.messages:
            logger.warning(
                "Skipping LLM request because no messages remain after agent/request "
                "hooks and context processing."
            )
            yield LLMResponse(
                role="err",
                completion_text="No messages remain for the LLM request.",
            )
            return

        payload = {
            **self.provider_kwargs,
            "contexts": self._sanitize_contexts_for_provider(self.run_context.messages),
            "func_tool": self._func_tool_for_provider(),
            "session_id": self.req.session_id,
            "conversation_id": (
                self.req.conversation.cid if self.req.conversation else None
            ),
            "extra_user_content_parts": copy.deepcopy(
                self._extra_user_content_parts_for_provider(
                    self.req.extra_user_content_parts
                )
            ),
            "output_contract": self.req.output_contract,
            "compiled_output_contract": self.req.compiled_output_contract,
            "abort_signal": self._abort_signal,
        }
        if include_model:
            # For primary provider we keep explicit model selection if provided.
            payload["model"] = self.req.model
        supports_streaming_request = getattr(
            self.provider,
            "supports_streaming_request",
            None,
        )
        should_stream_request = (
            supports_streaming_request() is True
            if callable(supports_streaming_request)
            else supports_text_chat_stream(self.provider)
        )
        if should_stream_request:
            stream_started = False
            try:
                async for resp in self._iter_provider_text_chat_stream(
                    emit_chunks=self.streaming,
                    **payload,
                ):
                    stream_started = True
                    yield resp
            except NotImplementedError:
                if stream_started:
                    raise
                logger.warning(
                    "Provider %s did not implement streaming requests; "
                    "falling back to non-streaming chat.",
                    self.provider.provider_config.get("id", "<unknown>"),
                )
                yield await self._call_provider_text_chat(**payload)
        else:
            yield await self._call_provider_text_chat(**payload)

    async def _refresh_prompt_before_provider(self) -> None:
        await self.agent_hooks.on_before_llm_request(self.run_context)
        self._fit_transient_prompt_context()

    def _fit_transient_prompt_context(self) -> None:
        if self.req is None or self.context_manager is None:
            return
        from astrbot.core.prompt.render.request_adapter import (
            PROMPT_TRANSIENT_MESSAGE_INDICES_KEY,
            PROMPT_TRANSIENT_SYSTEM_PROMPT_BASE_KEY,
            PROMPT_TRANSIENT_SYSTEM_PROMPT_DROPPED_KEY,
            PROMPT_TRANSIENT_SYSTEM_PROMPT_EXTENSION_KEY,
        )

        request_metadata = dict(self.req.metadata or {})
        system_base = request_metadata.get(PROMPT_TRANSIENT_SYSTEM_PROMPT_BASE_KEY)
        system_extension = request_metadata.get(
            PROMPT_TRANSIENT_SYSTEM_PROMPT_EXTENSION_KEY
        )
        system_extension_active = (
            isinstance(system_base, str)
            and isinstance(system_extension, str)
            and bool(system_extension)
            and request_metadata.get(PROMPT_TRANSIENT_SYSTEM_PROMPT_DROPPED_KEY)
            is not True
        )

        base_messages: list[Message] = []
        transient_messages: list[Message] = []
        transient_parts = []
        for message in self.run_context.messages:
            if getattr(message, "_prompt_transient", False):
                transient_messages.append(copy.deepcopy(message))
                continue
            base_message = copy.deepcopy(message)
            if isinstance(message.content, list):
                transient_parts.extend(
                    copy.deepcopy(part)
                    for part in message.content
                    if getattr(part, "_prompt_transient", False)
                )
                base_message.content = [
                    part
                    for part in base_message.content
                    if not getattr(part, "_prompt_transient", False)
                ]
            if (
                system_extension_active
                and base_message.role == "system"
                and isinstance(system_base, str)
            ):
                base_message.content = system_base
            base_messages.append(base_message)

        if system_extension_active:
            transient_messages.append(Message(role="user", content=system_extension))
        if transient_parts:
            transient_messages.append(Message(role="user", content=transient_parts))
        if not transient_messages:
            return

        token_counter = self.context_manager.token_counter
        try:
            base_tokens = token_counter.count_tokens(base_messages)
            transient_tokens = token_counter.count_tokens(transient_messages)
        except Exception:
            logger.warning(
                "Prompt transient token counting failed; using the built-in estimator",
                exc_info=True,
            )
            token_counter = EstimateTokenCounter()
            base_tokens = token_counter.count_tokens(base_messages)
            transient_tokens = token_counter.count_tokens(transient_messages)

        configured_limits = []
        for candidate in [self.provider, *self.fallback_providers]:
            provider_config = getattr(candidate, "provider_config", None)
            raw_limit = (
                provider_config.get("max_context_tokens", 0)
                if isinstance(provider_config, dict)
                else 0
            )
            try:
                limit = int(raw_limit)
            except (TypeError, ValueError):
                continue
            if limit > 0:
                configured_limits.append(limit)
        configured_limit = min(configured_limits) if configured_limits else 0
        remaining = (
            max(0, configured_limit - base_tokens)
            if configured_limit > 0
            else _PROMPT_TRANSIENT_TOKEN_BUDGET
        )
        allowed_tokens = min(_PROMPT_TRANSIENT_TOKEN_BUDGET, remaining)
        if transient_tokens <= allowed_tokens:
            return

        retained_messages = []
        for message in self.run_context.messages:
            if getattr(message, "_prompt_transient", False):
                continue
            if isinstance(message.content, list):
                message.content = [
                    part
                    for part in message.content
                    if not getattr(part, "_prompt_transient", False)
                ]
            if (
                system_extension_active
                and message.role == "system"
                and isinstance(system_base, str)
            ):
                message.content = system_base
            retained_messages.append(message)
        self.run_context.messages[:] = retained_messages

        if system_extension_active and isinstance(system_base, str):
            self.req.system_prompt = system_base
            request_metadata[PROMPT_TRANSIENT_SYSTEM_PROMPT_DROPPED_KEY] = True

        transient_indices = {
            index
            for index in request_metadata.get(
                PROMPT_TRANSIENT_MESSAGE_INDICES_KEY,
                [],
            )
            if isinstance(index, int) and index >= 0
        }
        if transient_indices:
            self.req.contexts = [
                message
                for index, message in enumerate(self.req.contexts or [])
                if index not in transient_indices
            ]
            request_metadata.pop(PROMPT_TRANSIENT_MESSAGE_INDICES_KEY, None)
        self.req.metadata = request_metadata
        logger.warning(
            "Skipping transient prompt additions over the request token budget: "
            "estimated_tokens=%s allowed_tokens=%s configured_context_tokens=%s",
            transient_tokens,
            allowed_tokens,
            configured_limit or None,
        )

    async def _call_provider_text_chat(self, **payload: T.Any) -> LLMResponse:
        if self.deadline is None:
            response = await self.provider.text_chat(**payload)
        else:
            async with self.deadline.enforce("provider_request"):
                response = await self.provider.text_chat(**payload)

        request_metadata = self.req.metadata if self.req is not None else {}
        if not isinstance(request_metadata, dict):
            request_metadata = {}
        log_prompt_cache_cohort(
            self.provider,
            response,
            origin=str(request_metadata.get("prompt_origin", "agent_runner")),
            target=str(request_metadata.get("prompt_target", "unknown")),
            phase=str(request_metadata.get("prompt_phase", "unknown")),
            model=self.req.model if self.req is not None else None,
            stream=False,
        )
        return response

    async def _iter_provider_text_chat_stream(
        self,
        *,
        emit_chunks: bool = True,
        **payload: T.Any,
    ) -> T.AsyncGenerator[LLMResponse, None]:
        stream = self.provider.text_chat_stream(**payload)
        latest_response = None
        completed = False
        try:
            if self.deadline is None:
                async for response in stream:
                    if response.usage is not None:
                        latest_response = response
                    if emit_chunks or not response.is_chunk:
                        yield response
                completed = True
            else:
                while True:
                    try:
                        async with self.deadline.enforce("provider_request"):
                            response = await anext(stream)
                    except StopAsyncIteration:
                        completed = True
                        break
                    if response.usage is not None:
                        latest_response = response
                    if emit_chunks or not response.is_chunk:
                        yield response
        finally:
            await self._close_executor(stream)
            if latest_response is not None:
                request_metadata = self.req.metadata if self.req is not None else {}
                if not isinstance(request_metadata, dict):
                    request_metadata = {}
                log_prompt_cache_cohort(
                    self.provider,
                    latest_response,
                    origin=str(request_metadata.get("prompt_origin", "agent_runner")),
                    target=str(request_metadata.get("prompt_target", "unknown")),
                    phase=str(request_metadata.get("prompt_phase", "unknown")),
                    model=self.req.model if self.req is not None else None,
                    stream=True,
                    status="completed" if completed else "interrupted",
                )

    async def _iter_llm_responses_with_fallback(
        self,
    ) -> T.AsyncGenerator[LLMResponse, None]:
        """Wrap _iter_llm_responses with provider fallback handling."""
        if not self.run_context.messages:
            logger.warning(
                "Skipping LLM request because no messages remain after agent/request "
                "hooks and context processing."
            )
            yield LLMResponse(
                role="err",
                completion_text="No messages remain for the LLM request.",
            )
            return

        candidates = [self.provider, *self.fallback_providers]
        total_candidates = len(candidates)
        initial_provider = self.provider
        last_exception: Exception | None = None
        primary_failure: LLMResponse | Exception | None = None
        skipped_fallbacks: list[tuple[str, int, int]] = []

        for idx, candidate in enumerate(candidates):
            candidate_id = candidate.provider_config.get("id", "<unknown>")
            is_last_candidate = idx == total_candidates - 1
            if idx > 0:
                raw_limit = candidate.provider_config.get("max_context_tokens", 0)
                candidate_limit = (
                    raw_limit
                    if isinstance(raw_limit, int)
                    and not isinstance(raw_limit, bool)
                    and raw_limit > 0
                    else 0
                )
                if candidate_limit:
                    try:
                        context_tokens = (
                            self.context_manager.token_counter.count_tokens(
                                self.run_context.messages
                            )
                        )
                    except Exception:
                        logger.warning(
                            "Could not estimate context size for fallback provider %s; trying it anyway.",
                            candidate_id,
                            exc_info=True,
                        )
                        context_tokens = 0
                    if context_tokens > candidate_limit:
                        skipped_fallbacks.append(
                            (str(candidate_id), context_tokens, candidate_limit)
                        )
                        logger.warning(
                            "Skipping fallback provider %s: context (~%d tokens) exceeds its window (%d).",
                            candidate_id,
                            context_tokens,
                            candidate_limit,
                        )
                        continue
            if idx > 0:
                logger.warning(
                    "Switched from %s to fallback chat provider: %s",
                    self.provider.provider_config.get("id", "<unknown>"),
                    candidate_id,
                )
            self.provider = candidate
            candidate_has_stream_output = False
            try:
                retrying = AsyncRetrying(
                    retry=retry_if_exception(
                        lambda exc: (
                            isinstance(exc, EmptyModelOutputError)
                            and not candidate_has_stream_output
                        )
                    ),
                    stop=stop_after_attempt(self.EMPTY_OUTPUT_RETRY_ATTEMPTS),
                    wait=wait_exponential(
                        multiplier=1,
                        min=self.EMPTY_OUTPUT_RETRY_WAIT_MIN_S,
                        max=self.EMPTY_OUTPUT_RETRY_WAIT_MAX_S,
                    ),
                    reraise=True,
                )

                async for attempt in retrying:
                    has_stream_output = False
                    with attempt:
                        try:
                            async for resp in self._iter_llm_responses(
                                include_model=idx == 0
                            ):
                                if resp.is_chunk:
                                    if (
                                        resp.completion_text
                                        or resp.reasoning_content
                                        or (
                                            resp.result_chain
                                            and resp.result_chain.chain
                                        )
                                    ):
                                        has_stream_output = True
                                        candidate_has_stream_output = True
                                    yield resp
                                    continue

                                if resp.role == "err" and not has_stream_output:
                                    if idx == 0 and primary_failure is None:
                                        primary_failure = resp
                                    if is_last_candidate and primary_failure is None:
                                        yield resp
                                        return
                                    logger.warning(
                                        "Chat Model %s returns error response, trying fallback to next provider.",
                                        candidate_id,
                                    )
                                    break

                                self._sanitize_malformed_tool_calls(resp)
                                yield resp
                                return

                            if has_stream_output:
                                return
                        except EmptyModelOutputError:
                            if has_stream_output:
                                logger.warning(
                                    "Chat Model %s returned empty output after streaming started; skipping empty-output retry.",
                                    candidate_id,
                                )
                            else:
                                logger.warning(
                                    "Chat Model %s returned empty output on attempt %s/%s.",
                                    candidate_id,
                                    attempt.retry_state.attempt_number,
                                    self.EMPTY_OUTPUT_RETRY_ATTEMPTS,
                                )
                            raise
            except TurnDeadlineExceeded:
                self.provider = initial_provider
                raise
            except TimeoutError as exc:
                if self.deadline is not None and self.deadline.expired():
                    self.provider = initial_provider
                    raise TurnDeadlineExceeded("provider_request") from exc
                if candidate_has_stream_output:
                    self.provider = initial_provider
                    raise
                if last_exception is None:
                    last_exception = exc
                if idx == 0 and primary_failure is None:
                    primary_failure = exc
            except Exception as exc:  # noqa: BLE001
                if candidate_has_stream_output:
                    logger.warning(
                        "Chat Model %s request error after stream start: %s",
                        candidate_id,
                        exc,
                        exc_info=True,
                    )
                    self.provider = initial_provider
                    raise
                if last_exception is None:
                    last_exception = exc
                if idx == 0 and primary_failure is None:
                    primary_failure = exc
                logger.warning(
                    "Chat Model %s request error: %s",
                    candidate_id,
                    exc,
                    exc_info=True,
                )
                continue

        if isinstance(primary_failure, LLMResponse):
            self.provider = initial_provider
            if skipped_fallbacks:
                _, context_tokens, candidate_limit = skipped_fallbacks[0]
                primary_failure = copy.copy(primary_failure)
                primary_failure.completion_text = (
                    f"{primary_failure.completion_text}; fallback skipped because "
                    f"context (~{context_tokens} tokens) exceeds its window "
                    f"({candidate_limit})"
                )
            yield primary_failure
            return
        if isinstance(primary_failure, Exception):
            self.provider = initial_provider
            skipped_note = ""
            if skipped_fallbacks:
                _, context_tokens, candidate_limit = skipped_fallbacks[0]
                skipped_note = (
                    f"; fallback skipped because context (~{context_tokens} tokens) "
                    f"exceeds its window ({candidate_limit})"
                )
            yield LLMResponse(
                role="err",
                completion_text=(
                    "All chat models failed: "
                    f"{type(primary_failure).__name__}: {primary_failure}{skipped_note}"
                ),
            )
            return
        if last_exception:
            self.provider = initial_provider
            skipped_note = ""
            if skipped_fallbacks:
                _, context_tokens, candidate_limit = skipped_fallbacks[0]
                skipped_note = (
                    f"; fallback skipped because context (~{context_tokens} tokens) "
                    f"exceeds its window ({candidate_limit})"
                )
            yield LLMResponse(
                role="err",
                completion_text=(
                    "All chat models failed: "
                    f"{type(last_exception).__name__}: {last_exception}{skipped_note}"
                ),
            )
            return
        if skipped_fallbacks:
            self.provider = initial_provider
            candidate_id, context_tokens, candidate_limit = skipped_fallbacks[0]
            yield LLMResponse(
                role="err",
                completion_text=(
                    f"Fallback provider {candidate_id} was skipped because context "
                    f"(~{context_tokens} tokens) exceeds its window ({candidate_limit})."
                ),
            )
            return
        self.provider = initial_provider
        yield LLMResponse(
            role="err",
            completion_text="All available chat models are unavailable.",
        )

    def _sanitize_contexts_for_provider(
        self,
        contexts: list[Message] | list[dict[str, T.Any]],
    ) -> list[Message] | list[dict[str, T.Any]]:
        if not self._should_fix_modalities_for_provider():
            return copy.deepcopy(contexts)
        sanitized_contexts, stats = sanitize_contexts_by_modalities(
            contexts,
            self.provider.provider_config.get("modalities", None),
        )
        log_context_sanitize_stats(stats)
        return sanitized_contexts

    def _should_fix_modalities_for_provider(self) -> bool:
        modalities = self.provider.provider_config.get("modalities", None)
        return isinstance(modalities, list)

    def _func_tool_for_provider(self) -> ToolSet | None:
        function_tools = self.req.func_tool
        terminal_tools = self.req.terminal_tools
        if not function_tools and not terminal_tools:
            return None
        modalities = self.provider.provider_config.get("modalities", None)
        if isinstance(modalities, list) and "tool_use" not in modalities:
            logger.debug(
                "Provider %s does not support tool_use, clearing tools for request.",
                self.provider,
            )
            return None
        if not terminal_tools:
            return function_tools

        provider_tools = ToolSet(
            list(function_tools.tools) if function_tools is not None else [],
        )
        provider_tools.merge(terminal_tools)
        return provider_tools

    def follow_up(
        self,
        *,
        message_text: str,
    ) -> FollowUpTicket | None:
        """Queue a follow-up message for the next tool result."""
        if self.done() or self._is_stop_requested():
            return None
        text = (message_text or "").strip()
        if not text:
            return None
        ticket = FollowUpTicket(seq=self._follow_up_seq, text=text)
        self._follow_up_seq += 1
        self._pending_follow_ups.append(ticket)
        return ticket

    def cancel_follow_up(self, ticket: FollowUpTicket) -> bool:
        """Withdraw a follow-up that has not yet entered an Agent turn."""
        for index, pending in enumerate(self._pending_follow_ups):
            if pending is not ticket:
                continue
            del self._pending_follow_ups[index]
            ticket.resolved.set()
            return True
        return False

    def _resolve_unconsumed_follow_ups(self) -> None:
        if not self._pending_follow_ups:
            return
        follow_ups = self._pending_follow_ups
        self._pending_follow_ups = []
        for ticket in follow_ups:
            ticket.resolved.set()

    def _consume_follow_up_notice(self) -> str:
        if not self._pending_follow_ups:
            return ""
        follow_ups = self._pending_follow_ups
        self._pending_follow_ups = []
        for ticket in follow_ups:
            ticket.consumed = True
            ticket.resolved.set()
        follow_up_lines = "\n".join(
            f"{idx}. {ticket.text}" for idx, ticket in enumerate(follow_ups, start=1)
        )
        return self.FOLLOW_UP_NOTICE_TEMPLATE.format(
            follow_up_lines=follow_up_lines,
        )

    def _merge_follow_up_notice(self, content: str) -> str:
        notice = self._consume_follow_up_notice()
        if not notice:
            return content
        return f"{content}{notice}"

    def _track_tool_call_streak(self, tool_name: str) -> int:
        if tool_name == self._last_tool_name:
            self._same_tool_streak += 1
        else:
            self._last_tool_name = tool_name
            self._same_tool_streak = 1
        return self._same_tool_streak

    def _build_repeated_tool_call_guidance(self, tool_name: str, streak: int) -> str:
        if streak < self.REPEATED_TOOL_NOTICE_L1_THRESHOLD:
            return ""

        if streak >= self.REPEATED_TOOL_NOTICE_L3_THRESHOLD:
            return self.REPEATED_TOOL_NOTICE_L3_TEMPLATE.format(
                tool_name=tool_name,
                streak=streak,
            )

        if streak >= self.REPEATED_TOOL_NOTICE_L2_THRESHOLD:
            return self.REPEATED_TOOL_NOTICE_L2_TEMPLATE.format(
                tool_name=tool_name,
                streak=streak,
            )

        return self.REPEATED_TOOL_NOTICE_L1_TEMPLATE.format(
            tool_name=tool_name,
            streak=streak,
        )

    def _sanitize_malformed_tool_calls(self, llm_resp: LLMResponse) -> None:
        llm_resp.tools_call_name = [
            self.MALFORMED_TOOL_NAME_PLACEHOLDER
            if tool_name is None or str(tool_name).strip() == ""
            else str(tool_name)
            for tool_name in llm_resp.tools_call_name
        ]

    @staticmethod
    def _normalize_tool_call_shape(llm_resp: LLMResponse) -> None:
        names = list(llm_resp.tools_call_name or [])
        args = list(llm_resp.tools_call_args or [])
        ids = list(llm_resp.tools_call_ids or [])
        if len(names) == len(args) == len(ids):
            return
        logger.error(
            "Malformed provider tool-call response: names=%s args=%s ids=%s",
            len(names),
            len(args),
            len(ids),
        )
        llm_resp.tools_call_name = []
        llm_resp.tools_call_args = []
        llm_resp.tools_call_ids = []
        llm_resp.completion_text = (
            "工具调用协议返回不完整，未执行任何工具。请重新尝试。"
        )

    @override
    async def step(self):
        """Process a single step of the agent.
        This method should return the result of the step.
        """
        if not self.req:
            raise ValueError(REQUEST_NOT_SET_MESSAGE)
        self._clear_tool_call_batch_context()

        if self._step_budget_max is not None:
            self._step_budget_used += 1

        if self._state == AgentState.IDLE:
            try:
                await self.agent_hooks.on_agent_begin(self.run_context)
            except Exception as e:
                logger.error(f"Error in on_agent_begin hook: {e}", exc_info=True)

        # 开始处理，转换到运行状态
        self._transition_state(AgentState.RUNNING)
        llm_resp_result = None
        buffered_streaming_responses: list[AgentResponse] = []
        buffer_streaming_step = bool(
            self.buffer_streaming_tool_steps
            and isinstance(self.req.func_tool, ToolSet)
            and not self.req.func_tool.empty()
        )

        # do truncate and compress
        token_usage = self.req.conversation.token_usage if self.req.conversation else 0
        # Request-local prompt facts are deliberately excluded from context
        # compression. They must never be summarized or truncated into durable
        # conversation material; the before-request hook refreshes them after
        # this step using the latest value.
        self.run_context.messages = [
            message
            for message in self.run_context.messages
            if not getattr(message, "_prompt_transient", False)
        ]
        self.run_context.messages = await self.context_manager.process(
            self.run_context.messages, trusted_token_usage=token_usage
        )

        async for llm_response in self._iter_llm_responses_with_fallback():
            if llm_response.is_chunk:
                if self.stats.time_to_first_token == 0:
                    self.stats.time_to_first_token = time.time() - self.stats.start_time

                streaming_responses: list[AgentResponse] = []
                if llm_response.reasoning_content:
                    streaming_responses.append(
                        AgentResponse(
                            type="streaming_delta",
                            data=AgentResponseData(
                                chain=MessageChain(type="reasoning").message(
                                    llm_response.reasoning_content,
                                ),
                            ),
                        )
                    )
                if llm_response.result_chain:
                    streaming_responses.append(
                        AgentResponse(
                            type="streaming_delta",
                            data=AgentResponseData(chain=llm_response.result_chain),
                        )
                    )
                elif llm_response.completion_text:
                    streaming_responses.append(
                        AgentResponse(
                            type="streaming_delta",
                            data=AgentResponseData(
                                chain=MessageChain().message(
                                    llm_response.completion_text
                                ),
                            ),
                        )
                    )
                if buffer_streaming_step:
                    buffered_streaming_responses.extend(streaming_responses)
                else:
                    for streaming_response in streaming_responses:
                        yield streaming_response
                if self._is_stop_requested():
                    for streaming_response in buffered_streaming_responses:
                        yield streaming_response
                    buffered_streaming_responses.clear()
                    llm_resp_result = LLMResponse(
                        role="assistant",
                        completion_text=self.USER_INTERRUPTION_MESSAGE,
                        reasoning_content=llm_response.reasoning_content,
                        reasoning_signature=llm_response.reasoning_signature,
                        replay_origin=llm_response.replay_origin,
                    )
                    break
                continue
            llm_resp_result = llm_response

            if not llm_response.is_chunk and llm_response.usage:
                # only count the token usage of the final response for computation purpose
                self.stats.token_usage += llm_response.usage
                if self.req.conversation:
                    self.req.conversation.token_usage = llm_response.usage.total
            break  # got final response

        if not llm_resp_result:
            for streaming_response in buffered_streaming_responses:
                yield streaming_response
            if self._is_stop_requested():
                llm_resp_result = LLMResponse(role="assistant", completion_text="")
            else:
                return

        if self._is_stop_requested():
            yield await self._finalize_aborted_step(llm_resp_result)
            return

        # 处理 LLM 响应
        llm_resp = llm_resp_result
        self._normalize_tool_call_shape(llm_resp)

        if any(name in self.terminal_tool_names for name in llm_resp.tools_call_name) and (
            llm_resp.completion_status is ProviderCompletionStatus.INCOMPLETE
            or llm_resp.tools_call_errors
        ):
            reason = next(iter(llm_resp.tools_call_errors.values()), None)
            llm_resp = LLMResponse(
                role="err",
                completion_text=(
                    "Terminal tool response was rejected because its arguments "
                    "were invalid or incomplete"
                    + (f": {reason}" if reason else ".")
                ),
            )

        if llm_resp.role == "err":
            yield self._fail_step(llm_resp)
            return

        if buffered_streaming_responses and not llm_resp.tools_call_name:
            for streaming_response in buffered_streaming_responses:
                yield streaming_response
        elif buffered_streaming_responses:
            logger.debug(
                "Suppressed %d streamed preamble chunks for a tool execution step.",
                len(buffered_streaming_responses),
            )

        has_terminal_tool_call = any(
            name in self.terminal_tool_names for name in llm_resp.tools_call_name
        )
        if has_terminal_tool_call:
            await self._complete_with_terminal_tool_response(llm_resp)
        elif not llm_resp.tools_call_name:
            await self._complete_with_assistant_response(llm_resp)

        # A response that already contains tool calls is an execution step, not
        # a completed assistant answer. Exposing its textual preamble here can
        # claim the interaction's final-output reservation and suppress the
        # actual result returned after the tool finishes.
        if not llm_resp.tools_call_name:
            if llm_resp.reasoning_content:
                yield AgentResponse(
                    type="llm_result",
                    data=AgentResponseData(
                        chain=MessageChain(type="reasoning").message(
                            llm_resp.reasoning_content,
                        ),
                    ),
                )
            if llm_resp.result_chain:
                yield AgentResponse(
                    type="llm_result",
                    data=AgentResponseData(chain=llm_resp.result_chain),
                )
            elif llm_resp.completion_text:
                yield AgentResponse(
                    type="llm_result",
                    data=AgentResponseData(
                        chain=MessageChain().message(llm_resp.completion_text),
                    ),
                )

        # 如果有工具调用，还需处理工具调用
        if llm_resp.tools_call_name and not has_terminal_tool_call:
            reject_all_stage1 = self.tool_schema_mode == "skills_like" and (
                llm_resp.completion_status is ProviderCompletionStatus.INCOMPLETE
                or bool(llm_resp.tools_call_errors)
            )
            if self.tool_schema_mode == "skills_like" and not reject_all_stage1:
                requery_resp, _ = await self._resolve_tool_exec(llm_resp)
                if not requery_resp.tools_call_name:
                    self._consecutive_tool_arg_error_rounds = 0
                    llm_resp = requery_resp
                    logger.warning(
                        "skills_like tool re-query returned no tool calls; fallback to assistant response."
                    )
                    if llm_resp.reasoning_content:
                        yield AgentResponse(
                            type="llm_result",
                            data=AgentResponseData(
                                chain=MessageChain(type="reasoning").message(
                                    llm_resp.reasoning_content,
                                ),
                            ),
                        )
                    if llm_resp.result_chain:
                        yield AgentResponse(
                            type="llm_result",
                            data=AgentResponseData(chain=llm_resp.result_chain),
                        )
                    elif llm_resp.completion_text:
                        yield AgentResponse(
                            type="llm_result",
                            data=AgentResponseData(
                                chain=MessageChain().message(llm_resp.completion_text),
                            ),
                        )

                    await self._complete_with_assistant_response(llm_resp)
                    # Re-query uses text_chat(), so its final answer has no
                    # provider stream chunks. Preserve the normal streaming
                    # output contract for the visible-output bridge.
                    if self.streaming:
                        if llm_resp.reasoning_content:
                            yield AgentResponse(
                                type="streaming_delta",
                                data=AgentResponseData(
                                    chain=MessageChain(type="reasoning").message(
                                        llm_resp.reasoning_content,
                                    ),
                                ),
                            )
                        chain = llm_resp.result_chain
                        if not chain and llm_resp.completion_text:
                            chain = MessageChain().message(llm_resp.completion_text)
                        if chain:
                            yield AgentResponse(
                                type="streaming_delta",
                                data=AgentResponseData(chain=chain),
                            )
                    return
                else:
                    llm_resp.tools_call_name = requery_resp.tools_call_name
                    llm_resp.tools_call_args = requery_resp.tools_call_args
                    llm_resp.tools_call_ids = requery_resp.tools_call_ids
                    llm_resp.tools_call_extra_content = (
                        requery_resp.tools_call_extra_content
                    )
                    llm_resp.tools_call_errors = requery_resp.tools_call_errors
                    llm_resp.completion_status = requery_resp.completion_status
                    llm_resp.finish_reason = requery_resp.finish_reason
                    llm_resp.reasoning_content = requery_resp.reasoning_content
                    llm_resp.reasoning_signature = requery_resp.reasoning_signature
                    llm_resp.replay_origin = requery_resp.replay_origin
                    # Anthropic-compatible models may require the exact assistant
                    # blocks from the response whose tool call is being executed.
                    # The visible preamble remains from the first (light-schema)
                    # response, while tool-call continuation data comes from the
                    # parameter re-query.
                    llm_resp.anthropic_content_blocks = (
                        requery_resp.anthropic_content_blocks
                    )
                    llm_resp.anthropic_content_blocks_origin = (
                        requery_resp.anthropic_content_blocks_origin
                    )
            elif reject_all_stage1 and llm_resp.tools_call_errors:
                first_error = next(iter(llm_resp.tools_call_errors.values()))
                for call_id in llm_resp.tools_call_ids:
                    llm_resp.tools_call_errors.setdefault(
                        call_id,
                        "Skipped because another tool call in the tool-selection "
                        f"stage had invalid arguments ({first_error})",
                    )

            all_tool_args_invalid = llm_resp.completion_status is (
                ProviderCompletionStatus.INCOMPLETE
            ) or (
                bool(llm_resp.tools_call_errors)
                and bool(llm_resp.tools_call_ids)
                and all(
                    call_id in llm_resp.tools_call_errors
                    for call_id in llm_resp.tools_call_ids
                )
            )
            if all_tool_args_invalid:
                self._consecutive_tool_arg_error_rounds += 1
                if (
                    self._consecutive_tool_arg_error_rounds
                    >= self.MAX_CONSECUTIVE_TOOL_ARG_ERROR_ROUNDS
                ):
                    if (
                        llm_resp.completion_status
                        is ProviderCompletionStatus.INCOMPLETE
                    ):
                        error_text = (
                            "Tool calls were rejected repeatedly because provider "
                            "responses were incomplete. Increase the output limit or "
                            "simplify the request."
                        )
                    else:
                        first_error = next(iter(llm_resp.tools_call_errors.values()))
                        error_text = (
                            "Tool calls were rejected repeatedly because their "
                            f"arguments were invalid: {first_error}"
                        )
                    yield self._fail_step(
                        LLMResponse(role="err", completion_text=error_text)
                    )
                    return
            else:
                self._consecutive_tool_arg_error_rounds = 0

            tool_call_result_blocks = []
            cached_images = []  # Collect cached images for LLM visibility
            try:
                async for result in self._handle_function_tools(self.req, llm_resp):
                    if result.kind == "tool_call_result_blocks":
                        if result.tool_call_result_blocks is not None:
                            tool_call_result_blocks = result.tool_call_result_blocks
                    elif result.kind == "cached_image":
                        if result.cached_image is not None:
                            # Collect cached image info
                            cached_images.append(result.cached_image)
                    elif result.kind == "message_chain":
                        chain = result.message_chain
                        if chain is None or chain.type is None:
                            # should not happen
                            continue
                        if chain.type == "tool_direct_result":
                            ar_type = "tool_call_result"
                        else:
                            ar_type = chain.type
                        yield AgentResponse(
                            type=ar_type,
                            data=AgentResponseData(chain=chain),
                        )
            except _ToolExecutionInterrupted:
                self._clear_tool_call_batch_context()
                yield await self._finalize_aborted_step(llm_resp)
                return

            # Keep budget accounting outside messages, which can be compressed.
            if tool_call_result_blocks and self._step_budget_max is not None:
                max_steps = self._step_budget_max
                used = self._step_budget_used
                notices = []
                if max_steps >= 16:
                    for percent, guidance in (
                        (80, "Focus on the core goal; avoid new exploration."),
                        (90, "Wrap up; prioritize essential fixes and verification."),
                        (95, "Finish verification and report unfinished work."),
                    ):
                        if (
                            used * 100 >= max_steps * percent
                            and percent not in self._step_budget_notified
                        ):
                            self._step_budget_notified.add(percent)
                            notices.append(
                                f"[SYSTEM NOTICE: Agent step budget {percent}%] "
                                f"Steps used: {used}/{max_steps}. "
                                f"Remaining steps: {max(0, max_steps - used)}. {guidance}"
                            )
                if used >= max_steps and 100 not in self._step_budget_notified:
                    self._step_budget_notified.add(100)
                    notices.append(self.MAX_STEPS_REACHED_PROMPT)
                if notices:
                    notice = "\n\n" + "\n".join(notices)
                    last_result = tool_call_result_blocks[-1]
                    if isinstance(last_result.content, str):
                        last_result.content += notice
                    else:
                        last_result.content = [
                            *(last_result.content or []),
                            TextPart(text=notice),
                        ]

            # 将结果添加到上下文中
            parts = []
            if think_part := llm_resp.to_think_part():
                parts.append(think_part)
            if llm_resp.completion_text:
                parts.append(TextPart(text=llm_resp.completion_text))
            if len(parts) == 0:
                parts = None
            tool_calls_result = ToolCallsResult(
                tool_calls_info=AssistantMessageSegment(
                    tool_calls=llm_resp.to_openai_to_calls_model(),
                    content=parts,
                    anthropic_content_blocks=llm_resp.anthropic_content_blocks,
                    anthropic_content_blocks_origin=(
                        llm_resp.anthropic_content_blocks_origin
                    ),
                ),
                tool_calls_result=tool_call_result_blocks,
            )
            # record the assistant message with tool calls
            self.run_context.messages.extend(
                tool_calls_result.to_openai_messages_model()
            )

            # If there are cached images and the model supports image input,
            # append a user message with images so LLM can see them
            if cached_images:
                modalities = self.provider.provider_config.get("modalities", [])
                supports_image = (
                    not isinstance(modalities, list) or "image" in modalities
                )
                if supports_image:
                    # Build user message with images for LLM to review
                    image_parts = []
                    for cached_img in cached_images:
                        img_data = tool_image_cache.get_image_base64_by_path(
                            cached_img.file_path, cached_img.mime_type
                        )
                        if img_data:
                            base64_data, mime_type = img_data
                            image_parts.append(
                                TextPart(
                                    text=f"[Image from tool '{cached_img.tool_name}', path='{cached_img.file_path}']"
                                )
                            )
                            image_parts.append(
                                ImageURLPart(
                                    image_url=ImageURLPart.ImageURL(
                                        url=f"data:{mime_type};base64,{base64_data}",
                                        id=cached_img.file_path,
                                    )
                                )
                            )
                    if image_parts:
                        self.run_context.messages.append(
                            Message(role="user", content=image_parts)
                        )
                        logger.debug(
                            f"Appended {len(cached_images)} cached image(s) to context for LLM review"
                        )

            self.req.append_tool_calls_result(tool_calls_result)

    def set_step_budget(self, max_step: int) -> None:
        """Set the budget for a new execution without changing configured limits."""
        self._step_budget_max = max_step
        self._step_budget_used = 0
        self._step_budget_notified = set()

    def _clear_tool_call_batch_context(self) -> None:
        self.run_context.tool_call_batch_index = None
        self.run_context.tool_call_batch_size = None

    async def step_until_done(
        self, max_step: int
    ) -> T.AsyncGenerator[AgentResponse, None]:
        """Process steps until the agent is done."""
        self.set_step_budget(max_step)
        step_count = 0
        while not self.done() and step_count < max_step:
            step_count += 1
            async for resp in self.step():
                yield resp

        #  如果循环结束了但是 agent 还没有完成，说明是达到了 max_step
        if not self.done():
            logger.warning(
                f"Agent reached max steps ({max_step}), forcing a final response."
            )
            # 拔掉所有工具
            if self.req:
                self.req.func_tool = None
            # 注入提示词
            self.run_context.messages.append(
                Message(
                    role="user",
                    content=self.MAX_STEPS_REACHED_PROMPT,
                )
            )
            # 再执行最后一步
            async for resp in self.step():
                yield resp

    async def _handle_function_tools(
        self,
        req: ProviderRequest,
        llm_response: LLMResponse,
    ) -> T.AsyncGenerator[_HandleFunctionToolsResult, None]:
        """处理函数工具调用。"""
        tool_call_result_blocks: list[ToolCallMessageSegment] = []
        logger.debug(
            "Agent tool calls: count=%s names=%s",
            len(llm_response.tools_call_name),
            list(llm_response.tools_call_name),
        )

        def _append_tool_call_result(tool_call_id: str, content: str) -> None:
            tool_call_result_blocks.append(
                ToolCallMessageSegment(
                    role="tool",
                    tool_call_id=tool_call_id,
                    content=self._merge_follow_up_notice(content),
                ),
            )

        call_count = len(llm_response.tools_call_name)
        if not (
            len(llm_response.tools_call_args) == call_count
            and len(llm_response.tools_call_ids) == call_count
        ):
            mismatch = (
                f"tool call arrays have inconsistent lengths: "
                f"names={call_count}, args={len(llm_response.tools_call_args)}, "
                f"ids={len(llm_response.tools_call_ids)}"
            )
            logger.error(mismatch)
            for index, tool_name in enumerate(llm_response.tools_call_name):
                call_id = (
                    llm_response.tools_call_ids[index]
                    if index < len(llm_response.tools_call_ids)
                    else f"malformed_call_{index}"
                )
                _append_tool_call_result(call_id, f"error: {mismatch}")
            self._clear_tool_call_batch_context()
            if tool_call_result_blocks:
                yield _HandleFunctionToolsResult.from_tool_call_result_blocks(
                    tool_call_result_blocks
                )
            return

        tool_call_batch_size = call_count

        # 执行函数调用
        for tool_call_index, (
            func_tool_name,
            func_tool_args,
            func_tool_id,
        ) in enumerate(
            zip(
                llm_response.tools_call_name,
                llm_response.tools_call_args,
                llm_response.tools_call_ids,
            )
        ):
            self.run_context.tool_call_batch_index = tool_call_index
            self.run_context.tool_call_batch_size = tool_call_batch_size
            tool_result_blocks_start = len(tool_call_result_blocks)
            tool_call_streak = self._track_tool_call_streak(func_tool_name)
            func_tool: FunctionTool | None = None
            valid_params: dict = {}
            _final_resp: CallToolResult | None = None
            tool_started = False
            yield _HandleFunctionToolsResult.from_message_chain(
                MessageChain(
                    type="tool_call",
                    chain=[
                        Json(
                            data={
                                "id": func_tool_id,
                                "name": func_tool_name,
                                "args": func_tool_args,
                                "ts": time.time(),
                            }
                        )
                    ],
                )
            )
            try:
                arg_error = llm_response.tools_call_errors.get(func_tool_id)
                if arg_error:
                    _append_tool_call_result(
                        func_tool_id,
                        f"error: Tool '{func_tool_name}' was not executed because "
                        f"its arguments are invalid ({arg_error}). Correct the "
                        "arguments and re-issue the tool call.",
                    )
                    continue

                if (
                    llm_response.completion_status
                    is ProviderCompletionStatus.INCOMPLETE
                ):
                    _append_tool_call_result(
                        func_tool_id,
                        f"error: Tool '{func_tool_name}' was not executed because "
                        "the provider response was incomplete and its arguments may "
                        "be truncated. Re-issue the tool call with complete arguments.",
                    )
                    continue

                if not req.func_tool:
                    return

                if (
                    self.tool_schema_mode == "skills_like"
                    and self._skill_like_raw_tool_set
                ):
                    # in 'skills_like' mode, raw.func_tool is light schema, does not have handler
                    # so we need to get the tool from the raw tool set
                    func_tool = self._skill_like_raw_tool_set.get_tool(func_tool_name)
                    available_tools = self._skill_like_raw_tool_set.names()
                else:
                    func_tool = req.func_tool.get_tool(func_tool_name)
                    available_tools = req.func_tool.names()

                # Some API may return None for tools with no parameters
                if func_tool_args is None:
                    func_tool_args = {}
                arg_keys = (
                    sorted(func_tool_args) if isinstance(func_tool_args, dict) else []
                )
                logger.debug(
                    "Tool call started: name=%s arg_count=%s arg_keys=%s",
                    func_tool_name,
                    len(func_tool_args) if isinstance(func_tool_args, dict) else 0,
                    arg_keys,
                )

                if not func_tool:
                    logger.warning(f"未找到指定的工具: {func_tool_name}，将跳过。")
                    _append_tool_call_result(
                        func_tool_id,
                        f"error: Tool {func_tool_name} not found. Available tools are: {', '.join(available_tools)}",
                    )
                    continue

                valid_params = {}
                real_handler = func_tool.handler or getattr(
                    getattr(func_tool, "_wrapped", None), "handler", None
                )
                if real_handler:
                    logger.debug(
                        "Tool schema selected: name=%s parameter_count=%s",
                        func_tool_name,
                        len(
                            (func_tool.parameters or {}).get("properties", {})
                            if isinstance(func_tool.parameters, dict)
                            else {}
                        ),
                    )
                    try:
                        accepts_var_kwargs = any(
                            param.kind is inspect.Parameter.VAR_KEYWORD
                            for param in inspect.signature(
                                real_handler
                            ).parameters.values()
                        )
                    except (TypeError, ValueError):
                        accepts_var_kwargs = False

                    params_schema = (
                        func_tool.parameters
                        if isinstance(func_tool.parameters, dict)
                        else {}
                    )
                    if (
                        accepts_var_kwargs
                        and params_schema.get("additionalProperties") is not False
                    ):
                        valid_params = func_tool_args
                    elif params_schema.get("properties"):
                        expected_params = set(func_tool.parameters["properties"].keys())

                        valid_params = {
                            k: v
                            for k, v in func_tool_args.items()
                            if k in expected_params
                        }

                    ignored_params = set(func_tool_args.keys()) - set(
                        valid_params.keys(),
                    )
                    if ignored_params:
                        logger.warning(
                            f"工具 {func_tool_name} 忽略非期望参数: {ignored_params}",
                        )
                else:
                    valid_params = func_tool_args

                execution_params = copy.deepcopy(valid_params)
                hook_params = copy.deepcopy(valid_params)

                if real_handler:
                    validation_error = self._validate_local_tool_parameters(
                        func_tool,
                        valid_params,
                    )
                    if validation_error is not None:
                        _append_tool_call_result(
                            func_tool_id,
                            f"error: Invalid arguments for tool {func_tool_name}: "
                            f"{validation_error}",
                        )
                        continue

                tool_started = True
                try:
                    await self.agent_hooks.on_tool_start(
                        self.run_context,
                        func_tool,
                        hook_params,
                    )
                except Exception as e:
                    logger.error(f"Error in on_tool_start hook: {e}", exc_info=True)

                executor = self.tool_executor.execute(
                    tool=func_tool,
                    run_context=self.run_context,
                    **execution_params,  # 只传递有效的参数
                )

                async for resp in self._iter_tool_results_with_deadline(executor):  # type: ignore
                    if isinstance(resp, CallToolResult):
                        res = resp
                        _final_resp = resp
                        result_prefix = (
                            "error: Tool reported an error: "
                            if bool(res.isError)
                            else ""
                        )
                        if not res.content:
                            structured = res.structuredContent
                            result_text = (
                                "The tool returned no content."
                                if structured is None
                                else json.dumps(structured, ensure_ascii=False)
                            )
                            _append_tool_call_result(
                                func_tool_id, result_prefix + result_text
                            )
                            continue

                        result_parts: list[str] = []
                        for index, content_item in enumerate(res.content):
                            if isinstance(content_item, TextContent):
                                result_parts.append(content_item.text)
                            elif isinstance(content_item, ImageContent):
                                # Cache the image instead of sending directly
                                cached_img = tool_image_cache.save_image(
                                    base64_data=content_item.data,
                                    tool_call_id=func_tool_id,
                                    tool_name=func_tool_name,
                                    index=index,
                                    mime_type=content_item.mimeType or "image/png",
                                )
                                result_parts.append(
                                    f"Image returned and cached at path='{cached_img.file_path}'. "
                                    f"Review the image below. Use send_message_to_user to send it to the user if satisfied, "
                                    f"with type='image' and path='{cached_img.file_path}'."
                                )
                                # Yield image info for LLM visibility (will be handled in step())
                                yield _HandleFunctionToolsResult.from_cached_image(
                                    cached_img
                                )
                            elif isinstance(content_item, EmbeddedResource):
                                resource = content_item.resource
                                if isinstance(resource, TextResourceContents):
                                    result_parts.append(resource.text)
                                elif (
                                    isinstance(resource, BlobResourceContents)
                                    and resource.mimeType
                                    and resource.mimeType.startswith("image/")
                                ):
                                    # Cache the image instead of sending directly
                                    cached_img = tool_image_cache.save_image(
                                        base64_data=resource.blob,
                                        tool_call_id=func_tool_id,
                                        tool_name=func_tool_name,
                                        index=index,
                                        mime_type=resource.mimeType,
                                    )
                                    result_parts.append(
                                        f"Image returned and cached at path='{cached_img.file_path}'. "
                                        f"Review the image below. Use send_message_to_user to send it to the user if satisfied, "
                                        f"with type='image' and path='{cached_img.file_path}'."
                                    )
                                    # Yield image info for LLM visibility
                                    yield _HandleFunctionToolsResult.from_cached_image(
                                        cached_img
                                    )
                                else:
                                    result_parts.append(
                                        "The tool has returned a data type that is not supported."
                                    )
                        if result_parts:
                            inline_result = "\n\n".join(result_parts)
                            inline_result = await self._materialize_large_tool_result(
                                tool_call_id=func_tool_id,
                                content=inline_result,
                            )
                            _append_tool_call_result(
                                func_tool_id,
                                result_prefix
                                + inline_result
                                + self._build_repeated_tool_call_guidance(
                                    func_tool_name, tool_call_streak
                                ),
                            )

                    elif resp is None:
                        # Tool 直接请求发送消息给用户
                        # 这里我们将直接结束 Agent Loop
                        # 发送消息逻辑在 ToolExecutor 中处理了
                        logger.warning(
                            f"{func_tool_name} 没有返回值，或者已将结果直接发送给用户。"
                        )
                        self._transition_state(AgentState.DONE)
                        self.stats.end_time = time.time()
                        _append_tool_call_result(
                            func_tool_id,
                            "The tool has no return value, or has sent the result directly to the user."
                            + self._build_repeated_tool_call_guidance(
                                func_tool_name, tool_call_streak
                            ),
                        )
                    else:
                        # 不应该出现其他类型
                        logger.warning(
                            f"Tool 返回了不支持的类型: {type(resp)}。",
                        )
                        _append_tool_call_result(
                            func_tool_id,
                            "*The tool has returned an unsupported type. Please tell the user to check the definition and implementation of this tool.*"
                            + self._build_repeated_tool_call_guidance(
                                func_tool_name, tool_call_streak
                            ),
                        )

            except TurnDeadlineExceeded:
                raise
            except Exception as e:
                if isinstance(e, _ToolExecutionInterrupted):
                    raise
                logger.warning(traceback.format_exc())
                _final_resp = CallToolResult(
                    content=[
                        TextContent(
                            type="text",
                            text=f"Tool execution failed: {e!s}",
                        )
                    ],
                    isError=True,
                )
                _append_tool_call_result(
                    func_tool_id,
                    f"error: {e!s}"
                    + self._build_repeated_tool_call_guidance(
                        func_tool_name, tool_call_streak
                    ),
                )
            finally:
                if tool_started:
                    try:
                        await self.agent_hooks.on_tool_end(
                            self.run_context,
                            func_tool,
                            valid_params,
                            _final_resp,
                        )
                    except Exception as e:
                        logger.error(f"Error in on_tool_end hook: {e}", exc_info=True)

            if len(tool_call_result_blocks) > tool_result_blocks_start:
                tool_result_content = str(tool_call_result_blocks[-1].content)
                yield _HandleFunctionToolsResult.from_message_chain(
                    MessageChain(
                        type="tool_call_result",
                        chain=[
                            Json(
                                data={
                                    "id": func_tool_id,
                                    "ts": time.time(),
                                    "result": tool_result_content,
                                }
                            )
                        ],
                    )
                )
                logger.debug(
                    "Tool call completed: name=%s result_length=%s",
                    func_tool_name,
                    len(tool_result_content),
                )

        # 处理函数调用响应
        self._clear_tool_call_batch_context()
        if tool_call_result_blocks:
            yield _HandleFunctionToolsResult.from_tool_call_result_blocks(
                tool_call_result_blocks
            )

    @staticmethod
    def _validate_local_tool_parameters(
        tool: FunctionTool,
        params: dict,
    ) -> str | None:
        schema = tool.parameters
        if not isinstance(schema, dict) or not schema:
            return None
        errors = sorted(
            jsonschema.Draft202012Validator(schema).iter_errors(params),
            key=lambda error: list(error.path),
        )
        if not errors:
            return None
        error = errors[0]
        path = ".".join(str(part) for part in error.path)
        location = f"{path}: " if path else ""
        return f"{location}{error.message}"

    def _build_tool_requery_context(
        self,
        tool_names: list[str],
        extra_instruction: str | None = None,
    ) -> list[dict[str, T.Any]]:
        """Build contexts for re-querying LLM with param-only tool schemas."""
        contexts: list[dict[str, T.Any]] = []
        for msg in self.run_context.messages:
            if hasattr(msg, "model_dump"):
                contexts.append(msg.model_dump())  # type: ignore[call-arg]
            elif isinstance(msg, dict):
                contexts.append(copy.deepcopy(msg))
        instruction = self.SKILLS_LIKE_REQUERY_INSTRUCTION_TEMPLATE.format(
            tool_names=", ".join(tool_names)
        )
        if extra_instruction:
            instruction = f"{instruction}\n{extra_instruction}"
        contexts.append({"role": "user", "content": instruction})
        return contexts

    @staticmethod
    def _has_meaningful_assistant_reply(llm_resp: LLMResponse) -> bool:
        text = (llm_resp.completion_text or "").strip()
        return bool(text)

    def _build_tool_subset(self, tool_set: ToolSet, tool_names: list[str]) -> ToolSet:
        """Build a subset of tools from the given tool set based on tool names."""
        subset = ToolSet()
        for name in tool_names:
            tool = tool_set.get_tool(name)
            if tool:
                subset.add_tool(tool)
        return subset

    async def _resolve_tool_exec(
        self,
        llm_resp: LLMResponse,
    ) -> tuple[LLMResponse, ToolSet | None]:
        """Used in 'skills_like' tool schema mode to re-query LLM with param-only tool schemas."""
        tool_names = llm_resp.tools_call_name
        if not tool_names:
            return llm_resp, self.req.func_tool
        full_tool_set = self.req.func_tool
        if not isinstance(full_tool_set, ToolSet):
            return llm_resp, self.req.func_tool

        subset = self._build_tool_subset(full_tool_set, tool_names)
        if not subset.tools:
            return llm_resp, full_tool_set

        if isinstance(self._tool_schema_param_set, ToolSet):
            param_subset = self._build_tool_subset(
                self._tool_schema_param_set, tool_names
            )
            if param_subset.tools and tool_names:
                requery_model = (
                    self.req.model if self.provider is self._primary_provider else None
                )
                await self._refresh_prompt_before_provider()
                contexts = self._build_tool_requery_context(tool_names)
                requery_resp = await self._call_provider_text_chat(
                    contexts=self._sanitize_contexts_for_provider(contexts),
                    func_tool=param_subset,
                    model=requery_model,
                    session_id=self.req.session_id,
                    conversation_id=(
                        self.req.conversation.cid if self.req.conversation else None
                    ),
                    extra_user_content_parts=self._extra_user_content_parts_for_provider(
                        self.req.extra_user_content_parts
                    ),
                    tool_choice="required",
                    abort_signal=self._abort_signal,
                )
                if requery_resp:
                    llm_resp = requery_resp
                    self._sanitize_malformed_tool_calls(llm_resp)

                # If the re-query still returns no tool calls, and also does not have a meaningful assistant reply,
                # we consider it as a failure of the LLM to follow the tool-use instruction,
                # and we will retry once with a stronger instruction that explicitly requires the LLM to either call the tool or give an explanation.
                if (
                    not llm_resp.tools_call_name
                    and not self._has_meaningful_assistant_reply(llm_resp)
                ):
                    logger.warning(
                        "skills_like tool re-query returned no tool calls and no explanation; retrying with stronger instruction."
                    )
                    await self._refresh_prompt_before_provider()
                    repair_contexts = self._build_tool_requery_context(
                        tool_names,
                        extra_instruction=self.SKILLS_LIKE_REQUERY_REPAIR_INSTRUCTION,
                    )
                    repair_resp = await self._call_provider_text_chat(
                        contexts=self._sanitize_contexts_for_provider(repair_contexts),
                        func_tool=param_subset,
                        model=requery_model,
                        session_id=self.req.session_id,
                        conversation_id=(
                            self.req.conversation.cid if self.req.conversation else None
                        ),
                        extra_user_content_parts=self._extra_user_content_parts_for_provider(
                            self.req.extra_user_content_parts
                        ),
                        tool_choice="required",
                        abort_signal=self._abort_signal,
                    )
                    if repair_resp:
                        llm_resp = repair_resp
                        self._sanitize_malformed_tool_calls(llm_resp)

        return llm_resp, subset

    def done(self) -> bool:
        """检查 Agent 是否已完成工作"""
        return self._state in (AgentState.DONE, AgentState.ERROR)

    def request_stop(self) -> None:
        self._abort_signal.set()

    def _is_stop_requested(self) -> bool:
        return self._abort_signal.is_set()

    def was_aborted(self) -> bool:
        return self._aborted

    def get_final_llm_resp(self) -> LLMResponse | None:
        return self.final_llm_resp

    async def _finalize_aborted_step(
        self,
        llm_resp: LLMResponse | None = None,
    ) -> AgentResponse:
        logger.info("Agent execution was requested to stop by user.")
        if llm_resp is None:
            llm_resp = LLMResponse(role="assistant", completion_text="")
        if llm_resp.role != "assistant":
            llm_resp = LLMResponse(
                role="assistant",
                completion_text=self.USER_INTERRUPTION_MESSAGE,
            )
        self.final_llm_resp = llm_resp
        self._aborted = True
        self._transition_state(AgentState.DONE)
        self.stats.end_time = time.time()

        parts = []
        if think_part := llm_resp.to_think_part():
            parts.append(think_part)
        history_text = self._assistant_history_text(llm_resp)
        if history_text:
            parts.append(TextPart(text=history_text))
        if parts:
            self.run_context.messages.append(Message(role="assistant", content=parts))

        try:
            await self.agent_hooks.on_agent_done(self.run_context, llm_resp)
        except Exception as e:
            logger.error(f"Error in on_agent_done hook: {e}", exc_info=True)

        self._resolve_unconsumed_follow_ups()
        return AgentResponse(
            type="aborted",
            data=AgentResponseData(chain=MessageChain(type="aborted")),
        )

    async def _close_executor(self, executor: T.Any) -> None:
        close_executor = getattr(executor, "aclose", None)
        if close_executor is None:
            return
        with suppress(asyncio.CancelledError, RuntimeError, StopAsyncIteration):
            await close_executor()

    async def _iter_tool_results_with_deadline(
        self,
        executor: AsyncIterator[ToolExecutorResultT],
    ) -> T.AsyncGenerator[ToolExecutorResultT, None]:
        results = self._iter_tool_executor_results(executor)
        try:
            while True:
                try:
                    if self.deadline is None:
                        result = await anext(results)
                    else:
                        async with self.deadline.enforce(
                            "tool_execution",
                            self.run_context.tool_call_timeout,
                        ):
                            result = await anext(results)
                except StopAsyncIteration:
                    return
                yield result
        finally:
            await results.aclose()
            await self._close_executor(executor)

    async def _iter_tool_executor_results(
        self,
        executor: AsyncIterator[ToolExecutorResultT],
    ) -> T.AsyncGenerator[ToolExecutorResultT, None]:
        executor = iterate_in_task(executor)
        try:
            while True:
                if self._is_stop_requested():
                    raise _ToolExecutionInterrupted(
                        "Tool execution interrupted before reading the next tool result."
                    )

                next_result_task = asyncio.create_task(anext(executor))
                abort_task = asyncio.create_task(self._abort_signal.wait())
                try:
                    done, _ = await asyncio.wait(
                        {next_result_task, abort_task},
                        return_when=asyncio.FIRST_COMPLETED,
                    )

                    if abort_task in done:
                        if not next_result_task.done():
                            next_result_task.cancel()
                            with suppress(asyncio.CancelledError, StopAsyncIteration):
                                await next_result_task
                        elif not next_result_task.cancelled():
                            next_result_task.exception()
                        raise _ToolExecutionInterrupted(
                            "Tool execution interrupted by a stop request."
                        )

                    try:
                        yield next_result_task.result()
                    except StopAsyncIteration:
                        return
                except asyncio.CancelledError:
                    if not next_result_task.done():
                        next_result_task.cancel()
                    await asyncio.gather(next_result_task, return_exceptions=True)
                    raise
                finally:
                    if not abort_task.done():
                        abort_task.cancel()
                        with suppress(asyncio.CancelledError):
                            await abort_task
        finally:
            await self._close_executor(executor)
