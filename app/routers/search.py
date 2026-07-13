"""搜索与收藏路由。"""

import logging
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.constants import RESEARCH_DIRECTIONS, TOP_VENUES
from app.database import get_db
from app.dependencies import get_current_user
from app.models.bookmark import PaperBookmark
from app.models.user import User
from app.schemas.search import BookmarkCreate
from app.services import search_service
from app.templating import templates

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/search", tags=["search"])

VALID_DIRECTIONS = {value for value, _ in RESEARCH_DIRECTIONS}


@router.get("", response_class=HTMLResponse)
async def search_page(
    request: Request,
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """搜索页面。"""
    return templates.TemplateResponse(
        request,
        "search/index.html",
        {
            "user": current_user,
            "directions": RESEARCH_DIRECTIONS,
            "top_venues": TOP_VENUES,
        },
    )


@router.get("/api")
async def search_api(
    q: str = Query(..., min_length=1, max_length=200),
    limit: int = Query(default=10, ge=1, le=50),
    current_user: User = Depends(get_current_user),
) -> dict:
    """搜索 API，返回 JSON 结果。"""
    results = await search_service.search_papers(q, limit)
    return results


@router.get("/htmx")
async def search_htmx(
    request: Request,
    q: str = Query(..., min_length=1, max_length=200),
    limit: int = Query(default=10, ge=1, le=50),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """HTMX 搜索接口，返回 HTML 片段。"""
    results = await search_service.search_papers(q, limit)

    # 查询用户已收藏的 paper_id 集合
    stmt = select(PaperBookmark.paper_id).where(PaperBookmark.user_id == current_user.id)
    result = await db.execute(stmt)
    bookmarked_ids = {row[0] for row in result.all()}

    return templates.TemplateResponse(
        request,
        "search/results.html",
        {
            "papers": results["papers"],
            "total": results["total"],
            "query": q,
            "bookmarked_ids": bookmarked_ids,
            "user": current_user,
        },
    )


# ---------- 顶刊顶会搜索 ----------


@router.get("/top", response_class=HTMLResponse)
async def top_search_page(
    request: Request,
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """顶刊顶会搜索页面。"""
    return templates.TemplateResponse(
        request,
        "search/top_index.html",
        {
            "user": current_user,
            "directions": RESEARCH_DIRECTIONS,
            "default_direction": current_user.research_direction or "object_detection",
            "top_venues": TOP_VENUES,
        },
    )


@router.get("/top/api")
async def top_search_api(
    q: str = Query(..., min_length=1, max_length=200),
    direction: str = Query(..., min_length=1, max_length=50),
    limit: int = Query(default=10, ge=1, le=50),
    current_user: User = Depends(get_current_user),
) -> dict:
    """顶刊顶会搜索 API，返回 JSON 结果。"""
    if direction not in VALID_DIRECTIONS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"无效的研究方向: {direction}",
        )
    results = await search_service.search_top_papers(q, direction, limit)
    return results


@router.get("/top/htmx")
async def top_search_htmx(
    request: Request,
    q: str = Query(..., min_length=1, max_length=200),
    direction: str = Query(..., min_length=1, max_length=50),
    limit: int = Query(default=10, ge=1, le=50),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """顶刊顶会 HTMX 搜索接口，返回 HTML 片段。"""
    if direction not in VALID_DIRECTIONS:
        return templates.TemplateResponse(
            request,
            "search/top_results.html",
            {
                "papers": [],
                "total": 0,
                "query": q,
                "direction": direction,
                "error": f"无效的研究方向: {direction}",
                "bookmarked_ids": set(),
                "user": current_user,
            },
        )

    results = await search_service.search_top_papers(q, direction, limit)

    # 查询用户已收藏的 paper_id 集合
    stmt = select(PaperBookmark.paper_id).where(PaperBookmark.user_id == current_user.id)
    result = await db.execute(stmt)
    bookmarked_ids = {row[0] for row in result.all()}

    response = templates.TemplateResponse(
        request,
        "search/top_results.html",
        {
            "papers": results["papers"],
            "total": results["total"],
            "filtered_count": results.get("filtered_count", 0),
            "query": q,
            "direction": direction,
            "direction_label": dict(RESEARCH_DIRECTIONS).get(direction, direction),
            "bookmarked_ids": bookmarked_ids,
            "user": current_user,
            "error": results.get("error"),
            "warnings": results.get("warnings", []),
        },
    )

    if results.get("error"):
        response.headers["X-Toast-Message"] = quote(results["error"])
        response.headers["X-Toast-Type"] = "error"
    elif results.get("warnings"):
        msg = "部分数据源不可用：" + "；".join(results["warnings"])
        response.headers["X-Toast-Message"] = quote(msg)
        response.headers["X-Toast-Type"] = "warning"

    return response


# ---------- 收藏功能（放在 search 路由下，也可独立为 bookmarks 路由）----------


@router.post("/bookmark")
async def add_bookmark(
    request: Request,
    data: BookmarkCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """添加收藏（HTMX 表单提交）。"""
    # 检查是否已收藏
    stmt = select(PaperBookmark).where(
        PaperBookmark.user_id == current_user.id,
        PaperBookmark.paper_id == data.paper_id,
    )
    result = await db.execute(stmt)
    existing = result.scalar_one_or_none()
    if existing:
        return templates.TemplateResponse(
            request,
            "search/bookmark_button.html",
            {"bookmarked": True, "paper_id": data.paper_id, "message": "已收藏"},
        )

    bookmark = PaperBookmark(
        user_id=current_user.id,
        paper_id=data.paper_id,
        source=data.source,
        title=data.title,
        authors=data.authors,
        abstract=data.abstract,
        url=data.url,
        published_date=data.published_date,
    )
    db.add(bookmark)
    await db.commit()
    await db.refresh(bookmark)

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
    stmt = select(PaperBookmark).where(
        PaperBookmark.user_id == current_user.id,
        PaperBookmark.paper_id == paper_id,
    )
    result = await db.execute(stmt)
    bookmark = result.scalar_one_or_none()
    if bookmark:
        await db.delete(bookmark)
        await db.commit()
    return {"status": "ok"}
