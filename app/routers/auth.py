"""认证路由。"""

from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.constants import RESEARCH_DIRECTIONS
from app.database import get_db
from app.dependencies import get_current_user
from app.schemas.auth import UserRegister
from app.services import auth_service
from app.services.captcha_service import generate_captcha, verify_captcha
from app.services.external_auth_service import SOURCE_XMOL, get_binding_status
from app.services.rate_limit_service import (
    check_login_rate_limit,
    check_register_rate_limit,
)
from app.templating import templates

router = APIRouter(prefix="/auth", tags=["auth"])
settings = get_settings()

VALID_DIRECTIONS = {value for value, _ in RESEARCH_DIRECTIONS}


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
    role: str = Form(default="student"),
    research_direction: str = Form(default=""),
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

    if role not in ("student", "teacher"):
        errors.append("无效的用户角色")

    # 学生必须选择研究方向
    if role == "student" and research_direction not in VALID_DIRECTIONS:
        errors.append("学生必须选择一个研究方向")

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

    data = UserRegister(email=email, username=username, password=password, role=role)
    user = await auth_service.create_user(db, data)

    # 设置研究方向
    if role == "student" and research_direction in VALID_DIRECTIONS:
        user.research_direction = research_direction
        await db.commit()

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
    return templates.TemplateResponse(request, "auth/login.html", {})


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
            "directions": RESEARCH_DIRECTIONS,
            "setup": setup == 1,
            "external_auth": external_auth,
        },
    )


@router.post("/profile")
async def update_profile(
    request: Request,
    research_direction: str = Form(...),
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
) -> RedirectResponse:
    """更新个人资料（研究方向）。"""
    if research_direction not in VALID_DIRECTIONS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="无效的研究方向",
        )

    current_user.research_direction = research_direction
    await db.commit()

    return RedirectResponse(url="/chat", status_code=status.HTTP_302_FOUND)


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
