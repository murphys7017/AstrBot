import asyncio

import pytest

from astrbot.core.platform.sources.webchat.webchat_queue_mgr import WebChatQueueMgr


@pytest.mark.asyncio
async def test_removed_back_queue_unblocks_pending_reader():
    queue_mgr = WebChatQueueMgr()
    back_queue = queue_mgr.get_or_create_back_queue("request-1", "conversation-1")
    reader = asyncio.create_task(queue_mgr.get_back_queue(back_queue))
    await asyncio.sleep(0)
    assert not reader.done()

    queue_mgr.remove_back_queue("request-1")

    assert await asyncio.wait_for(reader, timeout=1) == (False, None)


@pytest.mark.asyncio
async def test_removed_back_queue_unblocks_pending_writer():
    queue_mgr = WebChatQueueMgr(back_queue_maxsize=1)
    back_queue = queue_mgr.get_or_create_back_queue("request-1", "conversation-1")
    back_queue.put_nowait("queued")
    writer = asyncio.create_task(queue_mgr.put_back_queue(back_queue, "late"))
    await asyncio.sleep(0)
    assert not writer.done()

    queue_mgr.remove_back_queue("request-1")

    assert await asyncio.wait_for(writer, timeout=1) is False


@pytest.mark.asyncio
async def test_deleted_back_queue_does_not_drain_queued_items():
    queue_mgr = WebChatQueueMgr()
    back_queue = queue_mgr.get_or_create_back_queue("request-1", "conversation-1")
    back_queue.put_nowait({"type": "plain", "data": "stale"})

    queue_mgr.remove_queues("conversation-1")

    assert await queue_mgr.get_back_queue(back_queue) == (False, None)
    assert back_queue.qsize() == 1
    assert queue_mgr.is_back_queue_deleted(back_queue)


@pytest.mark.asyncio
async def test_listener_failure_emits_error_and_end_frames():
    queue_mgr = WebChatQueueMgr()
    input_queue = queue_mgr.get_or_create_queue("conversation-1")
    back_queue = queue_mgr.get_or_create_back_queue("request-1", "conversation-1")

    async def fail_listener(_data):
        raise RuntimeError("preprocessing failed")

    queue_mgr.set_listener(fail_listener)
    await input_queue.put(("user-1", "conversation-1", {"message_id": "request-1"}))

    error_ok, error = await asyncio.wait_for(
        queue_mgr.get_back_queue(back_queue),
        timeout=1,
    )
    end_ok, end = await asyncio.wait_for(
        queue_mgr.get_back_queue(back_queue),
        timeout=1,
    )
    await queue_mgr.clear_listener()

    assert error_ok and error["type"] == "error"
    assert end_ok and end["type"] == "end"


@pytest.mark.asyncio
async def test_listener_restarts_after_clear():
    queue_mgr = WebChatQueueMgr()
    input_queue = queue_mgr.get_or_create_queue("conversation-1")
    received = asyncio.Event()

    async def listener(_data):
        received.set()

    queue_mgr.set_listener(listener)
    await queue_mgr.clear_listener()
    queue_mgr.set_listener(listener)
    await input_queue.put(("user-1", "conversation-1", {"message_id": "request-1"}))

    await asyncio.wait_for(received.wait(), timeout=1)
    await queue_mgr.clear_listener()
