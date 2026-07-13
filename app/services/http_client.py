"""HTTP 客户端管理。

提供应用级复用的 httpx.AsyncClient，减少重复 TCP/TLS 握手带来的延迟。
同时兼容 Celery worker（每个任务可能运行在不同事件循环中）。
"""

import asyncio
import logging
from typing import Any

import httpx

from app.config import get_settings

logger = logging.getLogger(__name__)
settings = get_settings()

# 当前事件循环 -> AsyncClient 的映射
_client_cache: dict[int, httpx.AsyncClient] = {}


def _get_client_key() -> int:
    """返回当前事件循环的标识，用于按 loop 缓存 client。"""
    try:
        return id(asyncio.get_running_loop())
    except RuntimeError:
        return 0


def _create_client() -> httpx.AsyncClient:
    """创建配置好的 AsyncClient。"""
    limits = httpx.Limits(
        max_connections=settings.http_max_connections,
        max_keepalive_connections=settings.http_max_keepalive_connections,
    )
    timeout = httpx.Timeout(
        connect=settings.http_connect_timeout,
        read=settings.http_read_timeout,
        write=settings.http_write_timeout,
        pool=settings.http_pool_timeout,
    )
    return httpx.AsyncClient(
        http2=settings.http_http2_enabled,
        limits=limits,
        timeout=timeout,
        follow_redirects=True,
    )


def _cleanup_closed_clients() -> None:
    """清理已关闭的 client，避免 is_closed 的残留条目占用缓存。"""
    closed_keys = [key for key, client in _client_cache.items() if client.is_closed]
    for key in closed_keys:
        _client_cache.pop(key, None)


def get_async_client() -> httpx.AsyncClient:
    """获取当前事件循环的 AsyncClient（不存在则自动创建）。"""
    _cleanup_closed_clients()
    key = _get_client_key()
    client = _client_cache.get(key)
    if client is None or client.is_closed:
        client = _create_client()
        _client_cache[key] = client
        logger.debug("创建新的 AsyncClient (loop=%s)", key)
    return client


async def close_async_client() -> None:
    """关闭所有缓存的 AsyncClient，通常在应用关闭时调用。"""
    clients = list(_client_cache.values())
    _client_cache.clear()
    for client in clients:
        try:
            if not client.is_closed:
                await client.aclose()
        except Exception as exc:
            logger.warning("关闭 AsyncClient 失败: %s", exc)


async def safe_post(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    json: dict[str, Any] | None = None,
    timeout: float | httpx.Timeout | None = None,
    follow_redirects: bool = True,
) -> httpx.Response:
    """使用共享 client 发送 POST 请求。"""
    client = get_async_client()
    return await client.post(
        url, headers=headers, json=json, timeout=timeout, follow_redirects=follow_redirects
    )


async def safe_get(
    url: str,
    *,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float | httpx.Timeout | None = None,
    follow_redirects: bool = True,
) -> httpx.Response:
    """使用共享 client 发送 GET 请求。"""
    client = get_async_client()
    return await client.get(
        url, params=params, headers=headers, timeout=timeout, follow_redirects=follow_redirects
    )
