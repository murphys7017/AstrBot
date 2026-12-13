from __future__ import annotations

import asyncio
import time
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from astrbot import logger

from .reply_ready import BodyReactionRequest

DEFAULT_MAX_PENDING_BODY_REACTIONS = 64
DEFAULT_MAX_CONCURRENT_BODY_REACTIONS = 8
DEFAULT_BODY_REACTION_MAX_AGE_SECONDS = 60.0
BODY_REACTION_DEDUPE_TTL_SECONDS = 10 * 60.0
MAX_SEEN_BODY_REACTION_TURNS = 2048

BodyReactionHandler = Callable[[BodyReactionRequest], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class _QueuedBodyReaction:
    request: BodyReactionRequest
    queued_at: float


class BodyReactionQueue:
    """Bounded Personal-owned queue with FIFO processing per source session."""

    def __init__(
        self,
        *,
        max_pending: int = DEFAULT_MAX_PENDING_BODY_REACTIONS,
        max_concurrent_sources: int = DEFAULT_MAX_CONCURRENT_BODY_REACTIONS,
        max_age_seconds: float = DEFAULT_BODY_REACTION_MAX_AGE_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if max_pending <= 0:
            raise ValueError("max_pending must be positive")
        if max_concurrent_sources <= 0:
            raise ValueError("max_concurrent_sources must be positive")
        if max_age_seconds <= 0:
            raise ValueError("max_age_seconds must be positive")
        self._max_pending = max_pending
        self._max_concurrent_sources = max_concurrent_sources
        self._max_age_seconds = max_age_seconds
        self._clock = clock
        self._pending_by_source: dict[str, deque[_QueuedBodyReaction]] = {}
        self._pending_count = 0
        self._seen_turns: OrderedDict[tuple[str, str], float] = OrderedDict()
        self._source_events: dict[str, asyncio.Event] = {}
        self._workers: dict[str, asyncio.Task[None]] = {}
        self._handler: BodyReactionHandler | None = None
        self._accepting = True

    @property
    def pending_count(self) -> int:
        return self._pending_count

    def bind_handler(self, handler: BodyReactionHandler) -> None:
        if not callable(handler):
            raise TypeError("handler must be callable")
        if self._handler is not None and self._handler != handler:
            raise RuntimeError("A body reaction handler is already bound")
        self._handler = handler
        self._start_waiting_workers()

    def enqueue(self, request: BodyReactionRequest) -> bool:
        if not self._accepting:
            return False
        if not isinstance(request, BodyReactionRequest):
            raise TypeError("request must be a BodyReactionRequest")
        if self._handler is None:
            logger.debug(
                "Personal body reaction skipped: reason=processor_unavailable "
                "source=%s turn_id=%s",
                request.reply_context.source_umo,
                request.reply_context.source_turn_id,
            )
            return False

        context = request.reply_context
        source_umo = context.source_umo.strip()
        source_turn_id = context.source_turn_id.strip()
        if (
            not source_umo
            or not source_turn_id
            or not request.delivery_target.platform_id.strip()
            or not request.delivery_target.session_id.strip()
        ):
            return False

        now = self._clock()
        self._discard_expired(now)
        self._discard_expired_seen_turns(now)
        dedupe_key = (source_umo, source_turn_id)
        if dedupe_key in self._seen_turns:
            return False

        if self._pending_count >= self._max_pending:
            logger.info(
                "Personal body reaction dropped: reason=queue_full source=%s "
                "turn_id=%s",
                source_umo,
                source_turn_id,
            )
            return False

        self._remember_turn(dedupe_key, now)
        source_queue = self._pending_by_source.setdefault(source_umo, deque())
        source_queue.append(_QueuedBodyReaction(request, now))
        self._pending_count += 1
        self._start_waiting_workers()
        return True

    async def shutdown(self) -> None:
        if not self._accepting:
            return
        self._accepting = False
        for event in self._source_events.values():
            event.set()
        workers = tuple(self._workers.values())
        for worker in workers:
            worker.cancel()
        if workers:
            await asyncio.gather(*workers, return_exceptions=True)
        self._pending_by_source.clear()
        self._source_events.clear()
        self._workers.clear()
        self._seen_turns.clear()
        self._pending_count = 0

    def _ensure_worker(self, source_umo: str) -> None:
        worker = self._workers.get(source_umo)
        if worker is not None and not worker.done():
            self._source_events[source_umo].set()
            return
        if (
            self._handler is None
            or not self._accepting
            or len(self._workers) >= self._max_concurrent_sources
        ):
            return
        event = self._source_events.setdefault(source_umo, asyncio.Event())
        event.set()
        self._workers[source_umo] = asyncio.create_task(
            self._run_source(source_umo),
            name=f"personal_body_reaction_{hash(source_umo) & 0xFFFF:04x}",
        )

    def _start_waiting_workers(self) -> None:
        if self._handler is None or not self._accepting:
            return
        for source_umo in tuple(self._pending_by_source):
            if len(self._workers) >= self._max_concurrent_sources:
                return
            self._ensure_worker(source_umo)

    async def _run_source(self, source_umo: str) -> None:
        worker = asyncio.current_task()
        event = self._source_events[source_umo]
        try:
            while self._accepting:
                await event.wait()
                event.clear()
                while self._accepting:
                    queued = self._pop_next(source_umo)
                    if queued is None:
                        return
                    if self._is_expired(queued, self._clock()):
                        self._log_expired(queued.request)
                        continue
                    handler = self._handler
                    if handler is None:
                        break
                    try:
                        await handler(queued.request)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        logger.exception(
                            "Personal body reaction processing failed: source=%s "
                            "turn_id=%s",
                            source_umo,
                            queued.request.reply_context.source_turn_id,
                        )
        finally:
            if self._workers.get(source_umo) is worker:
                self._workers.pop(source_umo, None)
            if self._pending_by_source.get(source_umo) and self._accepting:
                self._ensure_worker(source_umo)
            else:
                self._pending_by_source.pop(source_umo, None)
                self._source_events.pop(source_umo, None)
            self._start_waiting_workers()

    def _pop_next(self, source_umo: str) -> _QueuedBodyReaction | None:
        source_queue = self._pending_by_source.get(source_umo)
        if not source_queue:
            return None
        queued = source_queue.popleft()
        self._pending_count -= 1
        if not source_queue:
            self._pending_by_source.pop(source_umo, None)
        return queued

    def _discard_expired(self, now: float) -> None:
        expired_count = 0
        for source_umo, source_queue in tuple(self._pending_by_source.items()):
            retained = deque(
                queued
                for queued in source_queue
                if not self._is_expired(queued, now)
            )
            expired_count += len(source_queue) - len(retained)
            if retained:
                self._pending_by_source[source_umo] = retained
            else:
                self._pending_by_source.pop(source_umo, None)
                event = self._source_events.get(source_umo)
                if event is not None:
                    event.set()
        if expired_count:
            self._pending_count -= expired_count
            logger.info(
                "Personal body reaction requests expired: count=%s",
                expired_count,
            )

    def _discard_expired_seen_turns(self, now: float) -> None:
        while self._seen_turns:
            _, expires_at = next(iter(self._seen_turns.items()))
            if expires_at > now:
                break
            self._seen_turns.popitem(last=False)

    def _remember_turn(self, dedupe_key: tuple[str, str], now: float) -> None:
        self._seen_turns[dedupe_key] = now + BODY_REACTION_DEDUPE_TTL_SECONDS
        while len(self._seen_turns) > MAX_SEEN_BODY_REACTION_TURNS:
            self._seen_turns.popitem(last=False)

    def _is_expired(self, queued: _QueuedBodyReaction, now: float) -> bool:
        return now - queued.queued_at >= self._max_age_seconds

    @staticmethod
    def _log_expired(request: BodyReactionRequest) -> None:
        logger.info(
            "Personal body reaction dropped: reason=expired source=%s turn_id=%s",
            request.reply_context.source_umo,
            request.reply_context.source_turn_id,
        )


__all__ = [
    "BodyReactionHandler",
    "BodyReactionQueue",
    "DEFAULT_BODY_REACTION_MAX_AGE_SECONDS",
    "DEFAULT_MAX_CONCURRENT_BODY_REACTIONS",
    "DEFAULT_MAX_PENDING_BODY_REACTIONS",
]
