"""生产级 Redis 分布式互斥锁 + 多租户并发信号量（高危沙箱与共享资源保护）。

核心机制：
1. Redis 分布式互斥锁（RedisDistributedLock）：
   - 原子加锁：`SET key owner_token NX PX ttl_ms`；
   - 防误删释放：Lua 脚本原子比对 `owner_token` 后 `DEL`；
   - Watchdog 自动续期：后台协程按 `ttl/3` 周期执行 Lua 原子 `PEXPIRE`，防止长任务超时失锁；
   - 优雅降级：Redis 不可用时自动退回进程内 `asyncio.Lock` 并记告警日志。
2. Redis 分布式多租户信号量（RedisDistributedSemaphore）：
   - ZSET 存带过期时间戳的租约，Lua 脚本一次原子完成「清理过期死锁 → 校验配额 → 占槽」；
   - 支持「单用户并发上限 + 全站高危并发上限」双层隔离，防单租户打爆集群。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from redis.asyncio import Redis

from app.config import get_settings

logger = logging.getLogger(__name__)

# Lua：仅当 value == owner_token 时删除锁，防止误删其他实例持有的锁
_LUA_LOCK_RELEASE = """
if redis.call("GET", KEYS[1]) == ARGV[1] then
    return redis.call("DEL", KEYS[1])
end
return 0
"""

# Lua：仅当 value == owner_token 时续期（Watchdog）
_LUA_LOCK_RENEW = """
if redis.call("GET", KEYS[1]) == ARGV[1] then
    return redis.call("PEXPIRE", KEYS[1], ARGV[2])
end
return 0
"""

# Lua：ZSET 分布式信号量原子抢槽（清理过期租约 → 检查配额 → 写入新租约 + 设键过期）
# KEYS[1] = sem_key
# ARGV[1] = now_ms, ARGV[2] = expire_at_ms, ARGV[3] = limit, ARGV[4] = token, ARGV[5] = key_ttl_ms
_LUA_SEM_ACQUIRE = """
redis.call("ZREMRANGEBYSCORE", KEYS[1], "-inf", ARGV[1])
local count = redis.call("ZCARD", KEYS[1])
if count < tonumber(ARGV[3]) then
    redis.call("ZADD", KEYS[1], ARGV[2], ARGV[4])
    redis.call("PEXPIRE", KEYS[1], ARGV[5])
    return 1
end
return 0
"""

# Lua：ZSET 信号量 Watchdog 续期（仅当成员仍存在时延长过期时间戳）
_LUA_SEM_RENEW = """
if redis.call("ZSCORE", KEYS[1], ARGV[1]) then
    redis.call("ZADD", KEYS[1], ARGV[2], ARGV[1])
    redis.call("PEXPIRE", KEYS[1], ARGV[3])
    return 1
end
return 0
"""

# 默认参数：高危沙箱默认单用户最多 2 并发、全局最多 8 并发、工作区锁 TTL 30s
DEFAULT_USER_SANDBOX_CONCURRENCY = 2
DEFAULT_GLOBAL_SANDBOX_CONCURRENCY = 8
DEFAULT_LOCK_TTL_S = 30.0
DEFAULT_ACQUIRE_TIMEOUT_S = 10.0

# Redis 不可用时的进程内降级容器
_local_locks: dict[str, asyncio.Lock] = {}
_local_semaphores: dict[tuple[str, int], asyncio.Semaphore] = {}

_shared_redis: Redis | None = None
_redis_retry_after: float = 0.0
_REDIS_COOLDOWN_S = 30.0


def _memory_fallback_allowed() -> bool:
    """开发单实例可降级；生产高风险执行在 Redis 故障时 fail-closed。"""
    try:
        return get_settings().app_environment.strip().lower() != "production"
    except Exception:  # noqa: BLE001 —— 配置不可知时按安全侧处理
        return False


class SandboxConcurrencyError(RuntimeError):
    """高危并发槽位已满或同会话工作区锁等待超时。"""


@dataclass
class GuardLeaseInfo:
    """本次锁/信号量获取的观测信息（写入结构化日志）。"""

    backend: str  # "redis" | "memory_fallback"
    wait_ms: int
    workspace_locked: bool
    user_key: str
    global_key: str


async def _get_redis_client() -> Redis | None:
    """获取复用的异步 Redis 客户端；连接失败后短暂冷却，避免每次调用反复卡超时。"""
    global _shared_redis, _redis_retry_after
    now = time.monotonic()
    if now < _redis_retry_after:
        return None
    if _shared_redis is not None:
        return _shared_redis
    settings = get_settings()
    redis_url = getattr(settings, "redis_url", None)
    if not redis_url:
        return None
    try:
        client = Redis.from_url(
            redis_url,
            encoding="utf-8",
            decode_responses=True,
            socket_connect_timeout=1.5,
            socket_timeout=1.5,
        )
        await client.ping()
        _shared_redis = client
        return _shared_redis
    except Exception as exc:
        _redis_retry_after = now + _REDIS_COOLDOWN_S
        logger.warning("distributed_lock redis unavailable, falling back to memory: %s", exc)
        return None


def _get_local_lock(key: str) -> asyncio.Lock:
    lock = _local_locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _local_locks[key] = lock
    return lock


def _get_local_semaphore(key: str, limit: int) -> asyncio.Semaphore:
    pair = (key, limit)
    sem = _local_semaphores.get(pair)
    if sem is None:
        sem = asyncio.Semaphore(limit)
        _local_semaphores[pair] = sem
    return sem


class RedisDistributedLock:
    """支持 Watchdog 自动续期与 Lua 防误删释放的 Redis 分布式互斥锁。"""

    def __init__(
        self,
        key: str,
        *,
        ttl_s: float = DEFAULT_LOCK_TTL_S,
        acquire_timeout_s: float = DEFAULT_ACQUIRE_TIMEOUT_S,
        redis_client: Any = None,
        owner_token: str | None = None,
    ) -> None:
        self.key = key
        self.ttl_ms = max(1000, int(ttl_s * 1000))
        self.acquire_timeout_s = max(0.1, float(acquire_timeout_s))
        self._explicit_redis = redis_client
        self.token = owner_token or uuid.uuid4().hex
        self._redis: Any = None
        self._local_lock: asyncio.Lock | None = None
        self._watchdog_task: asyncio.Task[None] | None = None
        self.backend: str = "redis"
        self.acquired: bool = False

    async def acquire(self) -> bool:
        redis = self._explicit_redis if self._explicit_redis is not None else await _get_redis_client()
        if redis is not None:
            self._redis = redis
            self.backend = "redis"
            deadline = time.monotonic() + self.acquire_timeout_s
            while True:
                try:
                    ok = await redis.set(self.key, self.token, nx=True, px=self.ttl_ms)
                except Exception as exc:
                    logger.warning("redis_lock acquire error key=%s fallback=memory err=%s", self.key, exc)
                    self._redis = None
                    break
                if ok:
                    self.acquired = True
                    self._start_watchdog()
                    return True
                if time.monotonic() >= deadline:
                    return False
                await asyncio.sleep(0.05 + random.uniform(0.0, 0.03))

        if not _memory_fallback_allowed():
            raise SandboxConcurrencyError("Redis 分布式锁不可用，生产环境已停止高风险沙箱执行")
        # 开发环境单进程降级兜底
        self.backend = "memory_fallback"
        lock = _get_local_lock(self.key)
        try:
            await asyncio.wait_for(lock.acquire(), timeout=self.acquire_timeout_s)
        except TimeoutError:
            return False
        self._local_lock = lock
        self.acquired = True
        return True

    def _start_watchdog(self) -> None:
        if self._redis is None:
            return
        interval_s = max(0.2, (self.ttl_ms / 1000.0) / 3.0)

        async def _renew_loop() -> None:
            while True:
                await asyncio.sleep(interval_s)
                if self._redis is None:
                    return
                try:
                    renewed = await self._redis.eval(
                        _LUA_LOCK_RENEW, 1, self.key, self.token, str(self.ttl_ms)
                    )
                    if not renewed:
                        return
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("redis_lock watchdog renew failed key=%s err=%s", self.key, exc)
                    return

        self._watchdog_task = asyncio.create_task(_renew_loop())

    async def release(self) -> bool:
        if self._watchdog_task is not None:
            self._watchdog_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._watchdog_task
            self._watchdog_task = None

        if not self.acquired:
            return False
        self.acquired = False

        if self._redis is not None:
            try:
                res = await self._redis.eval(_LUA_LOCK_RELEASE, 1, self.key, self.token)
                return bool(res)
            except Exception as exc:
                logger.warning("redis_lock release error key=%s err=%s", self.key, exc)
                return False

        if self._local_lock is not None:
            with contextlib.suppress(RuntimeError):
                self._local_lock.release()
            self._local_lock = None
            return True
        return False

    async def __aenter__(self) -> RedisDistributedLock:
        if not await self.acquire():
            raise SandboxConcurrencyError(f"获取分布式锁超时：{self.key}")
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.release()


class RedisDistributedSemaphore:
    """基于 Redis ZSET + Lua 原子租约的多用户分布式并发信号量。"""

    def __init__(
        self,
        key: str,
        limit: int,
        *,
        lease_s: float = DEFAULT_LOCK_TTL_S,
        acquire_timeout_s: float = DEFAULT_ACQUIRE_TIMEOUT_S,
        redis_client: Any = None,
        owner_token: str | None = None,
    ) -> None:
        self.key = key
        self.limit = max(1, int(limit))
        self.lease_ms = max(1000, int(lease_s * 1000))
        self.acquire_timeout_s = max(0.1, float(acquire_timeout_s))
        self._explicit_redis = redis_client
        self.token = owner_token or uuid.uuid4().hex
        self._redis: Any = None
        self._local_sem: asyncio.Semaphore | None = None
        self._watchdog_task: asyncio.Task[None] | None = None
        self.backend: str = "redis"
        self.acquired: bool = False

    async def acquire(self) -> bool:
        redis = self._explicit_redis if self._explicit_redis is not None else await _get_redis_client()
        if redis is not None:
            self._redis = redis
            self.backend = "redis"
            deadline = time.monotonic() + self.acquire_timeout_s
            key_ttl_ms = self.lease_ms * 2
            while True:
                now_ms = int(time.time() * 1000)
                expire_at_ms = now_ms + self.lease_ms
                try:
                    ok = await redis.eval(
                        _LUA_SEM_ACQUIRE,
                        1,
                        self.key,
                        str(now_ms),
                        str(expire_at_ms),
                        str(self.limit),
                        self.token,
                        str(key_ttl_ms),
                    )
                except Exception as exc:
                    logger.warning("redis_sem acquire error key=%s fallback=memory err=%s", self.key, exc)
                    self._redis = None
                    break
                if ok:
                    self.acquired = True
                    self._start_watchdog()
                    return True
                if time.monotonic() >= deadline:
                    return False
                await asyncio.sleep(0.05 + random.uniform(0.0, 0.03))

        if not _memory_fallback_allowed():
            raise SandboxConcurrencyError("Redis 分布式信号量不可用，生产环境已停止高风险沙箱执行")
        self.backend = "memory_fallback"
        sem = _get_local_semaphore(self.key, self.limit)
        try:
            await asyncio.wait_for(sem.acquire(), timeout=self.acquire_timeout_s)
        except TimeoutError:
            return False
        self._local_sem = sem
        self.acquired = True
        return True

    def _start_watchdog(self) -> None:
        if self._redis is None:
            return
        interval_s = max(0.2, (self.lease_ms / 1000.0) / 3.0)
        key_ttl_ms = self.lease_ms * 2

        async def _renew_loop() -> None:
            while True:
                await asyncio.sleep(interval_s)
                if self._redis is None:
                    return
                try:
                    expire_at_ms = int(time.time() * 1000) + self.lease_ms
                    renewed = await self._redis.eval(
                        _LUA_SEM_RENEW,
                        1,
                        self.key,
                        self.token,
                        str(expire_at_ms),
                        str(key_ttl_ms),
                    )
                    if not renewed:
                        return
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("redis_sem watchdog renew failed key=%s err=%s", self.key, exc)
                    return

        self._watchdog_task = asyncio.create_task(_renew_loop())

    async def release(self) -> bool:
        if self._watchdog_task is not None:
            self._watchdog_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._watchdog_task
            self._watchdog_task = None

        if not self.acquired:
            return False
        self.acquired = False

        if self._redis is not None:
            try:
                removed = await self._redis.zrem(self.key, self.token)
                return bool(removed)
            except Exception as exc:
                logger.warning("redis_sem release error key=%s err=%s", self.key, exc)
                return False

        if self._local_sem is not None:
            self._local_sem.release()
            self._local_sem = None
            return True
        return False


@asynccontextmanager
async def acquire_sandbox_guard(
    user_id: Any,
    conversation_id: Any = None,
    *,
    user_limit: int = DEFAULT_USER_SANDBOX_CONCURRENCY,
    global_limit: int = DEFAULT_GLOBAL_SANDBOX_CONCURRENCY,
    lease_s: float = DEFAULT_LOCK_TTL_S,
    acquire_timeout_s: float = DEFAULT_ACQUIRE_TIMEOUT_S,
    redis_client: Any = None,
) -> AsyncIterator[GuardLeaseInfo]:
    """高危沙箱执行的分布式并发保护（单用户限流槽 + 全局集群槽 + 同会话工作区互斥锁）。

    严格按「用户槽 → 全局槽 → 工作区锁」顺序加锁、逆序释放，避免死锁。
    """
    t0 = time.perf_counter()
    uid = str(user_id or "anonymous")
    user_key = f"yanshu:sem:sandbox:user:{uid}"
    global_key = "yanshu:sem:sandbox:global"

    user_sem = RedisDistributedSemaphore(
        user_key, user_limit, lease_s=lease_s,
        acquire_timeout_s=acquire_timeout_s, redis_client=redis_client,
    )
    global_sem = RedisDistributedSemaphore(
        global_key, global_limit, lease_s=lease_s,
        acquire_timeout_s=acquire_timeout_s, redis_client=redis_client,
    )
    ws_lock: RedisDistributedLock | None = None
    if conversation_id is not None:
        ws_key = f"yanshu:lock:sandbox:ws:{uid}:{conversation_id}"
        ws_lock = RedisDistributedLock(
            ws_key, ttl_s=lease_s,
            acquire_timeout_s=acquire_timeout_s, redis_client=redis_client,
        )

    if not await user_sem.acquire():
        raise SandboxConcurrencyError(
            f"当前账号同时运行的沙箱任务已达上限（{user_limit} 个），请等待已有任务完成后再试"
        )
    try:
        if not await global_sem.acquire():
            raise SandboxConcurrencyError(
                f"系统高危沙箱集群当前并发已满（全局上限 {global_limit}），请稍后重试"
            )
        try:
            if ws_lock is not None and not await ws_lock.acquire():
                raise SandboxConcurrencyError(
                    "当前会话已有代码/命令正在写入工作区，为防止文件覆盖已拦截并发执行，请稍候再试"
                )
            wait_ms = int((time.perf_counter() - t0) * 1000)
            info = GuardLeaseInfo(
                backend=user_sem.backend,
                wait_ms=wait_ms,
                workspace_locked=ws_lock is not None,
                user_key=user_key,
                global_key=global_key,
            )
            logger.info(
                "sandbox_guard_acquired user=%s conv=%s backend=%s wait_ms=%d ws_lock=%s",
                uid, conversation_id, info.backend, wait_ms, info.workspace_locked,
            )
            try:
                yield info
            finally:
                if ws_lock is not None:
                    await ws_lock.release()
        finally:
            await global_sem.release()
    finally:
        await user_sem.release()
