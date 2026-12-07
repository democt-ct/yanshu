"""学术搜索与收藏路由。"""

import logging

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.constants import TOP_VENUES
from app.constants_questions import get_random_hot_searches
from app.database import get_db
from app.dependencies import get_current_user
from app.models.bookmark import PaperBookmark
from app.models.user import User
from app.schemas.search import BookmarkCreate
from app.services import search_service
from app.services.browser_academic_search_service import get_browser_source_options
from app.services.citation_export_service import annotate_citations
from app.services.external_auth_service import SOURCE_XMOL, get_binding_status, load_storage_state
from app.services.journal_ranking_service import annotate_paper_rankings
from app.templating import templates

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/search", tags=["search"])

# 统一检索已直接出结果的来源（OpenAlex/Crossref/X-MOL 等）不再放跳转排；
# 只留需要人工登录官网、系统暂不直接检索的平台。
EXTERNAL_JUMP_SOURCE_IDS = frozenset(
    {"google_scholar", "cnki", "wanfang", "web_of_science", "sciencedirect"}
)


def _source_labels() -> dict[str, str]:
    """结果卡来源徽章的 id → 中文名映射（结构化 API + 浏览器来源）。"""
    labels = {
        source_id: spec["label"]
        for source_id, spec in search_service.NAVIGATION_ACADEMIC_SOURCES.items()
    }
    labels.update(
        {
            "semantic_scholar": "Semantic Scholar",
            "arxiv": "arXiv",
            "searxng": "SearXNG",
        }
    )
    labels.update({opt["id"]: opt["label"] for opt in get_browser_source_options()})
    return labels


async def _bookmarked_ids(db: AsyncSession, user_id: object) -> set[str]:
    result = await db.execute(select(PaperBookmark.paper_id).where(PaperBookmark.user_id == user_id))
    return {row[0] for row in result.all()}


@router.get("", response_class=HTMLResponse)
async def search_page(
    request: Request,
    direction: str | None = Query(default=None),  # 兼容旧链接，已忽略
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """统一学术搜索页面：结构化来源与绑定登录态的外部来源一体化。"""
    try:
        xmol_auth = await get_binding_status(
            db, user_id=current_user.id, source=SOURCE_XMOL
        )
    except Exception:
        logger.warning("读取 X-MOL 绑定状态失败 user=%s", current_user.id, exc_info=True)
        xmol_auth = {"source": SOURCE_XMOL, "bound": False, "status": None, "bound_at": None}
    return templates.TemplateResponse(
        request,
        "search/index.html",
        {
            "user": current_user,
            "top_venues": TOP_VENUES,
            "source_registry": [
                source
                for source in search_service.get_navigation_source_registry()
                if source["id"] in EXTERNAL_JUMP_SOURCE_IDS
            ],
            "xmol_auth": xmol_auth,
            "hot_searches": get_random_hot_searches("general", count=6),
        },
    )


async def _academic_results(
    q: str,
    limit: int,
    direction: str | None,
    only_top_venues: bool,
    sources: list[str] | None,
    search_mode: str = "structured",
    time_range: str = "2y",
    browser_source: str | None = "x_mol",
    fresh: bool = False,
    *,
    db: AsyncSession | None = None,
    user_id: object | None = None,
) -> dict:
    storage_state = None
    if db is not None and user_id is not None:
        try:
            storage_state = await load_storage_state(
                db, user_id=user_id, source=SOURCE_XMOL
            )
        except Exception:
            logger.warning("加载 X-MOL 登录态失败 user=%s", user_id)
    result = await search_service.search_academic(
        q,
        limit,
        direction=None,  # 领域无关：不再按方向筛选来源
        only_top_venues=only_top_venues,
        sources=sources,
        search_mode=search_mode,
        time_range=time_range,
        browser_source=browser_source,
        fresh=fresh,
        storage_state=storage_state,
        user_id=user_id,
    )
    # 引用格式导出（F1）：给每篇论文补 BibTeX / GB/T 7714 字段（卡片"引用"下拉用）
    annotate_citations(result.get("papers") or [])
    # 期刊分区/IF 补全：按 venue 查本地分区表（21k+ 刊），与来源无关
    if db is not None:
        try:
            await annotate_paper_rankings(db, result.get("papers") or [])
        except Exception:
            logger.warning("补期刊分区失败 q=%s", q[:40], exc_info=True)
    return result


@router.get("/api")
async def search_api(
    q: str = Query(..., min_length=1, max_length=200),
    limit: int = Query(default=10, ge=1, le=50),
    direction: str | None = Query(default=None),
    only_top_venues: bool = Query(default=False),
    sources: list[str] | None = Query(default=None),
    search_mode: str = Query(default="structured", pattern="^(structured|redirect)$"),
    time_range: str = Query(default="2y", pattern="^(2y|5y|all)$"),
    browser_source: str | None = Query(
        default="x_mol", pattern="^(x_mol|baidu_xueshu|google_scholar_mirror|none)$"
    ),
    fresh: bool = Query(default=False),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    """统一学术搜索 JSON 接口。"""
    return await _academic_results(
        q, limit, direction, only_top_venues, sources, search_mode, time_range,
        None if browser_source == "none" else browser_source, fresh,
        db=db, user_id=current_user.id,
    )


@router.get("/htmx", response_class=HTMLResponse)
async def search_htmx(
    request: Request,
    q: str = Query(..., min_length=1, max_length=200),
    limit: int = Query(default=10, ge=1, le=50),
    channel: str = Query(default="academic", pattern="^(academic|web)$"),
    direction: str | None = Query(default=None),
    only_top_venues: bool = Query(default=False),
    sources: list[str] | None = Query(default=None),
    search_mode: str = Query(default="structured", pattern="^(structured|redirect)$"),
    time_range: str = Query(default="2y", pattern="^(2y|5y|all)$"),
    browser_source: str | None = Query(
        default="none", pattern="^(x_mol|baidu_xueshu|google_scholar_mirror|none)$"
    ),
    fresh: bool = Query(default=False),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """统一外部检索 HTMX 片段：支持「全网与技术资料 (web)」与「学术论文 (academic)」双通道。"""
    if channel == "web":
        web_tr = "year" if time_range == "2y" else None
        # 来源状态带进页面：空结果时区分「搜索引擎故障」与「确实没有结果」
        web_statuses: list[dict] = []
        web_results = await search_service.search_web_general(
            q, limit=min(limit, 15), time_range=web_tr, source_statuses=web_statuses
        )
        return templates.TemplateResponse(
            request,
            "search/results.html",
            {
                "channel": "web",
                "web_results": web_results,
                "papers": [],
                "total": len(web_results),
                "query": q,
                "query_used": q,
                "time_range": time_range,
                "source_statuses": web_statuses,
                "user": current_user,
            },
        )

    effective_browser_source = None if browser_source == "none" else browser_source
    results = await _academic_results(
        q, limit, direction, only_top_venues, sources, search_mode, time_range,
        effective_browser_source, fresh,
        db=db, user_id=current_user.id,
    )
    return templates.TemplateResponse(
        request,
        "search/results.html",
        {
            "channel": "academic",
            "web_results": [],
            "papers": results["papers"],
            "total": results["total"],
            "query": q,
            "query_used": results.get("query_used", q),
            "external_links": results.get("external_links", []),
            "source_statuses": results.get("source_statuses", []),
            "only_top_venues": only_top_venues,
            "top_venue_fallback": results.get("top_venue_fallback", False),
            "search_mode": results.get("search_mode", search_mode),
            "time_range": results.get("time_range", time_range),
            "browser_source": effective_browser_source or "",
            "browser_sources": get_browser_source_options(),
            "source_labels": _source_labels(),
            "xmol_auth_expired": any(
                bool(status.get("auth_expired"))
                for status in results.get("source_statuses", [])
            ),
            "fresh": fresh,
            "error": results.get("error"),
            "bookmarked_ids": await _bookmarked_ids(db, current_user.id),
            "user": current_user,
        },
    )


# ---------- 旧顶刊顶会入口兼容 ----------


@router.get("/top", response_class=HTMLResponse)
async def top_search_page(
    request: Request,
    current_user: User = Depends(get_current_user),
) -> RedirectResponse:
    """跳转至统一搜索并预置顶刊筛选。"""
    return RedirectResponse(url="/search?only_top_venues=true", status_code=307)


@router.get("/top/api")
async def top_search_api(
    q: str = Query(..., min_length=1, max_length=200),
    direction: str = Query(..., min_length=1, max_length=50),
    limit: int = Query(default=10, ge=1, le=50),
    current_user: User = Depends(get_current_user),
) -> dict:
    """旧顶刊 JSON 接口兼容层。"""
    return await _academic_results(q, limit, direction, True, None)


@router.get("/top/htmx", response_class=HTMLResponse)
async def top_search_htmx(
    request: Request,
    q: str = Query(..., min_length=1, max_length=200),
    direction: str = Query(..., min_length=1, max_length=50),
    limit: int = Query(default=10, ge=1, le=50),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """旧顶刊 HTMX 接口兼容层。"""
    results = await _academic_results(q, limit, direction, True, None)
    return templates.TemplateResponse(
        request,
        "search/results.html",
        {
            "papers": results["papers"],
            "total": results["total"],
            "query": q,
            "query_used": results.get("query_used", q),
            "external_links": results.get("external_links", []),
            "source_statuses": results.get("source_statuses", []),
            "only_top_venues": True,
            "time_range": results.get("time_range", "2y"),
            "source_labels": _source_labels(),
            "error": results.get("error"),
            "bookmarked_ids": await _bookmarked_ids(db, current_user.id),
            "user": current_user,
        },
    )


@router.post("/bookmark")
async def add_bookmark(
    request: Request,
    data: BookmarkCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """添加收藏（HTMX 表单）。"""
    result = await db.execute(
        select(PaperBookmark).where(
            PaperBookmark.user_id == current_user.id,
            PaperBookmark.paper_id == data.paper_id,
        )
    )
    if result.scalar_one_or_none():
        return templates.TemplateResponse(
            request,
            "search/bookmark_button.html",
            {"bookmarked": True, "paper_id": data.paper_id, "message": "已收藏"},
        )

    bookmark = PaperBookmark(user_id=current_user.id, **data.model_dump())
    db.add(bookmark)
    await db.commit()
    return templates.TemplateResponse(
        request,
        "search/bookmark_button.html",
        {"bookmarked": True, "paper_id": data.paper_id, "message": "已收藏"},
    )


@router.delete("/bookmark/{paper_id}")
async def remove_bookmark(
    paper_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    """取消收藏。"""
    result = await db.execute(
        select(PaperBookmark).where(
            PaperBookmark.user_id == current_user.id,
            PaperBookmark.paper_id == paper_id,
        )
    )
    bookmark = result.scalar_one_or_none()
    if bookmark:
        await db.delete(bookmark)
        await db.commit()
    return {"status": "ok"}
