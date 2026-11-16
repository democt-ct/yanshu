"""停止信号服务测试。

覆盖「停止生成」在工作模式下失效的根因回归：
- register() 返回的 StopSignal 必须复用内存事件表里登记的同一个 asyncio.Event，
  保证同进程 set_stop() 后同步的 is_set() 立即为 True；
- Redis key 不存在（TTL 过期）或 Redis 异常时 set_stop() 回退内存事件；
- 跨 conversation/user 的停止请求一律拒绝且不置位事件；
- check() 轮询到 Redis stopped payload 时置位本地事件；
- unregister() 清理后 set_stop() 不再命中内存。

只使用轻量 Fake Redis（get/setex/delete），不连接真实 Redis、不依赖网络。
"""

import json
from uuid import uuid4

import pytest

from app.services import stop_signal_service as stop_module
from app.services.stop_signal_service import (
    StopSignal,
    StopSignalService,
    get_stop_signal_service,
)


class FakeRedis:
    """stop_signal_service 用到的最小 Redis 替身（get/setex/delete）。"""

    def __init__(self) -> None:
        self.store: dict[str, str] = {}
        self.ttls: dict[str, int] = {}
        self.get_error: Exception | None = None
        self.setex_error: Exception | None = None

    async def get(self, key: str) -> str | None:
        if self.get_error is not None:
            raise self.get_error
        return self.store.get(key)

    async def setex(self, key: str, ttl: int, value: str) -> bool:
        if self.setex_error is not None:
            raise self.setex_error
        self.store[key] = value
        self.ttls[key] = ttl
        return True

    async def delete(self, *keys: str) -> int:
        removed = 0
        for key in keys:
            if self.store.pop(key, None) is not None:
                removed += 1
        return removed


@pytest.fixture(autouse=True)
def _clear_memory_events():
    """每个用例前后清空进程级内存事件表，避免用例间互相污染。"""
    stop_module._memory_events.clear()
    yield
    stop_module._memory_events.clear()


def _service_with_redis() -> tuple[StopSignalService, FakeRedis]:
    service = StopSignalService()
    fake = FakeRedis()
    service._redis = fake  # 直接注入替身，跳过真实连接
    return service, fake


def _service_without_redis() -> StopSignalService:
    service = StopSignalService()
    service._redis = False  # False = 禁用 Redis，走纯内存路径
    return service


@pytest.mark.asyncio
async def test_set_stop_with_redis_marks_shared_memory_event():
    """同进程 set_stop 后 is_set() 立即为 True（根因回归）。"""
    service, fake = _service_with_redis()
    conv_id, user_id = uuid4(), uuid4()
    signal = await service.register("req-shared", conv_id, user_id)
    assert signal.is_set() is False

    # register 返回的 StopSignal 必须与内存事件表共用同一个 Event 对象
    assert signal._event is stop_module._memory_events["req-shared"][2]

    assert await service.set_stop("req-shared", conv_id, user_id) is True
    assert signal.is_set() is True
    assert await signal.check() is True
    payload = json.loads(fake.store["chat:stop:req-shared"])
    assert payload["stopped"] is True


@pytest.mark.asyncio
async def test_set_stop_falls_back_to_memory_when_redis_key_expired():
    """Redis key 不存在（模拟 TTL 过期）时回退内存并返回 True。"""
    service, fake = _service_with_redis()
    conv_id, user_id = uuid4(), uuid4()
    signal = await service.register("req-expired", conv_id, user_id)
    fake.store.clear()  # 模拟 Redis key 已过期

    assert await service.set_stop("req-expired", conv_id, user_id) is True
    assert signal.is_set() is True


@pytest.mark.asyncio
async def test_set_stop_rejects_cross_conversation_and_user():
    """跨 conversation / user 停止被拒绝且事件不被置位（Redis 路径）。"""
    service, fake = _service_with_redis()
    conv_a, conv_b, user_a, user_b = (uuid4() for _ in range(4))
    signal = await service.register("req-owned", conv_a, user_a)

    assert await service.set_stop("req-owned", conv_b, user_a) is False
    assert await service.set_stop("req-owned", conv_a, user_b) is False
    assert signal.is_set() is False
    payload = json.loads(fake.store["chat:stop:req-owned"])
    assert payload["stopped"] is False


@pytest.mark.asyncio
async def test_set_stop_rejects_ownership_mismatch_on_memory_fallback():
    """Redis key 过期后回退内存时，归属校验同样生效。"""
    service, fake = _service_with_redis()
    conv_id, user_id = uuid4(), uuid4()
    signal = await service.register("req-mem-owned", conv_id, user_id)
    fake.store.clear()

    assert await service.set_stop("req-mem-owned", uuid4(), user_id) is False
    assert await service.set_stop("req-mem-owned", conv_id, uuid4()) is False
    assert signal.is_set() is False


@pytest.mark.asyncio
async def test_set_stop_without_redis_uses_memory_path():
    """无 Redis（redis=None）时纯内存路径可用。"""
    service = _service_without_redis()
    conv_id, user_id = uuid4(), uuid4()
    signal = await service.register("req-no-redis", conv_id, user_id)
    assert signal.is_set() is False

    assert await service.set_stop("req-no-redis", conv_id, user_id) is True
    assert signal.is_set() is True


@pytest.mark.asyncio
async def test_check_sets_local_event_when_redis_payload_stopped():
    """check() 轮询到 stopped=true payload 时置位本地事件。"""
    service, fake = _service_with_redis()
    conv_id, user_id = uuid4(), uuid4()
    signal = await service.register("req-check", conv_id, user_id)
    fake.store["chat:stop:req-check"] = json.dumps(
        {"conversation_id": str(conv_id), "user_id": str(user_id), "stopped": True}
    )

    assert await signal.check() is True
    assert signal.is_set() is True


@pytest.mark.asyncio
async def test_check_ignores_registration_payload_and_does_not_block_set_stop():
    """check() 不把注册时的 stopped=false 误判为停止，且节流不影响共享事件。"""
    service, _ = _service_with_redis()
    conv_id, user_id = uuid4(), uuid4()
    signal = await service.register("req-check-false", conv_id, user_id)

    assert await signal.check() is False
    assert signal.is_set() is False

    assert await service.set_stop("req-check-false", conv_id, user_id) is True
    assert signal.is_set() is True


@pytest.mark.asyncio
async def test_set_stop_falls_back_to_memory_when_redis_get_raises():
    """Redis 读取异常时回退内存事件并返回 True。"""
    service, fake = _service_with_redis()
    conv_id, user_id = uuid4(), uuid4()
    signal = await service.register("req-get-error", conv_id, user_id)
    fake.get_error = ConnectionError("redis down")

    assert await service.set_stop("req-get-error", conv_id, user_id) is True
    assert signal.is_set() is True


@pytest.mark.asyncio
async def test_set_stop_falls_back_to_memory_when_redis_write_raises():
    """归属匹配但 Redis 写入失败时回退内存事件，同进程仍能停止。"""
    service, fake = _service_with_redis()
    conv_id, user_id = uuid4(), uuid4()
    signal = await service.register("req-setex-error", conv_id, user_id)
    fake.setex_error = ConnectionError("redis down")

    assert await service.set_stop("req-setex-error", conv_id, user_id) is True
    assert signal.is_set() is True


@pytest.mark.asyncio
async def test_unregister_clears_memory_and_prevents_further_stop():
    """unregister 清理后 is_set 不再命中内存，旧 request_id 重新注册得到全新事件。"""
    service, fake = _service_with_redis()
    conv_id, user_id = uuid4(), uuid4()
    signal = await service.register("req-unregister", conv_id, user_id)
    await service.unregister("req-unregister")

    assert "req-unregister" not in stop_module._memory_events
    assert "chat:stop:req-unregister" not in fake.store
    assert await service.set_stop("req-unregister", conv_id, user_id) is False
    assert signal.is_set() is False

    again = await service.register("req-unregister", conv_id, user_id)
    assert again.is_set() is False
    assert again._event is not signal._event


def test_stop_signal_two_arg_constructor_still_works():
    """公开 API 兼容：StopSignal(request_id, redis) 双参构造仍可用。"""
    signal = StopSignal("req-compat", None)
    assert signal.is_set() is False
    signal.set()
    assert signal.is_set() is True


def test_get_stop_signal_service_returns_singleton():
    """公开 API 兼容：get_stop_signal_service() 仍返回同一单例。"""
    assert get_stop_signal_service() is get_stop_signal_service()
