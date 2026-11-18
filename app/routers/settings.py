"""系统设置路由（管理员专用）。

当前承载模型档案管理（2026-11-18 方案 A）：列表 / 一键切换 / 连通性测试。
档案本身来自 `.env`（`LLM_PROFILE_*`），key 不经过界面、不进数据库；
切换只写生效指针（`app_settings`），并立即写回配置单例，Web 进程免重启生效。
权限：页面与接口都是 `require_admin`——普通用户/测试号无入口也无权限。
"""

import logging

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from app.dependencies import require_admin
from app.models.user import User
from app.services import llm_profile_service
from app.templating import templates

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/settings", tags=["settings"])


def _is_htmx(request: Request) -> bool:
    return request.headers.get("HX-Request") == "true"


async def _panel_response(request: Request, *, error: str | None = None) -> HTMLResponse:
    """渲染模型档案面板片段（HTMX 局部刷新用）。"""
    profiles = [p.public_dict() for p in llm_profile_service.available_profiles()]
    active = await llm_profile_service.resolve_active(force=True)
    return templates.TemplateResponse(
        request,
        "settings/llm_panel.html",
        {
            "profiles": profiles,
            "active": active.public_dict() if active else None,
            "error": error,
        },
    )


@router.get("", response_class=HTMLResponse)
async def settings_page(
    request: Request,
    current_user: User = Depends(require_admin),
) -> HTMLResponse:
    """管理员设置页：模型档案列表 + 一键切换 + 连通性测试。"""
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
    """切换生效模型档案。HTMX 返回面板片段；普通表单回 303 重定向。"""
    try:
        applied = await llm_profile_service.set_active(profile.strip(), current_user.id)
    except ValueError as exc:
        if _is_htmx(request):
            return await _panel_response(request, error=str(exc))
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    logger.info("管理员 %s 切换模型档案 → %s（model=%s）", current_user.email, applied.name, applied.model)
    if _is_htmx(request):
        return await _panel_response(request)
    return RedirectResponse("/settings", status_code=303)


@router.post("/llm/test")
async def test_llm_profile(
    request: Request,
    profile: str = Form(...),
    current_user: User = Depends(require_admin),
) -> HTMLResponse:
    """对指定档案做一次连通性测试，返回结果片段（不含 key）。"""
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
