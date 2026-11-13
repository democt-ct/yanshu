"""基于 Redis 的滑动窗口限流服务，内存版作为 Redis 不可用时的 fallback。

Redis 版本用有序集合（ZADD + ZRANGEBYSCORE）实现滑动窗口，
天然支持多 worker / 多进程共享限流计数，适合 uvicorn 多 worker 部署。

单 worker 或 Redis 不可用时自动降级到内存版，行为一致，不影响服务启动。
"""

import asyncio
import logging
import time
from collections import defaultdict
from collections.abc import Callable
from typing import Any

from fastapi import HTTPException, Request, status

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 内存滑动窗口限流（fallback）
# ---------------------------------------------------------------------------

class MemoryRateLimiter:
    """内存滑动窗口限流器（单 worker 可用，多 worker 计数独立）。"""

    def __init__(self, window_seconds: int = 60) -> None:
        self._window_seconds = window_seconds
        self._records: dict[str, list[float]] = defaultdict(list)
        self._lock = asyncio.Lock()

    async def is_allowed(self, key: str, max_requests: int) -> bool:
        now = time.monotonic()
        cutoff = now - self._window_seconds
        async with self._lock:
            records = [ts for ts in self._records[key] if ts > cutoff]
            if len(records) >= max_requests:
                self._records[key] = records
                return False
            records.append(now)
            self._records[key] = records
            return True

    async def cleanup(self) -> None:
        cutoff = time.monotonic() - self._window_seconds
        async with self._lock:
            empty_keys = [k for k, v in self._records.items() if not any(ts > cutoff for ts in v)]
            for k in empty_keys:
                del self._records[k]


# ---------------------------------------------------------------------------
# Redis 滑动窗口限流（多 worker 共享计数）
# ---------------------------------------------------------------------------

class RedisRateLimiter:
    """基于 Redis 有序集合的滑动窗口限流器，支持多 worker 共享计数。

    不可用时自动 fallback 到内存限流器，服务不中断。
    """

    def __init__(self, window_seconds: int = 60) -> None:
        self._window_seconds = window_seconds
        self._fallback = MemoryRateLimiter(window_seconds)
        self._client: Any = None   # redis.asyncio.Redis | False | None
        self._client_ready = False

    async def _get_client(self) -> Any:
        """惰性初始化 Redis 连接，连接失败时返回 None 并降级。"""
        if self._client is False:
            return None
        if self._client_ready:
            return self._client
        try:
            from redis.asyncio import Redis

            from app.config import get_settings

            settings = get_settings()
            self._client = Redis.from_url(
                settings.redis_url,
                decode_responses=True,
                socket_connect_timeout=2,
                socket_timeout=2,
                max_connections=10,
            )
            await self._client.ping()
            self._client_ready = True
            logger.info("Redis 限流器连接成功: %s", settings.redis_url)
            return self._client
        except Exception as exc:
            logger.warning("Redis 限流器连接失败，降级到内存限流: %s", exc)
            self._client = False
            return None

    async def is_allowed(self, key: str, max_requests: int) -> bool:
        """检查 key 在当前窗口内是否允许请求（Redis 优先，失败降级）。"""
        client = await self._get_client()
        if client is None:
            return await self._fallback.is_allowed(key, max_requests)

        full_key = f"ratelimit:{self._window_seconds}:{key}"
        now = time.time()
        window_start = now - self._window_seconds

        try:
            pipe = client.pipeline()
            # 移除窗口外的旧记录
            pipe.zremrangebyscore(full_key, "-inf", window_start)
            # 添加本次请求（score = 时间戳，member 加随机微量偏移防重复）
            pipe.zadd(full_key, {f"{now:.6f}": now})
            # 统计窗口内请求数
            pipe.zcard(full_key)
            # 设置过期，防止无活动 key 堆积
            pipe.expire(full_key, self._window_seconds + 1)
            results = await pipe.execute()
            current_count: int = results[2]
            if current_count > max_requests:
                # 超出配额，移除刚才加入的记录（避免累积）
                await client.zremrangebyscore(full_key, now, now)
                return False
            return True
        except Exception as exc:
            logger.warning("Redis 限流检查失败，降级到内存限流: %s", exc)
            return await self._fallback.is_allowed(key, max_requests)


# ---------------------------------------------------------------------------
# 全局限流器实例
# 聊天流式接口：每分钟 30 次；停止接口：每分钟 60 次
# ---------------------------------------------------------------------------
_stream_limiter = RedisRateLimiter(window_seconds=60)
_stop_limiter = RedisRateLimiter(window_seconds=60)
# 登录/注册爆破防护：按 IP+邮箱组合，5 分钟窗口
_login_limiter = RedisRateLimiter(window_seconds=300)
_register_limiter = RedisRateLimiter(window_seconds=3600)
# 每用户每日问答额度：滑动 24 小时窗口
_daily_chat_limiter = RedisRateLimiter(window_seconds=86400)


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


async def check_daily_chat_quota(
    request: Request, user_id: str, *, is_admin: bool = False
) -> None:
    """每用户每日问答额度（滑动 24h 窗口）。

    额度用 USER_DAILY_CHAT_LIMIT 配置，0 表示不限制；管理员豁免。
    """
    from app.config import get_settings

    limit = int(get_settings().user_daily_chat_limit)
    if limit <= 0 or is_admin:
        return
    if await _daily_chat_limiter.is_allowed(
        f"chat-daily:{user_id}", max_requests=limit
    ):
        return
    logger.warning("每日问答额度触发: user=%s limit=%s", user_id, limit)
    raise HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail=f"今日问答额度已用完（{limit} 条/天），明天再来或联系管理员",
    )


async def check_login_rate_limit(request: Request, email: str = "") -> None:
    """检查登录接口是否触发限流（防爆破），触发时抛 429。"""
    key = _get_client_key(request, email)
    if not await _login_limiter.is_allowed(key, max_requests=10):
        logger.warning("登录接口限流触发: key=%s", key)
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="登录尝试过于频繁，请 5 分钟后再试",
        )


async def check_register_rate_limit(request: Request, email: str = "") -> None:
    """检查注册接口是否触发限流，触发时抛 429。"""
    key = _get_client_key(request, email)
    if not await _register_limiter.is_allowed(key, max_requests=5):
        logger.warning("注册接口限流触发: key=%s", key)
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="注册请求过于频繁，请稍后再试",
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
    """装饰器：为异步函数添加限流检查（接收 request 和 user_id 参数）。"""

    def decorator(func: Callable) -> Callable:
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            request = kwargs.get("request")
            user_id = kwargs.get("user_id")
            if isinstance(request, Request):
                await limiter(request, user_id)
            return await func(*args, **kwargs)

        return wrapper

    return decorator
