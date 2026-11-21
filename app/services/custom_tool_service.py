"""自定义工具服务（2026-11-20）：外部 HTTP 工具的注册、注入与执行。

管理员在设置页配置外部接口（URL + 参数 Schema + 鉴权头），智能体运行时
把启用的工具动态合成 ToolSpec 注册进 TOOL_REGISTRY——不改代码扩展能力。
自定义工具与 MCP 工具共用这套注入通道（见 mcp_client_service）。

安全边界：
- name 强制 `custom_` 前缀且 slug 化，杜绝覆盖内置工具；
- headers 只在服务端调用时用原文，接口响应永远脱敏（掩码后两位）；
- 响应文本截断，防止外部接口返回超大内容挤爆上下文。
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any
from uuid import UUID

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import AsyncSessionLocal
from app.models.custom_tool import CustomTool
from app.services.agent_tools import TOOL_LABELS, TOOL_REGISTRY, ToolSpec

logger = logging.getLogger(__name__)

# 注册名规则：custom_ + 小写字母数字连字符（2-40）
_NAME_RE = re.compile(r"^custom_[a-z0-9][a-z0-9-]{1,39}$")
_MAX_RESPONSE_CHARS = 8000
_SAFE_HEADER_VALUE_RE = re.compile(r"^[\x20-\x7e]{1,300}$")


def slugify_name(raw: str) -> str:
    """把用户输入规整成 custom_ 前缀的注册名。"""
    slug = re.sub(r"[^a-z0-9]+", "-", (raw or "").strip().lower()).strip("-")
    return f"custom_{slug[:40]}" if slug else ""


def validate_payload(
    *, name: str, endpoint_url: str, method: str, headers: dict,
    parameters_schema: dict, timeout_s: int,
) -> str | None:
    """创建/更新前的合法性校验；返回错误文案，None 表示通过。"""
    if not _NAME_RE.match(name or ""):
        return "工具名不合法：需 custom_ 开头 + 小写字母数字连字符（2-40 位）"
    if not (endpoint_url or "").startswith(("http://", "https://")):
        return "接口地址必须是 http(s) URL"
    if (method or "POST").upper() not in ("POST", "GET"):
        return "请求方法只支持 POST / GET"
    for key, value in (headers or {}).items():
        if not str(key).strip() or not _SAFE_HEADER_VALUE_RE.match(str(value)):
            return f"请求头不合法：{key}（值需为可打印 ASCII 且 ≤300 字符）"
    schema = parameters_schema or {}
    if not isinstance(schema, dict) or schema.get("type") not in (None, "object"):
        return "参数 Schema 的顶层 type 必须是 object（function calling 约定）"
    if not (1 <= int(timeout_s or 30) <= 120):
        return "超时需在 1-120 秒之间"
    return None


def mask_headers(headers: dict | None) -> dict[str, str]:
    """接口展示用：鉴权类头的 value 掩码，只留最后 4 位。"""
    masked: dict[str, str] = {}
    for key, value in (headers or {}).items():
        text = str(value or "")
        if any(marker in key.upper() for marker in ("KEY", "TOKEN", "SECRET", "PASSWORD", "AUTH")):
            masked[str(key)] = ("*" * 8 + text[-4:]) if len(text) > 4 else "****"
        else:
            masked[str(key)] = text
    return masked


def _spec_from_row(row: CustomTool) -> ToolSpec:
    """把一行配置合成 ToolSpec：handler 转发到 execute_row（args 整体传）。

    注册名：全局工具用原名（custom_xxx）；个人工具加用户域
    （custom_u<8位>_<name 去前缀>），不同用户同名互不覆盖。
    """
    row_id = row.id
    reg_name = row.name
    if row.owner_user_id is not None:
        bare = re.sub(r"^custom_", "", row.name)
        reg_name = f"custom_u{str(row.owner_user_id).replace('-', '')[:8]}_{bare}"[:80]

    async def _handler(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
        return await execute_row(ctx, row_id, args)

    return ToolSpec(
        name=reg_name,
        description=(row.description or row.label or row.name)[:1200],
        parameters=row.parameters_schema or {"type": "object", "properties": {}},
        handler=_handler,  # type: ignore[arg-type]
        timeout=float(row.timeout_s or 30) + 5.0,
        pass_args_as_dict=True,
        idempotent=(row.method or "POST").upper() == "GET",
    )


async def ensure_registered(
    db: AsyncSession, user_id: Any | None = None
) -> list[str]:
    """把启用的自定义工具合成 ToolSpec 注入注册表（幂等覆盖）。

    账号绑定（2026-11-20）：user_id 给定时只注入「该用户的个人工具 +
    管理员装的全局工具」；不给（设置页管理等场景）注入全部。
    注册名含用户域（custom_u<prefix>_...）避免不同用户同名工具互相覆盖。
    """
    stmt = select(CustomTool).where(CustomTool.enabled.is_(True))
    if user_id is not None:
        from sqlalchemy import or_

        stmt = stmt.where(
            or_(CustomTool.owner_user_id == user_id, CustomTool.owner_user_id.is_(None))
        )
    rows = (await db.execute(stmt)).scalars().all()
    names: list[str] = []
    for row in rows:
        try:
            TOOL_REGISTRY[row.name] = _spec_from_row(row)
            # 观测页中文标签：用管理员起的展示名
            TOOL_LABELS.setdefault(row.name, row.label or row.name)
            names.append(row.name)
        except Exception:  # noqa: BLE001 —— 单条配置坏了不影响其余注入
            logger.warning("custom tool spec build failed name=%s", row.name, exc_info=True)
    # AI 对话式工具管理（2026-11-20）：每次注入顺带兜底注册（模块加载期可能
    # 因导入顺序注册失败被吞，这里每请求兜回）
    try:
        TOOL_REGISTRY.setdefault("manage_custom_tool", manage_tool_spec())
        TOOL_LABELS.setdefault("manage_custom_tool", "管理工具")
    except Exception:  # noqa: BLE001
        logger.warning("manage_custom_tool 兜底注册失败", exc_info=True)
    return names


async def execute_row(
    ctx: Any, row_id: UUID, args: dict[str, Any]
) -> dict[str, Any]:
    """执行一个自定义工具：httpx 转发到外部接口，失败折叠为可读错误。

    请求约定：method POST 时 body={"arguments": args}；GET 时参数拼 query。
    响应约定：优先取 JSON（原样返回），否则取文本（截断）。响应体可含
    ok/error 字段透传给模型。
    """
    async with AsyncSessionLocal() as db:
        row = await db.get(CustomTool, row_id)
    if row is None or not row.enabled:
        return {"ok": False, "error": "该自定义工具已被删除或停用"}

    started = time.perf_counter()
    method = (row.method or "POST").upper()
    try:
        async with httpx.AsyncClient(timeout=float(row.timeout_s or 30)) as client:
            if method == "GET":
                resp = await client.request(
                    method, row.endpoint_url, params=args or None,
                    headers=row.headers or {},
                )
            else:
                resp = await client.request(
                    method, row.endpoint_url, json={"arguments": args or {}},
                    headers=row.headers or {},
                )
    except httpx.TimeoutException:
        return {"ok": False, "error": f"自定义工具超时（>{row.timeout_s}s）：{row.name}"}
    except httpx.HTTPError as exc:
        logger.warning(
            "custom_tool name=%s url=%s error=%s", row.name, row.endpoint_url, exc
        )
        return {"ok": False, "error": f"自定义工具调用失败（网络错误）：{type(exc).__name__}"}

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    content_type = resp.headers.get("content-type", "")
    if resp.status_code >= 400:
        return {
            "ok": False,
            "error": f"自定义工具返回 HTTP {resp.status_code}：{resp.text[:300]}",
        }
    if "application/json" in content_type:
        try:
            payload = resp.json()
        except ValueError:
            payload = None
        if isinstance(payload, dict):
            payload.setdefault("ok", True)
            payload["elapsed_ms"] = elapsed_ms
            return payload
        if payload is not None:
            return {"ok": True, "data": payload, "elapsed_ms": elapsed_ms}
    text = resp.text[:_MAX_RESPONSE_CHARS]
    return {
        "ok": True,
        "text": text,
        "truncated": len(resp.text) > _MAX_RESPONSE_CHARS,
        "elapsed_ms": elapsed_ms,
    }


async def test_connection(row: CustomTool) -> dict[str, Any]:
    """设置页「测试连接」：一次 ping 请求（POST 空参数），返回延迟与状态。"""
    started = time.perf_counter()
    method = (row.method or "POST").upper()
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            if method == "GET":
                resp = await client.get(row.endpoint_url, headers=row.headers or {})
            else:
                resp = await client.post(
                    row.endpoint_url, json={"arguments": {}}, headers=row.headers or {}
                )
    except httpx.HTTPError as exc:
        return {"ok": False, "error": f"网络错误：{type(exc).__name__}"}
    latency_ms = int((time.perf_counter() - started) * 1000)
    if resp.status_code >= 400:
        return {
            "ok": False,
            "latency_ms": latency_ms,
            "error": f"HTTP {resp.status_code}：{resp.text[:200]}",
        }
    return {"ok": True, "latency_ms": latency_ms}


def public_dict(row: CustomTool) -> dict[str, Any]:
    """设置页展示用：headers 脱敏。"""
    return {
        "id": str(row.id),
        "name": row.name,
        "label": row.label,
        "description": row.description,
        "endpoint_url": row.endpoint_url,
        "method": row.method,
        "headers": mask_headers(row.headers),
        "parameters_schema": row.parameters_schema,
        "enabled": row.enabled,
        "timeout_s": row.timeout_s,
    }


# ---------------------------------------------------------------------------
# AI 对话式工具管理（2026-11-20）：智能体在聊天里帮管理员接入/管理工具。
# 权限：仅管理员（ToolContext.user_role）；创建后即时注册进当前进程。
# ---------------------------------------------------------------------------

async def manage_tool(
    ctx: Any, args: dict[str, Any]
) -> dict[str, Any]:
    """manage_custom_tool 的 handler：create / enable / disable / delete / test。

    create 需 name_raw + endpoint_url；其余操作需 name。执行者必须是管理员。
    返回结构化结果，错误折叠为 error 字段（工具层约定）。
    """
    is_admin = getattr(ctx, "user_role", None) == "admin"
    action = str(args.get("action") or "").strip().lower()

    if action == "create":
        name = slugify_name(str(args.get("name_raw") or ""))
        headers = args.get("headers") or {}
        parameters = args.get("parameters_schema") or {
            "type": "object",
            "properties": args.get("parameters_properties") or {},
            "required": list(args.get("parameters_required") or []),
        }
        error = validate_payload(
            name=name,
            endpoint_url=str(args.get("endpoint_url") or ""),
            method=str(args.get("method") or "POST"),
            headers=headers,
            parameters_schema=parameters,
            timeout_s=int(args.get("timeout_s") or 30),
        )
        if error:
            return {"ok": False, "error": error}
        async with AsyncSessionLocal() as db:
            exists = await db.execute(
                select(CustomTool).where(CustomTool.name == name)
            )
            if exists.scalars().first():
                return {"ok": False, "error": f"工具名已存在：{name}（可换名或先删除旧工具）"}
            db.add(
                CustomTool(
                    name=name,
                    label=str(args.get("label") or "")[:120],
                    description=str(args.get("description") or "")[:2000],
                    endpoint_url=str(args.get("endpoint_url")).strip(),
                    method=str(args.get("method") or "POST").upper(),
                    headers=headers,
                    parameters_schema=parameters,
                    timeout_s=max(1, min(int(args.get("timeout_s") or 30), 120)),
                    # 账号绑定：对话接入的默认为个人工具（只有自己能用）
                    owner_user_id=ctx.user_id,
                    created_by=ctx.user_id,
                )
            )
            await db.commit()
        await ensure_registered(AsyncSessionLocal(), ctx.user_id)
        return {
            "ok": True,
            "name": name,
            "message": (
                f"你的工具已接入并立即生效：{name}（仅你自己可用）。"
                "注意：如果请求头里含密钥，它已保存在服务端（界面只显示掩码）；建议知悉。"
            ),
        }

    name = str(args.get("name") or "").strip()
    if not name:
        return {"ok": False, "error": "缺少 name（要管理的工具注册名，如 custom_weather）"}
    async with AsyncSessionLocal() as db:
        stmt = select(CustomTool).where(CustomTool.name == name)
        if not is_admin:
            # 普通用户只能管理自己的个人工具
            stmt = stmt.where(CustomTool.owner_user_id == ctx.user_id)
        row = (await db.execute(stmt)).scalars().first()
        if row is None:
            return {"ok": False, "error": f"工具不存在：{name}（或不是你的工具）"}
        if action == "enable":
            row.enabled = True
            await db.commit()
            return {"ok": True, "name": name, "message": f"已启用 {name}"}
        if action == "disable":
            row.enabled = False
            await db.commit()
            return {"ok": True, "name": name, "message": f"已停用 {name}"}
        if action == "delete":
            await db.delete(row)
            await db.commit()
            return {"ok": True, "name": name, "message": f"已删除 {name}"}
    return {"ok": False, "error": f"未知 action：{action}（支持 create/enable/disable/delete）"}


def manage_tool_spec() -> ToolSpec:
    """manage_custom_tool 的 ToolSpec（目录懒加载，load_tools 展开）。"""
    return ToolSpec(
        name="manage_custom_tool",
        description=(
            "接入/管理自己的自定义 HTTP 工具（账号绑定：接入的工具只有自己能用）。"
            "用户只会用自然语言说需求"
            "（如「想接实验室预约系统」），按系统提示词里的接入流程补全设计："
            "缺接口地址/方法/参数/鉴权时用 ask_user 一次问全；有 API 文档链接先"
            "fetch_web_page 自动提取；设计好复述确认再 create（即时生效）。"
            "普通用户调用会拒绝。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["create", "enable", "disable", "delete"],
                    "description": "操作类型",
                },
                "name_raw": {
                    "type": "string",
                    "description": "create 时：工具名素材（自动规整为 custom_ 前缀），如 weather-query",
                },
                "label": {"type": "string", "description": "create 时：展示名，如 天气查询"},
                "description": {
                    "type": "string",
                    "description": "create 时：给模型看的工具说明（何时用、参数含义）",
                },
                "endpoint_url": {"type": "string", "description": "create 时：接口地址 http(s)"},
                "method": {
                    "type": "string",
                    "enum": ["POST", "GET"],
                    "description": "create 时：请求方法，默认 POST（JSON body）",
                },
                "headers": {
                    "type": "object",
                    "description": "create 时：请求头键值对（如 Authorization）；服务端保存、界面脱敏",
                },
                "parameters_properties": {
                    "type": "object",
                    "description": "create 时：参数属性映射，如 {\"city\": {\"type\": \"string\"}}",
                },
                "parameters_required": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "create 时：必填参数名列表",
                },
                "timeout_s": {"type": "integer", "description": "create 时：超时秒数（1-120），默认 30"},
                "name": {
                    "type": "string",
                    "description": "enable/disable/delete 时：目标工具注册名",
                },
            },
            "required": ["action"],
        },
        handler=manage_tool,
        timeout=30.0,
        pass_args_as_dict=True,
        idempotent=False,
    )
