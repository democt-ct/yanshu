"""Redis 分布式互斥锁、Watchdog 续期、ZSET 多租户并发信号量与优雅降级单测。"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.distributed_lock_service import (
    _LUA_LOCK_RELEASE,
    _LUA_LOCK_RENEW,
    _LUA_SEM_ACQUIRE,
    _LUA_SEM_RENEW,
    RedisDistributedLock,
    RedisDistributedSemaphore,
    SandboxConcurrencyError,
    acquire_sandbox_guard,
)


class FakeAsyncRedis:
    """确定性内存模拟 Redis，支持 SET NX PX 与四个 Lua 脚本语义。"""

    def __init__(self, *, fail_all: bool = False) -> None:
        self.fail_all = fail_all
        self.kv: dict[str, tuple[str, float]] = {}  # key -> (val, expire_at_s)
        self.zsets: dict[str, dict[str, float]] = {}  # key -> {member: score_ms}
        self.renew_calls: int = 0

    def _check_fail(self) -> None:
        if self.fail_all:
            raise ConnectionError("redis connection refused")

    def _prune_kv(self, key: str) -> None:
        entry = self.kv.get(key)
        if entry is not None and time.monotonic() >= entry[1]:
            self.kv.pop(key, None)

    async def set(
        self, key: str, value: str, *, nx: bool = False, px: int | None = None
    ) -> bool:
        self._check_fail()
        self._prune_kv(key)
        if nx and key in self.kv:
            return False
        ttl_s = (px / 1000.0) if px else 30.0
        self.kv[key] = (value, time.monotonic() + ttl_s)
        return True

    async def eval(self, script: str, numkeys: int, *args: Any) -> int:
        self._check_fail()
        key = str(args[0])
        if script == _LUA_LOCK_RELEASE:
            token = str(args[1])
            self._prune_kv(key)
            entry = self.kv.get(key)
            if entry is not None and entry[0] == token:
                self.kv.pop(key, None)
                return 1
            return 0
        if script == _LUA_LOCK_RENEW:
            token = str(args[1])
            ttl_ms = int(args[2])
            self._prune_kv(key)
            entry = self.kv.get(key)
            if entry is not None and entry[0] == token:
                self.kv[key] = (token, time.monotonic() + ttl_ms / 1000.0)
                self.renew_calls += 1
                return 1
            return 0
        if script == _LUA_SEM_ACQUIRE:
            now_ms = float(args[1])
            expire_at_ms = float(args[2])
            limit = int(args[3])
            token = str(args[4])
            zset = self.zsets.setdefault(key, {})
            for m in [k for k, sc in zset.items() if sc <= now_ms]:
                zset.pop(m, None)
            if len(zset) < limit:
                zset[token] = expire_at_ms
                return 1
            return 0
        if script == _LUA_SEM_RENEW:
            token = str(args[1])
            expire_at_ms = float(args[2])
            zset = self.zsets.get(key) or {}
            if token in zset:
                zset[token] = expire_at_ms
                self.renew_calls += 1
                return 1
            return 0
        raise AssertionError(f"unexpected script: {script[:40]}")

    async def zrem(self, key: str, member: str) -> int:
        self._check_fail()
        zset = self.zsets.get(key) or {}
        return 1 if zset.pop(member, None) is not None else 0


@pytest.mark.asyncio
async def test_redis_lock_mutual_exclusion_and_owner_protection():
    redis = FakeAsyncRedis()
    lock1 = RedisDistributedLock(
        "yanshu:lock:test", ttl_s=2.0, acquire_timeout_s=0.15, redis_client=redis, owner_token="owner-A"
    )
    lock2 = RedisDistributedLock(
        "yanshu:lock:test", ttl_s=2.0, acquire_timeout_s=0.15, redis_client=redis, owner_token="owner-B"
    )

    assert await lock1.acquire() is True
    # 持有期间第二个竞争者无法获取
    assert await lock2.acquire() is False
    # 强行模拟 owner-B 尝试释放 owner-A 的锁（Lua 校验防误删）
    lock2.acquired = True
    lock2._redis = redis
    assert await lock2.release() is False
    assert redis.kv["yanshu:lock:test"][0] == "owner-A"

    # owner-A 正常释放后，owner-B 可立即获得
    assert await lock1.release() is True
    assert await lock2.acquire() is True
    assert await lock2.release() is True


@pytest.mark.asyncio
async def test_redis_lock_watchdog_renews_ttl():
    redis = FakeAsyncRedis()
    lock = RedisDistributedLock(
        "yanshu:lock:watchdog", ttl_s=1.0, acquire_timeout_s=0.5, redis_client=redis
    )
    assert await lock.acquire() is True
    try:
        # ttl=1.0s -> watchdog 每 ~0.33s 续期一次
        await asyncio.sleep(0.55)
        assert redis.renew_calls >= 1
    finally:
        await lock.release()


@pytest.mark.asyncio
async def test_multi_tenant_semaphore_isolation_and_expiry_reclaim():
    redis = FakeAsyncRedis()
    # 模拟用户 A 已占满 2 个并发槽，其中 1 个租约已过期
    redis.zsets["yanshu:sem:sandbox:user:uA"] = {
        "expired_token": (time.time() - 5) * 1000,
        "active_token": (time.time() + 30) * 1000,
    }

    # 用户 A 再抢 1 个槽 → 过期租约被 Lua 自动清理，成功拿到第 2 槽
    sem_a1 = RedisDistributedSemaphore(
        "yanshu:sem:sandbox:user:uA", limit=2, lease_s=5.0, acquire_timeout_s=0.15, redis_client=redis
    )
    assert await sem_a1.acquire() is True

    # 用户 A 抢第 3 个槽 → 超过单用户上限被拦截
    sem_a2 = RedisDistributedSemaphore(
        "yanshu:sem:sandbox:user:uA", limit=2, lease_s=5.0, acquire_timeout_s=0.15, redis_client=redis
    )
    assert await sem_a2.acquire() is False

    # 用户 B 互不影响，可正常拿到自己的并发槽
    sem_b = RedisDistributedSemaphore(
        "yanshu:sem:sandbox:user:uB", limit=2, lease_s=5.0, acquire_timeout_s=0.15, redis_client=redis
    )
    assert await sem_b.acquire() is True

    await sem_a1.release()
    await sem_b.release()


@pytest.mark.asyncio
async def test_sandbox_guard_serializes_same_workspace_and_isolates_users():
    redis = FakeAsyncRedis()

    async with acquire_sandbox_guard(
        "user-1", "conv-1", user_limit=2, global_limit=4, acquire_timeout_s=0.15, redis_client=redis
    ) as lease1:
        assert lease1.backend == "redis"
        assert lease1.workspace_locked is True

        # 同用户同会话并发写工作区 → 触发工作区互斥锁拦截
        with pytest.raises(SandboxConcurrencyError, match="工作区"):
            async with acquire_sandbox_guard(
                "user-1", "conv-1", user_limit=2, global_limit=4, acquire_timeout_s=0.15, redis_client=redis
            ):
                pass

        # 不同用户并发执行 → 完全并行不阻塞
        async with acquire_sandbox_guard(
            "user-2", "conv-2", user_limit=2, global_limit=4, acquire_timeout_s=0.15, redis_client=redis
        ) as lease2:
            assert lease2.backend == "redis"


@pytest.mark.asyncio
async def test_redis_down_gracefully_falls_back_to_memory():
    broken_redis = FakeAsyncRedis(fail_all=True)
    async with acquire_sandbox_guard(
        "user-fallback", "conv-fb", user_limit=1, global_limit=2, acquire_timeout_s=0.15, redis_client=broken_redis
    ) as lease:
        assert lease.backend == "memory_fallback"
        with pytest.raises(SandboxConcurrencyError):
            async with acquire_sandbox_guard(
                "user-fallback",
                "conv-fb",
                user_limit=1,
                global_limit=2,
                acquire_timeout_s=0.15,
                redis_client=broken_redis,
            ):
                pass


@pytest.mark.asyncio
async def test_production_redis_down_fails_closed(monkeypatch):
    """生产环境不能把进程内锁误当成跨实例安全保障。"""
    monkeypatch.setattr(
        "app.services.distributed_lock_service.get_settings",
        lambda: SimpleNamespace(app_environment="production"),
    )
    broken_redis = FakeAsyncRedis(fail_all=True)

    with pytest.raises(SandboxConcurrencyError, match="生产环境"):
        async with acquire_sandbox_guard(
            "user-production",
            "conv-production",
            acquire_timeout_s=0.15,
            redis_client=broken_redis,
        ):
            pass
