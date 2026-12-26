"""系统设置路由：按功能拆分为独立子页面（模型档案 / 自定义工具 / MCP 服务 / 注册与账号 / 个人资料）。

可见性：模型档案、自定义工具、MCP 服务所有登录用户可见（非管理员只读），写操作恒为 `require_admin`；
注册与账号管理仅管理员可写。
"""

from __future__ import annotations

import json
import logging
from uuid import UUID

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import select

from app.database import AsyncSessionLocal
from app.dependencies import get_current_user, require_admin
from app.models.custom_tool import CustomTool, McpServer
from app.models.user import User
from app.schemas.auth import UserRegister
from app.services import (
    auth_service,
    custom_tool_service,
    llm_profile_service,
    mcp_client_service,
    registration_service,
)
from app.templating import templates

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/settings", tags=["settings"])


def _is_htmx(request: Request) -> bool:
    return request.headers.get("HX-Request") == "true"


# ---------------------------------------------------------------------------
# 1. 模型档案（/settings 与 /settings/models）
# ---------------------------------------------------------------------------


async def _panel_response(
    request: Request, current_user: User, *, error: str | None = None
) -> HTMLResponse:
    """渲染模型档案面板片段（HTMX 局部刷新用）。"""
    profiles = [p.public_dict() for p in llm_profile_service.available_profiles()]
    active = await llm_profile_service.resolve_active(force=True)
    return templates.TemplateResponse(
        request,
        "settings/llm_panel.html",
        {
            "user": current_user,
            "profiles": profiles,
            "active": active.public_dict() if active else None,
            "error": error,
        },
    )


@router.get("", response_class=HTMLResponse)
@router.get("/models", response_class=HTMLResponse)
async def settings_page(
    request: Request,
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """模型档案设置页（默认设置入口）。"""
    profiles = [p.public_dict() for p in llm_profile_service.available_profiles()]
    active = await llm_profile_service.resolve_active(force=True)
    return templates.TemplateResponse(
        request,
        "settings/settings.html",
        {
            "user": current_user,
            "active_tab": "models",
            "profiles": profiles,
            "active": active.public_dict() if active else None,
        },
    )


@router.post("/llm/active")
async def switch_active_profile(
    request: Request,
    profile: str = Form(...),
    current_user: User = Depends(require_admin),
) -> Response:
    """切换生效模型档案（仅管理员）。HTMX 返回面板片段；普通表单回 303 重定向。"""
    try:
        applied = await llm_profile_service.set_active(profile.strip(), current_user.id)
    except ValueError as exc:
        if _is_htmx(request):
            return await _panel_response(request, current_user, error=str(exc))
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    logger.info(
        "管理员 %s 切换模型档案 → %s（model=%s）", current_user.email, applied.name, applied.model
    )
    if _is_htmx(request):
        return await _panel_response(request, current_user)
    return RedirectResponse("/settings", status_code=303)


@router.post("/llm/test")
async def test_llm_profile(
    request: Request,
    profile: str = Form(...),
    current_user: User = Depends(require_admin),
) -> HTMLResponse:
    """对指定档案做一次连通性测试（仅管理员），返回结果片段（不含 key）。"""
    target = next(
        (p for p in llm_profile_service.available_profiles() if p.name == profile.strip()), None
    )
    if target is None:
        result: dict[str, object] = {"ok": False, "error": f"未知模型档案：{profile}"}
    else:
        result = await llm_profile_service.test_profile(target)
    return templates.TemplateResponse(
        request,
        "settings/llm_test_result.html",
        {"result": result, "profile_label": target.label if target else profile.strip()},
    )


# ---------------------------------------------------------------------------
# 2. 自定义 HTTP 工具（/settings/tools） & 3. MCP 服务（/settings/mcp）
# ---------------------------------------------------------------------------


async def _load_custom_tools() -> list[dict]:
    async with AsyncSessionLocal() as db:
        tools = (
            (await db.execute(select(CustomTool).order_by(CustomTool.created_at))).scalars().all()
        )
    return [custom_tool_service.public_dict(t) for t in tools]


async def _load_mcp_servers() -> list[dict]:
    async with AsyncSessionLocal() as db:
        servers = (
            (await db.execute(select(McpServer).order_by(McpServer.created_at))).scalars().all()
        )
    return [mcp_client_service.public_dict(s) for s in servers]


async def _custom_tools_panel_response(
    request: Request,
    current_user: User,
    *,
    error: str | None = None,
    notice: str | None = None,
) -> HTMLResponse:
    tools = await _load_custom_tools()
    return templates.TemplateResponse(
        request,
        "settings/custom_tools_panel.html",
        {"user": current_user, "tools": tools, "error": error, "notice": notice},
    )


async def _mcp_panel_response(
    request: Request,
    current_user: User,
    *,
    error: str | None = None,
    notice: str | None = None,
) -> HTMLResponse:
    servers = await _load_mcp_servers()
    return templates.TemplateResponse(
        request,
        "settings/mcp_panel.html",
        {"user": current_user, "servers": servers, "error": error, "notice": notice},
    )


def _parse_json_form(raw: str | None, field_label: str) -> dict:
    """表单里的 JSON 文本 → dict；空串视为空对象。"""
    raw = (raw or "").strip() or "{}"
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise ValueError(f"{field_label} 不是合法 JSON：{exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError(f"{field_label} 必须是 JSON 对象")
    return parsed


@router.get("/tools", response_class=HTMLResponse)
async def settings_tools_page(
    request: Request,
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """独立子页：自定义 HTTP 工具管理。"""
    tools = await _load_custom_tools()
    return templates.TemplateResponse(
        request,
        "settings/tools_page.html",
        {"user": current_user, "active_tab": "tools", "tools": tools},
    )


@router.get("/mcp", response_class=HTMLResponse)
async def settings_mcp_page(
    request: Request,
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """独立子页：MCP Server 管理。"""
    servers = await _load_mcp_servers()
    return templates.TemplateResponse(
        request,
        "settings/mcp_page.html",
        {"user": current_user, "active_tab": "mcp", "servers": servers},
    )


@router.get("/tools-panel")
async def tools_panel(
    request: Request,
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """自定义 HTTP 工具面板片段（HTMX 局部刷新）。"""
    return await _custom_tools_panel_response(request, current_user)


@router.get("/mcp-panel")
async def mcp_panel(
    request: Request,
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """MCP 服务面板片段（HTMX 局部刷新）。"""
    return await _mcp_panel_response(request, current_user)


@router.post("/custom-tools")
async def create_custom_tool(
    request: Request,
    name_raw: str = Form(...),
    label: str = Form(""),
    description: str = Form(""),
    endpoint_url: str = Form(...),
    method: str = Form("POST"),
    headers_json: str = Form("{}"),
    parameters_json: str = Form("{}"),
    timeout_s: int = Form(30),
    current_user: User = Depends(require_admin),
) -> Response:
    """新增自定义 HTTP 工具（仅管理员）。"""
    error: str | None = None
    notice: str | None = None
    try:
        name = custom_tool_service.slugify_name(name_raw)
        headers = _parse_json_form(headers_json, "请求头")
        parameters = _parse_json_form(parameters_json, "参数 Schema")
        error = custom_tool_service.validate_payload(
            name=name,
            endpoint_url=endpoint_url,
            method=method,
            headers=headers,
            parameters_schema=parameters,
            timeout_s=timeout_s,
        )
        if not error:
            async with AsyncSessionLocal() as db:
                exists = await db.scalar(select(CustomTool).where(CustomTool.name == name))
                if exists:
                    error = f"工具名已存在：{name}"
                else:
                    db.add(
                        CustomTool(
                            name=name,
                            label=label.strip()[:120],
                            description=description.strip()[:2000],
                            endpoint_url=endpoint_url.strip(),
                            method=method.upper(),
                            headers=headers,
                            parameters_schema=parameters,
                            timeout_s=max(1, min(int(timeout_s), 120)),
                            created_by=current_user.id,
                        )
                    )
                    await db.commit()
                    notice = f"已添加自定义工具：{name}"
            logger.info("管理员 %s 新增自定义工具 %s", current_user.email, name)
    except ValueError as exc:
        error = str(exc)
    if _is_htmx(request):
        return await _custom_tools_panel_response(
            request, current_user, error=error, notice=notice
        )
    if error:
        raise HTTPException(status_code=400, detail=error)
    return RedirectResponse("/settings/tools", status_code=303)


@router.post("/custom-tools/{tool_id}/toggle")
async def toggle_custom_tool(
    request: Request,
    tool_id: UUID,
    current_user: User = Depends(require_admin),
) -> Response:
    """启用/停用（仅管理员）。"""
    async with AsyncSessionLocal() as db:
        row = await db.get(CustomTool, tool_id)
        if row is None:
            raise HTTPException(status_code=404, detail="工具不存在")
        row.enabled = not row.enabled
        await db.commit()
        enabled, name = row.enabled, row.name
    logger.info("管理员 %s %s 自定义工具 %s", current_user.email, "启用" if enabled else "停用", name)
    if _is_htmx(request):
        return await _custom_tools_panel_response(request, current_user)
    return RedirectResponse("/settings/tools", status_code=303)


@router.post("/custom-tools/{tool_id}/delete")
async def delete_custom_tool(
    request: Request,
    tool_id: UUID,
    current_user: User = Depends(require_admin),
) -> Response:
    """删除（仅管理员）。"""
    async with AsyncSessionLocal() as db:
        row = await db.get(CustomTool, tool_id)
        if row is None:
            raise HTTPException(status_code=404, detail="工具不存在")
        name = row.name
        await db.delete(row)
        await db.commit()
    logger.info("管理员 %s 删除自定义工具 %s", current_user.email, name)
    if _is_htmx(request):
        return await _custom_tools_panel_response(request, current_user, notice=f"已删除工具：{name}")
    return RedirectResponse("/settings/tools", status_code=303)


@router.post("/custom-tools/{tool_id}/test")
async def test_custom_tool(
    request: Request,
    tool_id: UUID,
    current_user: User = Depends(require_admin),
) -> HTMLResponse:
    """测试连接（仅管理员）：一次 ping 请求，返回结果片段。"""
    async with AsyncSessionLocal() as db:
        row = await db.get(CustomTool, tool_id)
    if row is None:
        result = {"ok": False, "error": "工具不存在"}
    else:
        result = await custom_tool_service.test_connection(row)
    return templates.TemplateResponse(
        request, "settings/tool_test_result.html", {"result": result}
    )


@router.post("/mcp-servers")
async def create_mcp_server(
    request: Request,
    name_raw: str = Form(...),
    label: str = Form(""),
    endpoint_url: str = Form(...),
    headers_json: str = Form("{}"),
    timeout_s: int = Form(60),
    current_user: User = Depends(require_admin),
) -> Response:
    """新增 MCP server（仅管理员）。"""
    error: str | None = None
    notice: str | None = None
    try:
        name = mcp_client_service.slugify_server_name(name_raw)
        headers = _parse_json_form(headers_json, "请求头")
        error = mcp_client_service.validate_server(
            name=name, endpoint_url=endpoint_url, headers=headers, timeout_s=timeout_s
        )
        if not error:
            async with AsyncSessionLocal() as db:
                exists = await db.scalar(select(McpServer).where(McpServer.name == name))
                if exists:
                    error = f"Server 名已存在：{name}"
                else:
                    db.add(
                        McpServer(
                            name=name,
                            label=label.strip()[:120],
                            endpoint_url=endpoint_url.strip(),
                            headers=headers,
                            timeout_s=max(1, min(int(timeout_s), 300)),
                            created_by=current_user.id,
                        )
                    )
                    await db.commit()
                    notice = f"已添加 MCP Server：{name}"
            logger.info("管理员 %s 新增 MCP server %s", current_user.email, name)
    except ValueError as exc:
        error = str(exc)
    if _is_htmx(request):
        return await _mcp_panel_response(request, current_user, error=error, notice=notice)
    if error:
        raise HTTPException(status_code=400, detail=error)
    return RedirectResponse("/settings/mcp", status_code=303)


@router.post("/mcp-servers/{server_id}/toggle")
async def toggle_mcp_server(
    request: Request,
    server_id: UUID,
    current_user: User = Depends(require_admin),
) -> Response:
    async with AsyncSessionLocal() as db:
        row = await db.get(McpServer, server_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Server 不存在")
        row.enabled = not row.enabled
        await db.commit()
        enabled, name = row.enabled, row.name
    mcp_client_service._invalidate_cache(server_id)
    logger.info("管理员 %s %s MCP server %s", current_user.email, "启用" if enabled else "停用", name)
    if _is_htmx(request):
        return await _mcp_panel_response(request, current_user)
    return RedirectResponse("/settings/mcp", status_code=303)


@router.post("/mcp-servers/{server_id}/delete")
async def delete_mcp_server(
    request: Request,
    server_id: UUID,
    current_user: User = Depends(require_admin),
) -> Response:
    async with AsyncSessionLocal() as db:
        row = await db.get(McpServer, server_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Server 不存在")
        name = row.name
        await db.delete(row)
        await db.commit()
    mcp_client_service._invalidate_cache(server_id)
    logger.info("管理员 %s 删除 MCP server %s", current_user.email, name)
    if _is_htmx(request):
        return await _mcp_panel_response(request, current_user, notice=f"已删除 Server：{name}")
    return RedirectResponse("/settings/mcp", status_code=303)


@router.post("/mcp-servers/{server_id}/test")
async def test_mcp_server(
    request: Request,
    server_id: UUID,
    current_user: User = Depends(require_admin),
) -> HTMLResponse:
    """测试连接（仅管理员）：连接 + 工具发现。"""
    async with AsyncSessionLocal() as db:
        row = await db.get(McpServer, server_id)
    if row is None:
        result = {"ok": False, "error": "Server 不存在"}
    else:
        result = await mcp_client_service.test_connection(row)
    return templates.TemplateResponse(
        request, "settings/tool_test_result.html", {"result": result}
    )


# ---------------------------------------------------------------------------
# 4. 注册准入与账号管理（/settings/access，仅管理员可操作）
# ---------------------------------------------------------------------------


async def _load_access_data() -> dict:
    async with AsyncSessionLocal() as db:
        reg_mode = await registration_service.get_registration_mode(db)
        invites = await registration_service.list_invite_codes(db)
        users = await auth_service.list_users(db)
    return {
        "registration_mode": reg_mode,
        "invites": invites,
        "env_invites": registration_service.static_env_invite_codes(),
        "users": users,
    }


async def _access_panel_response(
    request: Request,
    current_user: User,
    *,
    error: str | None = None,
    notice: str | None = None,
) -> HTMLResponse:
    data = await _load_access_data()
    return templates.TemplateResponse(
        request,
        "settings/access_panel.html",
        {"user": current_user, "error": error, "notice": notice, **data},
    )


@router.get("/access", response_class=HTMLResponse)
async def settings_access_page(
    request: Request,
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """独立子页：注册准入模式、邀请码与成员账号管理。"""
    if current_user.role != "admin":
        return templates.TemplateResponse(
            request,
            "settings/access_page.html",
            {"user": current_user, "active_tab": "access"},
        )
    data = await _load_access_data()
    return templates.TemplateResponse(
        request,
        "settings/access_page.html",
        {"user": current_user, "active_tab": "access", **data},
    )


@router.post("/access/mode")
async def update_registration_mode(
    request: Request,
    mode: str = Form(...),
    current_user: User = Depends(require_admin),
) -> Response:
    """切换系统注册准入模式（open / invite / closed）。"""
    error: str | None = None
    notice: str | None = None
    mode_labels = {"open": "开放自助注册", "invite": "仅凭邀请码注册", "closed": "关闭公开注册"}
    try:
        async with AsyncSessionLocal() as db:
            applied = await registration_service.set_registration_mode(
                db, mode, updated_by=current_user.id
            )
        notice = f"注册策略已切换为：{mode_labels.get(applied, applied)}"
        logger.info("管理员 %s 切换注册模式 → %s", current_user.email, applied)
    except ValueError as exc:
        error = str(exc)
    if _is_htmx(request):
        return await _access_panel_response(request, current_user, error=error, notice=notice)
    if error:
        raise HTTPException(status_code=400, detail=error)
    return RedirectResponse("/settings/access", status_code=303)


@router.post("/access/invites")
async def create_invite(
    request: Request,
    note: str = Form(""),
    max_uses: int = Form(1),
    custom_code: str = Form(""),
    current_user: User = Depends(require_admin),
) -> Response:
    """创建新邀请码。"""
    error: str | None = None
    notice: str | None = None
    try:
        async with AsyncSessionLocal() as db:
            rec = await registration_service.create_invite_code(
                db,
                note=note,
                max_uses=max_uses,
                custom_code=custom_code,
                created_by=current_user.id,
            )
        notice = f"已生成邀请码：{rec['code']}"
        logger.info("管理员 %s 生成邀请码 %s", current_user.email, rec["code"])
    except ValueError as exc:
        error = str(exc)
    if _is_htmx(request):
        return await _access_panel_response(request, current_user, error=error, notice=notice)
    if error:
        raise HTTPException(status_code=400, detail=error)
    return RedirectResponse("/settings/access", status_code=303)


@router.post("/access/invites/{code}/toggle")
async def toggle_invite(
    request: Request,
    code: str,
    current_user: User = Depends(require_admin),
) -> Response:
    """启用或停用邀请码。"""
    error: str | None = None
    notice: str | None = None
    try:
        async with AsyncSessionLocal() as db:
            enabled = await registration_service.toggle_invite_code(
                db, code, updated_by=current_user.id
            )
        notice = f"邀请码 {code.upper()} 已{'启用' if enabled else '停用'}"
    except ValueError as exc:
        error = str(exc)
    if _is_htmx(request):
        return await _access_panel_response(request, current_user, error=error, notice=notice)
    return RedirectResponse("/settings/access", status_code=303)


@router.post("/access/invites/{code}/delete")
async def delete_invite(
    request: Request,
    code: str,
    current_user: User = Depends(require_admin),
) -> Response:
    """删除邀请码。"""
    error: str | None = None
    notice: str | None = None
    try:
        async with AsyncSessionLocal() as db:
            await registration_service.delete_invite_code(db, code, updated_by=current_user.id)
        notice = f"已删除邀请码：{code.upper()}"
    except ValueError as exc:
        error = str(exc)
    if _is_htmx(request):
        return await _access_panel_response(request, current_user, error=error, notice=notice)
    return RedirectResponse("/settings/access", status_code=303)


@router.post("/access/users")
async def admin_create_account(
    request: Request,
    email: str = Form(...),
    username: str = Form(...),
    password: str = Form(...),
    role: str = Form("user"),
    current_user: User = Depends(require_admin),
) -> Response:
    """管理员直接开通成员账号。"""
    clean_email = email.strip().lower()
    clean_username = username.strip()
    clean_role = role if role in {"user", "admin"} else "user"
    error: str | None = None
    notice: str | None = None

    if len(clean_username) < 2 or len(clean_username) > 50:
        error = "用户名长度需在 2~50 位之间"
    elif len(password) < 6:
        error = "初始密码长度不能少于 6 位"
    else:
        async with AsyncSessionLocal() as db:
            if await auth_service.get_user_by_email(db, clean_email):
                error = f"邮箱 {clean_email} 已被注册"
            elif await auth_service.get_user_by_username(db, clean_username):
                error = f"用户名 {clean_username} 已被使用"
            else:
                await auth_service.create_user(
                    db,
                    UserRegister(
                        email=clean_email,
                        username=clean_username,
                        password=password,
                        role=clean_role,
                    ),
                )
                notice = f"已创建账号：{clean_username}（{clean_email}）"
                logger.info(
                    "管理员 %s 创建账号 %s (%s)", current_user.email, clean_email, clean_role
                )

    if _is_htmx(request):
        return await _access_panel_response(request, current_user, error=error, notice=notice)
    if error:
        raise HTTPException(status_code=400, detail=error)
    return RedirectResponse("/settings/access", status_code=303)


@router.post("/access/users/{user_id}/toggle")
async def admin_toggle_user(
    request: Request,
    user_id: UUID,
    current_user: User = Depends(require_admin),
) -> Response:
    """管理员启用/停用指定用户（禁止停用当前登录管理员自身）。"""
    error: str | None = None
    notice: str | None = None
    if user_id == current_user.id:
        error = "不能停用当前登录的管理员账号"
    else:
        async with AsyncSessionLocal() as db:
            target = await auth_service.get_user_by_id(db, user_id)
            if target is None:
                error = "账号不存在"
            else:
                updated = await auth_service.set_user_active(db, target, not target.is_active)
                notice = f"账号 {updated.username} 已{'启用' if updated.is_active else '停用'}"
    if _is_htmx(request):
        return await _access_panel_response(request, current_user, error=error, notice=notice)
    return RedirectResponse("/settings/access", status_code=303)


@router.post("/access/users/{user_id}/reset-password")
async def admin_reset_password(
    request: Request,
    user_id: UUID,
    new_password: str = Form(...),
    current_user: User = Depends(require_admin),
) -> Response:
    """管理员重置指定用户密码。"""
    error: str | None = None
    notice: str | None = None
    if len(new_password) < 6:
        error = "新密码长度不能少于 6 位"
    else:
        async with AsyncSessionLocal() as db:
            target = await auth_service.get_user_by_id(db, user_id)
            if target is None:
                error = "账号不存在"
            else:
                await auth_service.update_user_password(db, target, new_password)
                notice = f"已重置 {target.username} 的登录密码"
    if _is_htmx(request):
        return await _access_panel_response(request, current_user, error=error, notice=notice)
    return RedirectResponse("/settings/access", status_code=303)
