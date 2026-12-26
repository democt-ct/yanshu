"""认证路由。"""

from __future__ import annotations

import asyncio
from html import escape

from fastapi import APIRouter, Depends, Form, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from jose import JWTError, jwt
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import get_db
from app.dependencies import get_current_user
from app.models.user import User
from app.schemas.auth import UserRegister
from app.services import auth_service, kg_service, registration_service
from app.services.captcha_service import generate_captcha, verify_captcha
from app.services.external_auth_service import SOURCE_XMOL, get_binding_status
from app.services.rate_limit_service import (
    check_login_rate_limit,
    check_register_rate_limit,
)
from app.templating import templates

router = APIRouter(prefix="/auth", tags=["auth"])
settings = get_settings()


def _safe_next_url(next_url: str | None) -> str:
    """仅允许站内相对路径跳转，防止开放重定向。"""
    candidate = (next_url or "").strip()
    if (
        not candidate
        or not candidate.startswith("/")
        or candidate.startswith("//")
        or candidate.startswith("/auth/login")
        or candidate.startswith("/auth/register")
    ):
        return "/studio"
    return candidate


async def _get_optional_logged_in_user(request: Request, db: AsyncSession) -> User | None:
    """若请求携带有效且启用状态的登录 Cookie，返回对应用户，否则返回 None。"""
    token = request.cookies.get("access_token")
    if not token:
        return None
    try:
        payload = jwt.decode(
            token,
            settings.jwt_secret,
            algorithms=[settings.jwt_algorithm],
        )
        user_id = payload.get("sub")
        if not user_id:
            return None
        user = await asyncio.wait_for(auth_service.get_user_by_id(db, user_id), timeout=1.5)
        if user and user.is_active:
            return user
    except (JWTError, Exception):
        return None
    return None


def _alert_html(message: str, level: str = "danger") -> str:
    icon = "bi-check-circle" if level == "success" else (
        "bi-info-circle" if level == "secondary" else "bi-exclamation-triangle"
    )
    return (
        f'<div class="alert alert-{level} alert-dismissible fade show" role="alert">'
        f'<i class="bi {icon} me-2"></i>'
        f"{escape(message)}"
        '<button type="button" class="btn-close" data-bs-dismiss="alert"></button>'
        "</div>"
    )


@router.get("/register", response_class=HTMLResponse)
async def register_page(
    request: Request,
    next: str | None = None,
    db: AsyncSession = Depends(get_db),
) -> Response:
    """注册页面：根据系统注册准入模式（open / invite / closed）动态展示。"""
    safe_next = _safe_next_url(next)
    if await _get_optional_logged_in_user(request, db) is not None:
        return RedirectResponse(url=safe_next, status_code=status.HTTP_302_FOUND)

    reg_mode = await registration_service.get_registration_mode(db)
    return templates.TemplateResponse(
        request,
        "auth/register.html",
        {
            "registration_mode": reg_mode,
            "next_url": safe_next,
        },
    )


@router.post("/register")
async def register(
    request: Request,
    email: str = Form(...),
    username: str = Form(...),
    password: str = Form(...),
    password_confirm: str | None = Form(default=None),
    invite_code: str = Form(default=""),
    next_url: str = Form(default=""),
    role: str = Form(default="user"),  # 兼容旧表单字段；实际一律注册为统一用户
    captcha_id: str = Form(default=""),
    captcha_text: str = Form(default=""),
    db: AsyncSession = Depends(get_db),
) -> HTMLResponse:
    """处理注册表单：准入模式校验 + 邀请码校验 + 验证码 + 重复检查。"""
    clean_email = email.strip().lower()
    clean_username = username.strip()

    try:
        await check_register_rate_limit(request, clean_email)
    except Exception:
        return HTMLResponse(
            content=_alert_html("注册请求过于频繁，请稍后再试"),
            status_code=status.HTTP_200_OK,
        )

    reg_mode = await registration_service.get_registration_mode(db)
    if reg_mode == "closed":
        return HTMLResponse(
            content=_alert_html("当前已关闭自助注册，请联系管理员开通账号"),
            status_code=status.HTTP_200_OK,
        )

    errors: list[str] = []
    if not verify_captcha(captcha_id, captcha_text):
        errors.append("验证码错误或已过期")

    if len(clean_username) < 2 or len(clean_username) > 50:
        errors.append("用户名长度需在 2~50 位之间")

    if len(password) < 6:
        errors.append("密码长度不能少于 6 位")

    if password_confirm is not None and password != password_confirm:
        errors.append("两次输入的密码不一致")

    if reg_mode == "invite":
        ok_invite, invite_err = await registration_service.check_invite_code(db, invite_code)
        if not ok_invite and invite_err:
            errors.append(invite_err)

    if not errors:
        existing_email = await auth_service.get_user_by_email(db, clean_email)
        if existing_email:
            errors.append("该邮箱已被注册")

        existing_username = await auth_service.get_user_by_username(db, clean_username)
        if existing_username:
            errors.append("该用户名已被使用")

    if errors:
        return HTMLResponse(
            content=_alert_html("；".join(errors)),
            status_code=status.HTTP_200_OK,
        )

    data = UserRegister(
        email=clean_email,
        username=clean_username,
        password=password,
        role="user",
    )
    user = await auth_service.create_user(db, data)

    if reg_mode == "invite":
        await registration_service.consume_invite_code(db, invite_code)

    access_token = auth_service.create_access_token(str(user.id), user.email, user.role)

    response = HTMLResponse(status_code=status.HTTP_200_OK)
    response.set_cookie(
        key="access_token",
        value=access_token,
        httponly=True,
        max_age=60 * 60 * 24 * 7,  # 7 天
        samesite="lax",
        secure=settings.cookie_secure,
    )
    response.headers["HX-Redirect"] = _safe_next_url(next_url)
    return response


@router.get("/login", response_class=HTMLResponse)
async def login_page(
    request: Request,
    next: str | None = None,
    db: AsyncSession = Depends(get_db),
) -> Response:
    """登录页面。"""
    safe_next = _safe_next_url(next)
    if await _get_optional_logged_in_user(request, db) is not None:
        return RedirectResponse(url=safe_next, status_code=status.HTTP_302_FOUND)

    reg_mode = await registration_service.get_registration_mode(db)
    return templates.TemplateResponse(
        request,
        "auth/login.html",
        {
            "test_login_enabled": settings.test_login_enabled,
            "registration_mode": reg_mode,
            "next_url": safe_next,
        },
    )


@router.get("/captcha")
async def captcha() -> dict:
    """获取图形验证码：返回 {captcha_id, svg}，前端内联渲染 SVG。"""
    captcha_id, svg = generate_captcha()
    return {"captcha_id": captcha_id, "svg": svg}


def _captcha_error_html() -> str:
    return _alert_html("验证码错误或已过期，请重新输入")


def _test_login_unavailable_html() -> str:
    return _alert_html("测试号一键登录未开启，请使用账号密码登录", level="secondary")


@router.post("/login")
async def login(
    request: Request,
    email: str = Form(...),
    password: str = Form(...),
    captcha_id: str = Form(default=""),
    captcha_text: str = Form(default=""),
    next_url: str = Form(default=""),
    db: AsyncSession = Depends(get_db),
) -> HTMLResponse:
    """处理登录表单：验证码 + 防爆破限流 + 密码校验。"""
    clean_email = email.strip().lower()
    try:
        await check_login_rate_limit(request, clean_email)
    except Exception:
        return HTMLResponse(
            content=_alert_html("登录尝试过于频繁，请 5 分钟后再试"),
            status_code=status.HTTP_200_OK,
        )

    if not verify_captcha(captcha_id, captcha_text):
        return HTMLResponse(content=_captcha_error_html(), status_code=200)

    user, error_msg = await auth_service.authenticate_user(db, clean_email, password)
    if not user:
        return HTMLResponse(
            content=_alert_html(error_msg or "登录失败"),
            status_code=status.HTTP_200_OK,
        )

    access_token = auth_service.create_access_token(str(user.id), user.email, user.role)

    response = HTMLResponse(status_code=status.HTTP_200_OK)
    response.set_cookie(
        key="access_token",
        value=access_token,
        httponly=True,
        max_age=60 * 60 * 24 * 7,
        samesite="lax",
        secure=settings.cookie_secure,
    )
    response.headers["HX-Redirect"] = _safe_next_url(next_url)
    return response


@router.post("/test-login")
async def test_login(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> HTMLResponse:
    """一键体验登录：仅映射配置的测试号（TEST_LOGIN_EMAIL）。"""
    if not settings.test_login_enabled or not settings.test_login_email:
        return HTMLResponse(
            content=_test_login_unavailable_html(), status_code=status.HTTP_200_OK
        )

    try:
        await check_login_rate_limit(request, settings.test_login_email)
    except Exception:
        return HTMLResponse(
            content=_alert_html("登录尝试过于频繁，请 5 分钟后再试"),
            status_code=status.HTTP_200_OK,
        )

    user = await auth_service.get_user_by_email(db, settings.test_login_email)
    if user is None or not user.is_active:
        return HTMLResponse(
            content=_test_login_unavailable_html(), status_code=status.HTTP_200_OK
        )

    access_token = auth_service.create_access_token(str(user.id), user.email, user.role)

    response = HTMLResponse(status_code=status.HTTP_200_OK)
    response.set_cookie(
        key="access_token",
        value=access_token,
        httponly=True,
        max_age=60 * 60 * 24 * 7,
        samesite="lax",
        secure=settings.cookie_secure,
    )
    response.headers["HX-Redirect"] = "/studio"
    return response


@router.post("/logout")
async def logout() -> RedirectResponse:
    """退出登录。"""
    response = RedirectResponse(url="/auth/login", status_code=status.HTTP_302_FOUND)
    response.delete_cookie(key="access_token")
    return response


@router.post("/change-password")
async def change_password(
    request: Request,
    current_password: str = Form(...),
    new_password: str = Form(...),
    confirm_password: str = Form(...),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """登录用户修改本人密码（设置页 → 个人资料）。"""
    if not auth_service.verify_password(current_password, current_user.hashed_password):
        return HTMLResponse(_alert_html("当前密码不正确"), status_code=status.HTTP_200_OK)
    if len(new_password) < 6:
        return HTMLResponse(_alert_html("新密码长度不能少于 6 位"), status_code=status.HTTP_200_OK)
    if new_password != confirm_password:
        return HTMLResponse(_alert_html("两次输入的新密码不一致"), status_code=status.HTTP_200_OK)

    await auth_service.update_user_password(db, current_user, new_password)
    return HTMLResponse(_alert_html("密码已更新，下次登录请使用新密码", level="success"))


@router.get("/profile", response_class=HTMLResponse)
async def profile_page(
    request: Request,
    setup: int = 0,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
) -> HTMLResponse:
    """个人资料页面（融入统一系统设置子页壳子）。"""
    try:
        external_auth = await get_binding_status(
            db, user_id=current_user.id, source=SOURCE_XMOL
        )
    except Exception:
        external_auth = {
            "source": SOURCE_XMOL,
            "bound": False,
            "status": None,
            "bound_at": None,
        }
    return templates.TemplateResponse(
        request,
        "auth/profile.html",
        {
            "user": current_user,
            "active_tab": "account",
            "setup": setup == 1,
            "external_auth": external_auth,
            "research_profile": await kg_service.get_profile(db, current_user.id),
        },
    )


@router.post("/profile")
async def update_profile(
    request: Request,
    current_user=Depends(get_current_user),
) -> RedirectResponse:
    """个人资料：研究方向已改为自动画像，此端点仅做兼容跳转。"""
    return RedirectResponse(url="/auth/profile", status_code=status.HTTP_302_FOUND)


@router.get("/me")
async def me(current_user=Depends(get_current_user)) -> dict:
    """获取当前登录用户信息（API 测试用）。"""
    return {
        "id": str(current_user.id),
        "email": current_user.email,
        "username": current_user.username,
        "role": current_user.role,
        "research_direction": current_user.research_direction,
    }
