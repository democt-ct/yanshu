"""来源级跨请求节流：限制同一外部来源的请求节奏，主动避开上游限流。"""

import asyncio
import logging
import time

from app.config import get_settings

logger = logging.getLogger(__name__)

# Semantic Scholar 相关的来源名（含大小写/下划线变体）统一收紧。
_SEMANTIC_SCHOLAR_KEYS = {"semantic scholar", "semanticscholar", "s2"}


class SourceThrottle:
    """同一外部来源的全局并发上限 + 两次请求启动的最小间隔。

    单次搜索内部的 Semaphore 只约束"本次请求"内部的并发（如 OpenAlex 三种
    排序策略）；本类约束的是跨请求叠加：多个用户或多轮 Agent 循环同时触发
    搜索时，同一来源的实际请求节奏。acquire 依次经过两道闸门：

    1. 并发信号量：限制同时在途的请求数；
    2. 启动间隔锁：同一来源两次请求的开始时间至少相差 min_interval_s。

    请求进入重试等待时保持占用槽位，形成背压：上游被限流时，后续请求在
    本地排队而不是继续冲击上游。
    """

    def __init__(self, concurrency: int, min_interval_s: float) -> None:
        self.concurrency = max(1, concurrency)
        self.min_interval_s = max(0.0, min_interval_s)
        self._semaphore = asyncio.Semaphore(self.concurrency)
        self._last_started = 0.0
        self._pacing_lock = asyncio.Lock()

    async def __aenter__(self) -> "SourceThrottle":
        await self._semaphore.acquire()
        try:
            async with self._pacing_lock:
                if self.min_interval_s > 0:
                    wait = self._last_started + self.min_interval_s - time.monotonic()
                    if wait > 0:
                        await asyncio.sleep(wait)
                self._last_started = time.monotonic()
        except BaseException:
            # 排队期间被取消（如外层 wait_for 超时）时必须归还信号量，
            # 否则槽位泄漏会让该来源从此永久卡死。
            self._semaphore.release()
            raise
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        self._semaphore.release()


_throttles: dict[str, SourceThrottle] = {}


def get_source_throttle(source: str) -> SourceThrottle:
    """按来源名取节流器（同来源共享同一实例）。

    Semantic Scholar 无有效 API Key 时走匿名共享池，是限流最凶的来源：
    单独收紧为串行（并发 1）+ 更长的启动间隔。
    """
    key = source.strip().lower().replace("_", " ")
    throttle = _throttles.get(key)
    if throttle is None:
        settings = get_settings()
        if key in _SEMANTIC_SCHOLAR_KEYS:
            throttle = SourceThrottle(
                concurrency=1,
                min_interval_s=settings.semantic_scholar_throttle_interval_ms / 1000,
            )
        else:
            throttle = SourceThrottle(
                concurrency=settings.search_throttle_concurrency,
                min_interval_s=settings.search_throttle_min_interval_ms / 1000,
            )
        _throttles[key] = throttle
    return throttle
