"""工具展开缓存：会话级复用与 Redis 故障降级。"""

from uuid import uuid4

import pytest

from app.services import tool_cache_service


class _FakeRedis:
    def __init__(self) -> None:
        self.store: dict[str, set[str]] = {}
        self.ttl: dict[str, int] = {}

    async def smembers(self, key: str) -> set[str]:
        return set(self.store.get(key, set()))

    async def sadd(self, key: str, *values: str) -> None:
        self.store.setdefault(key, set()).update(values)

    async def expire(self, key: str, ttl: int) -> None:
        self.ttl[key] = ttl


class _BrokenRedis:
    async def smembers(self, key: str):
        raise RuntimeError("redis down")

    async def sadd(self, *args):
        raise RuntimeError("redis down")

    async def expire(self, *args):
        raise RuntimeError("redis down")


@pytest.mark.asyncio
async def test_roundtrip_and_ttl(monkeypatch):
    fake = _FakeRedis()
    monkeypatch.setattr(tool_cache_service, "_get_client", lambda: fake)
    user_id, conversation_id = uuid4(), uuid4()

    await tool_cache_service.add_loaded(
        user_id, conversation_id, ["run_code", "run_code"]
    )
    loaded = await tool_cache_service.get_loaded(user_id, conversation_id)
    assert loaded == {"run_code"}
    assert any(key.startswith("agent-tools:loaded:") for key in fake.ttl)


@pytest.mark.asyncio
async def test_fail_open_when_redis_down(monkeypatch):
    monkeypatch.setattr(tool_cache_service, "_get_client", lambda: _BrokenRedis())
    user_id, conversation_id = uuid4(), uuid4()

    assert await tool_cache_service.get_loaded(user_id, conversation_id) == set()
    # 写入失败不应抛异常（不影响主流程）
    await tool_cache_service.add_loaded(user_id, conversation_id, {"run_code"})
