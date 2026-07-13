"""收藏路由。"""

import logging

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_user
from app.models.bookmark import PaperBookmark
from app.models.user import User
from app.templating import templates

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/bookmarks", tags=["bookmarks"])


@router.get("", response_class=HTMLResponse)
async def list_bookmarks(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """收藏列表页。"""
    stmt = (
        select(PaperBookmark)
        .where(PaperBookmark.user_id == current_user.id)
        .order_by(PaperBookmark.created_at.desc())
    )
    result = await db.execute(stmt)
    bookmarks = list(result.scalars().all())

    return templates.TemplateResponse(
        request,
        "bookmarks/list.html",
        {"bookmarks": bookmarks, "user": current_user},
    )


@router.delete("/{bookmark_id}")
async def delete_bookmark(
    bookmark_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    """取消收藏。"""
    from uuid import UUID

    try:
        bm_id = UUID(bookmark_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="无效的收藏 ID",
        ) from exc

    stmt = select(PaperBookmark).where(
        PaperBookmark.id == bm_id,
        PaperBookmark.user_id == current_user.id,
    )
    result = await db.execute(stmt)
    bookmark = result.scalar_one_or_none()
    if bookmark is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="收藏不存在",
        )

    await db.delete(bookmark)
    await db.commit()
    return {"status": "ok"}
