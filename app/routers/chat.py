"""RAG 问答路由（支持会话持久化）。"""

import json
import logging
import re as _re
import uuid as _uuid
from collections.abc import AsyncGenerator
from datetime import datetime
from pathlib import Path as _Path
from typing import Any
from uuid import UUID, uuid4

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
    status,
)
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.constants_questions import get_random_quick_questions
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
    classify_intent,
    classify_recommendation_intent,
    is_recent_request,
    is_recommendation_request,
)
from app.services.rag_service import (
    build_citations_list,
    retrieve_context,
    retrieve_full_document,
    retrieve_general_web_results,
    stream_answer,
)
from app.services.rate_limit_service import (
    check_stop_rate_limit,
    check_stream_rate_limit,
)
from app.services.recommendation_service import _parse_year, get_recommended_papers
from app.services.stop_signal_service import StopSignal, get_stop_signal_service
from app.templating import templates

_FILE_NAME_INVALID_CHARS = _re.compile(r'[\\/:*?"<>|]')
_ALLOWED_EXTENSIONS = {"pdf", "docx", "txt"}
_MAX_DISPLAY_NAME_LENGTH = 150


def _chat_build_display_file_name(title: str | None, file_type: str, fallback: str) -> str:
    if title:
        clean = _FILE_NAME_INVALID_CHARS.sub(" ", title)
        clean = _re.sub(r"\s+", " ", clean).strip()[:_MAX_DISPLAY_NAME_LENGTH].strip()
        if clean:
            return f"{clean}.{file_type}"
    return fallback or f"{_uuid.uuid4()}.{file_type}"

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
    """简单截断（同步版，保留向后兼容）。"""
    if not messages:
        return []
    truncated = messages[-max_messages:]
    total_chars = sum(len(m.get("content", "")) for m in truncated)
    while total_chars > max_chars and len(truncated) > 1:
        removed = truncated.pop(0)
        total_chars -= len(removed.get("content", ""))
    return truncated


async def _compress_old_messages(
    old_messages: list[dict[str, str]],
) -> dict[str, str] | None:
    """调用 LLM 将早期对话压缩为一段摘要，以系统消息形式注入后续上下文。

    失败时静默返回 None，调用方退回简单截断。
    """
    if not old_messages or not settings.llm_api_key:
        return None

    from app.services.http_client import get_async_client

    # 将所有早期消息都纳入压缩，而不是只取末尾12条；
    # 用字符预算保护，避免单次 LLM 调用输入过长
    lines = [
        f"{'用户' if m['role'] == 'user' else 'AI'}: {m['content'][:400]}"
        for m in old_messages
    ]
    conversation_text = "\n".join(lines)
    if len(conversation_text) > 6000:
        conversation_text = conversation_text[:6000] + "\n[早期对话已截断]"
    prompt = (
        "以下是一段学术问答对话的早期内容，请用 2~3 句话总结其中讨论的核心主题、"
        "关键结论和尚未解决的问题，供后续对话参考。请直接输出摘要，不加任何前缀。\n\n"
        f"{conversation_text}"
    )
    try:
        client = get_async_client()
        resp = await client.post(
            f"{settings.llm_base_url}/chat/completions",
            headers={"Authorization": f"Bearer {settings.llm_api_key}"},
            json={
                "model": settings.llm_model,
                "messages": [{"role": "user", "content": prompt}],
                "stream": False,
                "temperature": 0.3,
                "max_tokens": 200,
            },
            timeout=10.0,
        )
        resp.raise_for_status()
        data = resp.json()
        summary = data["choices"][0]["message"]["content"].strip()
        if summary:
            return {"role": "system", "content": f"【早期对话摘要】{summary}"}
    except Exception as exc:
        logger.warning("对话历史压缩失败，退回简单截断: %s", exc)
    return None


async def _smart_truncate_messages(
    messages: list[dict[str, str]],
    max_recent: int = 8,
    max_chars: int = 8000,
    compress_threshold: int = 10,
) -> list[dict[str, str]]:
    """智能截断：保留最近 max_recent 条消息，超出部分压缩为 LLM 摘要。

    对话轮次少于 compress_threshold 时走原有简单截断，避免不必要的 LLM 调用。
    LLM 压缩失败时自动退回简单截断，不影响正常问答。
    """
    if not messages:
        return []

    if len(messages) <= compress_threshold:
        return _truncate_messages(messages, max_messages=max_recent, max_chars=max_chars)

    recent = list(messages[-max_recent:])
    old = list(messages[:-max_recent])

    # 确保 recent 字符数在预算内，超出部分移入 old 一起压缩
    total_chars = sum(len(m.get("content", "")) for m in recent)
    while total_chars > max_chars and len(recent) > 1:
        moved = recent.pop(0)
        old.append(moved)
        total_chars -= len(moved.get("content", ""))

    summary_msg = await _compress_old_messages(old)
    if summary_msg:
        return [summary_msg] + recent
    return recent


_CONTEXTUAL_RECOMMENDATION_CUES = (
    "继续",
    "再",
    "这个",
    "该",
    "刚才",
    "上面",
    "前面",
    "类似",
    "相关",
    "方向",
    "领域",
    "same",
    "this",
    "that",
    "these",
    "previous",
    "similar",
    "more",
)


def _build_contextual_recommendation_hint(
    query: str,
    previous_messages: list[dict[str, str]] | None,
) -> str:
    """Use recent user turns when a recommendation request depends on prior context."""
    query_clean = query.strip()
    query_lower = query_clean.lower()
    if not any(cue in query_lower for cue in _CONTEXTUAL_RECOMMENDATION_CUES):
        return query_clean

    previous_user_queries = [
        msg["content"].strip()
        for msg in (previous_messages or [])
        if msg.get("role") == "user"
        and msg.get("content")
        and msg["content"].strip() != query_clean
    ]
    if not previous_user_queries:
        return query_clean

    context = " ".join(previous_user_queries[-2:])
    return f"{context} {query_clean}".strip()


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
            "quick_questions": get_random_quick_questions(
                current_user.research_direction or "object_detection", count=4
            ),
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
    general_web_results: list[dict[str, Any]] | None = None,
    previous_messages: list[dict[str, str]] | None = None,
    use_knowledge_base: bool = True,
    request: Request | None = None,
    stop_signal: StopSignal | None = None,
    mode: str = "default",
    deep_reading_context: str | None = None,
) -> AsyncGenerator[str, None]:
    """为指定会话流式生成回答并持久化助手消息。

    注意：流式生成不持有数据库连接，仅在最后保存消息时新建会话，避免长时间占用连接。
    """
    full_answer = ""
    citations: list[dict[str, Any]] = []
    stopped_by_user = False
    generation_failed = False
    try:
        async for token in stream_answer(
            query,
            local_items,
            web_papers,
            general_web_results=general_web_results,
            previous_messages=previous_messages,
            use_knowledge_base=use_knowledge_base,
            stop_signal=stop_signal,
            mode=mode,
            deep_reading_context=deep_reading_context,
        ):
            if stop_signal and await stop_signal.check():
                stopped_by_user = True
                break
            full_answer += token
            yield f"data: {json.dumps(token, ensure_ascii=False)}\n\n"

        # stream_answer 也会自行检测停止信号；生成器正常结束后再次检查，
        # 以便正确标记用户主动停止的部分回答。
        if stop_signal and await stop_signal.check():
            stopped_by_user = True

        # 只有文献类意图（本地文献/学术论文检索）才给出引用，普通知识问答不引用
        is_literature_mode = bool(local_items or web_papers)
        if use_knowledge_base and not stopped_by_user and is_literature_mode:
            citations = build_citations_list(local_items, web_papers, general_web_results)
    except Exception:
        generation_failed = True
        logger.exception("流式生成失败")
        yield "data: [ERROR] 生成回答时出现错误，请稍后重试\n\n"
    finally:
        # 生成失败时不保存半条回答；真实客户端断开会由 ASGI 取消生成器，
        # 不在 token 循环中轮询 request.is_disconnected，避免 SSE 误判导致首 token 前中断。
        answer_to_save = "" if generation_failed else full_answer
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


async def _stream_recommendation_summary(
    query: str,
    recommendations: list[RecommendedPaper],
) -> AsyncGenerator[str, None]:
    """调用 LLM 对推荐论文生成流式总结介绍。

    无 API Key 或调用失败时静默降级，不影响论文列表输出。
    """
    if not settings.llm_api_key or not recommendations:
        return

    from app.services.http_client import get_async_client

    papers_brief = "\n".join(
        f"{i}. 《{rec.title}》（{rec.venue or '来源未知'}，{rec.published_date or '年份未知'}）"
        for i, rec in enumerate(recommendations, start=1)
    )
    user_prompt = (
        f"用户提问：{query}\n\n"
        f"以下是为用户推荐的 {len(recommendations)} 篇顶刊顶会论文：\n{papers_brief}\n\n"
        "请用 2~3 句话对这批推荐做整体介绍，说明它们共同覆盖的研究方向和技术要点，"
        "帮助用户快速判断是否与自身需求相关。"
        "语气简洁学术，不超过 150 字，不要逐一列举论文标题。"
    )
    payload = {
        "model": settings.llm_model,
        "messages": [
            {
                "role": "system",
                "content": (
                    "你是专业的学术推荐助手，用简洁的中文为用户介绍推荐的论文集合。"
                    "直接给出整体介绍，不输出思考过程。"
                ),
            },
            {"role": "user", "content": user_prompt},
        ],
        "stream": True,
        "temperature": 0.3,
        "max_tokens": 300,
    }
    client = get_async_client()
    try:
        async with client.stream(
            "POST",
            f"{settings.llm_base_url}/chat/completions",
            headers={"Authorization": f"Bearer {settings.llm_api_key}"},
            json=payload,
            follow_redirects=True,
        ) as response:
            response.raise_for_status()
            async for line in response.aiter_lines():
                line = line.strip()
                if not line or line == "data: [DONE]":
                    continue
                if line.startswith("data: "):
                    line = line[6:]
                try:
                    data = json.loads(line)
                    delta = data.get("choices", [{}])[0].get("delta", {})
                    token = delta.get("content", "")
                    if token:
                        yield token
                except (json.JSONDecodeError, IndexError, KeyError):
                    continue
    except Exception as exc:
        logger.warning("推荐总结 LLM 调用失败: %s", exc)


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
        time_hint = "近年" if prefer_recent else "当前"
        text = (
            f"我没有找到能严格匹配“{query}”的{time_hint}论文，因此不会用相邻主题论文凑数。\n\n"
            "你可以继续这样检索：\n"
            f"- 补充对象、材料或应用场景：`{query} + 数据集/应用对象`\n"
            f"- 改用英文核心术语：`{query} review` 或 `{query} survey`\n"
            "- 在“学术搜索”中查看各导航来源的直达检索入口并核验结果。"
        )
        yield f"data: {json.dumps(text, ensure_ascii=False)}\n\n"
        yield "data: [DONE]\n\n"
        try:
            async with AsyncSessionLocal() as db:
                await add_message(db, conversation_id, "assistant", text)
        except Exception:
            logger.exception("保存推荐空结果消息失败")
        return

    current_year = datetime.utcnow().year

    # ── 第一步：LLM 流式总结 ──────────────────────────────────────────────────
    summary_text = ""
    if settings.llm_api_key:
        async for token in _stream_recommendation_summary(query, recommendations):
            summary_text += token
            yield f"data: {json.dumps(token, ensure_ascii=False)}\n\n"
        if summary_text:
            # 总结与论文列表之间加分隔线
            separator = "\n\n---\n\n"
            summary_text += separator
            yield f"data: {json.dumps(separator, ensure_ascii=False)}\n\n"

    # ── 第二步：论文列表 Markdown ─────────────────────────────────────────────
    if prefer_recent:
        lines = [f"## 近 {settings.recommendation_recent_years_strict} 年推荐论文\n\n"]
    else:
        lines = ["## 推荐论文\n\n"]
    rec_papers: list[dict[str, Any]] = []
    for i, rec in enumerate(recommendations, start=1):
        if rec.relevance_score >= 0.85:
            relevance_label = "高度贴合本次主题"
        elif rec.relevance_score >= 0.7:
            relevance_label = "与本次主题相关"
        else:
            relevance_label = "主题匹配度有限"

        if rec.journal_tier:
            quality_label = f"{rec.journal_tier} 收录"
        elif rec.venue_score >= 0.7:
            quality_label = "可信出版渠道"
        else:
            quality_label = "发表渠道待进一步核验"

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
            f"   - 主题匹配：{relevance_label}\n"
            f"   - 质量依据：{quality_label}\n"
            f"   - 推荐分：{rec.overall_score:.2f}\n"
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

    paper_list_markdown = "\n".join(lines)

    # 流式输出论文列表
    chunk_size = 40
    for i in range(0, len(paper_list_markdown), chunk_size):
        yield f"data: {json.dumps(paper_list_markdown[i : i + chunk_size], ensure_ascii=False)}\n\n"

    citations = build_citations_list([], rec_papers)
    if citations:
        yield f"data: [CITATIONS] {json.dumps(citations, ensure_ascii=False)}\n\n"
    yield "data: [DONE]\n\n"

    # 保存完整消息（LLM 总结 + 论文列表）
    full_markdown = summary_text + paper_list_markdown
    try:
        async with AsyncSessionLocal() as db:
            await add_message(db, conversation_id, "assistant", full_markdown, citations=citations)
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
    include_web: bool = Query(True, description="是否启用联网搜索"),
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
        prefer_recent = is_recent_request(query)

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
            history = await get_messages(db, conversation_id, current_user.id)
            previous_messages = await _smart_truncate_messages(
                [{"role": msg.role, "content": msg.content} for msg in history]
            )
            if not skip_user_message:
                await add_message(db, conversation_id, "user", query)
            recommendation_hint = _build_contextual_recommendation_hint(query, previous_messages)
            recommendations = await get_recommended_papers(
                db,
                current_user.id,
                research_direction=current_user.research_direction,
                user_hint=recommendation_hint,
                limit=3,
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
            previous_messages = await _smart_truncate_messages(
                [{"role": msg.role, "content": msg.content} for msg in history[:-1]]
            )

            # 统一意图分流：一次分类同时得到检索路径与回答模式
            intent = await classify_intent(query, include_web)
            use_knowledge_base = (
                intent.use_local_docs
                or intent.use_academic_search
                or intent.use_general_web
            )

            stop_signal = await stop_signal_service.register(effective_request_id, conversation_id, current_user.id)

            local_items: list[Any] = []
            web_papers: list[dict[str, Any]] = []
            general_web_results: list[dict[str, Any]] = []
            deep_reading_context: str | None = None

            effective_document_ids = document_ids or conversation.document_ids or None

            if intent.answer_mode == "deep_reading":
                # 精读：绕过向量检索，直接重解析原文件取完整全文
                yield "data: [STATUS] 正在读取文献全文...\n\n"
                deep_reading_context, _doc_title = await retrieve_full_document(
                    db, effective_document_ids or [], current_user.id
                )
                yield "data: [STATUS] 正在生成精读分析...\n\n"
            elif intent.use_local_docs or intent.use_academic_search:
                try:
                    if intent.use_academic_search:
                        yield "data: [STATUS] 正在检索本地文档与相关论文...\n\n"
                    else:
                        yield "data: [STATUS] 正在检索本地文档...\n\n"
                    local_items, web_papers = await retrieve_context(
                        db,
                        query,
                        user_id=current_user.id,
                        research_direction=current_user.research_direction,
                        document_ids=effective_document_ids,
                        include_web=intent.use_academic_search,
                        rewrite_query=rewrite_query,
                        stop_signal=stop_signal,
                    )
                except Exception:
                    yield "data: [ERROR] 检索失败，请稍后重试\n\n"
                    yield "data: [DONE]\n\n"
                    await stop_signal_service.unregister(effective_request_id)
                    return
            if intent.use_general_web:
                yield "data: [STATUS] 正在联网检索资料...\n\n"
                general_web_results = await retrieve_general_web_results(query, limit=3)
            if use_knowledge_base and intent.answer_mode != "deep_reading":
                yield "data: [STATUS] 正在生成回答...\n\n"

        # 数据库会话关闭后，开始流式输出
        try:
            yield "data: [START]\n\n"
            async for chunk in _stream_answer_for_conversation(
                conversation_id,
                query,
                local_items,
                web_papers,
                general_web_results=general_web_results,
                previous_messages=previous_messages,
                use_knowledge_base=use_knowledge_base,
                request=request,
                stop_signal=stop_signal,
                mode=intent.answer_mode,
                deep_reading_context=deep_reading_context,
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
    include_web: bool = Query(True, description="是否启用联网搜索"),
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
        prefer_recent = is_recent_request(query)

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
                limit=3,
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
        async with AsyncSessionLocal() as db:
            conversation = await create_conversation(
                db,
                current_user.id,
                title=query[:500],
                document_ids=document_ids,
            )
            if not skip_user_message:
                await add_message(db, conversation.id, "user", query)

            # 统一意图分类：一次决策拿到 category + answer_mode + 检索标志
            route_decision = await classify_intent(query, include_web)
            use_knowledge_base = (
                route_decision.use_local_docs
                or route_decision.use_academic_search
                or route_decision.use_general_web
            )

            stop_signal = await stop_signal_service.register(effective_request_id, conversation.id, current_user.id)

            local_items: list[Any] = []
            web_papers: list[dict[str, Any]] = []
            general_web_results: list[dict[str, Any]] = []
            deep_reading_context: str | None = None

            if route_decision.answer_mode == "deep_reading":
                yield "data: [STATUS] 正在读取文献全文...\n\n"
                deep_reading_context, _doc_title = await retrieve_full_document(
                    db, document_ids or [], current_user.id
                )
                yield "data: [STATUS] 正在生成精读分析...\n\n"
            elif route_decision.use_local_docs or route_decision.use_academic_search:
                try:
                    if route_decision.use_academic_search:
                        yield "data: [STATUS] 正在检索本地文档与相关论文...\n\n"
                    else:
                        yield "data: [STATUS] 正在检索本地文档...\n\n"
                    local_items, web_papers = await retrieve_context(
                        db,
                        query,
                        user_id=current_user.id,
                        research_direction=current_user.research_direction,
                        document_ids=document_ids,
                        include_web=route_decision.use_academic_search,
                        rewrite_query=rewrite_query,
                        stop_signal=stop_signal,
                    )
                except Exception:
                    yield "data: [ERROR] 检索失败，请稍后重试\n\n"
                    yield "data: [DONE]\n\n"
                    await stop_signal_service.unregister(effective_request_id)
                    return
            if route_decision.use_general_web:
                yield "data: [STATUS] 正在联网检索资料...\n\n"
                general_web_results = await retrieve_general_web_results(query, limit=3)
            if use_knowledge_base and route_decision.answer_mode != "deep_reading":
                yield "data: [STATUS] 正在生成回答...\n\n"

        # 开始流式输出
        try:
            yield "data: [START]\n\n"
            async for chunk in _stream_answer_for_conversation(
                conversation.id,
                query,
                local_items,
                web_papers,
                general_web_results=general_web_results,
                previous_messages=[],
                use_knowledge_base=use_knowledge_base,
                request=request,
                stop_signal=stop_signal,
                mode=route_decision.answer_mode,
                deep_reading_context=deep_reading_context,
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
    """删除指定会话及其消息，并清理该会话绑定的临时文档。"""
    from app.services.document_service import delete_temp_docs_for_conversation

    # 先清理临时文档（CASCADE 也会处理，但主动清理可以删除磁盘文件）
    # 即使会话不存在，清理操作也是幂等的，不会报错
    try:
        await delete_temp_docs_for_conversation(db, conversation_id)
    except Exception:
        logger.warning("清理会话 %s 的临时文档失败，继续删除会话", conversation_id)

    deleted = await delete_conversation(db, conversation_id, current_user.id)
    if not deleted:
        raise HTTPException(status_code=404, detail="会话不存在")

    if _is_htmx(request):
        return Response(status_code=204, headers={"HX-Redirect": "/chat"})
    return RedirectResponse(url="/chat", status_code=303)


@router.post("/conversations/{conversation_id}/upload")
async def chat_upload_document(
    request: Request,
    conversation_id: UUID,
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> JSONResponse:
    """聊天区临时上传文献。

    上传的文档标记为 is_temporary=True，绑定到当前会话，仅用于本次对话的
    精读分析，不进入文献库列表、不参与全局检索，随会话删除而自动清理。
    返回 JSON 供前端获取 document_id 并绑定到 SSE 请求。
    """
    # 验证会话归属
    conversation = await get_conversation(db, conversation_id, current_user.id)
    if conversation is None:
        raise HTTPException(status_code=404, detail="会话不存在")

    # 文件类型校验
    filename = (file.filename or "").strip()
    file_type = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if file_type not in _ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"不支持的文件类型，仅允许: {', '.join(_ALLOWED_EXTENSIONS)}",
        )

    # 读取内容并校验大小
    contents = await file.read()
    if len(contents) > settings.max_upload_size_bytes:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"文件大小超过 {settings.max_upload_size_mb}MB 限制",
        )

    # 保存文件
    from app.services.document_parser import extract_paper_metadata
    from app.services.document_service import create_document_record

    upload_dir = _Path(settings.upload_dir)
    upload_dir.mkdir(parents=True, exist_ok=True)
    stored_filename = f"{_uuid.uuid4()}.{file_type}"
    file_path = upload_dir / stored_filename
    with file_path.open("wb") as f:
        f.write(contents)

    # 提取标题元数据
    extracted = extract_paper_metadata(file_path, file_type)
    extracted_title = (extracted.get("title") or "").strip()
    display_file_name = _chat_build_display_file_name(extracted_title or None, file_type, filename or stored_filename)

    # 创建临时文档记录（绑定会话、标记为临时）
    document = await create_document_record(
        db,
        user_id=current_user.id,
        title=extracted_title or None,
        journal=(extracted.get("journal") or None),
        description=None,
        file_path=file_path,
        file_name=display_file_name,
        file_size=len(contents),
        file_type=file_type,
        research_direction=current_user.research_direction or "object_detection",
        is_temporary=True,
        conversation_id=conversation_id,
    )

    # 临时文档直接标记为 completed，无需经过 Celery 流水线。
    # 全文分析在提问时由 retrieve_full_document() 重解析原文件，无需提前分块或 embedding。
    document.status = "completed"
    await db.commit()

    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content={
            "document_id": str(document.id),
            "file_name": display_file_name,
            "status": "completed",
        },
    )

