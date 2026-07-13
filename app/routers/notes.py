"""笔记路由。"""

import logging
from uuid import UUID

from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_user
from app.models.note import Note
from app.models.user import User
from app.templating import templates

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/notes", tags=["notes"])


@router.get("", response_class=HTMLResponse)
async def list_notes(
    request: Request,
    tag: str | None = None,
    q: str | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """笔记列表页（支持标签筛选和搜索）。"""
    stmt = select(Note).where(Note.user_id == current_user.id)

    if tag:
        # PostgreSQL ARRAY 包含查询
        stmt = stmt.where(Note.tags.any(tag))

    if q:
        stmt = stmt.where((Note.title.ilike(f"%{q}%")) | (Note.content.ilike(f"%{q}%")))

    stmt = stmt.order_by(Note.updated_at.desc())
    result = await db.execute(stmt)
    notes = list(result.scalars().all())

    # 收集所有标签用于侧边栏
    all_tags: set[str] = set()
    for note in notes:
        all_tags.update(note.tags or [])

    return templates.TemplateResponse(
        request,
        "notes/list.html",
        {
            "notes": notes,
            "all_tags": sorted(all_tags),
            "current_tag": tag,
            "query": q,
            "user": current_user,
        },
    )


@router.get("/new", response_class=HTMLResponse)
async def new_note_page(
    request: Request,
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """新建笔记页面。"""
    return templates.TemplateResponse(
        request,
        "notes/edit.html",
        {"note": None, "user": current_user},
    )


@router.post("")
async def create_note(
    request: Request,
    title: str = Form(...),
    content: str = Form(default=""),
    tags: str = Form(default=""),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> RedirectResponse:
    """创建笔记。"""
    tag_list = [t.strip() for t in tags.split(",") if t.strip()] if tags else []

    note = Note(
        user_id=current_user.id,
        title=title,
        content=content,
        tags=tag_list,
    )
    db.add(note)
    await db.commit()
    await db.refresh(note)

    return RedirectResponse(url="/notes", status_code=status.HTTP_302_FOUND)


@router.get("/{note_id}", response_class=HTMLResponse)
async def edit_note_page(
    request: Request,
    note_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """编辑笔记页面。"""
    try:
        nid = UUID(note_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="无效的笔记 ID",
        ) from exc

    stmt = select(Note).where(Note.id == nid, Note.user_id == current_user.id)
    result = await db.execute(stmt)
    note = result.scalar_one_or_none()
    if note is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="笔记不存在",
        )

    return templates.TemplateResponse(
        request,
        "notes/edit.html",
        {"note": note, "user": current_user},
    )


@router.post("/{note_id}")
async def update_note(
    request: Request,
    note_id: str,
    title: str = Form(...),
    content: str = Form(default=""),
    tags: str = Form(default=""),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> RedirectResponse:
    """更新笔记。"""
    try:
        nid = UUID(note_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="无效的笔记 ID",
        ) from exc

    stmt = select(Note).where(Note.id == nid, Note.user_id == current_user.id)
    result = await db.execute(stmt)
    note = result.scalar_one_or_none()
    if note is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="笔记不存在",
        )

    tag_list = [t.strip() for t in tags.split(",") if t.strip()] if tags else []

    note.title = title
    note.content = content
    note.tags = tag_list
    await db.commit()
    await db.refresh(note)

    return RedirectResponse(url="/notes", status_code=status.HTTP_302_FOUND)


@router.delete("/{note_id}")
async def delete_note(
    note_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    """删除笔记。"""
    try:
        nid = UUID(note_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="无效的笔记 ID",
        ) from exc

    stmt = select(Note).where(Note.id == nid, Note.user_id == current_user.id)
    result = await db.execute(stmt)
    note = result.scalar_one_or_none()
    if note is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="笔记不存在",
        )

    await db.delete(note)
    await db.commit()
    return {"status": "ok"}
