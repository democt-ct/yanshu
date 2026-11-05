"""SSE 断线续传存储（PLAN 批次 D）：按 request_id 保存事件流原文，重连回放。

- 流式响应包装层对每个事件帧做 seq 编号并追加到 Redis 列表 `sse:{request_id}`
  （LTRIM 保留最近 4000 帧，TTL 15 分钟）；
- 前端断线重连带 `last_event_id` 调 /stream/resume，从该序号之后回放，
  期间继续轮询新帧直到 [DONE]/[ERROR]——**不重跑 LLM、不重复扣费**；
- Redis 不可用时静默降级（不影响正常流式）。
"""

from __future__ import annotations

import logging

import redis as redis_sync

from app.config import get_settings

logger = logging.getLogger(__name__)

_MAX_EVENTS = 4000
_TTL_S = 900

_client: redis_sync.Redis | bool | None = None


def _get_client() -> redis_sync.Redis | None:
    """惰性同步客户端；连接失败返回 None（调用方降级）。"""
    global _client
    if _client is False:
        return None
    if _client is None:
        try:
            _client = redis_sync.Redis.from_url(
                get_settings().redis_url,
                decode_responses=True,
                socket_timeout=2,
                socket_connect_timeout=2,
            )
            _client.ping()
        except Exception:
            logger.warning("SSE 回放存储不可用（Redis 连接失败），续传降级关闭")
            _client = False
            return None
    return _client


def _key(request_id: str) -> str:
    return f"sse:{request_id}"


def append_frame(request_id: str, frame: str) -> int | None:
    """追加一帧，返回序号（从 1 起）；失败返回 None。"""
    client = _get_client()
    if client is None:
        return None
    try:
        key = _key(request_id)
        seq = int(client.rpush(key, frame))
        client.ltrim(key, -_MAX_EVENTS, -1)
        client.expire(key, _TTL_S)
        return seq
    except Exception:
        logger.debug("SSE 回放写入失败 request_id=%s", request_id, exc_info=True)
        return None


def read_after(request_id: str, last_seq: int) -> list[tuple[int, str]]:
    """读取序号 > last_seq 的全部帧（返回 (seq, frame) 列表）。"""
    client = _get_client()
    if client is None:
        return []
    try:
        key = _key(request_id)
        total = client.llen(key)
        if not total or last_seq >= total:
            return []
        frames = client.lrange(key, max(0, last_seq), -1)
        return [(last_seq + 1 + i, str(frame)) for i, frame in enumerate(frames)]
    except Exception:
        logger.debug("SSE 回放读取失败 request_id=%s", request_id, exc_info=True)
        return []
