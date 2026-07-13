"""基于内存的滑动窗口限流服务。

无需外部依赖，适合单进程或少量 worker 场景。
对多 worker 部署，建议后续替换为 Redis 限流。
"""

import asyncio
import logging
import time
from collections import defaultdict
from collections.abc import Callable
from typing import Any

from fastapi import HTTPException, Request, status

logger = logging.getLogger(__name__)


class MemoryRateLimiter:
    """内存滑动窗口限流器。

    按 key 维护最近请求时间戳列表，自动清理过期记录。
    """

    def __init__(self, window_seconds: int = 60) -> None:
        self._window_seconds = window_seconds
        self._records: dict[str, list[float]] = defaultdict(list)
        self._lock = asyncio.Lock()

    async def is_allowed(self, key: str, max_requests: int) -> bool:
        """检查 key 在当前窗口内是否允许继续请求。"""
        now = time.monotonic()
        cutoff = now - self._window_seconds

        async with self._lock:
            # 清理并统计窗口内请求数
            records = [ts for ts in self._records[key] if ts > cutoff]
            if len(records) >= max_requests:
                self._records[key] = records
                return False
            records.append(now)
            self._records[key] = records
            return True

    async def cleanup(self) -> None:
        """清理所有 key 的过期记录，防止内存无限增长。"""
        cutoff = time.monotonic() - self._window_seconds
        async with self._lock:
            empty_keys: list[str] = []
            for key, records in self._records.items():
                fresh = [ts for ts in records if ts > cutoff]
                if fresh:
                    self._records[key] = fresh
                else:
                    empty_keys.append(key)
            for key in empty_keys:
                del self._records[key]


# 全局限流器实例
# 聊天流式接口：每分钟 30 次；停止接口：每分钟 60 次
_stream_limiter = MemoryRateLimiter(window_seconds=60)
_stop_limiter = MemoryRateLimiter(window_seconds=60)


def _get_client_key(request: Request, user_id: str) -> str:
    """生成限流 key：优先使用用户 ID，未登录时使用 IP 地址。"""
    if user_id:
        return f"user:{user_id}"
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return f"ip:{forwarded.split(',')[0].strip()}"
    return f"ip:{request.client.host if request.client else 'unknown'}"


async def check_stream_rate_limit(request: Request, user_id: str | None = None) -> None:
    """检查流式问答接口是否触发限流，触发时抛出 429。"""
    key = _get_client_key(request, user_id or "")
    if not await _stream_limiter.is_allowed(key, max_requests=30):
        logger.warning("流式接口限流触发: key=%s", key)
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="请求过于频繁，请稍后再试",
        )


async def check_stop_rate_limit(request: Request, user_id: str | None = None) -> None:
    """检查停止生成接口是否触发限流，触发时抛出 429。"""
    key = _get_client_key(request, user_id or "")
    if not await _stop_limiter.is_allowed(key, max_requests=60):
        logger.warning("停止接口限流触发: key=%s", key)
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="请求过于频繁，请稍后再试",
        )


def rate_limit(
    limiter: Callable[[Request, str | None], Any],
) -> Callable:
    """装饰器：为异步函数添加限流检查（接收 request 和 user_id 参数）。

    主要用于测试和后续扩展；路由函数中推荐直接调用 check_* 函数。
    """

    def decorator(func: Callable) -> Callable:
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            request = kwargs.get("request")
            user_id = kwargs.get("user_id")
            if isinstance(request, Request):
                await limiter(request, user_id)
            return await func(*args, **kwargs)

        return wrapper

    return decorator
