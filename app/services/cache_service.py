"""搜索缓存服务。"""

import hashlib
import json
import logging
from typing import Any

from redis.asyncio import Redis

from app.config import get_settings

logger = logging.getLogger(__name__)
settings = get_settings()


def build_qa_cache_key(direction: str | None, query: str, web: bool = False) -> str:
    """构造普通知识问答的缓存 key，按研究方向与是否联网检索隔离。

    同方向内相同问题命中同一缓存；不同方向即使问法相同也互不干扰，
    避免跨方向答案污染。是否联网会改变答案内容（网页上下文 vs 纯模型知识），
    因此作为独立维度写入 key。query 归一化（小写去空白）后取 md5 前缀。
    """
    normalized = " ".join(query.strip().lower().split())
    digest = hashlib.md5(normalized.encode("utf-8")).hexdigest()[:16]
    scope = "web" if web else "plain"
    return f"qa:{direction or 'none'}:{scope}:{digest}"


def build_search_cache_key(kind: str, query: str, direction: str | None = None) -> str:
    """Build a stable cache key for external web or academic search results."""
    normalized = " ".join(query.strip().lower().split())
    digest = hashlib.md5(normalized.encode("utf-8")).hexdigest()[:16]
    return f"search:{kind}:{direction or 'none'}:{digest}"


class SearchCache:
    """基于 Redis 的搜索结果缓存，连接失败时自动禁用。"""

    def __init__(self) -> None:
        self._client: Redis | None | bool = None

    async def _get_client(self) -> Redis | None:
        if self._client is False:
            return None
        if self._client is not None:
            return self._client
        if not settings.search_cache_enabled:
            self._client = False
            return None
        try:
            self._client = Redis.from_url(
                settings.redis_url,
                decode_responses=True,
                socket_connect_timeout=2,
                socket_timeout=2,
                max_connections=10,
            )
            await self._client.ping()
            return self._client
        except Exception as exc:
            logger.warning("Redis 连接失败，搜索缓存禁用: %s", exc)
            self._client = False
            return None

    async def get_json(self, key: str) -> Any | None:
        client = await self._get_client()
        if not client:
            return None
        try:
            raw = await client.get(key)
            return json.loads(raw) if raw else None
        except Exception as exc:
            logger.warning("缓存读取失败 %s: %s", key, exc)
            return None

    async def set_json(
        self,
        key: str,
        value: Any,
        ttl: int | None = None,
    ) -> None:
        client = await self._get_client()
        if not client:
            return
        if ttl is None:
            ttl = settings.search_cache_ttl_seconds
        try:
            await client.setex(key, ttl, json.dumps(value, ensure_ascii=False))
        except Exception as exc:
            logger.warning("缓存写入失败 %s: %s", key, exc)

    async def close(self) -> None:
        if isinstance(self._client, Redis):
            await self._client.close()
            self._client = False


_search_cache = SearchCache()


def get_search_cache() -> SearchCache:
    return _search_cache
