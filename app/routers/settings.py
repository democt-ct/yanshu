"""系统设置路由。

可见性（2026-11-18 用户拍板）：页面所有登录用户可见（只读），切换/测试仅管理员。
档案本身来自 `.env`（`LLM_PROFILE_*`），key 不经过界面、不进数据库；
切换只写生效指针（`app_settings`），并立即写回配置单例，Web 进程免重启生效。
服务端权限以接口为准：POST 端点恒为 `require_admin`，非管理员页面不渲染操作按钮。
"""

import logging

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from app.dependencies import get_current_user, require_admin
from app.models.user import User
from app.services import llm_profile_service
from app.templating import templates

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/settings", tags=["settings"])


def _is_htmx(request: Request) -> bool:
    return request.headers.get("HX-Request") == "true"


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
async def settings_page(
    request: Request,
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """设置页：所有登录用户可见（只读），操作按钮仅对管理员渲染。"""
    profiles = [p.public_dict() for p in llm_profile_service.available_profiles()]
    active = await llm_profile_service.resolve_active(force=True)
    return templates.TemplateResponse(
        request,
        "settings/settings.html",
        {
            "user": current_user,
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
        request, "settings/llm_test_result.html", {"result": result}
    )


# ---------------------------------------------------------------------------
# 工具集成面板（2026-11-20）：自定义 HTTP 工具 + MCP server 管理（仅管理员）。
# 配置即时生效：智能体每次请求实时注册启用的工具，无需重启。
# ---------------------------------------------------------------------------

import json  # noqa: E402
from uuid import UUID  # noqa: E402

from sqlalchemy import select  # noqa: E402

from app.database import AsyncSessionLocal  # noqa: E402
from app.models.custom_tool import CustomTool, McpServer  # noqa: E402
from app.services import custom_tool_service, mcp_client_service  # noqa: E402


async def _load_tools_panel_data() -> dict:
    async with AsyncSessionLocal() as db:
        tools = (
            (await db.execute(select(CustomTool).order_by(CustomTool.created_at))).scalars().all()
        )
        servers = (
            (await db.execute(select(McpServer).order_by(McpServer.created_at))).scalars().all()
        )
    return {
        "tools": [custom_tool_service.public_dict(t) for t in tools],
        "servers": [mcp_client_service.public_dict(s) for s in servers],
    }


async def _tools_panel_response(
    request: Request,
    current_user: User,
    *,
    error: str | None = None,
    notice: str | None = None,
) -> HTMLResponse:
    data = await _load_tools_panel_data()
    return templates.TemplateResponse(
        request,
        "settings/tools_panel.html",
        {"user": current_user, "error": error, "notice": notice, **data},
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


@router.get("/tools-panel")
async def tools_panel(
    request: Request,
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """工具集成面板片段（HTMX 局部刷新）。"""
    return await _tools_panel_response(request, current_user)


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
                exists = await db.scalar(
                    select(CustomTool).where(CustomTool.name == name)
                )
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
            logger.info("管理员 %s 新增自定义工具 %s", current_user.email, name)
    except ValueError as exc:
        error = str(exc)
    if _is_htmx(request):
        return await _tools_panel_response(request, current_user, error=error)
    if error:
        raise HTTPException(status_code=400, detail=error)
    return RedirectResponse("/settings", status_code=303)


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
        enabled = row.enabled
    logger.info("管理员 %s %s 自定义工具 %s", current_user.email, "启用" if enabled else "停用", row.name)
    if _is_htmx(request):
        return await _tools_panel_response(request, current_user)
    return RedirectResponse("/settings", status_code=303)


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
        await db.delete(row)
        await db.commit()
        name = row.name
    logger.info("管理员 %s 删除自定义工具 %s", current_user.email, name)
    if _is_htmx(request):
        return await _tools_panel_response(request, current_user)
    return RedirectResponse("/settings", status_code=303)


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
    from app.services import mcp_client_service

    error: str | None = None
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
            logger.info("管理员 %s 新增 MCP server %s", current_user.email, name)
    except ValueError as exc:
        error = str(exc)
    if _is_htmx(request):
        return await _tools_panel_response(request, current_user, error=error)
    if error:
        raise HTTPException(status_code=400, detail=error)
    return RedirectResponse("/settings", status_code=303)


@router.post("/mcp-servers/{server_id}/toggle")
async def toggle_mcp_server(
    request: Request,
    server_id: UUID,
    current_user: User = Depends(require_admin),
) -> Response:
    from app.services import mcp_client_service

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
        return await _tools_panel_response(request, current_user)
    return RedirectResponse("/settings", status_code=303)


@router.post("/mcp-servers/{server_id}/delete")
async def delete_mcp_server(
    request: Request,
    server_id: UUID,
    current_user: User = Depends(require_admin),
) -> Response:
    from app.services import mcp_client_service

    async with AsyncSessionLocal() as db:
        row = await db.get(McpServer, server_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Server 不存在")
        await db.delete(row)
        await db.commit()
        name = row.name
    mcp_client_service._invalidate_cache(server_id)
    logger.info("管理员 %s 删除 MCP server %s", current_user.email, name)
    if _is_htmx(request):
        return await _tools_panel_response(request, current_user)
    return RedirectResponse("/settings", status_code=303)


@router.post("/mcp-servers/{server_id}/test")
async def test_mcp_server(
    request: Request,
    server_id: UUID,
    current_user: User = Depends(require_admin),
) -> HTMLResponse:
    """测试连接（仅管理员）：连接 + 工具发现。"""
    from app.services import mcp_client_service

    async with AsyncSessionLocal() as db:
        row = await db.get(McpServer, server_id)
    if row is None:
        result = {"ok": False, "error": "Server 不存在"}
    else:
        result = await mcp_client_service.test_connection(row)
    return templates.TemplateResponse(
        request, "settings/tool_test_result.html", {"result": result}
    )
