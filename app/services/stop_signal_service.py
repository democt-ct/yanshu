"""分布式停止信号服务。

支持 Redis 分布式停止标记（多 uvicorn worker 场景）和本地内存回退。
注册时附带会话/用户归属信息，停止时校验所有权并设置 TTL 防止残留。
"""

import asyncio
import json
import logging
import time
from uuid import UUID

from redis.asyncio import Redis

from app.config import get_settings

logger = logging.getLogger(__name__)
settings = get_settings()

STOP_KEY_TTL = 300  # 停止信号默认存活 5 分钟
REDIS_POLL_INTERVAL = 1.0  # 本地轮询 Redis 的最小间隔（秒）


class StopSignal:
    """停止信号包装器。

    同时维护本地 asyncio.Event（用于同一进程内快速响应）和 Redis 远程标记
    （用于多 worker 场景）。check() 会对 Redis 做带缓存的轮询，避免每 token
    都访问 Redis；Redis 不可用时回退到内存事件表。
    """

    def __init__(
        self,
        request_id: str,
        redis: Redis | None,
        event: asyncio.Event | None = None,
    ):
        self.request_id = request_id
        self._redis = redis
        # register() 会传入 _memory_events 里登记的同一个 Event：set_stop() 的
        # 内存置位与流式循环的 is_set() 必须观察同一对象，否则同进程停止不生效。
        self._event = event if event is not None else asyncio.Event()
        self._last_check = 0.0
        self._stopped = False

    async def check(self) -> bool:
        """检查是否收到停止信号。"""
        if self._stopped or self._event.is_set():
            return True

        # 先检查内存事件（覆盖 Redis 不可用场景）
        mem_entry = _memory_events.get(self.request_id)
        if mem_entry is not None:
            _, _, event = mem_entry
            if event.is_set():
                self._stopped = True
                self._event.set()
                return True

        if self._redis is None:
            return False

        now = time.monotonic()
        if now - self._last_check < REDIS_POLL_INTERVAL:
            return False
        self._last_check = now

        try:
            raw = await self._redis.get(f"chat:stop:{self.request_id}")
            if raw and _is_redis_stop_payload_stopped(raw):
                self._stopped = True
                self._event.set()
                return True
        except Exception as exc:
            logger.warning("检查 Redis 停止信号失败: %s", exc)
        return False

    def is_set(self) -> bool:
        """同步检查本地事件（供现有代码快速判断）。"""
        return self._stopped or self._event.is_set()

    def set(self) -> None:
        """本地设置停止信号。"""
        self._stopped = True
        self._event.set()


class StopSignalService:
    """停止信号服务：Redis 优先，Redis 不可用时回退到内存。"""

    def __init__(self) -> None:
        self._redis: Redis | None | bool = None  # None=未初始化, False=禁用

    async def _get_redis(self) -> Redis | None:
        if self._redis is False:
            return None
        if self._redis is not None:
            return self._redis
        try:
            self._redis = Redis.from_url(
                settings.redis_url,
                decode_responses=True,
                socket_connect_timeout=2,
                socket_timeout=2,
                max_connections=10,
            )
            await self._redis.ping()
            logger.debug("Redis 停止信号服务已连接")
            return self._redis
        except Exception as exc:
            logger.warning("Redis 停止信号服务连接失败，回退到内存: %s", exc)
            self._redis = False
            return None

    async def register(
        self, request_id: str, conversation_id: UUID, user_id: UUID
    ) -> StopSignal:
        """注册一个停止信号，返回可用于流式循环检查的 StopSignal。"""
        redis = await self._get_redis()

        # 无论 Redis 是否可用，都向内存表注册，确保单机/Redis 故障时仍能停止。
        # 返回的 StopSignal 必须复用这里登记的同一个 Event，否则 set_stop() 置位
        # 的内存事件与 is_set() 观察的事件是两个对象，同进程停止永远不会生效。
        event = _register_memory_stop_event(request_id, conversation_id, user_id)
        signal = StopSignal(request_id, redis, event)

        if redis is not None:
            try:
                await redis.setex(
                    f"chat:stop:{request_id}",
                    STOP_KEY_TTL,
                    json.dumps(
                        {
                            "conversation_id": str(conversation_id),
                            "user_id": str(user_id),
                            "stopped": False,
                        },
                        ensure_ascii=False,
                    ),
                )
            except Exception as exc:
                logger.warning("注册 Redis 停止信号失败，已回退到内存: %s", exc)
        return signal

    async def set_stop(
        self, request_id: str, conversation_id: UUID, user_id: UUID
    ) -> bool:
        """触发指定请求 ID 的停止信号，仅当归属匹配时才生效。

        Redis key 存在且归属匹配时以 Redis 为准，同时置位本地内存事件，保证
        同进程的 is_set() 立即为 True；key 不存在（含 TTL 过期）或 Redis 异常
        时回退到内存事件表，内存归属校验通过同样生效。归属不匹配一律拒绝。
        """
        redis = await self._get_redis()
        if redis is not None:
            key = f"chat:stop:{request_id}"
            try:
                raw = await redis.get(key)
            except Exception as exc:
                logger.warning("读取 Redis 停止信号失败，回退到内存: %s", exc)
                raw = None

            if raw:
                data = _parse_redis_stop_payload(raw)
                if isinstance(data, dict):
                    if (
                        data.get("conversation_id") != str(conversation_id)
                        or data.get("user_id") != str(user_id)
                    ):
                        logger.warning(
                            "拒绝越权停止请求: request_id=%s 不属于 conversation=%s user=%s",
                            request_id,
                            conversation_id,
                            user_id,
                        )
                        return False
                    data["stopped"] = True
                    try:
                        await redis.setex(
                            key,
                            STOP_KEY_TTL,
                            json.dumps(data, ensure_ascii=False),
                        )
                    except Exception as exc:
                        logger.warning("设置 Redis 停止信号失败，回退到内存: %s", exc)
                        return _set_memory_stop_event(request_id, conversation_id, user_id)
                    # Redis 已记录：同步置位本地事件（若已登记），流式循环的
                    # is_set() 不必等下一轮 check() 轮询 Redis。
                    _set_memory_stop_event(request_id, conversation_id, user_id)
                    return True
                logger.warning(
                    "Redis 停止信号 payload 无法解析，回退到内存: request_id=%s",
                    request_id,
                )
            # key 不存在/已过期（或 Redis 异常）→ 回退内存事件表，内存同样校验归属
        return _set_memory_stop_event(request_id, conversation_id, user_id)

    async def unregister(self, request_id: str) -> None:
        """注销停止信号，清理 Redis 和内存中的残留条目。"""
        redis = await self._get_redis()
        if redis is not None:
            try:
                await redis.delete(f"chat:stop:{request_id}")
            except Exception as exc:
                logger.warning("注销 Redis 停止信号失败: %s", exc)
        _unregister_memory_stop_event(request_id)


# 内存回退：单进程/Redis 不可用场景使用
_memory_events: dict[str, tuple[UUID, UUID, asyncio.Event]] = {}


def _is_redis_stop_payload_stopped(raw: str | bytes) -> bool:
    """Return True only when the Redis stop payload explicitly says stopped."""
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="ignore")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return raw.lower() in {"1", "true", "stopped"}
    if isinstance(data, dict):
        return data.get("stopped") is True
    return data is True


def _parse_redis_stop_payload(raw: str | bytes) -> object | None:
    """解析 Redis 停止 payload；无法解析时返回 None（调用方按异常回退内存）。"""
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="ignore")
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return None


def _register_memory_stop_event(
    request_id: str, conversation_id: UUID, user_id: UUID
) -> asyncio.Event:
    event = asyncio.Event()
    _memory_events[request_id] = (conversation_id, user_id, event)
    return event


def _set_memory_stop_event(
    request_id: str, conversation_id: UUID, user_id: UUID
) -> bool:
    entry = _memory_events.get(request_id)
    if entry is None:
        return False
    registered_conv_id, registered_user_id, event = entry
    if registered_conv_id != conversation_id or registered_user_id != user_id:
        logger.warning(
            "拒绝越权停止请求: request_id=%s 不属于 conversation=%s user=%s",
            request_id,
            conversation_id,
            user_id,
        )
        return False
    event.set()
    return True


def _unregister_memory_stop_event(request_id: str) -> None:
    _memory_events.pop(request_id, None)


_stop_signal_service = StopSignalService()


def get_stop_signal_service() -> StopSignalService:
    """获取停止信号服务单例。"""
    return _stop_signal_service
