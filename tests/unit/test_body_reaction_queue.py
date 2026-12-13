import asyncio

import pytest

from astrbot.core.interaction.body_reaction_queue import BodyReactionQueue
from astrbot.core.interaction.reply_ready import (
    BodyReactionDeliveryTarget,
    BodyReactionRequest,
    ReplyReadyContext,
)


def _request(source: str, turn_id: str) -> BodyReactionRequest:
    return BodyReactionRequest(
        reply_context=ReplyReadyContext(
            source_umo=source,
            source_turn_id=turn_id,
            persona_id="default",
            sender_id="user",
            sender_name="User",
            user_text="hello",
            assistant_text="hi",
            recent_context=(),
            recent_context_includes_current_user=False,
            recent_context_includes_assistant_reply=False,
            reply_ready_at=1.0,
            source_kind="core_reply",
        ),
        delivery_target=BodyReactionDeliveryTarget(
            platform_id="desktop",
            session_id="client",
        ),
    )


def test_queue_rejects_requests_until_a_handler_is_bound() -> None:
    queue = BodyReactionQueue()

    assert not queue.enqueue(_request("qq:FriendMessage:1", "turn-1"))
    assert queue.pending_count == 0


@pytest.mark.asyncio
async def test_queue_deduplicates_turns_and_drops_when_full() -> None:
    release = asyncio.Event()
    started = asyncio.Event()

    async def handler(_request: BodyReactionRequest) -> None:
        started.set()
        await release.wait()

    queue = BodyReactionQueue(max_pending=1)
    queue.bind_handler(handler)
    first = _request("qq:FriendMessage:1", "turn-1")

    assert queue.enqueue(first)
    assert not queue.enqueue(first)
    assert not queue.enqueue(_request("qq:FriendMessage:2", "turn-2"))
    assert queue.pending_count == 1

    await started.wait()
    assert not queue.enqueue(first)
    await queue.shutdown()


@pytest.mark.asyncio
async def test_queue_full_rejection_does_not_dedupe_unaccepted_turn() -> None:
    release_first = asyncio.Event()
    first_started = asyncio.Event()
    delivered: list[str] = []

    async def handler(request: BodyReactionRequest) -> None:
        turn_id = request.reply_context.source_turn_id
        delivered.append(turn_id)
        if turn_id == "turn-1":
            first_started.set()
            await release_first.wait()

    queue = BodyReactionQueue(max_pending=1)
    queue.bind_handler(handler)
    source = "qq:FriendMessage:1"
    assert queue.enqueue(_request(source, "turn-1"))
    await first_started.wait()
    assert queue.enqueue(_request(source, "turn-2"))
    assert not queue.enqueue(_request(source, "turn-3"))

    release_first.set()
    for _ in range(3):
        await asyncio.sleep(0)

    assert delivered == ["turn-1", "turn-2"]
    assert queue.enqueue(_request(source, "turn-3"))
    await queue.shutdown()


@pytest.mark.asyncio
async def test_queue_expires_old_requests_before_admission() -> None:
    now = [0.0]
    delivered: list[str] = []

    async def handler(request: BodyReactionRequest) -> None:
        delivered.append(request.reply_context.source_turn_id)

    queue = BodyReactionQueue(
        max_pending=1,
        max_age_seconds=5,
        clock=lambda: now[0],
    )
    queue.bind_handler(handler)
    assert queue.enqueue(_request("qq:FriendMessage:1", "turn-1"))
    now[0] = 6.0
    assert queue.enqueue(_request("qq:FriendMessage:1", "turn-2"))

    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert delivered == ["turn-2"]
    await queue.shutdown()


@pytest.mark.asyncio
async def test_queue_serializes_per_source_without_blocking_other_sources() -> None:
    first_source_started = asyncio.Event()
    release_first_source = asyncio.Event()
    other_source_finished = asyncio.Event()
    second_source_started = asyncio.Event()

    async def handler(request: BodyReactionRequest) -> None:
        context = request.reply_context
        if context.source_umo.endswith(":1") and context.source_turn_id == "turn-1":
            first_source_started.set()
            await release_first_source.wait()
        elif context.source_umo.endswith(":1"):
            second_source_started.set()
        else:
            other_source_finished.set()

    queue = BodyReactionQueue()
    queue.bind_handler(handler)
    assert queue.enqueue(_request("qq:FriendMessage:1", "turn-1"))
    assert queue.enqueue(_request("qq:FriendMessage:1", "turn-2"))
    assert queue.enqueue(_request("qq:FriendMessage:2", "turn-3"))

    await first_source_started.wait()
    await other_source_finished.wait()
    assert not second_source_started.is_set()
    release_first_source.set()
    await second_source_started.wait()
    await queue.shutdown()


@pytest.mark.asyncio
async def test_queue_bounds_concurrent_sources() -> None:
    release = asyncio.Event()
    first_workers_started = asyncio.Event()
    third_worker_started = asyncio.Event()
    active_workers = 0
    maximum_active_workers = 0
    started_count = 0

    async def handler(_request: BodyReactionRequest) -> None:
        nonlocal active_workers, maximum_active_workers, started_count
        active_workers += 1
        started_count += 1
        maximum_active_workers = max(maximum_active_workers, active_workers)
        if started_count == 2:
            first_workers_started.set()
        elif started_count == 3:
            third_worker_started.set()
        await release.wait()
        active_workers -= 1

    queue = BodyReactionQueue(max_concurrent_sources=2)
    queue.bind_handler(handler)
    assert queue.enqueue(_request("qq:FriendMessage:1", "turn-1"))
    assert queue.enqueue(_request("qq:FriendMessage:2", "turn-2"))
    assert queue.enqueue(_request("qq:FriendMessage:3", "turn-3"))

    await first_workers_started.wait()
    assert not third_worker_started.is_set()
    assert queue.pending_count == 1

    release.set()
    await third_worker_started.wait()
    await queue.shutdown()

    assert maximum_active_workers == 2


@pytest.mark.asyncio
async def test_queue_restarts_source_worker_after_handler_cancellation() -> None:
    first_started = asyncio.Event()
    second_finished = asyncio.Event()

    async def handler(request: BodyReactionRequest) -> None:
        if request.reply_context.source_turn_id == "turn-1":
            first_started.set()
            raise asyncio.CancelledError
        else:
            second_finished.set()

    queue = BodyReactionQueue()
    queue.bind_handler(handler)
    source = "qq:FriendMessage:1"
    assert queue.enqueue(_request(source, "turn-1"))
    assert queue.enqueue(_request(source, "turn-2"))

    await first_started.wait()
    await second_finished.wait()
    await queue.shutdown()
