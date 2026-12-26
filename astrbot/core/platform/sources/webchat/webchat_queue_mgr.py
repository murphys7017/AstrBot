import asyncio
from collections.abc import Awaitable, Callable
from weakref import WeakKeyDictionary, WeakSet

from astrbot import logger

_LISTENER_CLOSE_TIMEOUT = 2.0


class WebChatQueueMgr:
    def __init__(self, queue_maxsize: int = 128, back_queue_maxsize: int = 512) -> None:
        self.queues: dict[str, asyncio.Queue] = {}
        """Conversation ID to asyncio.Queue mapping"""
        self.back_queues: dict[str, asyncio.Queue] = {}
        """Request ID to asyncio.Queue mapping for responses"""
        self._back_queue_close_events: WeakKeyDictionary[
            asyncio.Queue, asyncio.Event
        ] = WeakKeyDictionary()
        self._deleted_back_queues: WeakSet[asyncio.Queue] = WeakSet()
        self._conversation_back_requests: dict[str, set[str]] = {}
        self._request_conversation: dict[str, str] = {}
        self._queue_close_events: dict[str, asyncio.Event] = {}
        self._listener_tasks: dict[str, asyncio.Task] = {}
        self._listener_callback: Callable[[tuple], Awaitable[None]] | None = None
        self.queue_maxsize = queue_maxsize
        self.back_queue_maxsize = back_queue_maxsize

    def get_or_create_queue(self, conversation_id: str) -> asyncio.Queue:
        """Get or create a queue for the given conversation ID"""
        if conversation_id not in self.queues:
            self.queues[conversation_id] = asyncio.Queue(maxsize=self.queue_maxsize)
            self._queue_close_events[conversation_id] = asyncio.Event()
            self._start_listener_if_needed(conversation_id)
        return self.queues[conversation_id]

    def get_or_create_back_queue(
        self,
        request_id: str,
        conversation_id: str | None = None,
    ) -> asyncio.Queue:
        """Get or create a back queue for the given request ID"""
        if request_id not in self.back_queues:
            queue = asyncio.Queue(maxsize=self.back_queue_maxsize)
            self.back_queues[request_id] = queue
            self._back_queue_close_events[queue] = asyncio.Event()
        if conversation_id:
            self._request_conversation[request_id] = conversation_id
            if conversation_id not in self._conversation_back_requests:
                self._conversation_back_requests[conversation_id] = set()
            self._conversation_back_requests[conversation_id].add(request_id)
        return self.back_queues[request_id]

    def get_existing_back_queue(self, request_id: str) -> asyncio.Queue | None:
        """Return an active response queue without creating a replacement."""
        return self.back_queues.get(request_id)

    async def get_back_queue(
        self,
        queue: asyncio.Queue,
        *,
        timeout: float | None = None,
    ) -> tuple[bool, object | None]:
        """Get the next item, or report that this exact queue was closed."""
        close_event = self._back_queue_close_events.get(queue)
        if close_event is None:
            if timeout is None:
                return True, await queue.get()
            try:
                return True, await asyncio.wait_for(queue.get(), timeout=timeout)
            except asyncio.TimeoutError:
                return True, None

        if close_event.is_set():
            return False, None
        try:
            return True, queue.get_nowait()
        except asyncio.QueueEmpty:
            pass

        get_task = asyncio.create_task(queue.get())
        close_task = asyncio.create_task(close_event.wait())
        try:
            done, _ = await asyncio.wait(
                {get_task, close_task},
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if close_task in done or close_event.is_set():
                return False, None
            if get_task in done:
                return True, get_task.result()
            return True, None
        finally:
            for task in (get_task, close_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(get_task, close_task, return_exceptions=True)

    async def put_back_queue(
        self,
        queue: asyncio.Queue,
        item: object,
        *,
        best_effort: bool = False,
    ) -> bool:
        """Put an item unless this response queue has been closed."""
        close_event = self._back_queue_close_events.get(queue)
        if close_event is None:
            if best_effort:
                try:
                    queue.put_nowait(item)
                    return True
                except asyncio.QueueFull:
                    return False
            await queue.put(item)
            return True
        if close_event.is_set():
            return False
        if best_effort:
            try:
                queue.put_nowait(item)
                return True
            except asyncio.QueueFull:
                return False

        put_task = asyncio.create_task(queue.put(item))
        close_task = asyncio.create_task(close_event.wait())
        try:
            done, _ = await asyncio.wait(
                {put_task, close_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            return put_task in done and not close_event.is_set()
        finally:
            for task in (put_task, close_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(put_task, close_task, return_exceptions=True)

    def is_back_queue_deleted(self, queue: asyncio.Queue) -> bool:
        """Return whether a response queue was closed by conversation deletion."""
        return queue in self._deleted_back_queues

    def is_back_queue_closed(self, queue: asyncio.Queue) -> bool:
        """Return whether a response queue has been removed."""
        close_event = self._back_queue_close_events.get(queue)
        return close_event is not None and close_event.is_set()

    def remove_back_queue(self, request_id: str):
        """Remove back queue for the given request ID"""
        queue = self.back_queues.pop(request_id, None)
        if queue is not None:
            close_event = self._back_queue_close_events.get(queue)
            if close_event is not None:
                close_event.set()
        conversation_id = self._request_conversation.pop(request_id, None)
        if conversation_id:
            request_ids = self._conversation_back_requests.get(conversation_id)
            if request_ids is not None:
                request_ids.discard(request_id)
                if not request_ids:
                    self._conversation_back_requests.pop(conversation_id, None)

    def remove_queues(self, conversation_id: str) -> None:
        """Remove queues for the given conversation ID"""
        for request_id in list(
            self._conversation_back_requests.get(conversation_id, set())
        ):
            queue = self.back_queues.get(request_id)
            if queue is not None:
                self._deleted_back_queues.add(queue)
            self.remove_back_queue(request_id)
        self._conversation_back_requests.pop(conversation_id, None)
        self.remove_queue(conversation_id)

    def remove_queue(self, conversation_id: str):
        """Remove input queue and listener for the given conversation ID"""
        self.queues.pop(conversation_id, None)

        close_event = self._queue_close_events.pop(conversation_id, None)
        if close_event is not None:
            close_event.set()

        task = self._listener_tasks.pop(conversation_id, None)
        if task is not None:
            task.cancel()

    def list_back_request_ids(self, conversation_id: str) -> list[str]:
        """List active back-queue request IDs for a conversation."""
        return list(self._conversation_back_requests.get(conversation_id, set()))

    def has_queue(self, conversation_id: str) -> bool:
        """Check if a queue exists for the given conversation ID"""
        return conversation_id in self.queues

    def set_listener(
        self,
        callback: Callable[[tuple], Awaitable[None]],
    ):
        self._listener_callback = callback
        for conversation_id in list(self.queues.keys()):
            self._start_listener_if_needed(conversation_id)

    async def clear_listener(self) -> None:
        self._listener_callback = None
        for close_event in list(self._queue_close_events.values()):
            close_event.set()
        self._queue_close_events.clear()

        listener_items = list(self._listener_tasks.items())
        for conversation_id, task in listener_items:
            if self._listener_tasks.get(conversation_id) is task:
                self._listener_tasks.pop(conversation_id, None)
            task.cancel()
        if listener_items:
            await asyncio.gather(
                *(task for _, task in listener_items),
                return_exceptions=True,
            )

    def _start_listener_if_needed(self, conversation_id: str):
        if self._listener_callback is None:
            return
        if conversation_id in self._listener_tasks:
            task = self._listener_tasks[conversation_id]
            if not task.done():
                return
        queue = self.queues.get(conversation_id)
        close_event = self._queue_close_events.get(conversation_id)
        if queue is None:
            return
        if close_event is None or close_event.is_set():
            close_event = asyncio.Event()
            self._queue_close_events[conversation_id] = close_event
        task = asyncio.create_task(
            self._listen_to_queue(conversation_id, queue, close_event),
            name=f"webchat_listener_{conversation_id}",
        )
        self._listener_tasks[conversation_id] = task

        def cleanup_listener(done_task: asyncio.Task) -> None:
            if self._listener_tasks.get(conversation_id) is done_task:
                self._listener_tasks.pop(conversation_id, None)

        task.add_done_callback(cleanup_listener)
        logger.debug(f"Started listener for conversation: {conversation_id}")

    async def _listen_to_queue(
        self,
        conversation_id: str,
        queue: asyncio.Queue,
        close_event: asyncio.Event,
    ):
        while not close_event.is_set():
            get_task = asyncio.create_task(queue.get())
            close_task = asyncio.create_task(close_event.wait())
            data = None
            delivered = False
            try:
                done, pending = await asyncio.wait(
                    {get_task, close_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in pending:
                    task.cancel()
                if get_task in done and not get_task.cancelled():
                    data = get_task.result()
                if close_task in done and data is None:
                    break
                if data is None:
                    continue
                callback = self._listener_callback
                if callback is None:
                    continue
                try:
                    await callback(data)
                    delivered = True
                except Exception as exc:
                    logger.exception(
                        "WebChat preprocessing failed for %s", conversation_id
                    )
                    payload = data[2] if len(data) > 2 else None
                    request_id = (
                        payload.get("message_id") if isinstance(payload, dict) else None
                    )
                    if (
                        not request_id
                        or (back_queue := self.back_queues.get(request_id)) is None
                    ):
                        continue
                    code = "messageProcessingFailed"
                    message = "Message processing failed. Check the AstrBot logs and try again."
                    if str(exc) == "ffmpeg not found":
                        code = "ffmpegNotFound"
                        message = (
                            "Audio processing failed: install FFmpeg and ensure it "
                            "is in PATH."
                        )
                    try:
                        async with asyncio.timeout(_LISTENER_CLOSE_TIMEOUT):
                            await self.put_back_queue(
                                back_queue,
                                {
                                    "type": "error",
                                    "data": {"code": code, "message": message},
                                    "streaming": False,
                                    "message_id": request_id,
                                },
                            )
                    except Exception:
                        logger.exception(
                            "Failed to send WebChat preprocessing error frame."
                        )
            except asyncio.CancelledError:
                break
            finally:
                try:
                    for task in (get_task, close_task):
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(
                        get_task,
                        close_task,
                        return_exceptions=True,
                    )
                finally:
                    if (
                        data is None
                        and get_task.done()
                        and not get_task.cancelled()
                        and get_task.exception() is None
                    ):
                        data = get_task.result()
                    if data is not None and not delivered:
                        payload = data[2] if len(data) > 2 else None
                        request_id = (
                            payload.get("message_id")
                            if isinstance(payload, dict)
                            else None
                        )
                        if request_id:
                            back_queue = self.back_queues.get(request_id)
                            if back_queue is not None:
                                try:
                                    async with asyncio.timeout(_LISTENER_CLOSE_TIMEOUT):
                                        await self.put_back_queue(
                                            back_queue,
                                            {
                                                "type": "end",
                                                "data": "",
                                                "streaming": False,
                                                "message_id": request_id,
                                            },
                                        )
                                except Exception:
                                    logger.exception(
                                        "Failed to send WebChat closing frame."
                                    )


webchat_queue_mgr = WebChatQueueMgr()
