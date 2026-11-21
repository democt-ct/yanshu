"""MCP 客户端服务（2026-11-20）：接入远程 MCP server，工具映射进智能体。

管理员在设置页配置 MCP server（Streamable HTTP / SSE 端点 + 鉴权头），
智能体运行时连接 server 发现工具（list_tools），把每个工具动态合成
ToolSpec 注入注册表——模型可以直接调用外部 MCP 生态的能力。

与自定义 HTTP 工具共用注入通道（见 custom_tool_service）；连接按 server
做进程内 TTL 缓存：工具清单 60 秒内复用（MCP 握手 1-3s，避免每请求重连），
工具调用时实时连接（会话参数随调用变化，MCP 会话本身无状态化使用）。
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import AsyncSessionLocal
from app.models.custom_tool import McpServer
from app.services.agent_tools import TOOL_LABELS, TOOL_REGISTRY, ToolSpec

logger = logging.getLogger(__name__)

# server 注册名：mcp_<slug>；工具注册名：mcp_<serverslug>_<toolname>
_SERVER_SLUG_RE = re.compile(r"^mcp-[a-z0-9][a-z0-9-]{1,30}$")
_TOOL_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
# 工具清单缓存：<server_id> → (expires_at, specs)
_TOOLS_CACHE_TTL_S = 60.0
_tools_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
_MAX_RESPONSE_CHARS = 8000


def slugify_server_name(raw: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (raw or "").strip().lower()).strip("-")
    return f"mcp-{slug[:30]}" if slug else ""


def validate_server(*, name: str, endpoint_url: str, headers: dict, timeout_s: int) -> str | None:
    if not _SERVER_SLUG_RE.match(name or ""):
        return "Server 名不合法：需 mcp- 开头 + 小写字母数字连字符（2-30 位）"
    if not (endpoint_url or "").startswith(("http://", "https://")):
        return "端点必须是 http(s) URL"
    for key, value in (headers or {}).items():
        if not str(key).strip() or len(str(value)) > 300:
            return f"请求头不合法：{key}"
    if not (1 <= int(timeout_s or 60) <= 300):
        return "超时需在 1-300 秒之间"
    return None


def mask_headers(headers: dict | None) -> dict[str, str]:
    from app.services.custom_tool_service import mask_headers as _mask

    return _mask(headers)


def public_dict(row: McpServer) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "name": row.name,
        "label": row.label,
        "endpoint_url": row.endpoint_url,
        "headers": mask_headers(row.headers),
        "enabled": row.enabled,
        "timeout_s": row.timeout_s,
    }


def _invalidate_cache(server_id: UUID | str | None = None) -> None:
    if server_id is None:
        _tools_cache.clear()
    else:
        _tools_cache.pop(str(server_id), None)


async def _with_session(row: McpServer, action: Any) -> Any:
    """连接 MCP server（Streamable HTTP 优先，SSE 兜底）并执行动作。

    action: async (session) -> Any；连接失败折叠为 RuntimeError（中文可读）。
    """
    from mcp import ClientSession
    from mcp.client.sse import sse_client
    from mcp.client.streamable_http import streamable_http_client

    timeout = float(row.timeout_s or 60)
    headers = {str(k): str(v) for k, v in (row.headers or {}).items()}
    last_error: Exception | None = None
    for transport in ("streamable_http", "sse"):
        try:
            if transport == "streamable_http":
                # mcp 2.x：鉴权头通过自定义 httpx2 客户端注入（client 本身不带 headers 参数）
                import httpx2

                http_client = httpx2.AsyncClient(headers=headers, timeout=timeout)
                cm = streamable_http_client(row.endpoint_url, http_client=http_client)
            else:
                cm = sse_client(row.endpoint_url, headers=headers)
            async with cm as streams, ClientSession(*streams) as session:
                await asyncio.wait_for(session.initialize(), timeout=timeout)
                return await asyncio.wait_for(action(session), timeout=timeout)
        except Exception as exc:  # noqa: BLE001 —— 逐传输降级
            last_error = exc
            logger.info("mcp %s via %s failed: %s", row.name, transport, exc)
    raise RuntimeError(
        f"MCP server 连接失败（已尝试 streamable-http 与 SSE）：{type(last_error).__name__}: "
        f"{str(last_error)[:200]}"
    )


async def _fetch_tools(row: McpServer) -> list[dict[str, Any]]:
    """连接 server 发现工具：返回 [{name, description, schema}]；带 TTL 缓存。"""
    cached = _tools_cache.get(str(row.id))
    if cached and time.monotonic() < cached[0]:
        return cached[1]

    def _collect(session: Any) -> Any:
        return session  # 直接复用会话在 async 侧处理

    async def _do(session: Any) -> list[dict[str, Any]]:
        result = await session.list_tools()
        tools: list[dict[str, Any]] = []
        for tool in getattr(result, "tools", []) or []:
            schema = getattr(tool, "inputSchema", None)
            tools.append(
                {
                    "name": str(getattr(tool, "name", "") or ""),
                    "description": str(getattr(tool, "description", "") or "")[:1200],
                    "schema": schema if isinstance(schema, dict) else {"type": "object", "properties": {}},
                }
            )
        return tools

    try:
        tools = await _with_session(row, _do)
    except RuntimeError:
        raise
    except Exception as exc:  # noqa: BLE001 —— 兜底折叠
        raise RuntimeError(f"MCP 工具发现失败：{type(exc).__name__}: {str(exc)[:200]}") from exc

    _tools_cache[str(row.id)] = (time.monotonic() + _TOOLS_CACHE_TTL_S, tools)
    return tools


def _server_slug(row: McpServer) -> str:
    raw = re.sub(r"^mcp-", "", row.name)
    return re.sub(r"[^a-z0-9-]", "", raw) or "srv"


async def ensure_registered(db: AsyncSession) -> list[str]:
    """把启用的 MCP server 的工具发现并注入注册表（幂等）。

    单个 server 连不上只记警告，不影响其余 server 与主流程。
    返回注入的工具注册名列表。
    """
    rows = (
        (await db.execute(select(McpServer).where(McpServer.enabled.is_(True)))).scalars().all()
    )
    names: list[str] = []
    for row in rows:
        try:
            tools = await _fetch_tools(row)
        except RuntimeError as exc:
            logger.warning("mcp server %s 不可用：%s", row.name, exc)
            continue
        prefix = _server_slug(row)
        for tool in tools:
            tool_name = str(tool.get("name") or "")
            if not _TOOL_NAME_RE.match(tool_name):
                continue
            reg_name = f"mcp_{prefix}_{tool_name}"
            tool_row_id = row.id

            async def _handler(ctx: Any, args: dict[str, Any], _rid=tool_row_id, _tn=tool_name) -> dict[str, Any]:
                return await execute_tool(ctx, _rid, _tn, args)

            TOOL_REGISTRY[reg_name] = ToolSpec(
                name=reg_name,
                description=(
                    f"[MCP:{row.label or row.name}] {tool.get('description') or tool_name}"
                )[:1200],
                parameters=tool.get("schema") or {"type": "object", "properties": {}},
                handler=_handler,  # type: ignore[arg-type]
                timeout=float(row.timeout_s or 60) + 5.0,
                pass_args_as_dict=True,
            )
            TOOL_LABELS.setdefault(reg_name, f"MCP·{tool_name}")
            names.append(reg_name)
    return names


async def execute_tool(
    ctx: Any, server_id: UUID, tool_name: str, args: dict[str, Any]
) -> dict[str, Any]:
    """调用 MCP server 上的一个工具：实时连接，返回文本化结果。"""
    async with AsyncSessionLocal() as db:
        row = await db.get(McpServer, server_id)
    if row is None or not row.enabled:
        return {"ok": False, "error": "该 MCP server 已被删除或停用"}
    started = time.perf_counter()

    async def _do(session: Any) -> dict[str, Any]:
        result = await session.call_tool(tool_name, arguments=args or {})
        texts: list[str] = []
        for item in getattr(result, "content", []) or []:
            text = getattr(item, "text", None)
            if text:
                texts.append(str(text))
        is_error = bool(getattr(result, "isError", False) or False)
        joined = "\n".join(texts)[:_MAX_RESPONSE_CHARS]
        if is_error:
            return {"ok": False, "error": joined or "MCP 工具返回错误"}
        return {"ok": True, "text": joined, "truncated": len("\n".join(texts)) > _MAX_RESPONSE_CHARS}

    try:
        result = await _with_session(row, _do)
    except RuntimeError as exc:
        return {"ok": False, "error": str(exc)}
    result["elapsed_ms"] = int((time.perf_counter() - started) * 1000)
    return result


async def test_connection(row: McpServer) -> dict[str, Any]:
    """设置页「测试连接」：连接并发现工具，返回工具数与延迟。"""
    started = time.perf_counter()
    try:
        tools = await _fetch_tools(row)
    except RuntimeError as exc:
        _invalidate_cache(row.id)
        return {"ok": False, "error": str(exc)}
    _invalidate_cache(row.id)
    return {
        "ok": True,
        "latency_ms": int((time.perf_counter() - started) * 1000),
        "tools": len(tools),
        "tool_names": [t.get("name") for t in tools[:10]],
    }
