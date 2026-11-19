"""渐进式工具披露的工具加载缓存。

规则（2026-11-19 用户拍板）：
- 高频工具常驻，不走目录；只有低频/重型/描述长的工具进目录懒加载；
- 展开过的工具按「用户 + 会话」缓存，后续消息不再重复 load_tools；
- 白名单仍是外层边界：缓存与目录都只能落在白名单内（调用方负责求交集）。

Redis 不可用时 fail-open（当作没有缓存），不影响主流程。
"""

from __future__ import annotations

import logging
from uuid import UUID

import redis.asyncio as aioredis

from app.config import get_settings

logger = logging.getLogger(__name__)

_KEY_TTL_S = 7 * 24 * 3600  # 会话一周不活跃即失效
_client: aioredis.Redis | None = None


def _get_client() -> aioredis.Redis:
    global _client
    if _client is None:
        _client = aioredis.from_url(
            get_settings().redis_url, decode_responses=True
        )
    return _client


def _key(user_id: UUID, conversation_id: UUID) -> str:
    return f"agent-tools:loaded:{user_id}:{conversation_id}"


async def get_loaded(user_id: UUID, conversation_id: UUID) -> set[str]:
    """取该会话已展开过的工具（Redis 故障时返回空集）。"""
    try:
        members = await _get_client().smembers(_key(user_id, conversation_id))
        return {str(item) for item in members or []}
    except Exception:
        logger.warning("工具加载缓存读取失败（忽略）", exc_info=True)
        return set()


async def add_loaded(
    user_id: UUID, conversation_id: UUID, names: set[str] | list[str]
) -> None:
    """记录本会话展开过的工具（幂等，失败不影响主流程）。"""
    values = [str(name) for name in names or [] if str(name).strip()]
    if not values:
        return
    try:
        client = _get_client()
        key = _key(user_id, conversation_id)
        await client.sadd(key, *values)
        await client.expire(key, _KEY_TTL_S)
    except Exception:
        logger.warning("工具加载缓存写入失败（忽略）", exc_info=True)
