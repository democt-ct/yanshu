"""文献库洞察路由。"""

import logging
from collections.abc import AsyncGenerator
from uuid import UUID

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_user
from app.models.bookmark import PaperBookmark
from app.models.document import Document
from app.models.recommendation import RecommendedPaper
from app.models.user import User
from app.services.journal_service import (
    get_journals,
    list_distinct_tiers,
    search_journals_live,
    seed_journals_from_constants,
)
from app.services.recommendation_service import (
    get_paper_quality_report,
    get_recommended_papers,
)
from app.templating import templates

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/library", tags=["library"])


@router.get("", response_class=HTMLResponse)
async def library_index_page(
    request: Request,
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """文献库洞察首页。"""
    return templates.TemplateResponse(
        request,
        "library/index.html",
        {"user": current_user},
    )


@router.post("/seed-journals", response_class=HTMLResponse)
async def seed_journals(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """从 constants.py 初始化期刊档案（幂等）。"""
    count = await seed_journals_from_constants(db)
    if request.headers.get("hx-request"):
        return templates.TemplateResponse(
            request,
            "library/journal_seed_result.html",
            {"count": count},
        )
    return RedirectResponse(url="/library/journals", status_code=303)


@router.get("/journals", response_class=HTMLResponse)
async def journals_page(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """期刊浏览器页面。"""
    tiers = await list_distinct_tiers(db)
    return templates.TemplateResponse(
        request,
        "library/journals.html",
        {
            "user": current_user,
            "tiers": tiers,
            "directions": [
                ("object_detection", "深度学习目标检测"),
                ("medical_segmentation", "深度学习医学图像分割"),
                ("traditional_clustering", "常规聚类"),
                ("deep_clustering", "深度聚类"),
            ],
        },
    )


@router.get("/journals/htmx", response_class=HTMLResponse)
async def journals_htmx_fragment(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    direction: str | None = Query(None),
    tier: str | None = Query(None),
    q: str | None = Query(None, alias="q"),
    page: int = Query(1, ge=1),
    page_size: int = Query(12, ge=1, le=100),
) -> HTMLResponse:
    """HTMX 期刊列表片段。"""
    offset = (page - 1) * page_size
    journals, total = await get_journals(
        db,
        direction=direction,
        tier=tier,
        query=q,
        limit=page_size,
        offset=offset,
    )

    total_pages = (total + page_size - 1) // page_size

    return templates.TemplateResponse(
        request,
        "library/journals_list.html",
        {
            "journals": journals,
            "total": total,
            "page": page,
            "total_pages": total_pages,
            "page_size": page_size,
            "current_direction": direction,
            "current_tier": tier,
            "current_q": q,
        },
    )


@router.get("/journals/live", response_class=HTMLResponse)
async def journals_live_htmx_fragment(
    request: Request,
    q: str = Query(..., min_length=1, max_length=200),
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """通过 OpenAlex 实时检索期刊/会议元数据（HTMX 片段）。"""
    error: str | None = None
    results: list[dict] = []
    expanded_query: str | None = None
    try:
        outcome = await search_journals_live(q, limit=10)
        results = outcome["results"]
        expanded_query = outcome["expanded_query"]
    except Exception:
        logger.warning("OpenAlex 期刊实时检索失败 query=%s", q, exc_info=True)
        error = "实时检索暂时不可用，请稍后重试"
    return templates.TemplateResponse(
        request,
        "library/journals_live.html",
        {"results": results, "error": error, "current_q": q, "expanded_query": expanded_query},
    )


@router.get("/recommendations", response_class=HTMLResponse)
async def recommendations_page(
    request: Request,
    prefer_recent: bool = Query(False, description="是否优先推荐最新论文"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """论文推荐页：基于研究方向和上传文献生成推荐。"""
    recommendations = await get_recommended_papers(
        db,
        current_user.id,
        research_direction=current_user.research_direction,
        limit=5,
        strict=False,
        prefer_recent=prefer_recent,
    )
    return templates.TemplateResponse(
        request,
        "library/recommendations.html",
        {
            "user": current_user,
            "recommendations": recommendations,
            "prefer_recent": prefer_recent,
        },
    )


@router.get("/recommendations/htmx", response_class=HTMLResponse)
async def recommendations_htmx_fragment(
    request: Request,
    prefer_recent: bool = Query(False, description="是否优先推荐最新论文"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """HTMX 刷新推荐结果片段。"""
    recommendations = await get_recommended_papers(
        db,
        current_user.id,
        research_direction=current_user.research_direction,
        limit=5,
        strict=False,
        refresh=True,
        prefer_recent=prefer_recent,
    )
    return templates.TemplateResponse(
        request,
        "library/recommendations_list.html",
        {
            "user": current_user,
            "recommendations": recommendations,
            "prefer_recent": prefer_recent,
        },
    )


@router.get("/insights", response_class=HTMLResponse)
async def insights_page(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """洞察问答页：基于整个文献库的创新点问答。"""
    result = await db.execute(
        select(func.count(Document.id)).where(Document.user_id == current_user.id)
    )
    document_count = result.scalar() or 0

    return templates.TemplateResponse(
        request,
        "library/insights.html",
        {
            "user": current_user,
            "document_count": document_count,
        },
    )


@router.get("/insights/stream")
async def library_insights_stream(
    request: Request,
    query: str = Query(..., min_length=1, max_length=2000),
    conversation_id: str | None = Query(None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> StreamingResponse:
    """文献库洞察问答 SSE 流式接口。

    基于用户上传的全部文献进行 RAG 问答。
    """
    from app.services.conversation_service import (
        add_message,
        create_conversation,
        get_conversation,
        get_messages,
    )
    from app.services.intent_service import analyze_query
    from app.services.rag_service import (
        build_citations_list,
        retrieve_context,
        stream_answer,
    )

    # 处理会话：复用已有会话或新建
    conversation = None
    if conversation_id:
        try:
            conv_uuid = UUID(conversation_id)
            conversation = await get_conversation(db, conv_uuid, current_user.id)
        except ValueError:
            conversation = None

    if conversation is None:
        conversation = await create_conversation(
            db,
            current_user.id,
            title=f"文献库洞察: {query[:100]}",
            document_ids=[],
        )
        conv_uuid = conversation.id
    else:
        conv_uuid = conversation.id

    # 保存用户提问
    await add_message(db, conv_uuid, "user", query)

    # 获取历史消息
    history = await get_messages(db, conv_uuid, current_user.id)
    previous_messages = [{"role": msg.role, "content": msg.content} for msg in history[:-1]]

    # 原子化分析与策略：与聊天主链路同一管线（洞察不做联网，include_web=False）
    _, insight_plan = await analyze_query(
        query,
        include_web=False,
        research_direction=current_user.research_direction,
        previous_messages=previous_messages,
    )
    use_knowledge_base = (
        insight_plan.use_local_docs
        or insight_plan.use_academic_search
        or insight_plan.use_general_web
    )

    # 检索上下文：不限制 document_ids，检索整个文献库
    retrieval_failed = False
    if use_knowledge_base:
        try:
            local_items, web_papers = await retrieve_context(
                db,
                insight_plan.retrieval_query or query,
                user_id=current_user.id,
                research_direction=current_user.research_direction,
                document_ids=None,
                include_web=False,
                include_wiki=insight_plan.use_wiki,
                max_chunks_per_doc=8
                if insight_plan.question_type == "experiment_detail"
                else 3,
            )
        except Exception:
            # 检索失败不再静默降级为"无上下文照常回答"，走 [ERROR] 协议告知用户
            logger.exception("文献库洞察检索失败")
            local_items, web_papers = [], []
            retrieval_failed = True
    else:
        local_items, web_papers = [], []

    async def _stream() -> AsyncGenerator[str, None]:
        if retrieval_failed:
            yield "data: [ERROR] 检索失败，请稍后重试\n\n"
            yield "data: [DONE]\n\n"
            return
        full_answer = ""
        citations: list[str] = []
        try:
            async for token in stream_answer(
                query,
                local_items,
                web_papers,
                previous_messages=previous_messages,
                use_knowledge_base=use_knowledge_base,
                research_direction=current_user.research_direction,
            ):
                full_answer += token
                yield f"data: {token}\n\n"

            if use_knowledge_base:
                citations = build_citations_list(local_items, web_papers)
        except Exception as exc:
            logger.exception("文献库洞察流式生成失败")
            yield f"data: [ERROR] {str(exc)}\n\n"
        finally:
            if full_answer.strip():
                try:
                    await add_message(
                        db,
                        conv_uuid,
                        "assistant",
                        full_answer,
                        citations=citations,
                    )
                except Exception:
                    logger.exception("保存助手消息失败")
            yield "data: [DONE]\n\n"

    return StreamingResponse(
        _stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/papers/{paper_id}/quality", response_class=HTMLResponse)
async def paper_quality_page(
    request: Request,
    paper_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """单篇论文质量分析页。"""
    # 优先从推荐缓存中查找
    result = await db.execute(
        select(RecommendedPaper).where(
            RecommendedPaper.user_id == current_user.id,
            RecommendedPaper.paper_id == paper_id,
        )
    )
    cached = result.scalar_one_or_none()

    if cached:
        paper = {
            "source": cached.source,
            "paper_id": cached.paper_id,
            "title": cached.title,
            "authors": cached.authors,
            "abstract": cached.abstract,
            "url": cached.url,
            "published_date": cached.published_date,
            "venue": cached.venue,
            "cited_by_count": cached.cited_by_count,
        }
    else:
        # 从收藏中查找
        result = await db.execute(
            select(PaperBookmark).where(
                PaperBookmark.user_id == current_user.id,
                PaperBookmark.paper_id == paper_id,
            )
        )
        bookmark = result.scalar_one_or_none()
        if bookmark:
            paper = {
                "source": bookmark.source,
                "paper_id": bookmark.paper_id,
                "title": bookmark.title,
                "authors": bookmark.authors,
                "abstract": bookmark.abstract,
                "url": bookmark.url,
                "published_date": bookmark.published_date,
                "venue": "",
                "cited_by_count": 0,
            }
        else:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="未找到该论文",
            )

    report = await get_paper_quality_report(db, paper)
    return templates.TemplateResponse(
        request,
        "library/quality_report.html",
        {
            "user": current_user,
            "report": report,
        },
    )


@router.post("/quality", response_class=HTMLResponse)
async def analyze_paper_quality_from_form(
    request: Request,
    source: str = Form(...),
    paper_id: str = Form(...),
    title: str = Form(...),
    authors: str = Form(""),
    abstract: str = Form(""),
    url: str = Form(""),
    published_date: str = Form(""),
    venue: str = Form(""),
    cited_by_count: int = Form(0),
    journal_tier: str = Form(""),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """从前端表单接收论文信息并展示质量分析。"""
    paper = {
        "source": source,
        "paper_id": paper_id,
        "title": title,
        "authors": authors,
        "abstract": abstract,
        "url": url,
        "published_date": published_date,
        "venue": venue,
        "cited_by_count": cited_by_count,
        "journal_tier": journal_tier,
    }
    report = await get_paper_quality_report(db, paper)
    return templates.TemplateResponse(
        request,
        "library/quality_report.html",
        {
            "user": current_user,
            "report": report,
        },
    )
