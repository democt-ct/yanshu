"""Wiki 路由。"""

import logging
from pathlib import Path
from uuid import UUID

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, status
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


@router.post("/analysis")
async def create_analysis_page(    title: str = Body(..., embed=True),
    content: str = Body(..., embed=True),
    document_id: str | None = Body(default=None, embed=True),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    """将精读分析结果保存为 wiki analysis 页面。

    方向固定为当前用户的研究方向，确保跨方向隔离。
    """
    direction = current_user.research_direction
    if not direction:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="请先在个人资料中设置研究方向",
        )
    page = await wiki_service.save_analysis_to_wiki(
        db,
        title=title,
        content=content,
        research_direction=direction,
        document_id=document_id,
    )
    return {"slug": page.slug, "url": f"/wiki/pages/{page.slug}"}


@router.put("/pages/{slug}")
async def update_wiki_page(
    slug: str,
    content: str = Body(..., embed=True),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    """更新 analysis 类型 wiki 页面内容（仅 analysis 类型支持用户编辑）。

    其他类型由系统自动维护，用户不可直接修改。
    """
    result = await db.execute(select(WikiPage).where(WikiPage.slug == slug).limit(1))
    page = result.scalar_one_or_none()
    if page is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="页面不存在")
    if page.page_type != "analysis":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="只有 analysis 类型的页面支持用户编辑",
        )
    if page.research_direction != current_user.research_direction:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="不能编辑其他研究方向的页面",
        )

    updated = await wiki_service.update_analysis_page(db, slug=slug, content=content)
    if updated is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="更新失败")
    return {"slug": updated.slug, "ok": True}


@router.post("/analysis/from-message")
async def save_analysis_from_message(
    message_id: str = Body(..., embed=True),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    """根据消息 ID 将精读分析结果保存为 wiki analysis 页面。

    服务端从数据库取回消息内容，从"分析来源"标注行提取论文标题，
    避免大段文本在前端往返传输。
    """
    import re as _re
    from app.models.message import Message
    from app.models.conversation import Conversation

    direction = current_user.research_direction
    if not direction:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="请先在个人资料中设置研究方向",
        )

    # 校验消息属于当前用户的会话
    try:
        msg_uuid = UUID(message_id)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="无效的消息 ID") from exc

    result = await db.execute(
        select(Message).where(Message.id == msg_uuid)
    )
    message = result.scalar_one_or_none()
    if message is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="消息不存在")

    conv_result = await db.execute(
        select(Conversation).where(
            Conversation.id == message.conversation_id,
            Conversation.user_id == current_user.id,
        )
    )
    if conv_result.scalar_one_or_none() is None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="无权访问该消息")

    # 从"分析来源"标注行提取标题，格式：**分析来源：《标题》**
    content: str = message.content
    title_match = _re.search(r"\*\*分析来源：《(.+?)》\*\*", content)
    title = title_match.group(1) if title_match else "精读分析"

    # 提取关联文献 ID（若会话绑定了文献）
    conv_result2 = await db.execute(
        select(Conversation).where(Conversation.id == message.conversation_id)
    )
    conversation = conv_result2.scalar_one_or_none()
    doc_ids = conversation.document_ids if conversation else []
    document_id_str = str(doc_ids[0]) if doc_ids else None

    page = await wiki_service.save_analysis_to_wiki(
        db,
        title=title,
        content=content,
        research_direction=direction,
        document_id=document_id_str,
    )
    return {"slug": page.slug, "url": f"/wiki/pages/{page.slug}", "title": title}
