from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot.core.message.components import Image, Plain, Record
from astrbot.core.message.message_event_result import (
    MessageEventResult,
    ResultContentType,
)
from astrbot.core.pipeline.context import PipelineContext
from astrbot.core.pipeline.result_decorate.stage import ResultDecorateStage
from astrbot.core.voice.service import TextToSpeechResult, TTSState


class _Event:
    def __init__(self, chain, platform_name: str = "webchat"):
        self._result = MessageEventResult(
            chain=chain,
            result_content_type=ResultContentType.LLM_RESULT,
        )
        self.message_obj = SimpleNamespace(message_id="message-1")
        self.unified_msg_origin = "webchat:GroupMessage:session-1"
        self.platform_name = platform_name

    def get_result(self):
        return self._result

    def get_extra(self, key, default=None):
        return default

    def get_platform_name(self):
        return self.platform_name


def _make_context() -> PipelineContext:
    config = {
        "platform_settings": {
            "segmented_reply": {"enable": False},
            "forward_threshold": 999,
        },
        "provider_settings": {},
        "provider_tts_settings": {
            "enable": True,
            "trigger_probability": 1,
            "dual_output": True,
            "use_file_service": False,
        },
        "callback_api_base": "",
        "t2i": True,
        "t2i_word_threshold": 50,
        "t2i_strategy": "remote",
    }
    pre_output = SimpleNamespace(
        response_is_safe=lambda _event, _result: True,
        run_decorating_hooks=AsyncMock(return_value=False),
    )
    return PipelineContext(
        config,
        SimpleNamespace(context=SimpleNamespace()),
        "default",
        pre_output_processor=pre_output,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("render_fails", "platform_name"),
    [(False, "webchat"), (True, "webchat"), (False, "kook")],
)
async def test_tts_dual_output_renders_long_text_and_preserves_attachments(
    monkeypatch,
    render_fails: bool,
    platform_name: str,
):
    first_text = "A" * 60
    second_text = "B" * 60
    attachment = Image.fromURL("https://example.com/attachment.png")
    event = _Event(
        [Plain(first_text), attachment, Plain(second_text)],
        platform_name=platform_name,
    )
    stage = ResultDecorateStage()
    await stage.initialize(_make_context())
    rendered_texts = []
    audio_index = 0

    async def synthesize(_context, _event, text, **kwargs):
        nonlocal audio_index
        audio_index += 1
        state = TTSState(
            turn_id="turn-1",
            message_id=kwargs["message_id"],
            tts_request_id=f"request-{audio_index}",
            stage="pipeline.result_decorate_tts",
            status="succeeded",
            provider_id="test-tts",
            audio_path=f"audio-{audio_index}.wav",
        )
        return TextToSpeechResult(
            text=text,
            audio_path=state.audio_path or "",
            audio_url=None,
            provider_id="test-tts",
            metadata={},
            state=state,
        )

    async def render(text, **_kwargs):
        rendered_texts.append(text)
        if render_fails and len(rendered_texts) == 2:
            raise OSError("renderer unavailable")
        return f"https://example.com/render-{len(rendered_texts)}.png"

    monkeypatch.setattr(
        "astrbot.core.pipeline.result_decorate.stage.SessionServiceManager."
        "should_process_tts_request",
        AsyncMock(return_value=True),
    )
    monkeypatch.setattr(
        "astrbot.core.pipeline.result_decorate.stage.random.random",
        lambda: 0.0,
    )
    monkeypatch.setattr(
        "astrbot.core.pipeline.result_decorate.stage.synthesize_text",
        synthesize,
    )
    monkeypatch.setattr(
        "astrbot.core.pipeline.result_decorate.stage.html_renderer.render_t2i",
        render,
    )

    await stage.process(event)

    assert rendered_texts == [f"\n\n{first_text}", f"\n\n{second_text}"]
    result = event.get_result()
    if render_fails:
        assert [type(item) for item in result.chain] == [
            Record,
            Plain,
            Image,
            Record,
            Plain,
        ]
        assert result.chain[1].text == first_text
        assert result.chain[2] == attachment
        assert result.chain[4].text == second_text
    else:
        assert [type(item) for item in result.chain] == [
            Record,
            Image,
            Image,
            Record,
            Image,
        ]
        assert result.chain[2] == attachment
        assert result.chain[1].file == "https://example.com/render-1.png"
        assert result.chain[4].file == "https://example.com/render-2.png"
        if platform_name == "kook":
            assert result.chain[0].text == "Voice"
            assert result.chain[3].text == "Voice"
