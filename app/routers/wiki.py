"""Wiki 路由。"""

import logging
from uuid import UUID

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.constants import DIRECTION_LABELS
from app.database import get_db
from app.dependencies import get_current_user
from app.models.user import User
from app.models.wiki_page import WikiPage
from app.services import document_service, wiki_service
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
    q: str | None = Query(default=None),
    direction: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """知识卡片列表：只展示当前用户自己保存的 analysis 卡片。"""
    stmt = select(WikiPage).where(
        WikiPage.status.in_(["completed", "needs_review"]),
        WikiPage.user_id == current_user.id,
        # 自动生成的 source/entity/topic/index/log 已退役，只留用户主动保存的卡片
        WikiPage.page_type == "analysis",
    )
    if direction:
        stmt = stmt.where(WikiPage.research_direction == direction)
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

    # 旧版模板生成的实体/主题空壳页在列表中标记，提示用户可在文献页重建
    from app.services.wiki_service import is_placeholder_wiki_content

    for page in pages:
        page.is_placeholder = is_placeholder_wiki_content(page.content)

    return templates.TemplateResponse(
        request,
        "wiki/list.html",
        {
            "pages": pages,
            "q": q,
            "direction": direction,
            "directions": DIRECTION_LABELS,
            "user": current_user,
        },
    )


@router.post("/analysis/from-note/{note_id}")
async def save_note_to_wiki(
    note_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    """将个人笔记显式存入知识库（用户自主选择，尊重隐私边界）。

    生成的 analysis 页面归当前用户所有，只进入本人的 Wiki 与 RAG 检索。
    """
    from app.models.note import Note

    result = await db.execute(
        select(Note).where(Note.id == note_id, Note.user_id == current_user.id)
    )
    note = result.scalar_one_or_none()
    if note is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="笔记不存在")

    note_text = f"# {note.title}\n\n{note.content or ''}"
    page = await wiki_service.save_analysis_to_wiki(
        db,
        title=note.title[:80] or "个人笔记",
        content=note_text,
        research_direction=current_user.research_direction,
        user_id=current_user.id,
    )
    logger.info("笔记存入知识库 note_id=%s slug=%s user=%s", note_id, page.slug, current_user.id)
    return {"slug": page.slug, "url": f"/wiki/pages/{page.slug}", "title": page.title}


@router.get("/pages/{slug}", response_class=HTMLResponse)
async def wiki_page_detail(
    request: Request,
    slug: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """知识卡片详情：只能看自己保存的 analysis 卡片。"""
    result = await db.execute(
        select(WikiPage)
        .where(
            WikiPage.slug == slug,
            WikiPage.user_id == current_user.id,
            WikiPage.page_type == "analysis",
        )
        .limit(1)
    )
    page = result.scalar_one_or_none()
    if page is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="页面不存在",
        )

    # 卡片标题已在页头和正文上方展示；若正文又重复写同名 H1，渲染时去掉，
    # 避免详情页出现三层相同标题。
    content = page.content or ""
    stripped = content.lstrip()
    if stripped.startswith("# "):
        first_line, _, rest = stripped.partition("\n")
        if first_line[2:].strip() == (page.title or "").strip():
            content = rest.lstrip("\n")
    html_content = render_markdown_html(content)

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
    current_user: User = Depends(get_current_user),
) -> dict:
    """手动重新消化自己的某篇文献。"""
    try:
        doc_id = UUID(document_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="无效的文献 ID",
        ) from exc

    document = await document_service.get_document_by_id(
        db,
        doc_id,
        user_id=current_user.id,
        role=current_user.role,
    )
    if document is None or (
        document.user_id != current_user.id and current_user.role != "admin"
    ):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="文献不存在或无权访问",
        )

    # Wiki 生成（含长文献 map-reduce 分析）是多次 LLM 调用的长任务，
    # 不能在 HTTP 请求内执行；投递给 Celery worker 异步处理。
    from app.tasks.document_tasks import regenerate_wiki

    regenerate_wiki.delay(str(document.id))
    return {
        "document_id": document_id,
        "status": "queued",
        "detail": "Wiki 重建任务已投递，稍后刷新 Wiki 列表查看结果",
    }


@router.post("/analysis")
async def create_analysis_page(    title: str = Body(..., embed=True),
    content: str = Body(..., embed=True),
    document_id: str | None = Body(default=None, embed=True),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    """将精读分析结果保存为 wiki analysis 页面（归当前用户所有）。"""
    if document_id:
        try:
            doc_uuid = UUID(document_id)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="无效的文献 ID",
            ) from exc
        document = await document_service.get_document_by_id(
            db,
            doc_uuid,
            user_id=current_user.id,
            role=current_user.role,
        )
        if document is None or (
            document.user_id != current_user.id and current_user.role != "admin"
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="只能关联自己的文献",
            )

    page = await wiki_service.save_analysis_to_wiki(
        db,
        title=title,
        content=content,
        research_direction=current_user.research_direction,
        document_id=document_id,
        user_id=current_user.id,
    )
    return {"slug": page.slug, "url": f"/wiki/pages/{page.slug}"}


@router.post("/pages/{slug}/approve")
async def approve_wiki_page(
    slug: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> RedirectResponse:
    """将质量门控标记的 needs_review 页面确认为可用（仅本人页面）。"""
    result = await db.execute(
        select(WikiPage).where(
            WikiPage.slug == slug,
            WikiPage.user_id == current_user.id,
            WikiPage.page_type == "analysis",
        )
    )
    page = result.scalar_one_or_none()
    if page is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="页面不存在")
    if page.status == "needs_review":
        page.status = "completed"
        await db.commit()
        logger.info("Wiki 页面复核转正 slug=%s by=%s", slug, current_user.id)
    return RedirectResponse(url=f"/wiki/pages/{slug}", status_code=303)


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
    result = await db.execute(
        select(WikiPage)
        .where(WikiPage.slug == slug, WikiPage.user_id == current_user.id)
        .limit(1)
    )
    page = result.scalar_one_or_none()
    if page is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="页面不存在")
    if page.page_type != "analysis":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="只有 analysis 类型的页面支持用户编辑",
        )

    updated = await wiki_service.update_analysis_page(
        db, slug=slug, content=content, user_id=current_user.id
    )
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

    from app.models.conversation import Conversation
    from app.models.message import Message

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

    # 从"分析来源"标注行提取标题，格式：**分析来源：《标题》**；
    # 普通回答无标注行，用正文首个非空行截断为标题
    content: str = message.content
    title_match = _re.search(r"\*\*分析来源：《(.+?)》\*\*", content)
    if title_match:
        title = title_match.group(1)
    else:
        first_line = next(
            (line.strip() for line in content.splitlines() if line.strip()), ""
        )
        title = _re.sub(r"^[#>\s]+", "", first_line)[:40] or "对话沉淀"

    # 提取关联文献 ID（若会话绑定了文献）
    conv_result2 = await db.execute(
        select(Conversation).where(Conversation.id == message.conversation_id)
    )
    conversation = conv_result2.scalar_one_or_none()
    doc_ids = conversation.document_ids if conversation else []
    document_id_str = str(doc_ids[0]) if doc_ids else None

    # 会话里可能残留历史外部 ID：只关联当前用户自己的文献
    if document_id_str:
        try:
            linked_uuid = UUID(document_id_str)
        except ValueError:
            linked_uuid = None
        if linked_uuid is not None:
            linked = await document_service.get_document_by_id(
                db,
                linked_uuid,
                user_id=current_user.id,
                role=current_user.role,
            )
            if linked is None or (
                linked.user_id != current_user.id and current_user.role != "admin"
            ):
                document_id_str = None

    page = await wiki_service.save_analysis_to_wiki(
        db,
        title=title,
        content=content,
        research_direction=current_user.research_direction,
        document_id=document_id_str,
        user_id=current_user.id,
    )
    return {"slug": page.slug, "url": f"/wiki/pages/{page.slug}", "title": title}
