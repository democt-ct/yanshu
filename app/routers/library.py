"""文献库洞察路由。"""

import asyncio
import json
import logging
from collections.abc import AsyncGenerator
from uuid import UUID

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_user
from app.models.bookmark import PaperBookmark
from app.models.document import Document
from app.models.message import Message
from app.models.recommendation import RecommendedPaper
from app.models.user import User
from app.services import document_service
from app.services.journal_service import (
    get_journals,
    list_distinct_tiers,
    search_journals_live,
    seed_journals_from_constants,
)
from app.services.rate_limit_service import (
    check_daily_chat_quota,
    check_stream_rate_limit,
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
    conversation_id: str | None = Query(None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """洞察问答页：基于整个文献库的创新点问答。

    带 conversation_id 时恢复该会话的历史消息（刷新/返回页面不丢上文）。
    """
    from app.services.conversation_service import get_conversation, get_messages

    result = await db.execute(
        select(func.count(Document.id)).where(
            document_service.visibility_gate_clause(None, current_user.id)
        )
    )
    document_count = result.scalar() or 0

    history_messages: list[dict[str, str]] = []
    active_conversation_id: str | None = None
    if conversation_id:
        try:
            conv_uuid = UUID(conversation_id)
        except ValueError:
            conv_uuid = None
        if conv_uuid is not None:
            conversation = await get_conversation(db, conv_uuid, current_user.id)
            # 只恢复洞察会话，避免通过参数打开普通聊天记录
            if conversation is not None and conversation.mode == "insight":
                active_conversation_id = str(conversation.id)
                messages = await get_messages(db, conversation.id, current_user.id)
                history_messages = [
                    {"role": msg.role, "content": msg.content} for msg in messages
                ]

    return templates.TemplateResponse(
        request,
        "library/insights.html",
        {
            "user": current_user,
            "document_count": document_count,
            "history_messages": history_messages,
            "active_conversation_id": active_conversation_id,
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

    协议帧：
    - ``data: [CONV] <id>``：会话标识；前端后续提问回传，保证多轮上下文。
    - ``data: [STATUS] <text>``：阶段提示（理解问题/检索/生成）。
    - ``data: [NOTICE] <text>``：质量提示（如向量检索降级），不属于回答正文。
    - ``data: [PING] <seconds>``：心跳，表示服务端仍在工作。
    - ``data: [ERROR] <text>`` / ``data: [DONE]``：终态。

    意图分析与全库检索放在流内执行：先返回响应头，前端才能立即展示
    “正在理解/检索”，避免长时间无反馈被误认为卡死。
    """
    from app.services.conversation_service import (
        add_message,
        create_conversation,
        get_conversation,
        get_messages,
        set_conversation_mode,
    )
    from app.services.intent_service import analyze_query
    from app.services.rag_service import (
        build_citations_list,
        retrieve_context,
        stream_answer,
    )

    # 与聊天主链路一致的限流与每日配额，避免连点消耗模型调用
    await check_stream_rate_limit(request, str(current_user.id))
    await check_daily_chat_quota(
        request, str(current_user.id), is_admin=current_user.role == "admin"
    )

    # 处理会话：复用已有会话或新建
    conversation = None
    if conversation_id:
        try:
            conv_uuid = UUID(conversation_id)
            conversation = await get_conversation(db, conv_uuid, current_user.id)
        except ValueError:
            conversation = None
        # 只允许延续洞察会话，防止把洞察消息写进普通聊天记录
        if conversation is not None and conversation.mode != "insight":
            conversation = None

    if conversation is None:
        conversation = await create_conversation(
            db,
            current_user.id,
            title=f"文献库洞察: {query[:100]}",
            document_ids=[],
        )
        await set_conversation_mode(db, conversation.id, "insight")
    conv_uuid = conversation.id

    # 保存用户提问（失败/中止时回滚，避免留下只有问没有答的孤立记录）
    user_message = await add_message(db, conv_uuid, "user", query)

    # 获取历史消息（与聊天主链路一致：最近若干条保真 + 记忆卡增量压缩）
    from app.services.chat_memory_service import assemble_previous_messages

    history = await get_messages(db, conv_uuid, current_user.id)
    previous_messages = await assemble_previous_messages(
        conv_uuid,
        [
            {"id": msg.id, "role": msg.role, "content": msg.content}
            for msg in history[:-1]
        ],
    )

    async def _stream() -> AsyncGenerator[str, None]:
        # 首帧立即返回：前端据此保存会话 ID，并展示"正在理解问题"
        yield f"data: [CONV] {conv_uuid}\n\n"
        yield "data: [STATUS] 正在理解问题…\n\n"

        queue: asyncio.Queue[tuple[str, str]] = asyncio.Queue()

        state = {"saved": False}

        async def _produce() -> None:
            """后台完成分析、检索与生成，通过队列向 SSE 转发。"""
            stage = "理解问题"
            try:
                # 空文献库直接说明，避免模型在没有资料来源时编造"创新点"
                doc_count = (
                    await db.execute(
                        select(func.count(Document.id)).where(
                            document_service.visibility_gate_clause(
                                None, current_user.id
                            )
                        )
                    )
                ).scalar() or 0
                if doc_count == 0:
                    answer = (
                        "你的文献库还没有文献。请先在「文献管理」上传 PDF，"
                        "系统完成解析后就能基于全文回答创新点、方法对比等问题。"
                    )
                    await queue.put(("status", "文献库为空"))
                    await queue.put(("token", answer))
                    try:
                        await add_message(db, conv_uuid, "assistant", answer)
                        state["saved"] = True
                    except Exception:
                        logger.exception("保存空库提示失败")
                    return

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
                local_items: list = []
                web_papers: list = []
                if use_knowledge_base:
                    stage = "检索文献库"
                    await queue.put(("status", "正在检索文献库…"))
                    retrieval_status: dict = {}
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
                        retrieval_status=retrieval_status,
                    )
                    if retrieval_status.get("embedding_degraded"):
                        await queue.put(
                            (
                                "notice",
                                "向量检索服务当前降级，本次仅用关键词匹配，回答可能不完整。",
                            )
                        )
                stage = "生成回答"
                await queue.put(("status", "正在生成回答…"))

                full_answer = ""
                async for token in stream_answer(
                    query,
                    local_items,
                    web_papers,
                    previous_messages=previous_messages,
                    use_knowledge_base=use_knowledge_base,
                    research_direction=current_user.research_direction,
                ):
                    full_answer += token
                    await queue.put(("token", token))

                if full_answer.strip():
                    citations = (
                        build_citations_list(local_items, web_papers)
                        if use_knowledge_base
                        else []
                    )
                    try:
                        await add_message(
                            db,
                            conv_uuid,
                            "assistant",
                            full_answer,
                            citations=citations,
                        )
                        state["saved"] = True
                    except Exception:
                        logger.exception("保存助手消息失败")
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("文献库洞察流式生成失败")
                # 对用户只暴露阶段信息，不泄露供应商响应或堆栈
                message = (
                    "检索失败，请稍后重试"
                    if stage == "检索文献库"
                    else "生成回答时出现错误，请稍后重试"
                )
                await queue.put(("error", message))
            finally:
                await queue.put(("done", ""))

        task = asyncio.create_task(_produce())
        waited = 0
        try:
            while True:
                try:
                    kind, payload = await asyncio.wait_for(queue.get(), timeout=5.0)
                except TimeoutError:
                    # 检索或生成阶段长时间无输出时发心跳，前端据此续期
                    waited += 5
                    yield f"data: [PING] {waited}\n\n"
                    continue
                if kind == "done":
                    break
                if kind == "error":
                    yield f"data: [ERROR] {payload}\n\n"
                    break
                if kind == "status":
                    yield f"data: [STATUS] {payload}\n\n"
                elif kind == "notice":
                    yield f"data: [NOTICE] {payload}\n\n"
                else:
                    # token 统一 JSON 编码：模型输出里的换行/控制帧文本不能
                    # 直接拼进 SSE，否则换行后内容会被 EventSource 丢弃。
                    yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
        finally:
            if not task.done():
                task.cancel()
            # 没有落库回答（失败/中止）：回滚本次提问，避免孤立记录
            if not state["saved"]:
                try:
                    await db.execute(
                        delete(Message).where(Message.id == user_message.id)
                    )
                    await db.commit()
                    logger.info("已回滚未完成的洞察提问 message_id=%s", user_message.id)
                except Exception:
                    logger.warning(
                        "回滚洞察提问失败 message_id=%s", user_message.id, exc_info=True
                    )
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
