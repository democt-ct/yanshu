"""RAG 问答路由（支持会话持久化）。"""

import json
import logging
from collections.abc import AsyncGenerator
from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import AsyncSessionLocal, get_db
from app.dependencies import get_current_user
from app.models.recommendation import RecommendedPaper
from app.models.user import User
from app.schemas.chat import ConversationCreate
from app.services.conversation_service import (
    add_message,
    create_conversation,
    delete_conversation,
    get_conversation,
    get_messages,
    list_conversations,
)
from app.services.intent_service import (
    classify_recommendation_intent,
    force_web_search,
    is_classic_request,
    is_recommendation_request,
    needs_knowledge_base,
)
from app.services.rag_service import (
    build_citations_list,
    retrieve_context,
    stream_answer,
)
from app.services.rate_limit_service import (
    check_stop_rate_limit,
    check_stream_rate_limit,
)
from app.services.recommendation_service import _parse_year, get_recommended_papers
from app.services.stop_signal_service import StopSignal, get_stop_signal_service
from app.templating import templates

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/chat", tags=["chat"])
settings = get_settings()

stop_signal_service = get_stop_signal_service()


def _is_htmx(request: Request) -> bool:
    return request.headers.get("HX-Request") == "true"


def _truncate_messages(
    messages: list[dict[str, str]],
    max_messages: int = 10,
    max_chars: int = 6000,
) -> list[dict[str, str]]:
    """截断历史消息，避免超出 LLM 上下文窗口。

    保留最近 max_messages 条消息，并控制总字符数不超过 max_chars。
    """
    if not messages:
        return []
    truncated = messages[-max_messages:]
    total_chars = sum(len(m.get("content", "")) for m in truncated)
    while total_chars > max_chars and len(truncated) > 1:
        removed = truncated.pop(0)
        total_chars -= len(removed.get("content", ""))
    return truncated


@router.get("", response_class=HTMLResponse)
async def chat_page(
    request: Request,
    conversation_id: UUID | None = Query(None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """问答页面，返回当前用户及会话列表。"""
    conversations = await list_conversations(db, current_user.id)
    current_conversation = None
    messages: list[dict] = []
    if conversation_id:
        current_conversation = await get_conversation(db, conversation_id, current_user.id)
        if current_conversation:
            raw_messages = await get_messages(db, conversation_id, current_user.id)
            messages = [
                {
                    "id": m.id,
                    "role": m.role,
                    "content": m.content,
                    "citations": m.citations or [],
                    "created_at": m.created_at,
                }
                for m in raw_messages
            ]

    return templates.TemplateResponse(
        request,
        "chat/chat.html",
        {
            "user": current_user,
            "conversations": conversations,
            "current_conversation": current_conversation,
            "messages": messages,
        },
    )


@router.post("/conversations")
async def create_chat_conversation(
    request: Request,
    title: str | None = Form(None),
    document_ids: list[UUID] | None = Form(None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> Response:
    """创建新会话。"""
    data = ConversationCreate(title=title, document_ids=document_ids)
    conversation = await create_conversation(
        db,
        current_user.id,
        title=data.title,
        document_ids=data.document_ids,
    )
    target_url = f"/chat?conversation_id={conversation.id}"
    if _is_htmx(request):
        return Response(status_code=204, headers={"HX-Redirect": target_url})
    return RedirectResponse(url=target_url, status_code=303)


@router.get("/conversations/sidebar", response_class=HTMLResponse)
async def conversations_sidebar_fragment(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """侧边栏最近对话片段（最多5条）。"""
    conversations = await list_conversations(db, current_user.id)
    return templates.TemplateResponse(
        request,
        "chat/sidebar_conversations.html",
        {"conversations": conversations[:5]},
    )


@router.get("/conversations/{conversation_id}", response_class=HTMLResponse)
async def get_conversation_messages_fragment(
    request: Request,
    conversation_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """返回会话消息的 HTMX 片段。"""
    conversation = await get_conversation(db, conversation_id, current_user.id)
    if conversation is None:
        raise HTTPException(status_code=404, detail="会话不存在")

    messages = await get_messages(db, conversation_id, current_user.id)
    return templates.TemplateResponse(
        request,
        "chat/messages.html",
        {
            "conversation": conversation,
            "messages": messages,
        },
    )


async def _stream_answer_for_conversation(
    conversation_id: UUID,
    query: str,
    local_items: list[Any],
    web_papers: list[dict[str, Any]],
    previous_messages: list[dict[str, str]] | None = None,
    use_knowledge_base: bool = True,
    request: Request | None = None,
    stop_signal: StopSignal | None = None,
) -> AsyncGenerator[str, None]:
    """为指定会话流式生成回答并持久化助手消息。

    注意：流式生成不持有数据库连接，仅在最后保存消息时新建会话，避免长时间占用连接。
    """
    full_answer = ""
    citations: list[dict[str, Any]] = []
    stopped_by_user = False
    client_disconnected = False
    generation_failed = False
    try:
        async for token in stream_answer(
            query,
            local_items,
            web_papers,
            previous_messages=previous_messages,
            use_knowledge_base=use_knowledge_base,
            stop_signal=stop_signal,
        ):
            if stop_signal and await stop_signal.check():
                stopped_by_user = True
                break
            if request and await request.is_disconnected():
                client_disconnected = True
                break
            full_answer += token
            yield f"data: {json.dumps(token, ensure_ascii=False)}\n\n"

        # stream_answer 也会自行检测停止信号；生成器正常结束后再次检查，
        # 以便正确标记用户主动停止的部分回答。
        if stop_signal and await stop_signal.check():
            stopped_by_user = True

        if use_knowledge_base and not stopped_by_user and not client_disconnected:
            citations = build_citations_list(local_items, web_papers)
    except Exception:
        generation_failed = True
        logger.exception("流式生成失败")
        yield "data: [ERROR] 生成回答时出现错误，请稍后重试\n\n"
    finally:
        # 自动断线或生成失败时不保存半条回答：前端可能自动重试，保留它会让
        # 后续上下文出现重复提问或中断残片。只有用户明确停止时才保留部分内容。
        answer_to_save = "" if client_disconnected or generation_failed else full_answer
        if stopped_by_user and answer_to_save.strip():
            answer_to_save += "\n\n（生成已停止）"
        if answer_to_save.strip():
            try:
                async with AsyncSessionLocal() as session:
                    await add_message(
                        session,
                        conversation_id,
                        "assistant",
                        answer_to_save,
                        citations=citations,
                    )
            except Exception:
                logger.exception("保存助手消息失败")
        if citations:
            yield f"data: [CITATIONS] {json.dumps(citations, ensure_ascii=False)}\n\n"
        yield "data: [DONE]\n\n"


async def _stream_recommendations_for_conversation(
    conversation_id: UUID,
    query: str,
    user: User,
    recommendations: list[RecommendedPaper],
    *,
    prefer_recent: bool = False,
) -> AsyncGenerator[str, None]:
    """为推荐请求流式返回顶刊顶会论文列表。

    注意：推荐结果由调用方在数据库会话内预先算好传入，本生成器只负责流式输出，
    并在内部新建数据库会话来保存助手消息，避免依赖调用方已关闭的会话。
    """
    if not recommendations:
        if prefer_recent:
            text = (
                "未找到近年的合适推荐论文。请尝试上传更多近期文献、"
                "设置研究方向，或改用普通推荐模式获取更宽泛的结果。"
            )
        else:
            text = "未找到合适的推荐论文。请尝试上传更多文献、设置研究方向，或稍后再试。"
        yield f"data: {json.dumps(text, ensure_ascii=False)}\n\n"
        yield "data: [DONE]\n\n"
        try:
            async with AsyncSessionLocal() as db:
                await add_message(db, conversation_id, "assistant", text)
        except Exception:
            logger.exception("保存推荐空结果消息失败")
        return

    current_year = datetime.utcnow().year
    if prefer_recent:
        lines = [f"## 近 {settings.recommendation_recent_years_strict} 年推荐论文\n\n"]
    else:
        lines = ["## 推荐论文\n\n"]
    rec_papers: list[dict[str, Any]] = []
    for i, rec in enumerate(recommendations, start=1):
        year_label = ""
        if rec.published_date:
            year = _parse_year(rec.published_date)
            if year and year >= current_year - settings.recommendation_recent_years_strict:
                year_label = " 🆕"
        lines.append(
            f"{i}. **{rec.title}**{year_label}\n"
            f"   - 会议/期刊：{rec.venue or '未知'}\n"
            f"   - 发表时间：{rec.published_date or '未知'}\n"
            f"   - 被引次数：{rec.cited_by_count or 0}\n"
            f"   - 综合评分：{rec.overall_score:.2f}\n"
        )
        if rec.abstract:
            abstract_preview = rec.abstract[:200]
            if len(rec.abstract) > 200:
                abstract_preview += "..."
            lines.append(f"   - 摘要：{abstract_preview}\n")
        lines.append("")
        rec_papers.append(
            {
                "source": "recommendation",
                "paper_id": rec.paper_id,
                "title": rec.title,
                "url": rec.url,
                "abstract": rec.abstract,
            }
        )

    markdown = "\n".join(lines)

    # 模拟流式输出，保持 SSE 协议一致
    chunk_size = 40
    for i in range(0, len(markdown), chunk_size):
        yield f"data: {json.dumps(markdown[i : i + chunk_size], ensure_ascii=False)}\n\n"

    citations = build_citations_list([], rec_papers)
    if citations:
        yield f"data: [CITATIONS] {json.dumps(citations, ensure_ascii=False)}\n\n"
    yield "data: [DONE]\n\n"

    try:
        async with AsyncSessionLocal() as db:
            await add_message(db, conversation_id, "assistant", markdown, citations=citations)
    except Exception:
        logger.exception("保存推荐助手消息失败")


def _build_sse_response(
    generator: AsyncGenerator[str, None],
    request_id: str,
) -> StreamingResponse:
    """构造统一 SSE 响应。"""
    response = StreamingResponse(
        generator,
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
    response.headers["X-Request-Id"] = request_id
    return response


@router.get("/conversations/{conversation_id}/stream")
async def chat_stream_with_history(
    request: Request,
    conversation_id: UUID,
    query: str = Query(..., min_length=1, max_length=2000),
    document_ids: list[UUID] | None = Query(None),
    include_web: bool = Query(True, description="是否同时检索联网论文"),
    rewrite_query: bool = Query(False, description="是否启用 RAG 查询改写"),
    request_id: str | None = Query(None, description="前端生成的唯一请求 ID，用于停止生成"),
    skip_user_message: bool = Query(False, description="重试时跳过重复保存用户消息"),
    current_user: User = Depends(get_current_user),
) -> StreamingResponse:
    """SSE 流式问答接口（保存用户消息与助手回答）。

    注意：数据库会话仅在检索和保存用户消息期间使用，流式生成前会话已关闭，
    避免长时间占用数据库连接。
    """
    # request_id 向后兼容：未传时自动生成
    effective_request_id = request_id or str(uuid4())

    # 限流检查：按用户 ID
    await check_stream_rate_limit(request, str(current_user.id))

    # 预先判断是否推荐类请求（不需要知识库检索）
    is_recommend = False
    prefer_recent = False
    if settings.recommendation_llm_intent_detection_enabled and settings.llm_api_key:
        intent_result = await classify_recommendation_intent(query)
        is_recommend = intent_result["intent"] != "not_recommendation"
        prefer_recent = intent_result["intent"] == "recommend_recent"
    else:
        is_recommend = is_recommendation_request(query)
        prefer_recent = not is_classic_request(query)

    # 推荐类请求走独立路径
    if is_recommend:
        async with AsyncSessionLocal() as db:
            conversation = await get_conversation(db, conversation_id, current_user.id)
            if conversation is None:
                async def error_stream():
                    yield "data: [ERROR] 会话不存在\n\n"
                    yield "data: [DONE]\n\n"
                return StreamingResponse(
                    error_stream(),
                    media_type="text/event-stream",
                    headers={
                        "Cache-Control": "no-cache",
                        "Connection": "keep-alive",
                        "X-Accel-Buffering": "no",
                    },
                )
            if not skip_user_message:
                await add_message(db, conversation_id, "user", query)
            recommendations = await get_recommended_papers(
                db,
                current_user.id,
                research_direction=current_user.research_direction,
                user_hint=query,
                limit=10,
                prefer_recent=prefer_recent,
                refresh=True,
            )
        return _build_sse_response(
            _stream_recommendations_for_conversation(
                conversation_id, query, current_user, recommendations, prefer_recent=prefer_recent
            ),
            effective_request_id,
        )

    # RAG 类请求：先完成检索，再流式输出
    async def _stream_with_retrieval():
        nonlocal is_recommend, prefer_recent

        async with AsyncSessionLocal() as db:
            conversation = await get_conversation(db, conversation_id, current_user.id)
            if conversation is None:
                yield "data: [ERROR] 会话不存在\n\n"
                yield "data: [DONE]\n\n"
                return

            # 保存用户提问（重试时跳过，避免重复保存）
            if not skip_user_message:
                await add_message(db, conversation_id, "user", query)

            # 获取历史消息（不包含刚保存的当前问题），并截断避免超出上下文窗口
            history = await get_messages(db, conversation_id, current_user.id)
            previous_messages = _truncate_messages(
                [{"role": msg.role, "content": msg.content} for msg in history[:-1]]
            )

            # 意图分类：是否需要检索知识库
            use_knowledge_base = await needs_knowledge_base(query)

            # 对学术/论文/方法/算法/模型类问题，强制启用联网搜索
            effective_include_web = include_web or (use_knowledge_base and force_web_search(query))

            # 检索上下文（仅在需要知识库时执行）
            stop_signal = await stop_signal_service.register(effective_request_id, conversation_id, current_user.id)

            local_items: list[Any] = []
            web_papers: list[dict[str, Any]] = []

            if use_knowledge_base:
                effective_document_ids = document_ids or conversation.document_ids or None
                try:
                    # 发送检索开始状态
                    yield "data: [STATUS] 正在检索本地文献...\n\n"
                    local_items, web_papers = await retrieve_context(
                        db,
                        query,
                        user_id=current_user.id,
                        research_direction=current_user.research_direction,
                        document_ids=effective_document_ids,
                        include_web=effective_include_web,
                        rewrite_query=rewrite_query,
                        stop_signal=stop_signal,
                    )
                    if effective_include_web:
                        yield "data: [STATUS] 正在生成回答...\n\n"
                except Exception:
                    yield "data: [ERROR] 检索失败，请稍后重试\n\n"
                    yield "data: [DONE]\n\n"
                    await stop_signal_service.unregister(effective_request_id)
                    return

        # 数据库会话关闭后，开始流式输出
        try:
            yield "data: [START]\n\n"
            async for chunk in _stream_answer_for_conversation(
                conversation_id,
                query,
                local_items,
                web_papers,
                previous_messages=previous_messages,
                use_knowledge_base=use_knowledge_base,
                request=request,
                stop_signal=stop_signal,
            ):
                yield chunk
        finally:
            await stop_signal_service.unregister(effective_request_id)

    return _build_sse_response(_stream_with_retrieval(), effective_request_id)


@router.get("/stream")
async def chat_stream(
    request: Request,
    query: str = Query(..., min_length=1, max_length=2000),
    document_ids: list[UUID] | None = Query(None),
    include_web: bool = Query(True, description="是否同时检索联网论文"),
    rewrite_query: bool = Query(False, description="是否启用 RAG 查询改写"),
    request_id: str | None = Query(None, description="前端生成的唯一请求 ID，用于停止生成"),
    skip_user_message: bool = Query(False, description="重试时跳过重复保存用户消息"),
    current_user: User = Depends(get_current_user),
) -> StreamingResponse:
    """向后兼容的 SSE 流式接口：自动创建新会话并保存问答记录。

    数据库会话仅在创建会话、保存用户消息和检索上下文期间使用，流式生成前已关闭。
    """
    effective_request_id = request_id or str(uuid4())

    # 限流检查：按用户 ID
    await check_stream_rate_limit(request, str(current_user.id))

    # 预先判断推荐类请求
    is_recommend = False
    prefer_recent = False
    if settings.recommendation_llm_intent_detection_enabled and settings.llm_api_key:
        intent_result = await classify_recommendation_intent(query)
        is_recommend = intent_result["intent"] != "not_recommendation"
        prefer_recent = intent_result["intent"] == "recommend_recent"
    else:
        is_recommend = is_recommendation_request(query)
        prefer_recent = not is_classic_request(query)

    # 推荐类请求走独立路径
    if is_recommend:
        async with AsyncSessionLocal() as db:
            conversation = await create_conversation(
                db,
                current_user.id,
                title=query[:500],
                document_ids=document_ids,
            )
            if not skip_user_message:
                await add_message(db, conversation.id, "user", query)
            recommendations = await get_recommended_papers(
                db,
                current_user.id,
                research_direction=current_user.research_direction,
                user_hint=query,
                limit=10,
                prefer_recent=prefer_recent,
                refresh=True,
            )
        return _build_sse_response(
            _stream_recommendations_for_conversation(
                conversation.id, query, current_user, recommendations, prefer_recent=prefer_recent
            ),
            effective_request_id,
        )

    # RAG 类请求
    async def _stream_with_retrieval():
        nonlocal is_recommend, prefer_recent

        async with AsyncSessionLocal() as db:
            conversation = await create_conversation(
                db,
                current_user.id,
                title=query[:500],
                document_ids=document_ids,
            )
            if not skip_user_message:
                await add_message(db, conversation.id, "user", query)

            # 意图分类：是否需要检索知识库
            use_knowledge_base = await needs_knowledge_base(query)

            # 对学术/论文/方法/算法/模型类问题，强制启用联网搜索
            effective_include_web = include_web or (use_knowledge_base and force_web_search(query))

            # 检索上下文（仅在需要知识库时执行）
            stop_signal = await stop_signal_service.register(effective_request_id, conversation.id, current_user.id)

            local_items: list[Any] = []
            web_papers: list[dict[str, Any]] = []

            if use_knowledge_base:
                try:
                    yield "data: [STATUS] 正在检索本地文献...\n\n"
                    local_items, web_papers = await retrieve_context(
                        db,
                        query,
                        user_id=current_user.id,
                        research_direction=current_user.research_direction,
                        document_ids=document_ids,
                        include_web=effective_include_web,
                        rewrite_query=rewrite_query,
                        stop_signal=stop_signal,
                    )
                    yield "data: [STATUS] 正在生成回答...\n\n"
                except Exception:
                    yield "data: [ERROR] 检索失败，请稍后重试\n\n"
                    yield "data: [DONE]\n\n"
                    await stop_signal_service.unregister(effective_request_id)
                    return

        # 开始流式输出
        try:
            yield "data: [START]\n\n"
            async for chunk in _stream_answer_for_conversation(
                conversation.id,
                query,
                local_items,
                web_papers,
                use_knowledge_base=use_knowledge_base,
                request=request,
                stop_signal=stop_signal,
            ):
                yield chunk
        finally:
            await stop_signal_service.unregister(effective_request_id)

    return _build_sse_response(_stream_with_retrieval(), effective_request_id)


@router.post("/conversations/{conversation_id}/stop")
async def stop_chat_generation(
    request: Request,
    conversation_id: UUID,
    request_id: str = Query(..., description="SSE 连接返回的 X-Request-Id"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> Response:
    """停止指定请求 ID 的正在进行的生成。"""
    conversation = await get_conversation(db, conversation_id, current_user.id)
    if conversation is None:
        raise HTTPException(status_code=404, detail="会话不存在")

    # 限流检查：按用户 ID
    await check_stop_rate_limit(request, str(current_user.id))

    if await stop_signal_service.set_stop(request_id, conversation_id, current_user.id):
        logger.debug("用户 %s 请求停止生成 request_id=%s", current_user.id, request_id)
        return Response(status_code=204)
    # request_id 不存在或不属于当前用户/会话
    raise HTTPException(status_code=404, detail="未找到对应的生成任务或无权停止")


@router.delete("/conversations/{conversation_id}")
async def delete_chat_conversation(
    request: Request,
    conversation_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> Response:
    """删除指定会话及其消息。"""
    deleted = await delete_conversation(db, conversation_id, current_user.id)
    if not deleted:
        raise HTTPException(status_code=404, detail="会话不存在")

    if _is_htmx(request):
        return Response(status_code=204, headers={"HX-Redirect": "/chat"})
    return RedirectResponse(url="/chat", status_code=303)
