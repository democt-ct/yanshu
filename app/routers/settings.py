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
