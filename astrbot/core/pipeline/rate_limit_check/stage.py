import asyncio
from collections import Counter, defaultdict, deque
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from time import monotonic

from astrbot.core import logger
from astrbot.core.config.astrbot_config import RateLimitStrategy
from astrbot.core.platform.astr_message_event import AstrMessageEvent

from ..context import PipelineContext
from ..runtime_config import get_pipeline_turn_runtime_config
from ..stage import Stage, register_stage


@register_stage
class RateLimitStage(Stage):
    """检查是否需要限制消息发送的限流器。

    使用 Fixed Window 算法。
    如果触发限流，将 stall 流水线，直到下一个时间窗口来临时自动唤醒。
    """

    def __init__(self) -> None:
        # 存储每个会话的请求时间队列
        self.event_timestamps: defaultdict[str, deque[float]] = defaultdict(deque)
        # 为每个会话设置一个锁，避免并发冲突
        self.locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._in_flight: Counter[str] = Counter()
        self._next_cleanup: float | None = None
        self.ctx: PipelineContext | None = None

    async def initialize(self, ctx: PipelineContext) -> None:
        """Store dependencies; rate-limit policy is read from each turn snapshot."""
        self.ctx = ctx

    async def process(
        self,
        event: AstrMessageEvent,
    ) -> None | AsyncGenerator[None, None]:
        """检查并处理限流逻辑。如果触发限流，流水线会 stall 并在窗口期后自动恢复。

        Args:
            event (AstrMessageEvent): 当前消息事件。
            ctx (PipelineContext): 流水线上下文。

        Returns:
            MessageEventResult: 继续或停止事件处理的结果。

        """
        if self.ctx is None:
            raise RuntimeError("RateLimitStage has not been initialized")
        runtime_config = get_pipeline_turn_runtime_config(
            event,
            self.ctx.astrbot_config,
        )
        platform_settings = runtime_config.get("platform_settings", {})
        rate_limit = platform_settings.get("rate_limit", {})
        rate_limit_count = int(rate_limit.get("count", 0))
        if rate_limit_count <= 0:
            return

        rate_limit_time = float(rate_limit.get("time", 0))
        rl_strategy = rate_limit.get("strategy", RateLimitStrategy.STALL.value)
        umo = event.unified_msg_origin

        async with self._session_window(umo, rate_limit_time) as timestamps:
            # 检查并处理限流，可能需要多次检查直到满足条件
            while True:
                now = monotonic()
                self._remove_expired_timestamps(timestamps, now, rate_limit_time)

                if rate_limit_count <= 0:
                    break
                if len(timestamps) < rate_limit_count:
                    timestamps.append(now)
                    break
                next_window_time = timestamps[0] + rate_limit_time
                stall_duration = next_window_time - now + 0.3

                match rl_strategy:
                    case RateLimitStrategy.STALL.value:
                        logger.info(
                            f"会话 {umo} 被限流。根据限流策略，此会话处理将被暂停 {stall_duration:.2f} 秒。",
                        )
                        await asyncio.sleep(stall_duration)
                    case RateLimitStrategy.DISCARD.value:
                        logger.info(
                            f"会话 {umo} 被限流。根据限流策略，此请求已被丢弃，直到限额于 {stall_duration:.2f} 秒后重置。",
                        )
                        return event.stop_event()

    @asynccontextmanager
    async def _session_window(
        self,
        umo: str,
        rate_limit_time: float,
    ) -> AsyncIterator[deque[float]]:
        """Reclaim idle session state without splitting active lock handoffs."""
        now = monotonic()
        if self._next_cleanup is None or now >= self._next_cleanup:
            self._next_cleanup = now + rate_limit_time
            cutoff = now - rate_limit_time
            expired = [
                key
                for key, timestamps in self.event_timestamps.items()
                if key not in self._in_flight
                and (not timestamps or timestamps[-1] < cutoff)
            ]
            for key in expired:
                del self.event_timestamps[key]
                self.locks.pop(key, None)

        self._in_flight[umo] += 1
        try:
            async with self.locks[umo]:
                yield self.event_timestamps[umo]
        finally:
            self._in_flight[umo] -= 1
            if not self._in_flight[umo]:
                del self._in_flight[umo]

    def _remove_expired_timestamps(
        self,
        timestamps: deque[float],
        now: float,
        rate_limit_time: float,
    ) -> None:
        """移除时间窗口外的时间戳。

        Args:
            timestamps (Deque[datetime]): 当前会话的时间戳队列。
            now (datetime): 当前时间，用于计算过期时间。

        """
        expiry_threshold = now - rate_limit_time
        while timestamps and timestamps[0] < expiry_threshold:
            timestamps.popleft()
