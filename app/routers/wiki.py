"""Wiki 路由。"""

import logging
from pathlib import Path
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.constants import DIRECTION_LABELS
from app.database import get_db
from app.dependencies import get_current_user, require_role
from app.models.user import User
from app.models.wiki_page import WikiPage
from app.services import document_service, wiki_service
from app.services.document_parser import parse_document
from app.services.wiki_markdown import render_markdown_html
from app.templating import templates

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/wiki", tags=["wiki"])


@router.get("", response_class=HTMLResponse)
async def wiki_index(
    request: Request,
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """Wiki 首页。"""
    return templates.TemplateResponse(
        request,
        "wiki/index.html",
        {
            "user": current_user,
            "directions": DIRECTION_LABELS,
        },
    )


@router.get("/pages", response_class=HTMLResponse)
async def list_wiki_pages(
    request: Request,
    page_type: str | None = Query(default=None),
    q: str | None = Query(default=None),
    direction: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """Wiki 页面列表，支持按研究方向过滤。"""
    selected_direction = direction or current_user.research_direction
    stmt = select(WikiPage).where(
        WikiPage.status == "completed",
        WikiPage.research_direction == selected_direction,
    )
    if page_type:
        stmt = stmt.where(WikiPage.page_type == page_type)
    if q:
        stmt = stmt.where(
            or_(
                WikiPage.title.ilike(f"%{q}%"),
                WikiPage.content.ilike(f"%{q}%"),
            )
        )
    stmt = stmt.order_by(WikiPage.updated_at.desc()).limit(200)
    result = await db.execute(stmt)
    pages = list(result.scalars().all())

    return templates.TemplateResponse(
        request,
        "wiki/list.html",
        {
            "pages": pages,
            "page_type": page_type,
            "q": q,
            "direction": selected_direction,
            "directions": DIRECTION_LABELS,
            "user": current_user,
        },
    )


@router.get("/pages/{slug}", response_class=HTMLResponse)
async def wiki_page_detail(
    request: Request,
    slug: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """Wiki 页面详情。"""
    result = await db.execute(select(WikiPage).where(WikiPage.slug == slug).limit(1))
    page = result.scalar_one_or_none()
    if page is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="页面不存在",
        )

    html_content = render_markdown_html(page.content)

    return templates.TemplateResponse(
        request,
        "wiki/detail.html",
        {
            "page": page,
            "html_content": html_content,
            "user": current_user,
            "directions": DIRECTION_LABELS,
        },
    )


@router.post("/rebuild/{document_id}")
async def rebuild_wiki(
    document_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role("teacher", "admin")),
) -> dict:
    """手动重新消化某篇文献。"""
    try:
        doc_id = UUID(document_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="无效的文献 ID",
        ) from exc

    document = await document_service.get_document_by_id(db, doc_id)
    if document is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="文献不存在",
        )

    try:
        text = parse_document(Path(document.file_path), document.file_type)
        pages = await wiki_service.ingest_document(db, document, text)
        return {
            "document_id": document_id,
            "wiki_pages_count": len(pages),
            "wiki_pages": [{"title": p.title, "slug": p.slug, "type": p.page_type} for p in pages],
        }
    except Exception as exc:
        logger.exception("手动重建 wiki 失败: %s", document_id)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"重建失败: {exc}",
        ) from exc
