import asyncio
import importlib
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import astrbot.api.message_components as Comp
from tests.fixtures.helpers import (
    NoopAwaitable,
    create_mock_file,
    create_mock_update,
    make_platform_config,
)
from tests.fixtures.mocks.telegram import (
    MockTelegramBuilder,
    MockTelegramNetworkError,
    MockTelegramRetryAfter,
    create_mock_telegram_modules,
)

_TELEGRAM_PLATFORM_ADAPTER = None
_TELEGRAM_PLATFORM_EVENT = None
_TELEGRAM_MODULES: dict[str, object] = {}


def _build_telegram_patched_modules():
    mocks = create_mock_telegram_modules()
    return {
        "telegram": mocks["telegram"],
        "telegram.constants": mocks["telegram"].constants,
        "telegram.error": mocks["telegram"].error,
        "telegram.ext": mocks["telegram.ext"],
        "telegramify_markdown": mocks["telegramify_markdown"],
        "apscheduler": mocks["apscheduler"],
        "apscheduler.schedulers": mocks["apscheduler"].schedulers,
        "apscheduler.schedulers.asyncio": mocks["apscheduler"].schedulers.asyncio,
        "apscheduler.schedulers.background": mocks["apscheduler"].schedulers.background,
    }


def _load_telegram_module(module_name: str):
    module = _TELEGRAM_MODULES.get(module_name)
    if module is not None:
        return module

    with patch.dict(sys.modules, _build_telegram_patched_modules()):
        sys.modules.pop(module_name, None)
        module = importlib.import_module(module_name)

    sys.modules[module_name] = module
    _TELEGRAM_MODULES[module_name] = module
    return module


def _load_telegram_adapter():
    global _TELEGRAM_PLATFORM_ADAPTER
    if _TELEGRAM_PLATFORM_ADAPTER is not None:
        return _TELEGRAM_PLATFORM_ADAPTER

    module = _load_telegram_module("astrbot.core.platform.sources.telegram.tg_adapter")
    _TELEGRAM_PLATFORM_ADAPTER = module.TelegramPlatformAdapter
    return _TELEGRAM_PLATFORM_ADAPTER


def _load_telegram_platform_event():
    global _TELEGRAM_PLATFORM_EVENT
    if _TELEGRAM_PLATFORM_EVENT is not None:
        return _TELEGRAM_PLATFORM_EVENT

    module = _load_telegram_module("astrbot.core.platform.sources.telegram.tg_event")
    _TELEGRAM_PLATFORM_EVENT = module.TelegramPlatformEvent
    return _TELEGRAM_PLATFORM_EVENT


def _build_context() -> MagicMock:
    context = MagicMock()
    context.bot.username = "test_bot"
    context.bot.id = 12345678
    return context


@pytest.mark.asyncio
async def test_telegram_mentions_preserve_command_and_utf16_text():
    from telegram import Update

    text = "/help@test_bot \U0001f600 @test_bot @alice @test_bot"
    entities = []
    for offset, name in (
        (text.index("@test_bot", 15), "test_bot"),
        (text.index("@alice"), "alice"),
        (text.rindex("@test_bot"), "test_bot"),
    ):
        entities.append(
            {
                "type": "mention",
                "offset": len(text[:offset].encode("utf-16-le")) // 2,
                "length": len(name) + 1,
            }
        )
    update = Update.de_json(
        {
            "update_id": 1,
            "message": {
                "message_id": 42,
                "date": 1,
                "chat": {"id": -123, "type": "group", "title": "test"},
                "from": {"id": 123, "is_bot": False, "first_name": "test"},
                "text": text,
                "entities": entities,
            },
        },
        None,
    )
    adapter = _load_telegram_adapter()(
        make_platform_config("telegram"), {}, asyncio.Queue()
    )
    adapter.client.username = "test_bot"

    result = await adapter.convert_message(update, _build_context())

    assert result.message_str == "/help \U0001f600  @alice "
    assert [part.qq for part in result.message if isinstance(part, Comp.At)] == [
        "test_bot",
        "alice",
        "test_bot",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("in_caption", [False, True], ids=["text", "photo-caption"])
@pytest.mark.parametrize(
    "name", ["ExampleBot", "examplebot", "EXAMPLEBOT", "eXaMpLeBoT", "OtherBot"]
)
async def test_telegram_self_mention_is_case_insensitive(in_caption, name):
    """Normalize self-mention IDs while preserving the original display name."""
    from telegram import Message

    adapter = _load_telegram_adapter()(
        make_platform_config("telegram"), {}, asyncio.Queue()
    )
    context = _build_context()
    context.bot.username = "ExampleBot"
    text = f"😀 @{name} hello"
    sdk_message = Message.de_json(
        {
            "message_id": 1,
            "date": 0,
            "chat": {"id": -100123, "type": "supergroup"},
            "caption" if in_caption else "text": text,
            "caption_entities" if in_caption else "entities": [
                {"type": "mention", "offset": 3, "length": len(name) + 1}
            ],
        },
        bot=None,
    )
    if in_caption:
        update = create_mock_update(
            message_text=None,
            chat_type="supergroup",
            photo=[create_mock_file()],
            caption=text,
            caption_entities=sdk_message.caption_entities,
        )
        update.message.parse_caption_entity = sdk_message.parse_caption_entity
    else:
        update = create_mock_update(
            message_text=text, chat_type="supergroup", entities=sdk_message.entities
        )
        update.message.parse_entity = sdk_message.parse_entity

    result = await adapter.convert_message(update, context)

    assert result is not None
    mentions = [part for part in result.message if isinstance(part, Comp.At)]
    assert len(mentions) == 1
    is_self = name != "OtherBot"
    assert mentions[0].qq == ("ExampleBot" if is_self else name)
    assert mentions[0].name == name
    assert (mentions[0].qq == result.self_id) is is_self
    assert result.message_str == (text if in_caption or not is_self else "😀  hello")


@pytest.mark.asyncio
async def test_telegram_partial_quote_uses_exact_quote_text():
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"),
        {},
        asyncio.Queue(),
    )
    reply_update = create_mock_update(
        message_text="prefix target suffix",
        message_id=42,
        user_id=1001,
        username="original_sender",
    )
    update = create_mock_update(
        message_text="What does this mean?",
        reply_to_message=reply_update.message,
        quote=MagicMock(text="target"),
    )

    result = await adapter.convert_message(update, _build_context())

    assert result is not None
    reply = result.message[0]
    assert isinstance(reply, Comp.Reply)
    assert reply.id == "42"
    assert reply.message_str == "target"
    assert reply.text == "target"
    assert reply.chain is not None
    assert len(reply.chain) == 1
    assert isinstance(reply.chain[0], Comp.Plain)
    assert reply.chain[0].text == "target"


@pytest.mark.asyncio
@pytest.mark.parametrize("quote_text", [None, ""])
async def test_telegram_reply_without_quote_text_uses_full_message(quote_text):
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"),
        {},
        asyncio.Queue(),
    )
    reply_update = create_mock_update(
        message_text="Use the complete replied message",
        message_id=43,
        user_id=1002,
        username="original_sender",
    )
    update = create_mock_update(
        message_text="Follow-up question",
        reply_to_message=reply_update.message,
        quote=MagicMock(text=quote_text) if quote_text is not None else None,
    )

    result = await adapter.convert_message(update, _build_context())

    assert result is not None
    reply = result.message[0]
    assert isinstance(reply, Comp.Reply)
    assert reply.message_str == "Use the complete replied message"
    assert reply.text == "Use the complete replied message"
    assert reply.chain is not None
    assert len(reply.chain) == 1
    assert isinstance(reply.chain[0], Comp.Plain)
    assert reply.chain[0].text == "Use the complete replied message"


@pytest.mark.asyncio
async def test_telegram_document_caption_populates_message_text_and_plain():
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"),
        {},
        asyncio.Queue(),
    )
    document = create_mock_file("https://api.telegram.org/file/test/report.md")
    document.file_name = "report.md"
    mention = MagicMock(type="mention", offset=0, length=6)
    update = create_mock_update(
        message_text=None,
        document=document,
        caption="@alice 请总结这份文档",
        caption_entities=[mention],
    )

    result = await adapter.convert_message(update, _build_context())

    assert result is not None
    assert result.message_str == "@alice 请总结这份文档"
    assert any(isinstance(component, Comp.File) for component in result.message)
    assert any(
        isinstance(component, Comp.Plain) and component.text == "@alice 请总结这份文档"
        for component in result.message
    )
    assert any(
        isinstance(component, Comp.At) and component.qq == "alice"
        for component in result.message
    )


@pytest.mark.asyncio
async def test_telegram_video_caption_populates_message_text_and_plain():
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"),
        {},
        asyncio.Queue(),
    )
    video = create_mock_file("https://api.telegram.org/file/test/lesson.mp4")
    video.file_name = "lesson.mp4"
    update = create_mock_update(
        message_text=None,
        video=video,
        caption="这段视频讲了什么",
    )

    result = await adapter.convert_message(update, _build_context())

    assert result is not None
    assert result.message_str == "这段视频讲了什么"
    assert any(isinstance(component, Comp.Video) for component in result.message)
    assert any(
        isinstance(component, Comp.Plain) and component.text == "这段视频讲了什么"
        for component in result.message
    )


@pytest.mark.asyncio
async def test_telegram_voice_message_creates_record_component(tmp_path):
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"),
        {},
        asyncio.Queue(),
    )
    voice = create_mock_file("https://api.telegram.org/file/test/voice.oga")
    update = create_mock_update(
        message_text=None,
        voice=voice,
    )
    wav_path = tmp_path / "voice.oga.wav"
    convert_message_globals = adapter.convert_message.__func__.__globals__

    with patch.dict(
        convert_message_globals,
        {
            "get_astrbot_temp_path": MagicMock(return_value=str(tmp_path)),
            "download_file": AsyncMock(),
            "convert_audio_to_wav": AsyncMock(return_value=str(wav_path)),
        },
    ):
        result = await adapter.convert_message(update, _build_context())

    assert result is not None
    assert len(result.message) == 1
    assert isinstance(result.message[0], Comp.Record)
    assert result.message[0].file == str(wav_path)
    assert result.message[0].path == str(wav_path)
    assert result.message[0].url == str(wav_path)


@pytest.mark.asyncio
async def test_telegram_audio_message_creates_record_component_and_caption(tmp_path):
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"),
        {},
        asyncio.Queue(),
    )
    audio = create_mock_file("https://api.telegram.org/file/test/song.mp3")
    update = create_mock_update(
        message_text=None,
        audio=audio,
        caption="听听这首歌",
    )
    wav_path = tmp_path / "song.wav"
    convert_message_globals = adapter.convert_message.__func__.__globals__

    with patch.dict(
        convert_message_globals,
        {
            "get_astrbot_temp_path": MagicMock(return_value=str(tmp_path)),
            "download_file": AsyncMock(),
            "convert_audio_to_wav": AsyncMock(return_value=str(wav_path)),
        },
    ):
        result = await adapter.convert_message(update, _build_context())

    assert result is not None
    assert isinstance(result.message[0], Comp.Record)
    assert result.message[0].path == str(wav_path)
    assert result.message_str == "听听这首歌"
    assert any(
        isinstance(component, Comp.Plain) and component.text == "听听这首歌"
        for component in result.message
    )


@pytest.mark.asyncio
async def test_telegram_video_note_creates_video_component():
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"),
        {},
        asyncio.Queue(),
    )
    video_note = create_mock_file("https://api.telegram.org/file/test/note.mp4")
    update = create_mock_update(message_text=None, video_note=video_note)

    result = await adapter.convert_message(update, _build_context())

    assert result is not None
    assert len(result.message) == 1
    assert isinstance(result.message[0], Comp.Video)
    assert result.message[0].file.endswith("note.mp4")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("is_animated", "is_video", "expected_url"),
    [
        (False, False, "https://api.telegram.org/file/test/sticker.webp"),
        (True, False, "https://api.telegram.org/file/test/thumb.webp"),
        (False, True, "https://api.telegram.org/file/test/thumb.webp"),
    ],
)
async def test_telegram_sticker_uses_thumbnail_for_non_bitmap_stickers(
    is_animated,
    is_video,
    expected_url,
):
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"),
        {},
        asyncio.Queue(),
    )
    sticker = create_mock_file("https://api.telegram.org/file/test/sticker.webp")
    sticker.is_animated = is_animated
    sticker.is_video = is_video
    sticker.thumbnail = create_mock_file("https://api.telegram.org/file/test/thumb.webp")
    sticker.emoji = ":)"
    update = create_mock_update(message_text=None, sticker=sticker)

    result = await adapter.convert_message(update, _build_context())

    assert result is not None
    images = [item for item in result.message if isinstance(item, Comp.Image)]
    assert len(images) == 1
    assert images[0].url == expected_url
    assert result.message_str == "Sticker: :)"


@pytest.mark.asyncio
async def test_telegram_final_segment_splits_long_markdown_messages():
    TelegramPlatformEvent = _load_telegram_platform_event()
    client = MagicMock()
    client.send_message = AsyncMock()
    event = TelegramPlatformEvent("msg", MagicMock(), MagicMock(), "session", client)

    delta = "A" * (TelegramPlatformEvent.MAX_MESSAGE_LENGTH + 32)
    payload = {"chat_id": "123456"}

    await event._send_final_segment(delta, payload)

    assert client.send_message.await_count == 2
    first_call = client.send_message.await_args_list[0].kwargs
    second_call = client.send_message.await_args_list[1].kwargs
    assert len(first_call["text"]) == TelegramPlatformEvent.MAX_MESSAGE_LENGTH
    assert len(second_call["text"]) == 32
    assert first_call["parse_mode"] == "MarkdownV2"
    assert second_call["parse_mode"] == "MarkdownV2"


@pytest.mark.asyncio
async def test_telegram_final_segment_splits_long_plaintext_when_markdown_fails():
    TelegramPlatformEvent = _load_telegram_platform_event()
    client = MagicMock()
    client.send_message = AsyncMock()
    event = TelegramPlatformEvent("msg", MagicMock(), MagicMock(), "session", client)

    delta = "B" * (TelegramPlatformEvent.MAX_MESSAGE_LENGTH + 18)
    payload = {"chat_id": "123456"}

    with patch(
        "astrbot.core.platform.sources.telegram.tg_event.telegramify_markdown.markdownify",
        side_effect=Exception("boom"),
    ):
        await event._send_final_segment(delta, payload)

    assert client.send_message.await_count == 2
    first_call = client.send_message.await_args_list[0].kwargs
    second_call = client.send_message.await_args_list[1].kwargs
    assert len(first_call["text"]) == TelegramPlatformEvent.MAX_MESSAGE_LENGTH
    assert len(second_call["text"]) == 18
    assert "parse_mode" not in first_call
    assert "parse_mode" not in second_call


@pytest.mark.asyncio
async def test_telegram_text_chunks_skip_blank_chunks():
    TelegramPlatformEvent = _load_telegram_platform_event()
    client = MagicMock()
    client.send_message = AsyncMock()
    body = "A" * (TelegramPlatformEvent.MAX_MESSAGE_LENGTH + 10)

    await TelegramPlatformEvent._send_text_chunks(
        client,
        "\n\n" + body,
        {"chat_id": "123456"},
    )

    sent = [call.kwargs["text"] for call in client.send_message.await_args_list]
    assert sent == [
        "A" * TelegramPlatformEvent.MAX_MESSAGE_LENGTH,
        "A" * 10,
    ]


@pytest.mark.asyncio
async def test_telegram_keeps_mention_on_whitespace_only_text():
    TelegramPlatformEvent = _load_telegram_platform_event()
    MessageChain = _load_telegram_module(
        "astrbot.core.platform.sources.telegram.tg_event"
    ).MessageChain
    client = MagicMock()
    client.send_message = AsyncMock()
    client.send_chat_action = AsyncMock()
    message = MessageChain([Comp.At(qq="123", name="alice"), Comp.Plain("  ")])

    await TelegramPlatformEvent.send_with_client(client, message, "123456")

    client.send_message.assert_awaited_once()
    assert client.send_message.await_args.kwargs["text"].strip() == "@alice"


@pytest.mark.asyncio
async def test_telegram_group_stream_splits_long_delta_before_sending():
    TelegramPlatformEvent = _load_telegram_platform_event()
    MessageChain = _load_telegram_module(
        "astrbot.core.platform.sources.telegram.tg_event"
    ).MessageChain
    client = MagicMock()
    client.send_message = AsyncMock(
        side_effect=[
            MagicMock(message_id=1),
            MagicMock(message_id=2),
            MagicMock(message_id=3),
        ]
    )
    client.edit_message_text = AsyncMock()
    event = TelegramPlatformEvent("msg", MagicMock(), MagicMock(), "session", client)
    event._ensure_typing = AsyncMock()
    text = "C" * (TelegramPlatformEvent.MAX_MESSAGE_LENGTH * 2 + 808)

    async def chunks():
        yield MessageChain().message(text)

    await event._send_streaming_edit(
        "123456",
        None,
        {"chat_id": "123456"},
        chunks(),
    )

    sent_lengths = [len(call.kwargs["text"]) for call in client.send_message.await_args_list]
    edited_lengths = [
        len(call.kwargs["text"]) for call in client.edit_message_text.await_args_list
    ]
    assert all(length <= TelegramPlatformEvent.MAX_MESSAGE_LENGTH for length in sent_lengths)
    assert all(length <= TelegramPlatformEvent.MAX_MESSAGE_LENGTH for length in edited_lengths)
    assert sum(sent_lengths) + sum(edited_lengths) >= len(text)


@pytest.mark.asyncio
async def test_telegram_group_stream_retries_rate_limited_message_edits():
    TelegramPlatformEvent = _load_telegram_platform_event()
    MessageChain = _load_telegram_module(
        "astrbot.core.platform.sources.telegram.tg_event"
    ).MessageChain
    client = MagicMock()
    client.send_message = AsyncMock(return_value=MagicMock(message_id=1))
    client.edit_message_text = AsyncMock(
        side_effect=[MockTelegramRetryAfter(0), None]
    )
    event = TelegramPlatformEvent("msg", MagicMock(), MagicMock(), "session", client)
    event._ensure_typing = AsyncMock()

    async def chunks():
        yield MessageChain().message("first")
        await asyncio.sleep(0.61)
        yield MessageChain().message(" update")

    await event._send_streaming_edit(
        "123456",
        None,
        {"chat_id": "123456"},
        chunks(),
    )

    assert client.edit_message_text.await_count == 2
    assert client.edit_message_text.await_args.kwargs["text"] == "first update"


@pytest.mark.asyncio
async def test_telegram_group_stream_does_not_crash_after_failed_initial_send():
    TelegramPlatformEvent = _load_telegram_platform_event()
    MessageChain = _load_telegram_module(
        "astrbot.core.platform.sources.telegram.tg_event"
    ).MessageChain
    client = MagicMock()
    client.send_message = AsyncMock(
        side_effect=MockTelegramNetworkError("connection dropped")
    )
    client.edit_message_text = AsyncMock()
    event = TelegramPlatformEvent("msg", MagicMock(), MagicMock(), "session", client)
    event._ensure_typing = AsyncMock()

    async def chunks():
        yield MessageChain().message("reply")

    await event._send_streaming_edit(
        "123456",
        None,
        {"chat_id": "123456"},
        chunks(),
    )

    client.send_message.assert_awaited_once()
    client.edit_message_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_telegram_polling_error_requests_rebuild_after_threshold():
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"),
        {},
        asyncio.Queue(),
    )
    adapter._loop = asyncio.get_running_loop()

    assert not adapter._polling_recovery_requested.is_set()

    for _ in range(adapter._polling_recovery_threshold):
        adapter._on_polling_error(MockTelegramNetworkError("proxy disconnected"))

    await asyncio.sleep(0)

    assert adapter._polling_recovery_requested.is_set()


@pytest.mark.asyncio
async def test_telegram_run_rebuilds_application_after_repeated_polling_errors():
    TelegramPlatformAdapter = _load_telegram_adapter()
    module_globals = TelegramPlatformAdapter.__init__.__globals__
    app_one = MockTelegramBuilder.create_application()
    app_one.updater.running = True
    app_two = MockTelegramBuilder.create_application()
    app_two.updater.running = True
    created_apps = [app_one, app_two]

    builder = MagicMock()
    builder.token.return_value = builder
    builder.base_url.return_value = builder
    builder.base_file_url.return_value = builder
    builder.build.side_effect = created_apps

    adapter = None

    def start_polling_side_effect(*args, **kwargs):
        nonlocal adapter
        error_callback = kwargs["error_callback"]
        assert adapter is not None

        async def _emit_errors():
            await asyncio.sleep(0)
            for _ in range(adapter._polling_recovery_threshold):
                error_callback(MockTelegramNetworkError("proxy disconnected"))

        asyncio.create_task(_emit_errors())
        return NoopAwaitable()

    app_one.updater.start_polling.side_effect = start_polling_side_effect

    async def second_start_polling(*args, **kwargs):
        assert adapter is not None
        adapter._terminating = True

    app_two.updater.start_polling.side_effect = second_start_polling

    with patch.dict(
        module_globals,
        {
            "ApplicationBuilder": MagicMock(return_value=builder),
            "AsyncIOScheduler": MagicMock(
                return_value=MockTelegramBuilder.create_scheduler()
            ),
        },
    ):
        adapter = TelegramPlatformAdapter(
            make_platform_config("telegram"),
            {},
            asyncio.Queue(),
        )
        await adapter.run()

    assert builder.build.call_count == 2
    app_one.updater.stop.assert_awaited()
    app_one.bot.delete_my_commands.assert_not_awaited()
    app_one.stop.assert_awaited()
    app_one.shutdown.assert_awaited()
    app_two.initialize.assert_awaited()
    app_two.start.assert_awaited()


@pytest.mark.asyncio
async def test_telegram_recreate_application_is_skipped_during_termination():
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"),
        {},
        asyncio.Queue(),
    )
    adapter._terminating = True
    adapter._polling_recovery_requested.set()

    await adapter._recreate_application()

    assert not adapter._polling_recovery_requested.is_set()


@pytest.mark.asyncio
async def test_telegram_run_rebuilds_fresh_application_after_recreate_init_failure():
    TelegramPlatformAdapter = _load_telegram_adapter()
    module_globals = TelegramPlatformAdapter.__init__.__globals__
    app_one = MockTelegramBuilder.create_application()
    app_one.updater.running = True
    app_two = MockTelegramBuilder.create_application()
    app_three = MockTelegramBuilder.create_application()
    app_three.updater.running = True
    created_apps = [app_one, app_two, app_three]

    builder = MagicMock()
    builder.token.return_value = builder
    builder.base_url.return_value = builder
    builder.base_file_url.return_value = builder
    builder.build.side_effect = created_apps

    adapter = None

    def first_start_polling(*args, **kwargs):
        nonlocal adapter
        error_callback = kwargs["error_callback"]
        assert adapter is not None

        async def _emit_errors():
            await asyncio.sleep(0)
            for _ in range(adapter._polling_recovery_threshold):
                error_callback(MockTelegramNetworkError("proxy disconnected"))

        asyncio.create_task(_emit_errors())
        return NoopAwaitable()

    app_one.updater.start_polling.side_effect = first_start_polling
    app_two.initialize.side_effect = TimeoutError("init timeout")

    async def final_start_polling(*args, **kwargs):
        assert adapter is not None
        adapter._terminating = True

    app_three.updater.start_polling.side_effect = final_start_polling

    with patch.dict(
        module_globals,
        {
            "ApplicationBuilder": MagicMock(return_value=builder),
            "AsyncIOScheduler": MagicMock(
                return_value=MockTelegramBuilder.create_scheduler()
            ),
        },
    ):
        adapter = TelegramPlatformAdapter(
            make_platform_config(
                "telegram",
                telegram_polling_restart_delay=0.1,
            ),
            {},
            asyncio.Queue(),
        )
        await adapter.run()

    assert builder.build.call_count == 3
    app_two.stop.assert_awaited()
    app_two.shutdown.assert_awaited()
    app_three.initialize.assert_awaited()
    app_three.start.assert_awaited()
