"""认证路由。"""

from fastapi import APIRouter, Depends, Form, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import get_db
from app.dependencies import get_current_user
from app.schemas.auth import UserRegister
from app.services import auth_service, kg_service
from app.services.captcha_service import generate_captcha, verify_captcha
from app.services.external_auth_service import SOURCE_XMOL, get_binding_status
from app.services.rate_limit_service import (
    check_login_rate_limit,
    check_register_rate_limit,
)
from app.templating import templates

router = APIRouter(prefix="/auth", tags=["auth"])
settings = get_settings()


@router.get("/register", response_class=HTMLResponse)
async def register_page(request: Request) -> HTMLResponse:
    """注册页面。"""
    return templates.TemplateResponse(request, "auth/register.html", {})


@router.post("/register")
async def register(
    request: Request,
    email: str = Form(...),
    username: str = Form(...),
    password: str = Form(...),
    role: str = Form(default="user"),  # 兼容旧表单字段；实际一律注册为统一用户
    captcha_id: str = Form(default=""),
    captcha_text: str = Form(default=""),
    db: AsyncSession = Depends(get_db),
) -> HTMLResponse:
    """处理注册表单。"""
    try:
        await check_register_rate_limit(request, email)
    except Exception:
        return HTMLResponse(
            content=(
                '<div class="alert alert-danger alert-dismissible fade show" role="alert">'
                '<i class="bi bi-exclamation-triangle me-2"></i>'
                "注册请求过于频繁，请稍后再试"
                '<button type="button" class="btn-close" data-bs-dismiss="alert"></button>'
                "</div>"
            ),
            status_code=status.HTTP_200_OK,
        )

    errors = []
    if not verify_captcha(captcha_id, captcha_text):
        errors.append("验证码错误或已过期")

    if len(password) < 6:
        errors.append("密码长度不能少于 6 位")

    existing = await auth_service.get_user_by_email(db, email)
    if existing:
        errors.append("该邮箱已被注册")

    if errors:
        error_html = (
            '<div class="alert alert-danger alert-dismissible fade show" role="alert">'
            '<i class="bi bi-exclamation-triangle me-2"></i>'
            + " ".join(errors)
            + '<button type="button" class="btn-close" data-bs-dismiss="alert"></button>'
            + "</div>"
        )
        return HTMLResponse(content=error_html, status_code=status.HTTP_200_OK)

    data = UserRegister(email=email, username=username, password=password, role="user")
    user = await auth_service.create_user(db, data)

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
    response.headers["HX-Redirect"] = "/dashboard"
    return response


@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request) -> HTMLResponse:
    """登录页面。"""
    return templates.TemplateResponse(
        request, "auth/login.html", {"demo_login_enabled": settings.demo_login_enabled}
    )


@router.get("/captcha")
async def captcha() -> dict:
    """获取图形验证码：返回 {captcha_id, svg}，前端内联渲染 SVG。"""
    captcha_id, svg = generate_captcha()
    return {"captcha_id": captcha_id, "svg": svg}


def _captcha_error_html() -> str:
    return (
        '<div class="alert alert-danger alert-dismissible fade show" role="alert">'
        '<i class="bi bi-exclamation-triangle me-2"></i>'
        "验证码错误或已过期，请重新输入"
        '<button type="button" class="btn-close" data-bs-dismiss="alert"></button>'
        "</div>"
    )


def _demo_login_unavailable_html() -> str:
    return (
        '<div class="alert alert-secondary alert-dismissible fade show" role="alert">'
        '<i class="bi bi-info-circle me-2"></i>'
        "演示账号一键登录未开启，请使用账号密码登录"
        '<button type="button" class="btn-close" data-bs-dismiss="alert"></button>'
        "</div>"
    )


@router.post("/login")
async def login(
    request: Request,
    email: str = Form(...),
    password: str = Form(...),
    captcha_id: str = Form(default=""),
    captcha_text: str = Form(default=""),
    db: AsyncSession = Depends(get_db),
) -> HTMLResponse:
    """处理登录表单：验证码 + 防爆破限流 + 密码校验。"""
    try:
        await check_login_rate_limit(request, email)
    except Exception:
        return HTMLResponse(
            content=(
                '<div class="alert alert-danger alert-dismissible fade show" role="alert">'
                '<i class="bi bi-exclamation-triangle me-2"></i>'
                "登录尝试过于频繁，请 5 分钟后再试"
                '<button type="button" class="btn-close" data-bs-dismiss="alert"></button>'
                "</div>"
            ),
            status_code=status.HTTP_200_OK,
        )

    if not verify_captcha(captcha_id, captcha_text):
        return HTMLResponse(content=_captcha_error_html(), status_code=200)

    user, error_msg = await auth_service.authenticate_user(db, email, password)
    if not user:
        error_html = (
            '<div class="alert alert-danger alert-dismissible fade show" role="alert">'
            '<i class="bi bi-exclamation-triangle me-2"></i>'
            f"{error_msg}"
            '<button type="button" class="btn-close" data-bs-dismiss="alert"></button>'
            "</div>"
        )
        return HTMLResponse(content=error_html, status_code=status.HTTP_200_OK)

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
    response.headers["HX-Redirect"] = "/dashboard"
    return response


@router.post("/demo-login")
async def demo_login(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> HTMLResponse:
    """一键体验登录：仅映射配置的演示账号（DEMO_LOGIN_EMAIL）。

    演示账号凭据本就公开在 README，因此不走密码与验证码；仍复用登录限流，
    cookie 行为与正常登录完全一致。未配置或账号失效时返回可展示提示，不抛 5xx。
    """
    if not settings.demo_login_enabled or not settings.demo_login_email:
        return HTMLResponse(
            content=_demo_login_unavailable_html(), status_code=status.HTTP_200_OK
        )

    try:
        await check_login_rate_limit(request, settings.demo_login_email)
    except Exception:
        return HTMLResponse(
            content=(
                '<div class="alert alert-danger alert-dismissible fade show" role="alert">'
                '<i class="bi bi-exclamation-triangle me-2"></i>'
                "登录尝试过于频繁，请 5 分钟后再试"
                '<button type="button" class="btn-close" data-bs-dismiss="alert"></button>'
                "</div>"
            ),
            status_code=status.HTTP_200_OK,
        )

    user = await auth_service.get_user_by_email(db, settings.demo_login_email)
    if user is None or not user.is_active:
        return HTMLResponse(
            content=_demo_login_unavailable_html(), status_code=status.HTTP_200_OK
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
    response.headers["HX-Redirect"] = "/dashboard"
    return response


@router.post("/logout")
async def logout() -> RedirectResponse:
    """退出登录。"""
    response = RedirectResponse(url="/auth/login", status_code=status.HTTP_302_FOUND)
    response.delete_cookie(key="access_token")
    return response


@router.get("/profile", response_class=HTMLResponse)
async def profile_page(
    request: Request,
    setup: int = 0,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
) -> HTMLResponse:
    """个人资料页面，可修改研究方向。setup=1 时显示首次引导 banner。"""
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
