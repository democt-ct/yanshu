"""FastAPI 应用入口。"""

import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from jose import JWTError, jwt
from redis.asyncio import Redis
from sqlalchemy import text

from app.config import get_settings
from app.database import AsyncSessionLocal
from app.routers import (
    agent,
    agents,
    api_v2,
    auth,
    bookmarks,
    chat,
    dashboard,
    documents,
    eval,
    knowledge_graph,
    libraries,
    library,
    notes,
    qa_runs,
    resources,
    search,
    shares,
    teacher,
    wiki,
    workflows,
)
from app.routers import (
    settings as settings_router,
)
from app.services import llm_profile_service
from app.services.auth_service import get_user_by_id
from app.services.cache_service import get_search_cache
from app.services.http_client import close_async_client
from app.services.runtime.scenario_loader import get_scenario_registry
from app.templating import templates

settings = get_settings()

# 配置日志
logging.basicConfig(
    level=getattr(logging, settings.log_level.upper(), logging.INFO),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
# httpx 的 INFO 请求日志会包含完整查询串；部分学术来源把 API key 放在
# query parameter 中，因此生产与本地日志都只保留 warning 以上级别。
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """应用生命周期上下文：启动时预热全局 HTTP client，关闭时释放资源。"""
    logger.info("%s 启动完成", settings.app_name)
    settings.validate_production_settings()
    # 声明式场景包 Fail-Fast 校验：manifest.yaml / agent.md 异常在启动期即刻暴露
    registry = get_scenario_registry()
    logger.info("已加载 %d 个声明式场景包", len(registry.list_loaded(visible_only=False)))
    # 模型档案：启动即同步一次生效档案，再起轮询（其他进程切换后 ≤ 间隔秒数跟上）。
    # 间隔 0 = 关闭（测试环境 conftest 置 0，避免测试碰真实数据库）。
    llm_profile_task: asyncio.Task | None = None
    if settings.llm_profile_sync_interval_s > 0:
        try:
            await llm_profile_service.apply_to_settings(force=True)
        except Exception as exc:
            logger.warning("启动同步模型档案失败: %s", exc)
        llm_profile_task = asyncio.create_task(_llm_profile_poller())
    yield
    logger.info("%s 关闭中...", settings.app_name)
    if llm_profile_task is not None:
        llm_profile_task.cancel()
        with suppress(asyncio.CancelledError):
            await llm_profile_task
    try:
        await get_search_cache().close()
    except Exception as exc:
        logger.warning("关闭搜索缓存连接失败: %s", exc)
    await close_async_client()


async def _llm_profile_poller() -> None:
    """周期同步生效档案到配置单例；失败只告警，沿用当前配置。"""
    interval = max(5, settings.llm_profile_sync_interval_s)
    while True:
        await asyncio.sleep(interval)
        try:
            await llm_profile_service.apply_to_settings()
        except Exception:
            logger.warning("同步模型档案失败，沿用当前配置", exc_info=True)


# 创建 FastAPI 应用
app = FastAPI(
    title=settings.app_name,
    description="研枢 · 个人 AI 科研助手（文献 RAG 问答、工作模式 Agent、学术检索、知识卡片）",
    version="1.0.0",
    debug=settings.debug,
    lifespan=lifespan,
)

# 挂载静态文件
app.mount("/static", StaticFiles(directory="app/static"), name="static")


@app.middleware("http")
async def no_cache_middleware(request: Request, call_next):
    """开发模式：禁用 HTML 页面缓存，刷新浏览器即可看到最新修改。"""
    response = await call_next(request)
    content_type = response.headers.get("content-type", "")
    if "text/html" in content_type:
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response


@app.middleware("http")
async def csrf_origin_middleware(request: Request, call_next):
    """CSRF 防护：写方法校验 Origin 同源（Cookie 均为 SameSite=Lax，此处纵深防御）。

    - 非写方法（GET/HEAD/OPTIONS）不校验；
    - 浏览器写请求必带 Origin：同源放行，跨源 403；
    - 非浏览器客户端（无 Origin 头，如 curl/服务间调用）放行，由认证层保护。
    """
    if request.method in {"POST", "PUT", "DELETE", "PATCH"}:
        origin = request.headers.get("origin")
        if origin:
            from urllib.parse import urlparse

            origin_host = urlparse(origin).netloc
            host = request.headers.get("host", "")
            if origin_host != host:
                logger.warning(
                    "CSRF 拦截: origin=%s host=%s path=%s",
                    origin,
                    host,
                    request.url.path,
                )
                return JSONResponse(
                    status_code=status.HTTP_403_FORBIDDEN,
                    content={"detail": "跨站请求被拒绝"},
                )
    return await call_next(request)


@app.get("/favicon.ico")
async def favicon() -> Response:
    """返回空响应，避免浏览器 favicon 请求产生 404 日志。"""
    return Response(status_code=204)


@app.get("/", response_class=HTMLResponse)
async def root(request: Request) -> Response:
    """首页：已登录用户直接进入唯一工作台 /studio；未登录展示欢迎页。"""
    user = await _get_current_user_or_none(request)
    if user is not None:
        return RedirectResponse(url="/studio", status_code=status.HTTP_302_FOUND)
    return templates.TemplateResponse(request, "index.html", {"user": user})


async def _get_current_user_or_none(request: Request):
    """尝试从 JWT 获取当前用户，未登录或失败时返回 None（用于首页等匿名场景）。"""
    from app.database import AsyncSessionLocal

    token_str = request.cookies.get("access_token")
    if not token_str:
        auth_header = request.headers.get("authorization")
        if auth_header and auth_header.startswith("Bearer "):
            token_str = auth_header[7:]
    if not token_str:
        return None

    try:
        payload = jwt.decode(token_str, settings.jwt_secret, algorithms=[settings.jwt_algorithm])
        user_id = payload.get("sub")
        if not user_id:
            return None
    except JWTError:
        return None

    async with AsyncSessionLocal() as db:
        user = await get_user_by_id(db, user_id)
        if user is None or not user.is_active:
            return None
        return user


@app.get("/health")
@app.get("/health/live")
async def health_check() -> dict:
    """健康检查端点。"""
    return {"status": "ok", "app": settings.app_name}


@app.get("/health/ready")
async def readiness_check() -> JSONResponse:
    """Confirm that dependencies needed to serve traffic are reachable."""
    redis_client: Redis | None = None
    try:
        async with AsyncSessionLocal() as db:
            await db.execute(text("SELECT 1"))

        redis_client = Redis.from_url(
            settings.redis_url,
            socket_connect_timeout=2,
            socket_timeout=2,
        )
        await redis_client.ping()
    except Exception as exc:
        logger.warning("Readiness check failed: %s", exc)
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"status": "not_ready"},
        )
    finally:
        if redis_client is not None:
            await redis_client.aclose()

    return JSONResponse(content={"status": "ready", "app": settings.app_name})


@app.get("/health/ai")
async def ai_dependency_health() -> dict:
    """AI 依赖健康快照（只读诊断，不含任何密钥）。

    精排 402/401 这类"配置还在、额度没了"的故障不会影响存活与就绪，
    但会静默拉低检索质量；把状态放到可查询端点，便于部署后一眼确认。
    """
    from app.services.rerank_service import get_rerank_health

    return {
        "llm_model": settings.llm_model,
        "embedding_model": settings.embedding_model,
        "rerank": get_rerank_health(),
    }


@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException) -> Response:
    """对未认证的 HTML 请求重定向到登录页。"""
    if exc.status_code == status.HTTP_401_UNAUTHORIZED and "text/html" in request.headers.get("accept", ""):
        return RedirectResponse(url="/auth/login", status_code=status.HTTP_303_SEE_OTHER)
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.detail},
    )


# ---------- 全局异常处理 ----------
@app.exception_handler(RequestValidationError)
async def validation_exception_handler(
    request: Request,
    exc: RequestValidationError,
) -> JSONResponse:
    """处理请求参数校验错误。"""
    logger.warning("请求校验失败: %s", exc.errors())
    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        content={"detail": exc.errors()},
    )


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """捕获未处理异常，避免泄露敏感信息。"""
    logger.exception("未捕获异常: %s", exc)
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={"detail": "服务器内部错误，请稍后重试"},
    )


# 注册路由
app.include_router(auth.router)
app.include_router(api_v2.router)
app.include_router(agent.router)
app.include_router(agents.router)
app.include_router(dashboard.router)
app.include_router(documents.router)
app.include_router(eval.router)
app.include_router(knowledge_graph.router)
app.include_router(libraries.router)
app.include_router(library.router)
app.include_router(chat.router)
app.include_router(qa_runs.router)
app.include_router(wiki.router)
app.include_router(search.router)
app.include_router(settings_router.router)
app.include_router(bookmarks.router)
app.include_router(notes.router)
app.include_router(teacher.router)
app.include_router(resources.router)
app.include_router(shares.router)
app.include_router(workflows.router)

_STUDIO_INDEX = Path(__file__).resolve().parent / "static" / "studio" / "index.html"


@app.get("/studio", response_class=HTMLResponse)
@app.get("/studio/{full_path:path}", response_class=HTMLResponse)
async def studio_spa(request: Request, full_path: str = "") -> Response:
    """独立 React 工作台 SPA 入口（未登录跳转登录页，与 /chat 鉴权保持一致）。"""
    user = await _get_current_user_or_none(request)
    if user is None:
        return RedirectResponse(url="/auth/login", status_code=302)
    if not _STUDIO_INDEX.is_file():
        return HTMLResponse(
            content="<h3>Studio 前端尚未构建，请先在 frontend 目录执行 npm run build。</h3>",
            status_code=503,
        )
    public_url = (os.getenv("AGENTLENS_PUBLIC_URL") or "").strip().rstrip("/")
    if public_url:
        html = _STUDIO_INDEX.read_text(encoding="utf-8")
        inject = f"<script>window.__AGENTLENS_PUBLIC_URL={json.dumps(public_url)};</script>"
        if "</head>" in html:
            html = html.replace("</head>", f"{inject}</head>", 1)
        else:
            html = inject + html
        return HTMLResponse(content=html)
    return FileResponse(_STUDIO_INDEX, media_type="text/html")
