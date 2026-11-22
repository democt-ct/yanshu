"""RAG 问答路由（支持会话持久化）。"""

import asyncio
import base64
import contextlib
import json
import logging
import re as _re
import time
import uuid as _uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from pathlib import Path as _Path
from typing import Any
from urllib.parse import quote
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
    WebSocket,
    status,
)
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    StreamingResponse,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.constants_questions import get_random_quick_questions
from app.database import AsyncSessionLocal, get_db
from app.dependencies import get_current_user, get_current_user_ws
from app.models.message import Message
from app.models.recommendation import RecommendedPaper
from app.models.user import User
from app.schemas.chat import ConversationCreate
from app.services import document_service, tool_cache_service
from app.services.agent_context import build_user_snapshot
from app.services.agent_escalation import should_escalate_to_agent
from app.services.agent_loop import AgentLoopResult, run_agent_loop
from app.services.agent_preflight import (
    RETRIEVAL_TOOLS_TO_BLOCK,
    no_retrieval_directive,
    preflight_clarification,
)
from app.services.agent_tools import ToolContext, is_safe_artifact_filename
from app.services.cache_service import build_qa_cache_key, get_search_cache
from app.services.chat_workflow_bridge import (
    CHAT_FLOW_BUDGET_S,
    match_flow,
    pop_flow_confirm_target,
    register_flow_confirm,
    start_flow_run,
    stream_flow_events,
)
from app.services.confirm_signal_service import get_confirm_signal_service
from app.services.conversation_service import (
    add_message,
    create_conversation,
    delete_conversation,
    get_conversation,
    get_messages,
    list_conversations,
    set_conversation_mode,
    supersede_last_assistant_message,
)
from app.services.deep_research_service import (
    build_fallback_report,
    compress_evidence,
    plan_research,
    retrieve_evidence,
    screen_papers,
    stream_report,
    time_range_to_year_from,
)
from app.services.embedding_service import embed_texts
from app.services.external_auth_service import (
    SOURCE_XMOL,
    delete_auth,
    get_binding_status,
    load_storage_state,
    save_storage_state,
)
from app.services.intent_service import (
    analyze_query,
    classify_recommendation_intent,
    is_recent_request,
    is_recommendation_request,
    retrieval_plan_to_intent_decision,
)
from app.services.kg_service import profile_prompt
from app.services.mode_presets import (
    KIND_AGENT,
    KIND_PIPELINE,
    ModePreset,
    get_mode_preset,
    presets_context,
)
from app.services.pipeline_observability import PipelineRecorder
from app.services.qa_run_service import (  # noqa: F401 —— record_qa_run 已迁 helpers
    STATUS_CACHED,
    STATUS_COMPLETED,
    STATUS_FAILED,
    STATUS_RETRIEVAL_FAILED,
    STATUS_STOPPED,
    build_context_titles,
    count_local_items,
    record_qa_run,
)
from app.services.quick_intent import needs_quick_tools, query_has_url
from app.services.rag_service import (
    LLMStreamError,
    _retrieve_academic,
    build_citations_list,
    retrieve_context,
    retrieve_full_document,
    retrieve_general_web_results,
    stream_answer,
)
from app.services.rate_limit_service import (
    check_daily_chat_quota,
    check_stop_rate_limit,
    check_stream_rate_limit,
)
from app.services.recommendation_service import _parse_year, get_recommended_papers
from app.services.remote_login_service import get_remote_login_manager
from app.services.report_export_service import markdown_to_docx
from app.services.search_service import top_text_relevance
from app.services.sse_replay import append_frame, read_after
from app.services.stage_timer import record
from app.services.stop_signal_service import StopSignal, get_stop_signal_service
from app.services.title_service import ensure_conversation_title
from app.services.tool_gate_service import get_tool_gate
from app.services.user_reply_service import get_user_reply_service
from app.services.workflow_context import (
    deep_read_prompt,
    prepare_deep_read_context,
)
from app.services.workflow_registry import (
    match_workflow,
    strip_workflow_prefix,
    workflow_catalog,
)
from app.templating import templates

_FILE_NAME_INVALID_CHARS = _re.compile(r'[\\/:*?"<>|]')
_ALLOWED_EXTENSIONS = {"pdf", "docx", "txt"}
_MAX_DISPLAY_NAME_LENGTH = 150

# 检索降级说明：embedding 故障切换关键词检索时，作为回答的前置说明随消息持久化，
# 用户在实时流与历史记录中都能看到本次结果为何质量可能打折
DEGRADED_RETRIEVAL_NOTICE = (
    "> ⚠️ **检索降级说明**：语义检索服务暂时不可用，本次已自动切换为关键词检索，"
    "结果覆盖可能不全。\n\n"
)
# 精排（rerank）不可用时的说明：向量召回本身正常，只是最终排序退化为原序/本地兜底
RERANK_DEGRADED_NOTICE = (
    "> ⚠️ **精排降级说明**：精排服务当前不可用，本次检索按向量相似度兜底排序，"
    "结果顺序可能不是最优。\n\n"
)
_BOTH_DEGRADED_NOTICE = (
    "> ⚠️ **检索降级说明**：语义检索与精排服务当前均不可用，本次使用关键词兜底，"
    "结果覆盖与排序可能打折。\n\n"
)


def _degraded_notice(reasons: Any) -> str:
    """按降级来源选择用户可见说明（embedding / rerank / 两者）。"""
    reason_set = set(reasons or [])
    if "embedding" in reason_set and "rerank" in reason_set:
        return _BOTH_DEGRADED_NOTICE
    if "rerank" in reason_set and "embedding" not in reason_set:
        return RERANK_DEGRADED_NOTICE
    return DEGRADED_RETRIEVAL_NOTICE



async def _build_message_attachments(
    db: AsyncSession,
    document_ids: list[UUID] | None,
    user_id: UUID,
) -> list[dict[str, str]]:
    """按 document_ids 查出文件名，构建用户消息的附件信息。

    用于把问答区上传的文献随用户消息一起持久化展示。查不到的 id 静默跳过，
    不阻断问答主流程。返回的每项含 document_id / file_name / file_type。
    """
    if not document_ids:
        return []

    from sqlalchemy import select

    from app.models.document import Document

    attachments: list[dict[str, str]] = []
    try:
        result = await db.execute(
            select(Document).where(
                Document.id.in_(document_ids),
                document_service.visibility_gate_clause(None, user_id),
            )
        )
        docs = {doc.id: doc for doc in result.scalars().all()}
    except Exception:
        logger.warning("构建消息附件信息失败，忽略附件展示")
        return []

    # 保持传入顺序
    for doc_id in document_ids:
        doc = docs.get(doc_id)
        if doc is None:
            continue
        attachments.append(
            {
                "document_id": str(doc.id),
                "file_name": doc.file_name or (doc.title or "未命名文献"),
                "file_type": doc.file_type or "",
            }
        )
    return attachments


logger = logging.getLogger(__name__)
from app.services.chat_helpers import (  # noqa: F401,E402 —— 从 routers.chat 拆出，re-export 兼容
    _build_contextual_recommendation_hint,
    _chat_build_display_file_name,
    _complete_despite_cancellation,
    _compress_old_messages,
    _evidence_all_metadata_only,
    _fill_retrieval_stats,
    _finalize_qa_run,
    _has_recommendation_context,
    _new_qa_run_info,
    _sse_research_event,
    _trace_event,
    _truncate_messages,
    build_agent_progress_summary,
    inject_progress_summaries,
    resume_ledger_note,
    summarize_agent_tool_results,
)
from app.services.chat_memory_service import assemble_previous_messages  # noqa: E402
from app.services.chat_profile_service import (  # noqa: E402
    get_profile_prompt,
    maybe_merge_profile,
)

router = APIRouter(prefix="/chat", tags=["chat"])
settings = get_settings()

stop_signal_service = get_stop_signal_service()


def _is_htmx(request: Request) -> bool:
    return request.headers.get("HX-Request") == "true"


_QA_TRACE_STEP_LABELS = {
    "intent": "意图",
    "retrieval": "检索",
    "generation": "生成",
    "recommend": "推荐筛选",
}

# 工具名中文标签：必须与 static/js/chat.js 的 TL_TOOL_LABELS 保持一致
# （实时卡片用前端那份，历史回看用这份；两处不同会出现"生成时中文、刷新后英文"）。
_TOOL_DISPLAY_LABELS = {
    "search_knowledge": "检索本地文献",
    "search_web_papers": "学术搜索",
    "save_note": "记笔记",
    "list_documents": "文献清单",
    "read_document": "读文献",
    "run_code": "运行代码",
    "run_shell": "执行命令",
    "fetch_web_page": "读网页",
    "analyze_image": "看图",
    "export_citation": "导出引用",
    "read_artifact": "读产物",
    "save_to_library": "存文库",
    "ask_user": "询问你",
    "load_skill": "加载技能",
    "read_skill_file": "读技能文件",
}


def _compact_trace_steps(meta: dict | None) -> list[dict]:
    """从消息 meta.trace 提取步骤（历史消息"轨迹"块用）。

    两段来源：
    - 智能体：只取 tool:N 帧的最终状态（ok/failed），含工具名/参数摘要/耗时/
      结果条数；running 中间帧与 confirm 帧不重复计入。
    - 快速问答（2026-11-14 起）：意图/检索/生成/推荐筛选帧，标题用中文标签，
      摘要取 detail——刷新历史后与实时视图看到的轨迹保持一致。
    """
    trace = (meta or {}).get("trace") or []
    # 同一步骤可能有多个终态帧（工具执行完先发一帧，回喂循环再补出定型
    # render/结果条数）。历史取"最后一条终态帧"，否则会丢掉 1A 的定型数据。
    latest: dict[str, dict] = {}
    order: list[str] = []
    for frame in trace:
        if not isinstance(frame, dict):
            continue
        step_key = str(frame.get("step") or "")
        is_tool = step_key.startswith("tool:")
        is_qa_phase = step_key in _QA_TRACE_STEP_LABELS
        is_prose = step_key.startswith("prose:")
        if not (is_tool or is_qa_phase or is_prose):
            continue
        if frame.get("status") not in ("ok", "failed", "degraded"):
            continue
        if step_key not in latest:
            order.append(step_key)
        latest[step_key] = frame

    steps: list[dict] = []
    for step_key in order:
        frame = latest[step_key]
        info = frame.get("meta") or {}
        if step_key.startswith("tool:"):
            raw_tool = str(info.get("tool") or "")
            steps.append(
                {
                    # 中文标签与实时工具卡保持一致；原始工具名留在 tool_key 备查
                    "tool": _TOOL_DISPLAY_LABELS.get(raw_tool, raw_tool),
                    "tool_key": raw_tool,
                    "args_summary": str(info.get("args_summary") or "")[:120],
                    "ms": info.get("ms"),
                    "result_count": info.get("result_count"),
                    "ok": frame.get("status") != "failed",
                    # 结果摘要：历史轨迹每步点开可见，与执行中的工具卡一致
                    "preview": str(info.get("result_preview") or "")[:240],
                    # 命令/代码输出尾部：历史回看时终端区仍有内容
                    "output": str(info.get("output_tail") or "")[-800:],
                    # 展示定型（1A）：历史与实时共用同一份结构
                    "render": info.get("render") or None,
                }
            )
        elif step_key.startswith("prose:"):
            steps.append(
                {
                    "kind": "prose",
                    "prose": str(frame.get("detail") or "")[:500],
                    "tool": "过程",
                    "args_summary": "",
                    "ms": None,
                    "result_count": None,
                    "ok": True,
                }
            )
        else:
            label = _QA_TRACE_STEP_LABELS[step_key]
            detail = str(frame.get("detail") or "")
            # 去掉与标签重复的前缀（"意图：…"→"…"；"推荐筛选完成：…"→"完成：…"）
            if detail.startswith(label):
                detail = detail[len(label):].lstrip("：: ")
            steps.append(
                {
                    "tool": label,
                    "args_summary": detail[:120],
                    "ms": info.get("retrieve_ms"),
                    "result_count": None,
                    "ok": frame.get("status") != "failed",
                }
            )
    return steps










@router.get("", response_class=HTMLResponse)
async def chat_page(
    request: Request,
    conversation_id: UUID | None = Query(None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """问答页面，返回当前用户及会话列表。"""
    conversations = await list_conversations(
        db, current_user.id, exclude_modes=["insight"]
    )
    current_conversation = None
    messages: list[dict] = []
    if not conversation_id:
        # TTL 回上次会话（2026-11-22 用户拍板 24h）：切走再回来接着聊，
        # 超时才开空白新会话；侧边栏"新建对话"始终可开新的。
        # list_conversations 已按 updated_at 倒序并排除 insight 会话。
        ttl_hours = settings.chat_last_conversation_ttl_h
        latest = conversations[0] if conversations else None
        if (
            ttl_hours > 0
            and latest is not None
            and latest.updated_at is not None
            and datetime.now(UTC) - latest.updated_at <= timedelta(hours=ttl_hours)
        ):
            conversation_id = latest.id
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
                    "attachments": m.attachments or [],
                    "request_id": m.request_id,
                    "meta": m.meta or {},
                    "trace_steps": _compact_trace_steps(m.meta),
                    "trace_total_ms": (m.meta or {}).get("total_ms"),
                    "created_at": m.created_at,
                }
                for m in raw_messages
            ]

    # 最近一次运行的上下文用量（历史回看也显示徽章；[RUN] 只覆盖当轮）
    last_run = None
    if current_conversation:
        from app.models.qa_run import QaRun

        latest_run = (
            await db.execute(
                select(QaRun)
                .where(
                    QaRun.conversation_id == current_conversation.id,
                    QaRun.user_id == current_user.id,
                )
                .order_by(QaRun.created_at.desc())
                .limit(1)
            )
        ).scalars().first()
        if latest_run is not None:
            last_run = _build_run_badge(latest_run)

    # 本会话已绑定附件（问答区上传的临时文档）：页面加载时回填徽章，
    # 刷新后追问仍能带上 document_ids，不必重新上传。
    attached_docs: list[dict[str, str]] = []
    if current_conversation and current_conversation.document_ids:
        from app.models.document import Document

        rows = (
            await db.execute(
                select(Document.id, Document.title, Document.file_name).where(
                    Document.id.in_(current_conversation.document_ids),
                    Document.user_id == current_user.id,
                )
            )
        ).all()
        attached_docs = [
            {"id": str(row.id), "title": row.title or row.file_name}
            for row in rows
        ]

    return templates.TemplateResponse(
        request,
        "chat/chat.html",
        {
            "user": current_user,
            "last_run": last_run,
            "conversations": conversations,
            "current_conversation": current_conversation,
            "attached_docs": attached_docs,
            "messages": messages,
            "mode_presets": presets_context(),
            "quick_questions": get_random_quick_questions(
                current_user.research_direction or "general", count=4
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
    # 只接受本人文献 ID：会话附件会进入检索/精读，不能把别人的 ID 存进来
    safe_ids: list[UUID] = []
    if document_ids:
        from app.models.document import Document

        owned = await db.execute(
            select(Document.id).where(
                Document.id.in_(document_ids),
                document_service.visibility_gate_clause(None, current_user.id),
            )
        )
        safe_ids = list(owned.scalars().all())
    data = ConversationCreate(title=title, document_ids=safe_ids or None)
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
    conversations = await list_conversations(
        db, current_user.id, exclude_modes=["insight"]
    )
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
    # 与 chat_page 同一映射：ORM 裸对象没有 trace_steps，直接传模板会让
    # HTMX 切换会话后历史时间线整体消失（2026-11-21 顺带修复）
    mapped = [
        {
            "id": m.id,
            "role": m.role,
            "content": m.content,
            "citations": m.citations or [],
            "attachments": m.attachments or [],
            "request_id": m.request_id,
            "meta": m.meta or {},
            "trace_steps": _compact_trace_steps(m.meta),
            "trace_total_ms": (m.meta or {}).get("total_ms"),
            "created_at": m.created_at,
        }
        for m in messages
    ]
    return templates.TemplateResponse(
        request,
        "chat/messages.html",
        {
            "conversation": conversation,
            "messages": mapped,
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
    research_direction: str | None = None,
    doc_title: str | None = None,
    show_citations: bool = False,
    cache_key: str | None = None,
    run_info: dict[str, Any] | None = None,
    intent_category: str | None = None,
    question_type: str | None = None,
    reasoning_effort: str | None = None,
    dialogue_act: str | None = None,
    answer_depth: str | None = None,
    retrieval_notice: str | None = None,
    trace: list[dict[str, Any]] | None = None,
    pipeline_recorder: PipelineRecorder | None = None,
) -> AsyncGenerator[str, None]:
    """为指定会话流式生成回答并持久化助手消息。

    注意：流式生成不持有数据库连接，仅在最后保存消息时新建会话，避免长时间占用连接。

    cache_key 非空时，普通知识问答成功生成后将答案写入 Redis 缓存，供同方向重复提问命中。
    run_info 非空时回填首 token 耗时、停止/失败状态、校验结果，并在结束时写入问答运行记录。
    retrieval_notice 非空时作为前置说明随回答一起流式下发并持久化（检索降级提示）。
    """
    full_answer = ""
    citations: list[dict[str, Any]] = []
    stopped_by_user = False
    generation_failed = False

    def _mark_first_token() -> None:
        if run_info is None or run_info.get("first_token_ms") is not None:
            return
        t0 = run_info.get("t0")
        if t0:
            run_info["first_token_ms"] = int((time.perf_counter() - t0) * 1000)

    try:
        # 精读模式：在回答正文前插入来源标注行（随消息一起持久化，不产生编号引用）
        if mode == "deep_reading" and doc_title:
            source_line = f"**分析来源：《{doc_title}》**\n\n"
            full_answer += source_line
            _mark_first_token()
            yield f"data: {json.dumps(source_line, ensure_ascii=False)}\n\n"

        # 检索降级：在回答正文前插入降级说明（随消息一起持久化，历史记录可见）
        if retrieval_notice:
            full_answer += retrieval_notice
            _mark_first_token()
            yield f"data: {json.dumps(retrieval_notice, ensure_ascii=False)}\n\n"

        generate_started = time.perf_counter()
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
            research_direction=research_direction,
            validation_out=run_info,
            intent_category=intent_category,
            question_type=question_type,
            reasoning_effort=reasoning_effort,
            dialogue_act=dialogue_act,
            answer_depth=answer_depth,
        ):
            if stop_signal and await stop_signal.check():
                stopped_by_user = True
                break
            _mark_first_token()
            full_answer += token
            yield f"data: {json.dumps(token, ensure_ascii=False)}\n\n"

        # 观测：生成段耗时。stream_answer 内部含生成后校验，校验耗时已单独记在
        # run_info["validate_ms"]，这里扣掉，避免时间线上同一段时间被算两次。
        if run_info is not None:
            loop_ms = int((time.perf_counter() - generate_started) * 1000)
            run_info["generate_ms"] = max(0, loop_ms - int(run_info.get("validate_ms") or 0))
            # 供时间线展开详情使用
            run_info["model"] = settings.llm_model
            run_info["answer_chars"] = len(full_answer)

        # stream_answer 也会自行检测停止信号；生成器正常结束后再次检查，
        # 以便正确标记用户主动停止的部分回答。
        if stop_signal and await stop_signal.check():
            stopped_by_user = True

        # 引用构建（2026-11-21 放宽）：本地文献命中也构建——用户期望"带文献的回答
        # 能看到来源且历史可回看"；此前仅 show_citations=True 时才存，普通文献问答
        # 的引用整单不入库，历史里永远缺来源。
        if not stopped_by_user and (
            local_items or web_papers or general_web_results
        ):
            citations = build_citations_list(local_items, web_papers, general_web_results)
    except LLMStreamError as exc:
        # LLM 调用失败：exc 文案是面向用户的安全提示，不含堆栈或供应商响应；
        # 错误文本不产出为正常 token，因此不会落库、不会写入 Q&A 缓存
        generation_failed = True
        if run_info is not None:
            run_info["error"] = str(exc)
            run_info["error_stage"] = "generation"
        logger.warning("流式生成失败（LLM）: %s", exc)
        yield f"data: [ERROR] {exc}\n\n"
    except Exception:
        generation_failed = True
        if run_info is not None:
            run_info["error"] = "生成回答时出现错误，请稍后重试"
            run_info["error_stage"] = "generation"
        logger.exception("流式生成失败")
        yield "data: [ERROR] 生成回答时出现错误，请稍后重试\n\n"
    finally:
        # 生成失败时不保存半条回答；真实客户端断开会由 ASGI 取消生成器，
        # 不在 token 循环中轮询 request.is_disconnected，避免 SSE 误判导致首 token 前中断。
        answer_to_save = "" if generation_failed else full_answer
        if stopped_by_user and answer_to_save.strip():
            answer_to_save += "\n\n（生成已停止）"
        if answer_to_save.strip():
            async def _persist_answer() -> Any:
                async with AsyncSessionLocal() as session:
                    return await add_message(
                        session,
                        conversation_id,
                        "assistant",
                        answer_to_save,
                        citations=citations,
                        request_id=run_info.get("request_id") if run_info else None,
                        meta={
                            "mode": "chat",
                            "trace": trace or [],
                            # 刷新后还能回看每步耗时。此处 persist_ms 尚未产生
                            # （落库本身就是这一步），历史视图会少一条 persist。
                            "pipeline_steps": (
                                pipeline_recorder.collect() if pipeline_recorder else []
                            ),
                        },
                    )

            try:
                # 客户端断连/用户停止会取消当前生成器；屏蔽取消，保证带
                # "（生成已停止）"标记的部分回答一定落库，落库完成后取消语义继续向上传递
                persist_started = time.perf_counter()
                saved_msg = await _complete_despite_cancellation(_persist_answer())
                if run_info is not None:
                    run_info["persist_ms"] = int(
                        (time.perf_counter() - persist_started) * 1000
                    )
                # 下发消息 ID：前端为回答挂"存入知识库"按钮（问答沉淀入口）
                if saved_msg is not None and not generation_failed and not stopped_by_user:
                    yield (
                        f"data: [MSG_ID] {json.dumps({'message_id': str(saved_msg.id)}, ensure_ascii=False)}\n\n"
                    )
                # 精读模式：发送 ANALYSIS_DONE 事件，前端渲染"保存到 Wiki"按钮
                if (
                    mode == "deep_reading"
                    and not generation_failed
                    and not stopped_by_user
                    and saved_msg is not None
                    and doc_title
                ):
                    yield (
                        f"data: [ANALYSIS_DONE] {json.dumps({'message_id': str(saved_msg.id), 'title': doc_title}, ensure_ascii=False)}\n\n"
                    )
            except Exception:
                logger.exception("保存助手消息失败")
                if run_info is not None:
                    run_info["error_stage"] = "persist"
                    run_info.setdefault("error", "消息落库失败")
        # 普通知识问答成功生成后写入缓存（未被中断、未失败、有实际内容）
        if (
            cache_key
            and not generation_failed
            and not stopped_by_user
            and full_answer.strip()
        ):
            try:
                await get_search_cache().set_json(
                    cache_key,
                    {"answer": full_answer},
                    ttl=settings.qa_cache_ttl_seconds,
                )
            except Exception:
                logger.exception("写入 Q&A 缓存失败")
        # 写入问答运行记录（取消安全：断连/停止也必须落记录），并下发 [RUN] 事件
        if run_info is not None:
            final_status = (
                STATUS_STOPPED
                if stopped_by_user
                else STATUS_FAILED
                if generation_failed
                else STATUS_COMPLETED
            )
            run_payload = await _complete_despite_cancellation(
                _finalize_qa_run(run_info, final_status, error=run_info.get("error"))
            )
            yield f"data: [RUN] {json.dumps(run_payload, ensure_ascii=False)}\n\n"
        if citations:
            yield f"data: [CITATIONS] {json.dumps(citations, ensure_ascii=False)}\n\n"
        # 执行时间线：落库之后才发，这样 persist 这一步的耗时也在里面
        if pipeline_recorder is not None:
            pipeline_steps = pipeline_recorder.collect()
            if pipeline_steps:
                yield "data: [STEPS] " + json.dumps(
                    {
                        "total_ms": int(
                            (time.perf_counter() - pipeline_recorder.started) * 1000
                        ),
                        "steps": pipeline_steps,
                    },
                    ensure_ascii=False,
                ) + "\n\n"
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
                    choices = data.get("choices") or []
                    if not choices:
                        continue
                    delta = choices[0].get("delta", {})
                    token = delta.get("content", "")
                    if token:
                        yield token
                except (json.JSONDecodeError, IndexError, KeyError):
                    continue
    except Exception as exc:
        logger.warning("推荐总结 LLM 调用失败: %s", exc)


_Q1Q2_RELAX_KEYWORDS = (
    "放宽",
    "不限期刊",
    "不限分区",
    "不用一二区",
    "不要求一二区",
    "其他期刊",
    "都可以",
)


def _is_q1q2_relax_request(query: str) -> bool:
    """用户明确表示可以放开一二区限制（"放宽"/"其他期刊"等）。"""
    text = (query or "").strip()
    return any(keyword in text for keyword in _Q1Q2_RELAX_KEYWORDS)


def _recommendation_empty_message(reason: str | None) -> str:
    """按推荐链路失败的具体阶段给出可执行提示，避免一律说"没有论文"。"""
    if reason == "sources_unavailable":
        return (
            "这次没能连上学术检索来源（OpenAlex、Crossref 等），"
            "**不代表没有相关论文**。请稍后重试；本地文献问答不受影响。"
        )
    if reason == "no_candidates":
        return (
            "这次学术检索没有返回候选论文。可能是主题词太窄，或来源暂时不可用。"
            "换个更具体的主题词，或稍后重试。"
        )
    if reason == "all_bookmarked":
        return (
            "这次检索到的论文你都已经收藏过了。"
            "可以换个更具体的主题词，或去「收藏论文」页查看已有内容。"
        )
    if reason == "venue_filter":
        return (
            "检索到了论文，但按顶刊顶会筛选后没有符合的。"
            "可以换成更具体的中英文关键词，或放宽到近 5 年/全部再试。"
        )
    if reason == "no_q1q2":
        return (
            "这次没有找到**中科院一二区期刊（或领域顶级会议）**的相关论文"
            "（按你的要求只看一二区）。可以换更具体的关键词再试；"
            "如果愿意看其他期刊，回复**“放宽”**，我按相关性和质量重新推荐。"
        )
    if reason == "relevance_filter":
        return (
            "检索到了候选论文，但和你这次的主题不够相关。"
            "请换一个更具体的主题词，例如具体方法、任务或数据集。"
        )
    if reason == "time_filter":
        return (
            "候选论文的年份不符合当前时间范围。"
            "可以让我推荐“经典论文”，或放宽到近 5 年再试。"
        )
    if reason == "relevance_threshold":
        return (
            "候选论文的相关性分数不够，暂时没有值得推荐的。"
            "换个更具体的主题词，或去「学术搜索」页直接检索。"
        )
    return (
        "这次没有挑出合适的推荐论文。你可以直接告诉我主题，"
        "例如：`推荐几篇小目标检测方向的论文`；"
        "或在「学术搜索」页用具体关键词检索。"
    )


async def _stream_recommendations_for_conversation(
    conversation_id: UUID,
    query: str,
    user: User,
    recommendations: list[RecommendedPaper],
    *,
    prefer_recent: bool = False,
    empty_reason: str | None = None,
    trace: list[dict[str, Any]] | None = None,
) -> AsyncGenerator[str, None]:
    """为推荐请求流式返回顶刊顶会论文列表。

    注意：推荐结果由调用方在数据库会话内预先算好传入，本生成器只负责流式输出，
    并在内部新建数据库会话来保存助手消息，避免依赖调用方已关闭的会话。
    trace 随消息 meta 落库，刷新历史后仍能看到推荐阶段的执行轨迹。
    """
    if not recommendations:
        text = _recommendation_empty_message(empty_reason)
        yield f"data: {json.dumps(text, ensure_ascii=False)}\n\n"
        yield "data: [DONE]\n\n"
        try:
            async with AsyncSessionLocal() as db:
                await add_message(
                    db,
                    conversation_id,
                    "assistant",
                    text,
                    meta={"mode": "chat", "trace": trace or []},
                )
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
    # 一二区优先 + 补位说明（2026-11-15）：标注其中几篇为一二区，其余为补位候选
    q12_count = sum(
        1
        for r in recommendations
        if r.journal_tier and ("中科院1区" in r.journal_tier or "中科院2区" in r.journal_tier)
    )
    if prefer_recent:
        lines = [f"## 近 {settings.recommendation_recent_years_strict} 年推荐论文\n\n"]
    else:
        lines = ["## 推荐论文\n\n"]
    if recommendations:
        if q12_count == len(recommendations):
            lines.append("> 本次推荐均为一二区/领域顶会论文。\n\n")
        elif q12_count == 0:
            lines.append(
                "> 说明：这次没有找到中科院一二区的相关论文，以下为按相关性补位的候选，"
                "等级见各条「质量依据」。\n\n"
            )
        else:
            lines.append(
                f"> 说明：其中 {q12_count} 篇为中科院一二区/领域顶会，"
                "其余为相关性补位候选（等级见各条「质量依据」）。\n\n"
            )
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
            await add_message(
                db,
                conversation_id,
                "assistant",
                full_markdown,
                citations=citations,
                meta={"mode": "chat", "trace": trace or []},
            )
    except Exception:
        logger.exception("保存推荐助手消息失败")


def _build_sse_response(
    generator: AsyncGenerator[str, None],
    request_id: str,
) -> StreamingResponse:
    """构造统一 SSE 响应。

    断线续传（PLAN 批次D）：每个事件帧带 `id: <seq>` 并存入 Redis，
    客户端重连时用 /stream/resume?last_event_id=N 从断点回放，不重跑 LLM。
    """

    async def _tee() -> AsyncGenerator[str, None]:
        async for chunk in generator:
            if not chunk:
                continue
            seq = append_frame(request_id, chunk)
            if seq is not None:
                yield f"id: {seq}\n{chunk}"
            else:
                yield chunk

    response = StreamingResponse(
        _tee(),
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
    mode: str = Query("chat", description="问答模式：chat 快速问答 / deep 深度研究 / agent 智能体"),
    trace: bool = Query(False, description="是否下发统一链路事件（新版前端启用）"),
    skill: str | None = Query(None, max_length=60, description="斜杠技能名（/name 菜单选中时携带）"),
    regenerate: bool = Query(False, description="重新生成：把上一条回答标记为已废弃后再生成"),
    confirm_gate: bool = Query(True, description="变更前确认：改你东西的动作（代码/命令/入库/归类）先弹确认条"),
    # 深度研究四参数 UI 已下线（PLAN 模块 B）：问句解析出参，URL 显式传参仍兼容并优先
    paper_limit: int | None = Query(None, ge=3, le=20, description="深度研究：精选篇数（旧客户端兼容）"),
    deep_range: str | None = Query(None, description="深度研究：时间范围 2y/5y/all（旧客户端兼容）"),
    deep_top_venues: bool | None = Query(None, description="深度研究：仅顶刊顶会（旧客户端兼容）"),
    deep_screen_mode: str | None = Query(None, description="深度研究：survey/dataset（旧客户端兼容）"),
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
    await check_daily_chat_quota(
        request, str(current_user.id), is_admin=current_user.role == "admin"
    )

    # 注册停止信号（响应建立前），随后进入统一流水线
    async with AsyncSessionLocal() as db:
        conversation = await get_conversation(db, conversation_id, current_user.id)
        if conversation is None:
            async def error_stream():
                yield "data: [ERROR] 会话不存在\n\n"
                yield "data: [DONE]\n\n"

            return _build_sse_response(error_stream(), effective_request_id)
    stop_signal = await stop_signal_service.register(
        effective_request_id, conversation_id, current_user.id
    )
    return _build_sse_response(
        _qa_event_stream(
            request=request,
            conversation_id=conversation_id,
            query=query,
            paper_limit=paper_limit,
            deep_range=deep_range,
            deep_top_venues=deep_top_venues,
            deep_screen_mode=deep_screen_mode,
            current_user=current_user,
            document_ids=document_ids,
            include_web=include_web,
            rewrite_query=rewrite_query,
            effective_request_id=effective_request_id,
            skip_user_message=skip_user_message,
            stop_signal=stop_signal,
            mode=mode,
            trace_enabled=trace,
            skill=skill,
            regenerate=regenerate,
            confirm_gate=confirm_gate,
        ),
        effective_request_id,
    )




def _agent_query_with_skill(
    query: str, skill: str | None, context_prefix: str = ""
) -> str:
    """斜杠技能 + 本轮上下文前置注入。

    技能：服务端预加载方法论嵌进任务文本（省 1-3 轮工具调用），需要更多分片
    仍可 read_skill_file；技能名不在注册表时按原文处理。
    上下文：context_prefix（用户知识库快照）拼在任务文本最前面——不进系统
    提示词，保住稳定前缀与 prompt 缓存；用户消息落库/展示仍用原文。
    """
    text = query
    if context_prefix:
        text = f"{context_prefix}\n\n{text}"
    if not skill:
        return text
    from app.services.skill_registry import get_skill_registry

    skill = get_skill_registry().resolve_alias(skill) or skill  # 中文/短别名归一
    if not any(c["name"] == skill for c in get_skill_registry().catalog()):
        return text  # 技能名无效时仍带上上下文前缀
    loaded = get_skill_registry().load(skill)
    router_text = ""
    if loaded.get("found"):
        router_text = loaded.get("adaptation", "") + "\n\n" + loaded.get("content", "")
        router_text = router_text[:8000]
    match = _re.match(r"^/[A-Za-z0-9._-一-鿿]+\s+([\s\S]+)$", query)
    task = match.group(1).strip() if match else query
    prefix = f"{context_prefix}\n\n" if context_prefix else ""
    return prefix + (
        f"【已指定技能 {skill}】技能方法论已加载如下，严格按其执行完成下面的任务；"
        f"回答中不要复述技能加载或工具调用过程，直接给出结果。"
        f"需要更多细节可用 read_skill_file 读取（已列出清单）。\n\n"
        f"=== 技能方法论 ===\n{router_text}\n=== 方法论结束 ===\n\n任务：{task}"
    )


def _build_run_badge(run: Any) -> dict[str, Any]:
    """把最近一次 qa_run 转成输入框下方徽章的文案与明细（历史回看用）。"""
    prompt_tokens = int(getattr(run, "prompt_tokens", 0) or 0)
    completion_tokens = int(getattr(run, "completion_tokens", 0) or 0)
    context_tokens = int(getattr(run, "context_tokens", 0) or 0)
    rounds = getattr(run, "rounds", None)
    used = prompt_tokens + completion_tokens

    if context_tokens:
        note = f"上下文≈{context_tokens / 1000:.1f}k token · 本轮累计 {used / 1000:.1f}k"
    elif used:
        note = f"本轮输入 {prompt_tokens / 1000:.1f}k · 输出 {completion_tokens / 1000:.1f}k"
    else:
        note = "上下文用量未记录"

    details: list[str] = []
    if context_tokens:
        details.append(f"上下文估算：≈{context_tokens} token")
    if rounds:
        details.append(f"工具轮数：{rounds}")
    if used:
        details.append(f"本轮用量：输入 {prompt_tokens} / 输出 {completion_tokens}")
    hits = []
    if getattr(run, "chunks_count", 0):
        hits.append(f"分块 {run.chunks_count}")
    if getattr(run, "wiki_count", 0):
        hits.append(f"卡片 {run.wiki_count}")
    if getattr(run, "web_papers_count", 0):
        hits.append(f"论文 {run.web_papers_count}")
    if hits:
        details.append("命中：" + " · ".join(hits))
    if getattr(run, "total_ms", None):
        details.append(f"耗时：{run.total_ms / 1000:.1f}s")
    return {"note": note, "details": details}


# 自动升级信号的用户可读文案（PLAN 模块 D：执行过程首行明示原因）
_ESCALATION_SIGNAL_LABELS = {
    "open_ended": "开放式问题",
    "cross_doc": "多文献串行任务",
    "self_eval_failed": "证据不足",
    "intent_route": "任务需要多步规划",
}




def _deep_research_meta(
    plan: dict[str, Any],
    phases: list[dict[str, Any]],
    stats: dict[str, Any],
    source_stats: list[dict[str, Any]],
    started: float,
) -> dict[str, Any]:
    return {
        "mode": "deep_research",
        "plan": plan,
        "phases": phases,
        "stats": stats,
        "sources": source_stats,
        "total_ms": int((time.perf_counter() - started) * 1000),
    }


async def _persist_deep_research_message(
    *,
    conversation_id: UUID,
    report: str,
    citations: list[dict[str, Any]],
    request_id: str,
    meta: dict[str, Any],
) -> Any:
    async with AsyncSessionLocal() as db:
        return await add_message(
            db,
            conversation_id,
            "assistant",
            report,
            citations=citations,
            request_id=request_id,
            meta=meta,
        )


_DEEP_PHASE_STAGES = {"planning": "plan", "retrieving": "retrieve", "writing": "write"}


def _sync_deep_phases_to_recorder(
    recorder: PipelineRecorder | None, phases: list[dict[str, Any]]
) -> None:
    """把深度研究已测得的 phases 转成时间线步骤（只转真实测量值，不造假）。"""
    if recorder is None:
        return
    recorder.steps.clear()
    for phase in phases:
        name = _DEEP_PHASE_STAGES.get(str(phase.get("phase")), str(phase.get("phase") or "unknown"))
        meta: dict[str, Any] = {}
        if phase.get("fallback") is not None:
            meta["fallback"] = bool(phase.get("fallback"))
        if phase.get("sources"):
            meta["sources"] = len(phase["sources"])
        record(
            recorder.steps,
            name,
            float(phase.get("elapsed_ms") or 0),
            status=str(phase.get("status") or "ok"),
            **meta,
        )


async def _deep_research_event_stream(
    *,
    conversation_id: UUID,
    query: str,
    current_user: User,
    effective_request_id: str,
    skip_user_message: bool,
    stop_signal: StopSignal,
    recorder: PipelineRecorder | None = None,
    # 四个参数均来自旧版深度参数面板（URL 显式传参优先于问句解析，UI 已下线）；
    # None = 未传，用问句解析结果
    paper_limit: int | None = None,
    deep_range: str | None = None,
    deep_top_venues: bool | None = None,
    deep_screen_mode: str | None = None,
) -> AsyncGenerator[str, None]:
    """深度研究 SSE 编排：规划 → 并行检索 → 压缩 → 流式撰写 → 落库。

    筛选参数（篇数/时间/类型/顶刊）由规划阶段从问句解析（PLAN 模块 B）；
    paper_intent=false 的非文献调研跳过学术源与筛选，只走本地库 + 通用网页。
    """
    run_info = await _new_qa_run_info(
        effective_request_id, conversation_id, query, True, current_user
    )
    run_info["intent_category"] = "literature"
    run_info["answer_mode"] = "deep_research"
    # 观测：phases 里的规划/检索/撰写耗时是真实测量值，结束时转成步骤
    if recorder is not None:
        recorder.attach_run_info(run_info)

    started = time.perf_counter()
    phases: list[dict[str, Any]] = []
    citations: list[dict[str, Any]] = []
    source_stats: list[dict[str, Any]] = []
    plan: dict[str, Any] = {"queries": [query], "fallback": True, "elapsed_ms": 0}
    stats: dict[str, Any] = {}
    report = ""
    status = STATUS_COMPLETED
    error: str | None = None

    yield "data: [START]\n\n"
    try:
        async with AsyncSessionLocal() as db:
            conversation = await get_conversation(db, conversation_id, current_user.id)
            if conversation is None:
                run_info["error_stage"] = "conversation"
                yield "data: [ERROR] 会话不存在\n\n"
                yield "data: [DONE]\n\n"
                return
            if not skip_user_message:
                await add_message(db, conversation_id, "user", query)

            # 1) 规划：一次 LLM 同时产出检索查询与筛选参数（失败回退原句 + 默认参数）
            yield _sse_research_event({"phase": "planning", "detail": "正在规划检索方向…"})
            plan = await plan_research(query)
            phases.append(
                {
                    "phase": "planning",
                    "elapsed_ms": plan["elapsed_ms"],
                    "queries": plan["queries"],
                    "fallback": plan["fallback"],
                }
            )
            # 参数合成：URL 显式传参（旧客户端兼容）优先，其次问句解析，兜底默认
            plan_params = plan.get("params") or {}
            paper_intent = bool(plan_params.get("paper_intent", True))
            limit = paper_limit if paper_limit is not None else int(plan_params.get("limit") or 5)
            time_range = deep_range or str(plan_params.get("time_range") or "2y")
            screen_mode = deep_screen_mode or str(plan_params.get("screen_mode") or "survey")
            top_venues_only = (
                deep_top_venues
                if deep_top_venues is not None
                else bool(plan_params.get("top_venues_only", True))
            )
            plan["resolved_params"] = {
                "paper_intent": paper_intent,
                "limit": limit,
                "time_range": time_range,
                "screen_mode": screen_mode,
                "top_venues_only": top_venues_only,
            }
            # 执行过程一句话回显本次参数（PLAN 模块 B 验收项）
            if paper_intent:
                range_label = {"2y": "近 2 年", "5y": "近 5 年", "all": "全部年份"}.get(
                    time_range, time_range
                )
                mode_label = "数据集调研" if screen_mode == "dataset" else "主题综述"
                echo = f"本次按 {limit} 篇 / {range_label} / {mode_label} 筛选"
                if top_venues_only:
                    echo += " / 仅顶刊顶会"
            else:
                echo = "本次为网页调研，未走文献管线"
            yield _sse_research_event(
                {"phase": "planned", "detail": echo, "params": plan["resolved_params"]}
            )

            # 2) 并行检索：本地知识库 + （文献诉求时）多路学术搜索 + 通用网页
            retrieval_detail = (
                f"正在并行检索：本地知识库 + {len(plan['queries'])} 路学术搜索…"
                if paper_intent
                else "正在并行检索：本地知识库 + 通用网页…"
            )
            yield _sse_research_event(
                {
                    "phase": "retrieving",
                    "detail": retrieval_detail,
                    "queries": plan["queries"],
                }
            )
            evidence = await retrieve_evidence(
                db,
                topic=query,
                user_id=current_user.id,
                queries=plan["queries"],
                research_direction=current_user.research_direction,
                time_range=time_range,
                include_papers=paper_intent,
            )
            source_stats = evidence["source_stats"]
            phases.append(
                {
                    "phase": "retrieving",
                    "elapsed_ms": evidence["elapsed_ms"],
                    "sources": source_stats,
                }
            )

            # 2.5) 文献精选（PLAN 阶段 5.2）：硬过滤 + 批量判摘要，一次调用判全部候选。
            # 筛选是增强而非硬门槛：未选出任何一篇时回退用未筛选候选，避免空报告。
            # 非文献调研（paper_intent=false）整段跳过。
            screening: dict[str, Any] | None = None
            screened_papers: list[dict[str, Any]] = []
            if paper_intent:
                yield _sse_research_event(
                    {"phase": "screening", "detail": "正在精选文献（年份/期刊硬过滤 + 批量语义匹配）…"}
                )
                screening = await screen_papers(
                    query,
                    evidence.get("web_papers") or [],
                    limit=limit,
                    year_from=time_range_to_year_from(time_range),
                    top_venues_only=top_venues_only,
                    mode=screen_mode,
                    research_direction=current_user.research_direction,
                )
                screened_papers = [item["paper"] for item in screening["selected"]]
                for item in screening["selected"]:
                    item["paper"]["match_reason"] = item["reason"]
                    if item.get("datasets"):
                        item["paper"]["datasets"] = item["datasets"]
                phases.append(
                    {
                        "phase": "screening",
                        "elapsed_ms": screening["elapsed_ms"],
                        "stats": screening["stats"],
                        "fallback": screening["fallback"],
                    }
                )
                yield _sse_research_event(
                    {
                        "phase": "screened",
                        "detail": (
                            f"文献精选完成：候选 {screening['stats'].get('input', 0)} → "
                            f"硬过滤后 {screening['stats'].get('candidates', 0)} → "
                            f"精选 {screening['stats'].get('matched', 0)} 篇"
                            + ("（LLM 暂不可用，按年份回退）" if screening["fallback"] else "")
                        ),
                        "stats": screening["stats"],
                        "fallback": screening["fallback"],
                    }
                )
            else:
                phases.append({"phase": "screening", "elapsed_ms": 0, "status": "skipped"})

            # 3) 证据压缩（去重、限量、编号与引用对齐）：优先使用精选文献
            compressed = compress_evidence(
                evidence["local_items"],
                screened_papers or evidence.get("web_papers") or [],
                evidence.get("general_results") or [],
            )
            citations = compressed["citations"]
            stats = compressed["stats"]
            run_info.update(
                chunks_count=stats["local_documents"],
                wiki_count=stats["wiki_pages"],
                web_papers_count=stats["public_abstracts"],
                no_context=not citations,
            )
            # 观测详情页"本次回答使用的资料"清单（quick QA 同口径；F3 反馈修复）
            run_info["context_titles"] = [
                str(c.get("title")) for c in citations[:10] if c.get("title")
            ]
            yield _sse_research_event(
                {
                    "phase": "retrieved",
                    "detail": (
                        f"已获得证据：本地 {stats['local_documents']} 篇 · "
                        f"Wiki {stats['wiki_pages']} 页 · "
                        f"公开论文 {stats['public_abstracts']} 篇"
                        f"（题录 {stats['public_metadata_only']} 篇、"
                        f"网页 {stats['web_pages']} 条）"
                    ),
                    "stats": stats,
                    # 源级状态：每个检索通道成功/失败/结果数（展开可见）
                    "sources": source_stats,
                }
            )
            # 会话标记为研究型（历史列表图标区分）
            await set_conversation_mode(db, conversation_id, "deep_research")

        if not citations:
            report = "未检索到与当前主题匹配的本地或公开资料，请调整主题后重试。"
            status = STATUS_FAILED
            error = report
            run_info["error_stage"] = "retrieval"
            yield f"data: [ERROR] {report}\n\n"
        else:
            # 4) 流式撰写（DB 会话已关闭，不占用连接）；数据集模式要求附数据集清单
            yield _sse_research_event({"phase": "writing", "detail": "正在撰写综述…"})
            writing_started = time.perf_counter()
            try:
                async for token in stream_report(
                    query,
                    compressed["context_text"],
                    # 数据集清单只对文献调研有意义；非文献路径按主题综述撰写
                    mode=screen_mode if paper_intent else "survey",
                    stop_signal=stop_signal,
                ):
                    report += token
                    yield f"data: {json.dumps(token, ensure_ascii=False)}\n\n"
                if not report.strip():
                    raise ValueError("empty report")
                phases.append(
                    {
                        "phase": "writing",
                        "elapsed_ms": int((time.perf_counter() - writing_started) * 1000),
                    }
                )
            except asyncio.CancelledError:
                # 客户端断开/停止：已生成内容尽力落库后再传播取消
                await _complete_despite_cancellation(
                    _persist_deep_research_message(
                        conversation_id=conversation_id,
                        report=report or "（生成已中断）",
                        citations=citations,
                        request_id=effective_request_id,
                        meta=_deep_research_meta(plan, phases, stats, source_stats, started),
                    )
                )
                raise
            except Exception:
                logger.exception("deep research report generation failed")
                if not report.strip():
                    fallback = build_fallback_report(
                        citations, reason="模型生成失败，未能完成综述。"
                    )
                    report = fallback
                    yield f"data: {json.dumps(fallback, ensure_ascii=False)}\n\n"
                else:
                    tail = "\n\n（生成中断，以上内容不完整）"
                    report += tail
                    yield f"data: {json.dumps(tail, ensure_ascii=False)}\n\n"
                phases.append(
                    {
                        "phase": "writing",
                        "elapsed_ms": int((time.perf_counter() - writing_started) * 1000),
                        "status": "degraded",
                    }
                )

        _sync_deep_phases_to_recorder(recorder, phases)
        meta = _deep_research_meta(plan, phases, stats, source_stats, started)
        message = await _persist_deep_research_message(
            conversation_id=conversation_id,
            report=report,
            citations=citations,
            request_id=effective_request_id,
            meta=meta,
        )
        yield f"data: [CITATIONS] {json.dumps(citations, ensure_ascii=False)}\n\n"
        yield (
            "data: [MSG_ID] "
            f"{json.dumps({'message_id': str(message.id)}, ensure_ascii=False)}\n\n"
        )
        run_payload = await _finalize_qa_run(run_info, status, error)
        yield f"data: [RUN] {json.dumps(run_payload, ensure_ascii=False)}\n\n"
        yield "data: [DONE]\n\n"
    except asyncio.CancelledError:
        # 断连/停止：把已测得的阶段同步进时间线再传播取消
        _sync_deep_phases_to_recorder(recorder, phases)
        raise
    except Exception:
        logger.exception("deep research stream failed")
        error_text = "研究任务执行失败，请稍后重试。"
        run_info["error_stage"] = "pipeline"
        _sync_deep_phases_to_recorder(recorder, phases)
        yield f"data: [ERROR] {error_text}\n\n"
        run_payload = await _finalize_qa_run(run_info, STATUS_FAILED, error_text)
        yield f"data: [RUN] {json.dumps(run_payload, ensure_ascii=False)}\n\n"
        yield "data: [DONE]\n\n"


async def _upsert_draft_message(
    *,
    conversation_id: UUID,
    request_id: str,
    steps: list[dict[str, Any]],
) -> None:
    """增量落库（2026-11-20）：每完成一步就 upsert 一条"执行中"草稿消息。

    把已完成（ok/failed）的工具步骤转成统一 trace 帧格式写进 meta.trace，
    历史渲染与实时共用同一份数据结构。进程任何死法（reload/重启/kill）
    都至少保住已执行步骤的轨迹；正常收尾时由 _persist_agent_message 原地
    转正，不产生第二条消息。
    """
    from app.models.message import Message

    draft_trace: list[dict[str, Any]] = []
    done = 0
    for s in steps or []:
        status = str(s.get("status") or "")
        if status not in ("ok", "failed"):
            continue
        done += 1
        draft_trace.append(
            {
                "phase": "agent",
                "step": f"tool:{s.get('idx') or len(draft_trace) + 1}",
                "status": status,
                "meta": {
                    "tool": str(s.get("tool") or ""),
                    "args_summary": str(s.get("args_summary") or ""),
                    "ms": s.get("elapsed_ms"),
                    "result_count": s.get("result_count"),
                    "result_preview": str(s.get("result_preview") or "")[:240],
                    "render": s.get("render") or None,
                },
            }
        )
    if not draft_trace:
        return
    async with AsyncSessionLocal() as db:
        row = (
            await db.execute(
                select(Message)
                .where(
                    Message.request_id == request_id,
                    Message.conversation_id == conversation_id,
                    Message.role == "assistant",
                )
                .order_by(Message.created_at.desc())
                .limit(1)
            )
        ).scalars().first()
        if row is None:
            db.add(
                Message(
                    conversation_id=conversation_id,
                    role="assistant",
                    content=f"（执行中…已完成 {done} 步，下方轨迹实时更新）",
                    request_id=request_id,
                    meta={"mode": "agent", "draft": True, "trace": draft_trace},
                )
            )
        elif (row.meta or {}).get("draft"):
            meta = dict(row.meta or {})
            meta["trace"] = draft_trace
            row.content = f"（执行中…已完成 {done} 步，下方轨迹实时更新）"
            row.meta = meta
        await db.commit()


async def _persist_agent_message(
    *,
    conversation_id: UUID,
    text: str,
    request_id: str,
    meta: dict[str, Any],
    citations: list[dict[str, Any]] | None = None,
) -> Any:
    """智能体最终答案落库（独立会话，与流式生成解耦）。

    增量落库（2026-11-20）：若本请求已存在"执行中"草稿消息，则原地转正
    （更新正文/meta、去掉 draft 标记），不再插入第二条——刷新前后同一条
    消息从"执行中"变为最终回答；进程被杀时草稿仍在，轨迹不丢。
    """
    from app.models.message import Message

    async with AsyncSessionLocal() as db:
        draft = (
            await db.execute(
                select(Message)
                .where(
                    Message.request_id == request_id,
                    Message.conversation_id == conversation_id,
                    Message.role == "assistant",
                )
                .order_by(Message.created_at.desc())
                .limit(1)
            )
        ).scalars().first()
        if draft is None:
            return await add_message(
                db,
                conversation_id,
                "assistant",
                text,
                citations=citations,
                request_id=request_id,
                meta=meta,
            )
        # 草稿转正：合并旧 meta（保留 trace 等），写入最终内容
        old_meta = dict(draft.meta or {})
        old_meta.pop("draft", None)
        old_meta.update(meta or {})
        draft.content = text
        draft.citations = list(citations) if citations else []
        draft.meta = old_meta
        await db.commit()
        await db.refresh(draft)
        # 产物登记回填（与 add_message 同逻辑）
        from sqlalchemy import update as _update

        from app.models.artifact import Artifact

        await db.execute(
            _update(Artifact)
            .where(
                Artifact.request_id == request_id,
                Artifact.conversation_id == conversation_id,
                Artifact.message_id.is_(None),
            )
            .values(message_id=draft.id)
        )
        await db.commit()
        return draft


async def _persist_aborted_agent_turn(
    *,
    conversation_id: UUID,
    request_id: str,
    text: str,
    steps: list[dict[str, Any]],
    citations: list[dict[str, Any]] | None = None,
    trace: list[dict[str, Any]],
    started: float,
    run_info: dict[str, Any],
    recorder: Any | None = None,
    tool_results: list[dict[str, Any]] | None = None,
) -> None:
    """断线取消后的兜底落库：保住已流出的正文、工具步骤与引用，观测标成停止。

    客户端断开时生成器被取消，正常收尾（落库/观测）不会执行；不补这一步，
    用户刷新回来整轮答案消失，qa_runs 还会被记成"已完成"。
    断点续跑（2026-11-19）：已获得的工具成果同时整理成进度摘要存 meta，
    下一轮装配注入——重发消息从存档继续，不再从头检索。
    """
    body = (text or "").strip()
    if not body and not steps:
        return  # 什么都没产出，不留空消息
    progress_summary = build_agent_progress_summary(tool_results)
    body = body or "（回答生成已中断，未产出正文。）"
    body += "\n\n（连接已断开，生成已停止。）"
    if progress_summary:
        body += "\n（中断前的进度已存档，重新发送任务可从存档继续，不必从头检索。）"
    await _persist_agent_message(
        conversation_id=conversation_id,
        text=body,
        request_id=request_id,
        meta={
            "mode": "agent",
            "trace": trace or [],
            "pipeline_steps": [
                {
                    "stage": str(s.get("tool") or "unknown"),
                    "status": str(s.get("status") or "ok"),
                    "ms": s.get("elapsed_ms"),
                    "meta": {
                        "round": s.get("round"),
                        "args": s.get("args_summary"),
                        "result_count": s.get("result_count"),
                        "preview": str(s.get("result_preview") or "")[:240],
                    },
                }
                for s in steps
            ],
            "stopped_reason": "disconnected",
            "total_ms": int((time.perf_counter() - started) * 1000),
            **({"progress_summary": progress_summary} if progress_summary else {}),
        },
        citations=citations or None,
    )
    if recorder is not None:
        with contextlib.suppress(Exception):
            recorder.mark_stopped()
    await _finalize_qa_run(run_info, STATUS_STOPPED)


_CITE_NORM_RE = _re.compile(r"[^0-9a-z\u4e00-\u9fff]+")
_CITE_WORD_RE = _re.compile(r"[0-9a-z\u4e00-\u9fff]{2,}")
_CITE_STOPWORDS = {
    "a", "an", "the", "of", "for", "and", "based", "on", "with", "in", "to", "via", "using",
}


def _title_mention_keys(title: str) -> list[str]:
    """题名的"被答案提及"判定键（归一化后做子串匹配）。

    三层键，命中任一即算提及：
    - 全串归一化（最严格，模型照抄题名时命中）；
    - 冒号短名："AM-DETR: adaptive…" → "amdetr"（论文题名最常见形态）；
    - 前五个内容词连写（无冒号题名的特征词组，如
      "lightweightdefectdetectiontransformerprinted"——通用词已被剔除，
      答案泛谈"缺陷检测"不会误命中）。
    """
    normalized_title = _CITE_NORM_RE.sub("", (title or "").lower())
    keys: list[str] = []
    if normalized_title:
        keys.append(normalized_title)
    head = _re.match(r"\s*([A-Za-z0-9][A-Za-z0-9\-]{1,24})\s*:", title or "")
    if head:
        key = _CITE_NORM_RE.sub("", head.group(1).lower())
        if key:
            keys.append(key)
    words = [
        word
        for word in _CITE_WORD_RE.findall((title or "").lower())
        if word not in _CITE_STOPWORDS
    ][:5]
    if len(words) >= 3:
        keys.append("".join(words))
    return keys


def _agent_citations_from_tool_results(
    tool_results: list[dict[str, Any]],
    answer_text: str = "",
) -> list[dict[str, Any]]:
    """把智能体工具结果映射为引用卡（回答下方引用区 + 右侧资料栏）。

    来源：search_web_papers 的 papers（联网论文）、search_knowledge 的 matches
    （本地 chunk / Wiki）、read_document（精读文献）。按首次出现编号并按
    url/document_id/标题去重；list_documents 是目录不是证据，save_note 与
    run_code 与引用无关，均不进引用。

    本地文献两道过滤（2026-11-21）：① 向量相似度低于
    RAG_CITATION_SIMILARITY_THRESHOLD 的 chunk 不进（跨域查询足迹）；
    ② answer_text 非空时，题名未被答案提及的本地文献不进（同域顺带捞上的
    " consulted ≠ cited"，呈现只保留答案真正依据的来源）。answer_text 为空
    （评测/旧调用方）不过滤提及，保持旧语义。联网与 Wiki 不做提及过滤。
    """
    citations: list[dict[str, Any]] = []
    seen: set[str] = set()
    answer_norm = _CITE_NORM_RE.sub("", (answer_text or "").lower())

    def _mentioned(title: str) -> bool:
        if not answer_norm:
            return True
        return any(key and key in answer_norm for key in _title_mention_keys(title))

    def _push(cite: dict[str, Any]) -> None:
        key = str(
            cite.get("url") or cite.get("document_id") or cite.get("title") or ""
        ).strip().lower()
        if not key or key in seen:
            return
        seen.add(key)
        cite["number"] = len(citations) + 1
        citations.append(cite)

    for item in tool_results:
        tool = str(item.get("tool") or "")
        payload = item.get("result")
        if not isinstance(payload, dict):
            continue
        if tool == "search_web_papers":
            for paper in payload.get("papers") or []:
                if not isinstance(paper, dict):
                    continue
                title = str(paper.get("title") or "").strip()
                if not title:
                    continue
                _push({"type": "web", "title": title, "url": paper.get("url")})
        elif tool == "search_knowledge":
            # 相关性门槛（2026-11-21）：向量检索永不返回空——问题与本地库无关时
            # 也会带出"最近的"低分 chunk，那只是查询足迹不是答案依据。按向量
            # 相似度逐条过滤（实测 bge-m3：跨域查询 ≤0.60、同域相关 ≥0.62，
            # 门槛取 0.62；换 embedding 模型需重校准）。关键词通道命中无 score，
            # 字面命中即足迹成立，不过滤；Wiki 命中是用户主动沉淀的分析卡，不过滤。
            threshold = get_settings().rag_citation_similarity_threshold
            for match in payload.get("matches") or []:
                if not isinstance(match, dict):
                    continue
                if match.get("type") == "chunk":
                    title = str(match.get("doc_title") or "").strip()
                    if not title:
                        continue
                    score = match.get("score")
                    if (
                        threshold > 0
                        and isinstance(score, (int, float))
                        and score < threshold
                    ):
                        continue
                    if not _mentioned(title):
                        continue
                    _push(
                        {
                            "type": "local",
                            "title": title,
                            "document_id": match.get("document_id") or None,
                        }
                    )
                elif match.get("type") == "wiki":
                    title = str(match.get("title") or match.get("slug") or "").strip()
                    if title:
                        _push({"type": "wiki", "title": title})
        elif tool == "read_document":
            if not payload.get("found"):
                continue
            title = str(payload.get("title") or "").strip()
            if title and _mentioned(title):
                _push(
                    {
                        "type": "local",
                        "title": title,
                        "document_id": payload.get("document_id") or None,
                    }
                )
    return citations


def _agent_tool_trace_payload(step: dict[str, Any]) -> dict[str, Any]:
    """把 agent_loop 的工具步骤转成统一链路事件负载（前端工具行渲染）。"""
    tool = str(step.get("tool") or "tool")
    status = str(step.get("status") or "running")
    if status == "running":
        detail = f"正在调用 {tool}…"
    elif status == "ok":
        count = step.get("result_count")
        detail = f"✔ {tool} · {count} 条结果" if count is not None else f"✔ {tool}"
    else:
        detail = f"✕ {tool} 调用失败"
    args_summary = str(step.get("args_summary") or "")
    if args_summary:
        detail = f"{detail}（{args_summary}）" if status == "running" else detail
    return {
        "phase": "agent",
        "step": f"tool:{step.get('idx') or tool}",
        "status": status,
        "detail": detail,
        "meta": {
            "idx": step.get("idx"),
            "round": step.get("round"),
            "tool": tool,
            "args_summary": args_summary,
            "ms": step.get("elapsed_ms"),
            "result_count": step.get("result_count"),
            "ok": step.get("ok"),
            # 工具输出摘要（≤700 字）：工具卡展开时显示，历史/观测不依赖它
            "result_preview": str(step.get("result_preview") or "")[:20000],
            # 执行进度（工具内部上报的最新阶段）与序号：前端实时显示；
            # 序号参与去重，保证"只有进度变化"的帧也能送到前端。
            "progress": str(step.get("progress") or "")[:80],
            "progress_seq": int(step.get("progress_seq") or 0),
            # 命令/代码实时输出尾部：工具卡终端区边跑边刷新；序号参与去重，
            # 保证"只有输出变化"的帧也能送到前端。
            "output_tail": str(step.get("output_tail") or "")[-2400:],
            "output_seq": int(step.get("output_seq") or 0),
            # 步骤开始时间（毫秒）：前端工具卡计时用（历史回看用 ms）
            "started_at": step.get("started_at"),
            # 子智能体进度（spawn_subagent）：父卡里按子任务行显示
            "children": step.get("children") or [],
            "nested_seq": int(step.get("nested_seq") or 0),
            # 展示定型（1A）：实时卡与历史轨迹共用；前端按 render.type 套模板
            "render": step.get("render"),
        },
    }


def _agent_artifacts_from_tool_results(
    tool_results: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """收集代码/命令产物（沙箱落盘后带本人鉴权下载 URL），供聊天流渲染下载卡。"""
    artifacts: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in tool_results:
        if str(item.get("tool") or "") not in ("run_code", "run_shell"):
            continue
        payload = item.get("result")
        if not isinstance(payload, dict):
            continue
        for art in payload.get("artifacts") or []:
            if not isinstance(art, dict):
                continue
            url = str(art.get("url") or "")
            filename = str(art.get("filename") or "")
            if not url or not filename or url in seen:
                continue
            seen.add(url)
            artifacts.append(
                {
                    "filename": filename,
                    "size_bytes": int(art.get("size_bytes") or 0),
                    "url": url,
                }
            )
    return artifacts


async def _verify_agent_artifacts(artifacts: list[dict[str, Any]]) -> list[str]:
    """交付前自检（回路批次2）：产物文件存在且结构有效；pptx 页数>0 且无整页空白。"""
    settings = get_settings()
    problems: list[str] = []
    from app.services.agent_tools import extract_artifact_structure

    for art in artifacts[:5]:
        url = str(art.get("url") or "")
        parts = url.strip("/").split("/")
        if len(parts) != 5:
            continue
        path = _Path(settings.upload_dir) / "sandbox" / parts[2] / parts[3] / parts[4]
        if not path.is_file() or path.stat().st_size == 0:
            problems.append(f"{art.get('filename')} 文件缺失或为空")
            continue
        if path.suffix.lower() == ".pptx":
            try:
                structure = extract_artifact_structure(path)
                if not structure.get("total_pages"):
                    problems.append(f"{art.get('filename')} 没有任何页面")
                else:
                    empty = [
                        pg["page"] for pg in structure.get("pages", [])
                        if pg.get("title") == "(空页)" and not pg.get("texts")
                    ]
                    if empty:
                        problems.append(
                            f"{art.get('filename')} 第 {empty} 页为空白页"
                        )
            except Exception as exc:  # noqa: BLE001 —— 损坏文件给出可读原因
                problems.append(f"{art.get('filename')} 无法解析（{type(exc).__name__}）")
    return problems


async def _build_agent_context(
    conversation_id: UUID, user_id: UUID, query: str
) -> tuple[list[dict[str, str]], str]:
    """工作模式多轮上下文（借鉴会话摘要设计）：返回（前置轮次, 记忆卡文本）。

    记忆卡并入系统提示词，近期 user/assistant 消息作为前置轮次；失败返回空，
    上下文增强绝不拖垮主流程。
    """
    try:
        async with AsyncSessionLocal() as ctx_db:
            history = await get_messages(ctx_db, conversation_id, user_id)
        prev = list(history)
        if prev and prev[-1].role == "user" and prev[-1].content == query:
            prev = prev[:-1]
        if not prev:
            return [], ""
        # 断点续跑：中断/停止轮的 meta 里若存了进度摘要，注入到发给模型的
        # 历史正文（前端消息正文不变）——上一轮已精读的成果直接可见。
        enriched = inject_progress_summaries(
            [
                {
                    "id": m.id,
                    "role": m.role,
                    "content": m.content,
                    "meta": (m.meta if isinstance(m.meta, dict) else {}) or {},
                }
                for m in prev
            ]
        )
        assembled = await assemble_previous_messages(conversation_id, enriched)
        turns = [
            {"role": str(m.get("role")), "content": str(m.get("content"))}
            for m in assembled
            if m.get("role") in ("user", "assistant")
        ]
        memory = "\n\n".join(
            m["content"] for m in assembled if m.get("role") == "system"
        )
        # 跨轮续跑（P2）：用户说「继续」时，把上一轮检索过的关键词带进系统提示，
        # 避免从零重搜同一批词。新话题不注入（旧词会被误当成约束）。
        last_assistant = next(
            (m for m in reversed(prev) if str(m.role) == "assistant"), None
        )
        ledger_note = resume_ledger_note(
            query, getattr(last_assistant, "meta", None) if last_assistant else None
        )
        if ledger_note:
            memory = f"{memory}\n\n{ledger_note}".strip()
        return turns, memory
    except Exception:
        logger.warning("agent context assembly failed", exc_info=True)
        return [], ""


def _make_abort_check(request: Request | None):
    """构造 agent_loop 的断连探测回调（2026-11-20）。

    客户端断开后 uvicorn 的 receive 通道关闭，request.is_disconnected()
    变为 True——循环在每轮开始时探测一次。粒度粗于逐 token（尊重既有
    注释：不在 token 循环里轮询，避免首 token 前误判），但足以在分钟级
    长工具之后感知断开并停止烧 token。无 request（评测等非会话入口）
    返回 None。
    """
    if request is None:
        return None

    async def _check() -> bool:
        try:
            return bool(await request.is_disconnected())
        except Exception:  # noqa: BLE001 —— 探测失败按"未断开"处理
            return False

    return _check


async def _flow_bridge_stream(
    *,
    flow_match: Any,
    conversation_id: UUID,
    query: str,
    current_user: User,
    effective_request_id: str,
    skip_user_message: bool,
    stop_signal: StopSignal | None,
    trace: list[dict[str, Any]],
    trace_enabled: bool,
    run_info: dict[str, Any],
    started: float,
) -> AsyncGenerator[str, None]:
    """DAG 工作流/多智能体聊天桥接（F3）：发起 run → 轮询快照 → 时间线帧。

    与 agent 循环不同：执行完全在 workflow_engine 的后台任务里，本生成器只
    转发节点状态（tool:{node_id} 帧）与确认条帧；终态正文一次性分片下发。
    断线时 run 继续后台执行（详情页可看/续跑），本轮补一条草稿消息占位。
    """
    from app.services import workflow_engine
    from app.services.chat_workflow_bridge import flow_detail_url
    from app.services.workflow_store import WorkflowStore

    definition = flow_match.definition
    task = str(flow_match.task or "").strip()
    run_info["workflow_key"] = definition.key
    yield "data: [START]\n\n"
    flow_frame = _trace_event(
        trace,
        {
            "phase": "agent",
            "step": "flow",
            "status": "ok",
            "detail": (
                f"流程：{definition.name}"
                + (
                    f"（聊天内预算 {int(CHAT_FLOW_BUDGET_S / 60)} 分钟）"
                    if definition.budget_s > CHAT_FLOW_BUDGET_S
                    else ""
                )
            ),
        },
        trace_enabled,
    )
    if flow_frame:
        yield flow_frame

    async with AsyncSessionLocal() as db:
        conversation = await get_conversation(db, conversation_id, current_user.id)
        if conversation is None:
            run_info["error_stage"] = "conversation"
            yield "data: [ERROR] 会话不存在\n\n"
            yield "data: [DONE]\n\n"
            return
        if not skip_user_message:
            await add_message(db, conversation_id, "user", query)
        await set_conversation_mode(db, conversation_id, "agent")

    async def _finish_and_stream(final_text: str, status: str, meta: dict[str, Any]) -> AsyncGenerator[str, None]:
        # 先落库再下发：断线/离开页面时消息不丢（与 agent 路径同纪律）
        message = await _persist_agent_message(
            conversation_id=conversation_id,
            text=final_text,
            request_id=effective_request_id,
            meta=meta,
        )
        for i in range(0, len(final_text), 24):
            yield f"data: {json.dumps(final_text[i : i + 24], ensure_ascii=False)}\n\n"
        yield (
            "data: [MSG_ID] "
            f"{json.dumps({'message_id': str(message.id)}, ensure_ascii=False)}\n\n"
        )
        run_payload = await _complete_despite_cancellation(_finalize_qa_run(run_info, status))
        yield f"data: [RUN] {json.dumps(run_payload, ensure_ascii=False)}\n\n"
        yield "data: [DONE]\n\n"

    # 空任务：提示后直接收尾（/综述 后面没写任务）
    if not task:
        hint = f"请补充任务描述，例如：/{definition.command} <要做什么>"
        run_info["generate_ms"] = int((time.perf_counter() - started) * 1000)
        async for chunk in _finish_and_stream(
            hint,
            STATUS_COMPLETED,
            {"mode": "agent", "trace": trace, "workflow_key": definition.key,
             "total_ms": run_info["generate_ms"]},
        ):
            yield chunk
        return

    # 发起 run（预算砍到聊天上限；多智能体挂黑板回调）
    try:
        run_id, effective_definition = await start_flow_run(current_user.id, flow_match)
    except Exception as exc:  # noqa: BLE001 —— 启动失败折叠为友好文案
        logger.warning("工作流启动失败 key=%s", definition.key, exc_info=True)
        run_info["generate_ms"] = int((time.perf_counter() - started) * 1000)
        run_info["error_stage"] = "workflow_start"
        async for chunk in _finish_and_stream(
            f"流程「{definition.name}」启动失败：{exc}",
            STATUS_FAILED,
            {"mode": "agent", "trace": trace, "workflow_key": definition.key,
             "total_ms": run_info["generate_ms"]},
        ):
            yield chunk
        return
    run_info["context_note"] = f"工作流 {definition.name} · {len(effective_definition.nodes)} 节点"

    confirm_idx = 0
    final_event: dict[str, Any] | None = None
    stopped_flow = False
    try:
        async for event in stream_flow_events(run_id, effective_definition):
            kind = event.get("kind")
            if kind == "step":
                frame = _trace_event(
                    trace,
                    {
                        "phase": "agent",
                        "step": f"tool:{event['node_id']}",
                        "status": str(event["status"]),
                        "detail": str(event["detail"]),
                        "meta": {
                            **(event.get("meta") or {}),
                            "workflow_run_id": str(run_id),
                        },
                    },
                    trace_enabled,
                )
                if frame:
                    yield frame
            elif kind == "confirm_wait":
                # 复用聊天确认条：{request_id}:{idx} 映射到引擎的 {run_id}:{node_id}
                confirm_idx += 1
                register_flow_confirm(
                    f"{effective_request_id}:{confirm_idx}", str(event["workflow_key"])
                )
                frame = _trace_event(
                    trace,
                    {
                        "phase": "agent",
                        "step": f"confirm:{confirm_idx}",
                        "status": "running",
                        "detail": str(event["detail"]),
                        "meta": {
                            "tool": "confirm",
                            "args_summary": str(event.get("label") or ""),
                            "idx": confirm_idx,
                            "workflow_run_id": str(run_id),
                        },
                    },
                    trace_enabled,
                )
                if frame:
                    yield frame
            elif kind == "heartbeat":
                yield f"data: [STATUS] {event.get('detail')}\n\n"
            elif kind == "final":
                final_event = event
                break
            if stop_signal is not None and stop_signal.is_set():
                workflow_engine.cancel_run(run_id)
                await WorkflowStore().update_run(run_id, status="canceled", error="用户取消")
                stopped_flow = True
                break
    except asyncio.CancelledError:
        # 断线：run 继续后台执行（详情页可看/续跑），补一条草稿消息占位
        draft_meta = {
            "mode": "agent",
            "draft": True,
            "trace": [f for f in trace if f.get("status") in {"ok", "failed", "degraded"}],
            "workflow_run_id": str(run_id),
            "workflow_key": definition.key,
        }
        try:
            await _complete_despite_cancellation(
                _persist_agent_message(
                    conversation_id=conversation_id,
                    text=f"（流程「{definition.name}」仍在后台执行，断开前进度见时间线；"
                    f"[查看运行详情]({flow_detail_url(definition.key, run_id)}）",
                    request_id=effective_request_id,
                    meta=draft_meta,
                )
            )
        except Exception:  # noqa: BLE001
            logger.warning("工作流断线草稿落库失败 request_id=%s", effective_request_id)
        raise

    if final_event is None:
        final_event = {
            "kind": "final",
            "status": "canceled",
            "text": "",
            "detail_url": flow_detail_url(definition.key, run_id),
            "degraded": False,
            "error": "用户取消",
            "tokens": {},
        }
    flow_status = str(final_event.get("status") or "failed")
    if stopped_flow or flow_status == "canceled":
        final_text = f"流程「{definition.name}」已停止。已完成节点的产出已存档，重新发起可从存档续跑。"
        qa_status = STATUS_STOPPED
    elif flow_status == "failed":
        final_text = (
            f"流程「{definition.name}」执行失败：{final_event.get('error') or '未知错误'}"
        )
        qa_status = STATUS_FAILED
    else:
        final_text = str(final_event.get("text") or "").strip()
        if not final_text:
            final_text = "流程已执行完成，但最终节点没有产出文本。"
        if final_event.get("degraded"):
            final_text += (
                "\n\n（本轮触达聊天内时间/用量上限，部分节点已降级作答；"
                "可在运行详情页续跑或用完整预算重新发起。）"
            )
        qa_status = STATUS_COMPLETED
    final_text += f"\n\n[查看运行详情]({final_event.get('detail_url')})"

    usage = final_event.get("tokens") or {}
    if usage.get("prompt_tokens") or usage.get("completion_tokens"):
        run_info["tokens"] = dict(usage)
        total_tokens = usage.get("prompt_tokens", 0) + usage.get("completion_tokens", 0)
        run_info["context_note"] += f" · 用量≈{total_tokens / 1000:.1f}k token"
    run_info["generate_ms"] = int((time.perf_counter() - started) * 1000)
    meta = {
        "mode": "agent",
        "trace": trace or [],
        "workflow_run_id": str(run_id),
        "workflow_key": definition.key,
        "total_ms": run_info["generate_ms"],
        "stopped_reason": flow_status,
    }
    async for chunk in _finish_and_stream(final_text, qa_status, meta):
        yield chunk


async def _agent_event_stream(
    *,
    conversation_id: UUID,
    query: str,
    current_user: User,
    effective_request_id: str,
    skip_user_message: bool,
    stop_signal: StopSignal,
    recorder: PipelineRecorder | None = None,
    trace_enabled: bool = False,
    intro_detail: str | None = None,
    skill: str | None = None,
    preset: ModePreset | None = None,
    document_ids: list[UUID] | None = None,
    request: Request | None = None,
    confirm_gate: bool = True,
) -> AsyncGenerator[str, None]:
    """智能体 SSE 编排：agent_loop 自主调工具，工具步骤实时下发，最终答案
    以普通 token 流输出；落库与观测骨架与 deep 分支同构。

    run_agent_loop 的 on_step 回调无法直接 yield——用 asyncio.Queue 把步骤
    事件搬回生成器，轮询窗口 0.25s（既实时又不会空转）。
    提示词/工具/预算来自模式预设（P2），未传时用 agent 预设。
    """
    run_info = await _new_qa_run_info(
        effective_request_id, conversation_id, query, True, current_user
    )
    run_info["intent_category"] = "agent"
    run_info["answer_mode"] = "agent"
    if recorder is not None:
        recorder.attach_run_info(run_info)

    started = time.perf_counter()
    trace: list[dict[str, Any]] = []
    settings = get_settings()
    # 预设解析（P2）：提示词/工具/预算一次性取出，数值字段缺省回落 settings。
    # 聊天页交互式等待上限用 agent_chat_budget_s（2026-11-16 用户拍板 300→120s）；
    # 评测 / /agent/run 等非交互入口仍走各自入口的 agent_total_budget_s。
    mode_preset = preset or get_mode_preset("agent")
    preset_budget_s = (
        mode_preset.budget_s
        if mode_preset.budget_s is not None
        else settings.agent_chat_budget_s
    )
    # 聊天工作模式的 token 预算：0 = 不限制（预设显式给了就按预设）
    preset_token_budget = (
        mode_preset.token_budget
        if mode_preset.token_budget is not None
        else settings.agent_chat_token_budget
    )
    preset_max_rounds = (
        mode_preset.max_rounds
        if mode_preset.max_rounds is not None
        else settings.agent_max_rounds
    )
    preset_tools = list(mode_preset.tools)
    # 自定义 / MCP 工具注入（2026-11-20）：管理员配置的外部工具实时注册并
    # 拼进白名单（不改代码扩展智能体）；失败不拖垮主流程。
    ext_tool_names: list[str] = []
    try:
        async with AsyncSessionLocal() as ext_db:
            from app.services import custom_tool_service, mcp_client_service

            ext_tool_names = await custom_tool_service.ensure_registered(
                ext_db, current_user.id
            )
            ext_tool_names += await mcp_client_service.ensure_registered(ext_db)
    except Exception:
        logger.warning("自定义/MCP 工具注入失败", exc_info=True)
    preset_tools.extend(ext_tool_names)
    # 「不检索，直接做」指令拦截（2026-11-19）：用户明确说不要检索/联网时，
    # 从本轮工具集（白名单边界）收走检索类工具，模型只能直接生成——
    # 只拦显式否定句式，普通"直接做综述"不拦（见 agent_preflight）。
    block_retrieval = no_retrieval_directive(query)
    if block_retrieval:
        preset_tools = [t for t in preset_tools if t not in RETRIEVAL_TOOLS_TO_BLOCK]
    # 渐进式披露：高频工具常驻；低频/重型工具走目录 + load_tools，
    # 展开过的按会话缓存，下一条消息直接可见（白名单仍是外层边界）。
    if len(preset_tools) <= 8:
        initial_tool_names = list(preset_tools)
    else:
        from app.services.agent_tools import CORE_AGENT_TOOLS

        initial_tool_names = [
            name for name in preset_tools if name in CORE_AGENT_TOOLS
        ]
        cached_tools = await tool_cache_service.get_loaded(
            current_user.id, conversation_id
        )
        for name in sorted(cached_tools & set(preset_tools)):
            if name not in initial_tool_names:
                initial_tool_names.append(name)
        # 自定义/MCP 工具常驻 schema（数量少，需要模型直接看见能力）
        initial_tool_names.extend(
            n for n in ext_tool_names if n not in initial_tool_names
        )

    yield "data: [START]\n\n"
    # 模式行：执行过程首行（自动升级时展示切换原因，不混入回答正文）
    mode_frame = _trace_event(
        trace,
        {
            "phase": "agent",
            "step": "mode",
            "status": "ok",
            "detail": intro_detail or "智能体模式：自主调用工具（检索/精读/计算），逐步可见",
        },
        trace_enabled,
    )
    if mode_frame:
        yield mode_frame
    # 拦截说明帧：让用户看到指令被执行（收走了哪些工具），可随时用新消息推翻
    if block_retrieval:
        block_frame = _trace_event(
            trace,
            {
                "phase": "agent",
                "step": "no_retrieval",
                "status": "ok",
                "detail": "已按你的要求跳过文献检索（检索/精读/派子智能体已收起），直接生成",
            },
            trace_enabled,
        )
        if block_frame:
            yield block_frame
    # 工作流（斜杠 /精读 或自然语言命中）：流程提示词随后并入系统提示
    workflow = match_workflow(query)
    workflow_query = strip_workflow_prefix(query, workflow) if workflow else query
    if workflow is not None:
        wf_frame = _trace_event(
            trace,
            {
                "phase": "agent",
                "step": "workflow",
                "status": "ok",
                "detail": f"工作流：{workflow.name}",
            },
            trace_enabled,
        )
        if wf_frame:
            yield wf_frame
    # DAG 工作流/多智能体（F3 桥接）：斜杠 /综述 /文献对比 或触发词命中，
    # 进桥接流程直跑（workflow_engine 后台执行 + 快照轮询），不走 agent_loop
    flow_match = match_flow(query) if workflow is None else None
    if flow_match is not None:
        async for frame in _flow_bridge_stream(
            flow_match=flow_match,
            conversation_id=conversation_id,
            query=query,
            current_user=current_user,
            effective_request_id=effective_request_id,
            skip_user_message=skip_user_message,
            stop_signal=stop_signal,
            trace=trace,
            trace_enabled=trace_enabled,
            run_info=run_info,
            started=started,
        ):
            yield frame
        return

    loop_task: asyncio.Task | None = None
    ctx = None
    stopped = False
    result: AgentLoopResult | None = None
    llm_error: str | None = None
    # 循环结果容器：取消（停止/断线）时任务拿不到返回值，但循环内部一直在原地
    # 更新这个对象——落库时用它回收已完成的步骤、工具结果与引用，不再写"0 步"。
    partial_result = AgentLoopResult(final_text="")
    streamed_parts: list[str] = []
    try:
        async with AsyncSessionLocal() as db:
            conversation = await get_conversation(db, conversation_id, current_user.id)
            if conversation is None:
                run_info["error_stage"] = "conversation"
                yield "data: [ERROR] 会话不存在\n\n"
                yield "data: [DONE]\n\n"
                return
            if not skip_user_message:
                await add_message(db, conversation_id, "user", query)
            # 会话标记为智能体型（历史列表图标区分）
            await set_conversation_mode(db, conversation_id, "agent")

            # 本轮附件：问答区上传的临时文档不在文献库列表里。这里取出标题写进
            # 系统提示，并让工具层（list_documents）也把它们列出来——否则工作
            # 模式看不到用户刚上传的这篇，会直接回答"找不到"。
            attachment_note = ""
            if document_ids:
                from app.models.document import Document

                rows = (
                    await db.execute(
                        select(Document.id, Document.title, Document.file_name).where(
                            Document.id.in_(document_ids),
                            Document.user_id == current_user.id,
                        )
                    )
                ).all()
                if rows:
                    lines = "\n".join(
                        f"- id={row.id} 《{row.title or row.file_name}》" for row in rows
                    )
                    attachment_note = (
                        "【本轮附件文献】用户本轮附带了以下文献（仅本轮可见）：\n"
                        f"{lines}\n"
                        "用户说「这篇/本文/这份」时，优先用 read_document 精读对应 id，"
                        "不要回答找不到该文献。"
                    )

        # 多轮上下文：历史消息 → 记忆卡 + 近期轮次（本地循环用）
        agent_context, agent_memory = await _build_agent_context(
            conversation_id, current_user.id, query
        )
        local_system_prompt = mode_preset.system_prompt
        # F3：把自动聚合的研究画像注入系统提示（≤200 字），失败不影响问答
        try:
            async with AsyncSessionLocal() as kg_db:
                kg_text = await profile_prompt(kg_db, current_user.id)
            if kg_text:
                local_system_prompt = f"{local_system_prompt}\n\n{kg_text}"
        except Exception:
            logger.warning("研究画像注入失败", exc_info=True)
        if agent_memory:
            local_system_prompt = f"{local_system_prompt}\n\n{agent_memory}"
        # 跨会话对话画像（2026-11-16）：常问主题/关注方法注入系统提示，
        # 让 Agent 跨会话"记得"用户的关注点；失败不影响主流程
        try:
            chat_profile_line = await get_profile_prompt(current_user.id)
            if chat_profile_line:
                local_system_prompt = f"{local_system_prompt}\n\n{chat_profile_line}"
        except Exception:
            logger.warning("对话画像注入失败", exc_info=True)

        if attachment_note:
            local_system_prompt = f"{local_system_prompt}\n\n{attachment_note}"

        # 「不检索，直接做」：配合工具收走，提示词同步说明——模型没有检索工具
        # 可用时不会再试图规划检索，直接基于快照/历史存档/自身知识生成。
        if block_retrieval:
            local_system_prompt = (
                f"{local_system_prompt}\n\n"
                "用户本轮明确要求不检索文献：直接进入生成流程，用任务文本附带的"
                "上下文、历史存档与你的领域知识完成任务；缺少的数据在产物中"
                "如实标注，不要试图检索。"
            )

        # 用户知识库快照（2026-11-18）：不进系统提示词（保住稳定前缀与 prompt 缓存），
        # 作为本轮用户消息的前置上下文注入，措辞注明"截至本轮开始"；失败不影响主流程。
        snapshot_text = ""
        try:
            async with AsyncSessionLocal() as snapshot_db:
                snapshot_text = await build_user_snapshot(snapshot_db, current_user.id)
        except Exception:
            logger.warning("知识库快照构建失败", exc_info=True)

        # 权限模式注入（2026-11-22）：全部权限档告诉模型动作直接执行——
        # 提示词里"变更前确认档先征求同意"的技能纪律以本段为准。
        if not confirm_gate:
            local_system_prompt = (
                f"{local_system_prompt}\n\n"
                "【权限模式】本轮为全部权限：改用户数据的动作（跑代码/命令、入库、归类等）"
                "直接执行，不需要征求用户同意。"
            )

        # P0-2 开工前澄清门（2026-11-16）：无历史、无挂载文献时，孤立 token 或无
        # 上下文的指代词先问清楚再开工，避免像「nh1」那样跑满预算才说"无法确定"。
        # 斜杠技能/工作流本身带明确指令，不拦。
        if workflow is None and not skill:
            clarify_question = preflight_clarification(
                query,
                has_history=bool(agent_context) or bool(agent_memory),
                has_documents=bool(getattr(conversation, "document_ids", None))
                or bool(document_ids),
            )
            if clarify_question:
                clarify_trace = _trace_event(
                    trace,
                    {
                        "phase": "agent",
                        "step": "clarify",
                        "status": "ok",
                        "detail": "问题信息不足，先请用户补充来源",
                    },
                    trace_enabled,
                )
                if clarify_trace:
                    yield clarify_trace
                try:
                    async with AsyncSessionLocal() as clarify_db:
                        await add_message(
                            clarify_db,
                            conversation_id,
                            "assistant",
                            f"> 🤔 **需要澄清**：{clarify_question}",
                            request_id=effective_request_id,
                            meta={"mode": "agent", "trace": trace},
                        )
                except Exception:
                    logger.exception("保存工作模式澄清消息失败")
                run_payload = await _complete_despite_cancellation(
                    _finalize_qa_run(run_info, STATUS_COMPLETED)
                )
                yield (
                    "data: [CLARIFY] "
                    + json.dumps(clarify_question, ensure_ascii=False)
                    + "\n\n"
                )
                yield f"data: [RUN] {json.dumps(run_payload, ensure_ascii=False)}\n\n"
                yield "data: [DONE]\n\n"
                return

        # 推理型模型会先烧掉大量 reasoning token：8192 常被思考吃光导致正文为空，
        # 这里给足输出预算（未用到的 token 不计费）。
        workflow_max_tokens = 32768
        if workflow is not None:
            local_system_prompt = f"{local_system_prompt}\n\n{workflow.prompt}"
            if workflow.tool_names:
                preset_tools = [t for t in preset_tools if t in workflow.tool_names]
            workflow_max_tokens = 32768
            # 精读卡：服务端一次定位目标文献，避免模型反复查找
            if workflow.key == "deep_read_card":
                prepared = None
                try:
                    async with AsyncSessionLocal() as wf_db:
                        prepared = await prepare_deep_read_context(
                            wf_db, query, current_user
                        )
                except Exception:
                    logger.warning(
                        "workflow deep read prepare failed", exc_info=True
                    )
                if prepared is not None:
                    local_system_prompt += deep_read_prompt(
                        prepared["document_id"],
                        prepared["title"],
                        prepared.get("fragments") or "",
                    )
                    preset_tools = []

        queue: asyncio.Queue[str] = asyncio.Queue()

        seen_steps: dict[int, str] = {}

        draft_state = {"done": 0}

        async def on_step(steps: list[dict[str, Any]]) -> None:
            # 增量落库（2026-11-20）：完成步骤数变化时 upsert 草稿；
            # 失败静默——写库问题绝不影响主流程
            done_now = sum(
                1 for s in steps if str(s.get("status")) in ("ok", "failed")
            )
            if done_now != draft_state["done"]:
                draft_state["done"] = done_now
                try:
                    await _upsert_draft_message(
                        conversation_id=conversation_id,
                        request_id=effective_request_id,
                        steps=steps,
                    )
                except Exception:
                    logger.warning("draft upsert failed", exc_info=True)
            for step in steps:
                step_idx = int(step.get("idx") or 0)
                step_sig = (
                    str(step.get("status"))
                    + "|"
                    + str(step.get("elapsed_ms"))
                    + "|"
                    + str(step.get("result_count"))
                    # 进度序号：只变进度的帧也要推（否则前端看不到实时阶段）
                    + "|"
                    + str(step.get("progress_seq") or 0)
                    # 输出序号：只变输出的帧也要推（命令边跑边出字）
                    + "|"
                    + str(step.get("output_seq") or 0)
                    # 子任务进度序号：只变子任务状态的帧也要推
                    + "|"
                    + str(step.get("nested_seq") or 0)
                    # 定型结构是否已生成：回喂后才补 render，这一帧必须放行
                    + "|"
                    + ("1" if step.get("render") else "0")
                )
                if seen_steps.get(step_idx) == step_sig:
                    continue
                seen_steps[step_idx] = step_sig
                frame = _trace_event(
                    trace, _agent_tool_trace_payload(step), trace_enabled
                )
                if frame:
                    queue.put_nowait(frame)

        # 轮次开始帧：填补"工具结束 → 下一轮模型开口"之间的空档，
        # 前端据此显示「第 N 步：思考中」的呼吸行（2026-11-17 用户反馈像卡死）
        async def on_round(round_no: int) -> None:
            frame = _trace_event(
                trace,
                {
                    "phase": "agent",
                    "step": f"round:{round_no}",
                    "status": "running",
                    "detail": f"第 {round_no} 步：思考中",
                },
                trace_enabled,
            )
            if frame:
                queue.put_nowait(frame)

        # 收工具/降级解释（1D3）：循环检测、零结果熔断、预算见底时给用户一句
        # 可见说明，避免"模型突然不检索了"看起来像卡住。
        notice_count = {"n": 0}

        prose_count = {"n": 0}

        async def on_prose(text: str) -> None:
            """过程叙述（2026-11-20）：实时进度 + trace 帧（历史穿插）。"""
            prose_count["n"] += 1
            queue.put_nowait(
                "data: [PROSE] " + json.dumps(text, ensure_ascii=False) + "\n\n"
            )
            frame = _trace_event(
                trace,
                {
                    "phase": "agent",
                    "step": f"prose:{prose_count['n']}",
                    "status": "ok",
                    "detail": str(text or "")[:500],
                    "meta": {"kind": "prose"},
                },
                trace_enabled,
            )
            if frame:
                queue.put_nowait(frame)

        async def on_notice(text: str) -> None:
            notice_count["n"] += 1
            frame = _trace_event(
                trace,
                {
                    "phase": "agent",
                    "step": f"notice:{notice_count['n']}",
                    "status": "ok",
                    "detail": str(text or ""),
                    "meta": {"kind": "notice"},
                },
                trace_enabled,
            )
            if frame:
                queue.put_nowait(frame)

        # 确认机制（PLAN-PPT 批次2）：run_code 执行前等用户批准；等待时长计入
        # pause_tracker 从 180s 预算中扣除（用户思考不烧执行预算）
        pause_tracker = {"total": 0.0}
        confirm_service = get_confirm_signal_service()
        reply_service = get_user_reply_service()
        ask_count = {"n": 0}
        # 等待用户确认/选择期间，心跳文案要改口（否则看起来像模型在思考）
        waiting_user = {"flag": False, "label": ""}

        async def ask_user_hook(arguments: dict[str, Any], step: dict[str, Any]) -> dict[str, Any]:
            """ask_user 交互（回路批次4）：弹选项等用户选；等待不烧预算。"""
            if ask_count["n"] >= 2:
                return {
                    "ok": False,
                    "error": "本次任务提问次数已达上限（2 次），请基于现有信息自行判断继续",
                }
            question = str(arguments.get("question") or "").strip()[:200]
            options = [str(o).strip()[:60] for o in (arguments.get("options") or [])[:4] if str(o).strip()]
            if not question or len(options) < 2:
                return {"ok": False, "error": "ask_user 需要 question 和至少 2 个 options"}
            ask_count["n"] += 1
            idx = step.get("idx") or 0
            ask_key = f"{effective_request_id}:ask:{idx}"
            frame = _trace_event(
                trace,
                {
                    "phase": "agent",
                    "step": f"ask:{idx}",
                    "status": "running",
                    "detail": question,
                    "meta": {"options": options, "idx": idx},
                },
                trace_enabled,
            )
            if frame:
                queue.put_nowait(frame)
            t0 = time.perf_counter()
            waiting_user["flag"] = True
            waiting_user["label"] = "等待你选择…"
            try:
                answer = await reply_service.wait(
                    ask_key, timeout_s=settings.agent_ask_timeout_s
                )
            finally:
                waiting_user["flag"] = False
            paused = time.perf_counter() - t0
            pause_tracker["total"] += paused
            if answer is None:
                frame2 = _trace_event(
                    trace,
                    {
                        "phase": "agent",
                        "step": f"ask:{idx}",
                        "status": "degraded",
                        "detail": "用户未响应，已基于现有信息自行继续",
                        "meta": {"idx": idx, "waited_ms": int(paused * 1000)},
                    },
                    trace_enabled,
                )
                if frame2:
                    queue.put_nowait(frame2)
                return {
                    "ok": True,
                    "result": {
                        "user_reply": None,
                        "note": "用户未响应，请基于现有信息自行判断并继续任务",
                    },
                }
            frame2 = _trace_event(
                trace,
                {
                    "phase": "agent",
                    "step": f"ask:{idx}",
                    "status": "ok",
                    "detail": f"用户选择：{answer}",
                    "meta": {"idx": idx},
                },
                trace_enabled,
            )
            if frame2:
                queue.put_nowait(frame2)
            return {"ok": True, "result": {"user_reply": answer}}

        _confirm_kinds = {
            "run_code": "代码执行",
            "run_shell": "命令执行",
            "save_to_library": "文献入库",
            "move_documents": "文献归类/转正",
        }

        async def before_tool(name: str, arguments: dict[str, Any], step: dict[str, Any]) -> bool:
            kind = _confirm_kinds.get(name)
            if kind is None:
                return True
            decision_key = f"{effective_request_id}:{name}"
            idx = step.get("idx") or 0
            confirm_key = f"{effective_request_id}:{idx}"
            # 请求级决定记忆：仅代码/命令生效（首次询问后同请求内不再打扰）；
            # 存库/归类属低频变更，每次都确认
            gate = get_tool_gate()
            decision = (
                gate.get_run_code_decision(decision_key)
                if name in ("run_code", "run_shell")
                else None
            )
            if decision == "allowed":
                frame = _trace_event(
                    trace,
                    {
                        "phase": "agent",
                        "step": f"confirm:{idx}",
                        "status": "ok",
                        "detail": f"本次请求已允许过{kind}执行，自动放行",
                        "meta": {"idx": idx},
                    },
                    trace_enabled,
                )
                if frame:
                    queue.put_nowait(frame)
                return True
            if decision == "denied":
                frame = _trace_event(
                    trace,
                    {
                        "phase": "agent",
                        "step": f"confirm:{idx}",
                        "status": "failed",
                        "detail": f"此前{kind}执行未获确认，已自动跳过",
                        "meta": {"idx": idx},
                    },
                    trace_enabled,
                )
                if frame:
                    queue.put_nowait(frame)
                return False
            frame = _trace_event(
                trace,
                {
                    "phase": "agent",
                    "step": f"confirm:{idx}",
                    "status": "running",
                    "detail": f"请求执行{kind}，等待你的确认",
                    "meta": {
                        "tool": name,
                        "args_summary": str(step.get("args_summary") or "")[:140],
                        "idx": idx,
                    },
                },
                trace_enabled,
            )
            if frame:
                queue.put_nowait(frame)
            t0 = time.perf_counter()
            waiting_user["flag"] = True
            waiting_user["label"] = f"等待你确认执行{kind}…"
            try:
                allowed = await confirm_service.wait(
                    confirm_key, timeout_s=settings.agent_confirm_timeout_s
                )
            finally:
                waiting_user["flag"] = False
            if name in ("run_code", "run_shell"):
                gate.set_run_code_decision(
                    decision_key, "allowed" if allowed else "denied"
                )
            paused = time.perf_counter() - t0
            pause_tracker["total"] += paused
            frame2 = _trace_event(
                trace,
                {
                    "phase": "agent",
                    "step": f"confirm:{idx}",
                    "status": "ok" if allowed else "failed",
                    "detail": (
                        f"已允许{kind}" if allowed else f"已拒绝{kind}（或超时未响应），跳过该工具"
                    ),
                    "meta": {"idx": idx, "waited_ms": int(paused * 1000)},
                },
                trace_enabled,
            )
            if frame2:
                queue.put_nowait(frame2)
            return allowed

        # 独立 DB 会话给工具层（save_note/run_code 本就自管会话，检索类工具
        # 只读）：循环与流式下发并行，队列桥接步骤事件。
        async with AsyncSessionLocal() as tool_db:
            ctx = ToolContext(
                db=tool_db,
                user_id=current_user.id,
                research_direction=current_user.research_direction,
                document_ids=list(document_ids) if document_ids else None,
                # 产物登记（2A）：把本次 run_code/run_shell 产物挂到会话与请求
                conversation_id=conversation_id,
                request_id=effective_request_id,
                # 工具管理（2026-11-20）：AI 对话式接入工具仅限管理员
                user_role=current_user.role,
            )
            # 最终回答实时流式下发（2026-11-15 修复"不是流式 SSE"）：
            # agent_loop 的流式 LLM 每收到一个 token 就推进队列，前端边收边渲染；
            # 这里记录已发出的文本，收尾时只补发后处理新增的尾部（如产物链接）。
            # 容器在 try 之外初始化：断线取消时也要能拿到已流出的内容。
            streamed_parts.clear()

            async def _on_reasoning(delta: str, chars: int) -> None:
                # 思考内容按增量流式下发（前端逐字追加），不再只给字数
                payload = json.dumps(
                    {"delta": delta, "chars": chars}, ensure_ascii=False
                )
                queue.put_nowait(f"data: [THINK] {payload}\n\n")

            async def _on_token(token: str) -> None:
                # P0-4 观测：记录首字耗时（此前 Agent 路径 first_token_ms 永远为空）
                if run_info.get("first_token_ms") is None:
                    _t0 = run_info.get("t0")
                    if _t0:
                        run_info["first_token_ms"] = int(
                            (time.perf_counter() - _t0) * 1000
                        )
                streamed_parts.append(token)
                queue.put_nowait(f"data: {json.dumps(token, ensure_ascii=False)}\n\n")

            loop_task = asyncio.ensure_future(
                run_agent_loop(
                    ctx,
                    system_prompt=local_system_prompt,
                    user_message=_agent_query_with_skill(
                        workflow_query, skill, context_prefix=snapshot_text
                    ),
                    context_messages=agent_context or None,
                    tool_names=preset_tools,
                    initial_tool_names=initial_tool_names,
                    allowed_tools=set(preset_tools),
                    max_tokens=workflow_max_tokens,
                    max_rounds=preset_max_rounds,
                    total_budget_s=preset_budget_s,
                    total_token_budget=preset_token_budget,
                    on_step=on_step,
                    on_round=on_round,
                    on_notice=on_notice,
                    on_prose=on_prose,
                    before_tool=before_tool,
                    confirm_tools=(
                        {"run_code", "run_shell", "save_to_library", "move_documents"}
                        if confirm_gate
                        else None
                    ),
                    pause_tracker=pause_tracker,
                    artifact_verifier=_verify_agent_artifacts,
                    interactive_tools={"ask_user": ask_user_hook},
                    on_token=_on_token,
                    on_reasoning=_on_reasoning,
                    check_aborted=_make_abort_check(request),
                    result_out=partial_result,
                )
            )
            _last_frame_at = time.perf_counter()
            while True:
                if stop_signal is not None and stop_signal.is_set():
                    stopped = True
                    loop_task.cancel()
                    with contextlib.suppress(
                        asyncio.CancelledError, Exception
                    ):  # noqa: BLE001 —— 停止路径不向外抛
                        await loop_task
                    break
                try:
                    frame = await asyncio.wait_for(queue.get(), timeout=0.25)
                except TimeoutError:
                    if loop_task.done():
                        while not queue.empty():
                            yield queue.get_nowait()
                        break
                    # 长等待心跳（2026-11-18）：模型首字可能要一两分钟，
                    # 每 10s 发一条状态，前端不至于看起来像卡死。
                    idle = time.perf_counter() - _last_frame_at
                    if idle >= 10:
                        if waiting_user["flag"]:
                            heartbeat = waiting_user["label"] or "等待你的操作…"
                        else:
                            heartbeat = f"模型生成中…已等待 {int(idle)}s"
                        yield f"data: [STATUS] {heartbeat}\n\n"
                        _last_frame_at = time.perf_counter()
                    continue
                yield frame
                _last_frame_at = time.perf_counter()
            if not stopped:
                try:
                    result = await loop_task
                except asyncio.CancelledError:
                    stopped = True
                except Exception as exc:  # noqa: BLE001 —— 循环异常按 LLM 失败降级
                    logger.exception("agent loop failed in chat stream")
                    llm_error = str(exc)

        # 交付前自检（回路批次2）：结果在流内亮一行
        self_checked = [
            r for r in (result.tool_results if result else [])
            if r.get("tool") == "run_code"
            and isinstance(r.get("result"), dict)
            and r["result"].get("self_check") == "passed"
        ]
        if self_checked:
            frame = _trace_event(
                trace,
                {
                    "phase": "agent",
                    "step": "self_check",
                    "status": "ok",
                    "detail": "自检通过：产物文件结构完整",
                },
                trace_enabled,
            )
            if frame:
                yield frame

        # 停止/取消时 result 拿不到返回值，回落到循环原地更新的容器：
        # 已完成的工具步骤、结果与引用都能保住，停止说明里不再写"0 步"。
        if result is None:
            result = partial_result

        # 工具轨迹 → 观测时间线（stage=工具名，meta 带参数摘要/结果数）。
        # 不清空既有步骤：自动升级路径在切换前已记入 escalation 行
        agent_steps = result.steps if result else []
        if recorder is not None and agent_steps:
            for step in agent_steps:
                record(
                    recorder.steps,
                    str(step.get("tool") or "unknown"),
                    float(step.get("elapsed_ms") or 0),
                    status=str(step.get("status") or "ok"),
                    round_no=step.get("round"),
                    args=str(step.get("args_summary") or "")[:140],
                    **({"result_count": step["result_count"]} if step.get("result_count") is not None else {}),
                )

        final_text = (result.final_text if result else "") or ""
        streamed_text = "".join(streamed_parts)
        # 断点续跑摘要：停止/断线轮已获得的成果（精读要点、子智能体结论、
        # 已产出文件）存进 meta，下一轮装配时注入模型上下文——重发可接着干。
        progress_summary = build_agent_progress_summary(
            result.tool_results if result else None
        )
        resume_hint = (
            "中断前的进度已存档，重新发送任务可从存档继续，不必从头检索。"
            if progress_summary
            else ""
        )
        client_gone = (
            result is not None and getattr(result, "stopped_reason", None) == "disconnected"
        )
        if client_gone:
            # 断连感知（2026-11-20）：循环自主探测到客户端断开而退出（非生成器
            # 取消）。走与手动停止一致的存档收尾，用户回来重发可从存档继续。
            done_count = sum(1 for s in agent_steps if s.get("status") == "ok")
            final_text = (
                f"检测到连接已断开，任务已自动暂停。本次共执行 {len(agent_steps)} 步工具调用"
                f"（成功 {done_count} 步），已获取的资料已存档。"
            )
            if resume_hint:
                final_text = f"{final_text}{resume_hint}"
            if streamed_text:
                final_text = streamed_text + "\n\n" + final_text
        elif stopped:
            done_count = sum(1 for s in agent_steps if s.get("status") == "ok")
            final_text = (
                f"已按停止键中断。本次共执行 {len(agent_steps)} 步工具调用"
                f"（成功 {done_count} 步），已获取的资料未生成结论。"
            )
            if resume_hint:
                final_text = f"{final_text}{resume_hint}"
            if streamed_text:
                # 中断前已实时显示的部分保留，停止说明接在后面
                final_text = streamed_text + "\n\n" + final_text
        elif not final_text.strip():
            final_text = (
                "智能体本轮未能生成结论"
                + (f"（模型服务异常：{llm_error}）" if llm_error else "")
                + "。已执行的工具步骤见上方时间线，可稍后重试。"
            )
            if progress_summary:
                final_text = f"{final_text}{resume_hint}"
            run_info["error_stage"] = "generation"

        # 引用卡：智能体工具结果 → 引用区 + 右侧资料栏（与深度研究同一通路）
        citations = _agent_citations_from_tool_results(
            result.tool_results if result else [], answer_text=final_text
        )
        run_info["context_titles"] = [
            str(c.get("title")) for c in citations[:10] if c.get("title")
        ]
        # 产物闭环（PLAN-PPT批次1）：run_code 产物 → 下载卡 + 正文追加链接
        artifacts = _agent_artifacts_from_tool_results(
            result.tool_results if result else []
        )
        # 引用编号卫生（第三轮批次1）：回答里的 [n] 超出引用数量时观测标异常
        if citations:
            used = {int(n) for n in _re.findall(r"\[(\d+)\]", final_text)}
            if used and max(used) > len(citations):
                record(
                    recorder.steps if recorder is not None else [],
                    "citation_gate",
                    0,
                    status="degraded",
                    used_max=max(used),
                    available=len(citations),
                )
                logger.warning(
                    "agent citation mismatch user=%s used_max=%d available=%d",
                    current_user.id, max(used), len(citations),
                )
        # 成本观测（批次3）：全循环 LLM token 用量进观测（先可见不设限）
        usage = getattr(result, "usage", None) or {}
        if usage:
            run_info["tokens"] = dict(usage)
        # P0-4 观测：Agent 没有统一上下文列表，按工具结果回算命中数，让 qa_runs
        # 的 chunks/wiki/web 字段不再恒为 0（去重后计数）；context_titles 仍沿用
        # 下方引用卡口径，避免两处格式打架。
        if result is not None:
            _evidence = summarize_agent_tool_results(result.tool_results)
            for _key in ("chunks_count", "wiki_count", "web_papers_count"):
                run_info[_key] = _evidence.get(_key, 0)
        # 上下文徽章（Agent 口径）：按循环实际消息体估算上下文规模；
        # 网关折算 usage 可用时再附本轮累计 token
        _rounds = getattr(result, "rounds_used", None)
        _msg_chars = 0
        try:
            _msg_chars = sum(
                len(json.dumps(m, ensure_ascii=False)) for m in (result.messages or [])
            )
        except Exception:
            _msg_chars = 0
        _ctx_tokens = _msg_chars / 1.6
        _ctx_disp = f"{_ctx_tokens / 1000:.1f}k" if _ctx_tokens >= 1000 else f"{int(_ctx_tokens)}"
        run_info["context_tokens"] = int(_ctx_tokens)
        if _rounds is not None:
            run_info["rounds"] = int(_rounds)
        # 上下文明细：系统提示 / 工具定义 / 历史与检索（按字符/1.6 粗估 token）
        try:
            from app.services.agent_tools import TOOL_REGISTRY as _TOOL_REG

            _visible = set(initial_tool_names) | set(ctx.dynamic_tools)
            _tool_chars = sum(
                len(
                    json.dumps(
                        {
                            "name": _name,
                            "description": _TOOL_REG[_name].description,
                            "parameters": _TOOL_REG[_name].parameters,
                        },
                        ensure_ascii=False,
                    )
                )
                for _name in _visible
                if _name in _TOOL_REG
            )
            _sys_tokens = int(len(local_system_prompt) / 1.6)
            _tool_tokens = int(_tool_chars / 1.6)
            run_info["system_prompt_tokens"] = _sys_tokens
            run_info["tool_schema_tokens"] = _tool_tokens
            # 消息上下文 = 系统提示 + 历史/检索（工具 schema 随请求另发，单独列）
            run_info["history_tokens"] = max(0, int(_ctx_tokens) - _sys_tokens)
        except Exception:
            logger.warning("上下文明细计算失败", exc_info=True)
        if usage:
            _used = (usage.get("prompt_tokens") or 0) + (usage.get("completion_tokens") or 0)
            run_info["context_note"] = (
                f"上下文≈{_ctx_disp} token · 本轮累计 {_used / 1000:.1f}k"
            )
        elif _rounds is not None:
            run_info["context_note"] = f"上下文≈{_ctx_disp} token · {_rounds} 轮"

        # 产物追加为正文链接段（随 token 流下发并落库，历史可回看下载）
        if artifacts:
            lines = ["", "", "**产物下载**"]
            for art in artifacts:
                size_kb = art["size_bytes"] / 1024
                size_text = f"{size_kb:.0f} KB" if size_kb < 1024 else f"{size_kb / 1024:.1f} MB"
                lines.append(
                    f"- [{art['filename']}]({art['url']})（{size_text}）"
                )
            final_text += "\n".join(lines)

        # P0-2 预算提示：强停时告诉用户"可以继续"，避免把截断当成完整答案
        if (
            result is not None
            and result.stopped_reason
            in {"budget_forced", "budget_exceeded", "token_budget_forced"}
        ):
            final_text = final_text.rstrip() + (
                "\n\n（已达到本次任务的时间/用量上限，以上基于已获取的资料作答；"
                "发送「继续」可以接着完成剩余部分。）"
            )

        # P0-4 观测：generate_ms 只记 LLM 耗时（此前等于整段 Agent 墙钟，
        # 导致 pipeline_steps 的 llm_generate 与各工具步骤之和超过 total_ms）。
        _llm_ms = int(getattr(result, "llm_ms", 0) or 0) if result is not None else 0
        run_info["generate_ms"] = (
            _llm_ms if _llm_ms > 0 else int((time.perf_counter() - started) * 1000)
        )
        status = STATUS_STOPPED if (stopped or client_gone) else (
            STATUS_FAILED if run_info.get("error_stage") else STATUS_COMPLETED
        )
        meta = {
            "mode": "agent",
            "trace": trace or [],
            "pipeline_steps": [
                {
                    "stage": str(s.get("tool") or "unknown"),
                    "status": str(s.get("status") or "ok"),
                    "ms": s.get("elapsed_ms"),
                    "meta": {
                        "round": s.get("round"),
                        "args": s.get("args_summary"),
                        "result_count": s.get("result_count"),
                        "preview": str(s.get("result_preview") or "")[:240],
                    },
                }
                for s in agent_steps
            ],
            "stopped_reason": (
                "stopped" if stopped else (result.stopped_reason if result else "error")
            ),
            "total_ms": run_info["generate_ms"],
        }
        if usage:
            meta["tokens"] = dict(usage)
        if result is not None:
            # 批次5 观测三件套：轮数 / 停止原因 / token（循环收走的工具一并留痕）
            meta["rounds_used"] = result.rounds_used
            if result.disabled_tools:
                meta["disabled_tools"] = result.disabled_tools
            # 回合台账（P0-1）：实际执行次数 / 被拒次数 / 触发过的收工具原因。
            # 「继续」时据此告诉模型哪些已经搜过（P2 消费），观测页也可展示。
            if result.turn_state:
                meta["turn_state"] = result.turn_state
        # 正常完成 = 未被停止/未断连且循环产出了最终结论；只有未正常完成的轮才需要存档
        finished_normally = (
            not stopped
            and not client_gone
            and result is not None
            and bool((result.final_text or "").strip())
            and getattr(result, "stopped_reason", None) != "disconnected"
        )
        if progress_summary and not finished_normally:
            # 断点续跑：未正常产出结论（停止/断线/模型失败）但已有成果时的进度存档；
            # 正常完成的轮次结论就在正文里，不存档也不注入。
            meta["progress_summary"] = progress_summary
        if artifacts:
            meta["artifacts"] = artifacts
        message = await _persist_agent_message(
            conversation_id=conversation_id,
            text=final_text,
            request_id=effective_request_id,
            meta=meta,
            citations=citations,
        )
        # 会话收尾：记忆卡有更新则合并进跨会话画像（幂等、失败静默）
        try:
            await maybe_merge_profile(current_user.id, conversation_id)
        except Exception:
            logger.warning("对话画像合并钩子失败", exc_info=True)
        # 先落库再下发最终答案：用户中途离开页面时消息不会丢，重进历史可回看
        # （此前先 yield 后落库，客户端断开会让整段结果消失——用户实测 PPT 场景）。
        # 流式已在循环中实时下发；这里只补发后处理新增的尾部（如产物下载链接）。
        # 非流式路径（未产生 token）保留原分片下发，兼容降级场景。
        if streamed_text:
            if final_text.startswith(streamed_text):
                tail = final_text[len(streamed_text):]
                if tail:
                    yield f"data: {json.dumps(tail, ensure_ascii=False)}\n\n"
        else:
            for i in range(0, len(final_text), 24):
                yield f"data: {json.dumps(final_text[i:i + 24], ensure_ascii=False)}\n\n"
        if citations:
            yield f"data: [CITATIONS] {json.dumps(citations, ensure_ascii=False)}\n\n"
        if artifacts:
            yield f"data: [ARTIFACTS] {json.dumps(artifacts, ensure_ascii=False)}\n\n"
        yield (
            "data: [MSG_ID] "
            f"{json.dumps({'message_id': str(message.id)}, ensure_ascii=False)}\n\n"
        )
        if recorder is not None and recorder.collect():
            yield "data: [STEPS] " + json.dumps(
                {
                    "total_ms": int((time.perf_counter() - started) * 1000),
                    "steps": recorder.collect(),
                },
                ensure_ascii=False,
            ) + "\n\n"
        run_payload = await _complete_despite_cancellation(
            _finalize_qa_run(run_info, status)
        )
        yield f"data: [RUN] {json.dumps(run_payload, ensure_ascii=False)}\n\n"
        yield "data: [DONE]\n\n"
    except asyncio.CancelledError:
        # 断连/停止：已完成的轨迹同步进时间线后传播取消
        if loop_task is not None and not loop_task.done():
            loop_task.cancel()
        # 断线兜底：正常收尾不会执行，这里把已流出的正文、工具步骤与引用补落库，
        # 并把观测标成停止；用 _complete_despite_cancellation 保证取消后仍能写完。
        try:
            await _complete_despite_cancellation(
                _persist_aborted_agent_turn(
                    conversation_id=conversation_id,
                    request_id=effective_request_id,
                    text="".join(streamed_parts),
                    steps=partial_result.steps,
                    citations=_agent_citations_from_tool_results(
                        partial_result.tool_results
                    ),
                    trace=trace,
                    started=started,
                    run_info=run_info,
                    recorder=recorder,
                    tool_results=partial_result.tool_results,
                )
            )
        except asyncio.CancelledError:
            pass  # 落库已完成，继续走下面的 raise 传播取消
        except Exception:  # noqa: BLE001 —— 兜底落库失败不能掩盖取消
            logger.warning("断线兜底落库失败", exc_info=True)
        raise
    finally:
        if loop_task is not None and not loop_task.done():
            loop_task.cancel()
        # 展开过的工具写回会话缓存：下一条消息直接可见，不必重新 load_tools
        if ctx is not None and ctx.dynamic_tools:
            try:
                await tool_cache_service.add_loaded(
                    current_user.id, conversation_id, ctx.dynamic_tools
                )
            except Exception:
                logger.warning("工具加载缓存写入失败", exc_info=True)




async def _qa_event_stream(
    *,
    request: Request,
    conversation_id: UUID,
    query: str,
    current_user: User,
    document_ids: list[UUID] | None,
    include_web: bool,
    rewrite_query: bool,
    effective_request_id: str,
    skip_user_message: bool,
    stop_signal: StopSignal,
    mode: str = "chat",
    trace_enabled: bool = False,
    skill: str | None = None,
    regenerate: bool = False,
    confirm_gate: bool = True,
    paper_limit: int | None = None,
    deep_range: str | None = None,
    deep_top_venues: bool | None = None,
    deep_screen_mode: str | None = None,
) -> AsyncGenerator[str, None]:
    """问答 SSE 入口：本层只负责可观测（阶段耗时落库），编排在 inner。

    包一层而不是把 recorder 塞进原函数，是为了让早退分支（澄清、推荐、
    检索失败）和断连取消都走同一个 finally——漏掉任何一条路，
    观测数据就会有缺口，而这正是本轮要修的问题。
    """
    recorder = PipelineRecorder(
        user_id=current_user.id,
        # 深度研究/智能体是独立任务形态，不能记成"问答"——否则观测页会出现
        # 「问答 · 完成 · 0 步」的幽灵记录（耗时却是整段研究的）。
        kind={
            "deep": "deep_search",
            "agent": "agent",
        }.get(mode, "qa"),
        input_summary=query,
    )
    try:
        async for chunk in _qa_event_stream_inner(
            request=request,
            confirm_gate=confirm_gate,
            conversation_id=conversation_id,
            query=query,
            current_user=current_user,
            document_ids=document_ids,
            include_web=include_web,
            rewrite_query=rewrite_query,
            effective_request_id=effective_request_id,
            skip_user_message=skip_user_message,
            stop_signal=stop_signal,
            mode=mode,
            trace_enabled=trace_enabled,
            recorder=recorder,
            regenerate=regenerate,
            paper_limit=paper_limit,
            deep_range=deep_range,
            deep_top_venues=deep_top_venues,
            deep_screen_mode=deep_screen_mode,
        ):
            yield chunk
    finally:
        if stop_signal is not None and stop_signal.is_set():
            recorder.mark_stopped()
        # 客户端断连会取消本生成器，落库要屏蔽取消，否则观测数据随连接一起丢
        await _complete_despite_cancellation(recorder.finish())
        # P0-3：统一清理停止信号。Agent 分支此前从不 unregister，内存表随请求泄漏；
        # unregister 幂等，快速问答分支里既有的显式调用不受影响。
        try:
            await _complete_despite_cancellation(
                stop_signal_service.unregister(effective_request_id)
            )
        except Exception:
            logger.warning("停止信号清理失败 request_id=%s", effective_request_id)
        # 会话收尾：本次记忆卡有更新则合并进跨会话画像（幂等、失败静默）
        try:
            await _complete_despite_cancellation(
                maybe_merge_profile(current_user.id, conversation_id)
            )
        except Exception:
            logger.warning("对话画像合并钩子失败", exc_info=True)


_IMAGE_FILE_TYPES = frozenset({"png", "jpg", "jpeg", "gif", "webp", "bmp"})


async def _attachments_are_images(
    user_id: UUID, document_ids: list[UUID] | None
) -> bool:
    """本轮附件是否全是图片：图片走轻工具看图，不能当论文全文去解析。"""
    if not document_ids:
        return False
    from app.models.document import Document

    async with AsyncSessionLocal() as db:
        rows = (
            (
                await db.execute(
                    select(Document.file_type).where(
                        Document.id.in_(document_ids),
                        Document.user_id == user_id,
                    )
                )
            )
            .scalars()
            .all()
        )
    types = {str(value or "").lower().lstrip(".") for value in rows if value}
    return bool(types) and types <= _IMAGE_FILE_TYPES


async def _qa_event_stream_inner(
    *,
    request: Request,
    conversation_id: UUID,
    query: str,
    current_user: User,
    document_ids: list[UUID] | None,
    include_web: bool,
    rewrite_query: bool,
    effective_request_id: str,
    skip_user_message: bool,
    stop_signal: StopSignal,
    mode: str = "chat",
    trace_enabled: bool = False,
    skill: str | None = None,
    recorder: PipelineRecorder,
    regenerate: bool = False,
    confirm_gate: bool = True,
    paper_limit: int | None = None,
    deep_range: str | None = None,
    deep_top_venues: bool | None = None,
    deep_screen_mode: str | None = None,
) -> AsyncGenerator[str, None]:
    """问答统一 SSE 编排：分析 → 检索 → 生成 → 落库（全系统唯一流水线）。

    会话式问答与旧 /chat/stream 两端点的全部差异（会话是否新建、有无历史）
    都在参数里，执行逻辑只有这一份，避免双流水线分叉。
    """
    # 模式分派统一走预设注册表（P2）：qa 继续下面的问答流水线，
    # agent 进智能体循环，pipeline 走独立研究管线
    preset = get_mode_preset(mode)

    # 重新生成：先把上一条回答标记为已废弃（保留记录做审计，读取接口不再返回），
    # 再走正常生成；前端同时传 skip_user_message=true，避免用户提问落两条。
    if regenerate:
        try:
            async with AsyncSessionLocal() as regen_db:
                await supersede_last_assistant_message(
                    regen_db, conversation_id, current_user.id
                )
        except Exception:
            logger.warning("重新生成：标记旧回答失败", exc_info=True)

    # 深度研究（pipeline）：一次规划 + 并行检索 + 流式撰写（独立于快速问答
    # 流水线，跳过意图分类；研究任务不做推荐/澄清分支）
    if preset.kind == KIND_PIPELINE:
        async for chunk in _deep_research_event_stream(
            conversation_id=conversation_id,
            query=query,
            current_user=current_user,
            effective_request_id=effective_request_id,
            skip_user_message=skip_user_message,
            stop_signal=stop_signal,
            recorder=recorder,
            paper_limit=paper_limit,
            deep_range=deep_range,
            deep_top_venues=deep_top_venues,
            deep_screen_mode=deep_screen_mode,
        ):
            yield chunk
        return

    # 智能体模式（PLAN 模块 C）：agent_loop 自主决策调工具，每步工具调用
    # 经 SSE 实时下发；与 deep 分支同构（复用会话/落库/停止/观测骨架）
    if preset.kind == KIND_AGENT:
        async for chunk in _agent_event_stream(
                confirm_gate=confirm_gate,
            conversation_id=conversation_id,
            query=query,
            current_user=current_user,
            effective_request_id=effective_request_id,
            skip_user_message=skip_user_message,
            stop_signal=stop_signal,
            request=request,
            recorder=recorder,
            trace_enabled=trace_enabled,
            skill=skill,
            preset=preset,
            document_ids=document_ids,
        ):
            yield chunk
        return

    # 统一链路事件：快速问答模式的执行轨迹（意图 → 检索 → 生成），
    # 启用 trace 时实时下发，并随助手消息持久化供历史回看。
    trace: list[dict[str, Any]] = []
    # 问答观测：贯穿检索→生成→落库的运行记录字段
    run_info = await _new_qa_run_info(
        effective_request_id, conversation_id, query, include_web, current_user
    )
    # 观测：生成/校验/落库三段的时间在下层写进 run_info，结束时统一转成步骤
    recorder.attach_run_info(run_info)
    async with AsyncSessionLocal() as db:
        conversation = await get_conversation(db, conversation_id, current_user.id)
        if conversation is None:
            run_info["error_stage"] = "conversation"
            yield "data: [ERROR] 会话不存在\n\n"
            yield "data: [DONE]\n\n"
            return

        # 保存用户提问（重试时跳过，避免重复保存）
        if not skip_user_message:
            attachments = await _build_message_attachments(db, document_ids, current_user.id)
            await add_message(db, conversation_id, "user", query, attachments=attachments)

        # 获取历史消息（不含刚保存的当前问题）→ 记忆卡装配（落库/增量压缩/预算截断）
        history = await get_messages(db, conversation_id, current_user.id)
        previous_messages = await assemble_previous_messages(
            conversation_id,
            [
                {"id": msg.id, "role": msg.role, "content": msg.content}
                for msg in history[:-1]
            ],
        )
        # 上下文用量显示（2026-11-16 用户需求）：估算发给模型的历史 token。
        # 中文约 1.6 字符/token；含 system 消息说明历史已被记忆卡压缩。
        _hist_chars = sum(len(str(m.get("content") or "")) for m in previous_messages)
        _has_card = any(str(m.get("role")) == "system" for m in previous_messages)
        _hist_tokens = _hist_chars / 1.6
        _hist_disp = (
            f"{_hist_tokens / 1000:.1f}k" if _hist_tokens >= 1000 else f"{int(_hist_tokens)}"
        )
        run_info["context_note"] = (
            f"≈{_hist_disp} token（历史{'·已压缩' if _has_card else '·原文'}，检索另计）"
        )

        # 工作流自然语言触发：命中则直接转工作模式执行（斜杠命令同路径）
        _wf = match_workflow(query)
        if _wf is not None:
            async for chunk in _agent_event_stream(
                confirm_gate=confirm_gate,
                conversation_id=conversation_id,
                query=query,
                current_user=current_user,
                effective_request_id=effective_request_id,
                skip_user_message=True,
                stop_signal=stop_signal,
                request=request,
                recorder=recorder,
                trace_enabled=trace_enabled,
                skill=skill,
                intro_detail=f"已识别「{_wf.name}」工作流，使用工作模式执行",
                document_ids=document_ids,
            ):
                yield chunk
            return

        # DAG 工作流/多智能体（F3 桥接）：触发词命中同样转工作模式执行
        _flow = match_flow(query) if _wf is None else None
        if _flow is not None:
            async for chunk in _agent_event_stream(
                confirm_gate=confirm_gate,
                conversation_id=conversation_id,
                query=query,
                current_user=current_user,
                effective_request_id=effective_request_id,
                skip_user_message=True,
                stop_signal=stop_signal,
                request=request,
                recorder=recorder,
                trace_enabled=trace_enabled,
                skill=skill,
                intro_detail=f"已识别「{_flow.definition.name}」流程，使用工作模式执行",
                document_ids=document_ids,
            ):
                yield chunk
            return

        # 斜杠技能：快速问答模式下选定的 /技能 也要生效。技能=打磨过的方法论，
        # 与工作流同路转工作模式执行（用户消息已落库，skip_user_message=True）。
        # 此前 skill 参数在这里被静默忽略，选了技能也只会得到普通 RAG 回答。
        if skill:
            from app.services.skill_registry import get_skill_registry

            _skill_registry = get_skill_registry()
            _resolved_skill = _skill_registry.resolve_alias(skill) or skill
            if any(c["name"] == _resolved_skill for c in _skill_registry.catalog()):
                async for chunk in _agent_event_stream(
                confirm_gate=confirm_gate,
                    conversation_id=conversation_id,
                    query=query,
                    current_user=current_user,
                    effective_request_id=effective_request_id,
                    skip_user_message=True,
                    stop_signal=stop_signal,
                    request=request,
                    recorder=recorder,
                    trace_enabled=trace_enabled,
                    skill=skill,
                    intro_detail=f"已加载技能 {skill}，使用工作模式执行",
                    document_ids=document_ids,
                ):
                    yield chunk
                return

        # 投机 embedding：与意图分析（灰色地带最长 5s）并行。先对原始问题起任务，
        # 分析后的检索 query 与其不一致时（LLM 解析了指代）取消重嵌。
        embed_started = time.perf_counter()
        embed_task = asyncio.ensure_future(embed_texts([query]))

        def _consume_embed_failure(task: asyncio.Future) -> None:
            # 取消后不再消费结果；异常被取走避免 "never retrieved" 告警
            if not task.cancelled():
                task.exception()

        embed_task.add_done_callback(_consume_embed_failure)

        # 实时进度：灰区问题要付 10 秒 LLM 分析（实测），开始前必须先给反馈，
        # 否则用户在整段分析期间看不到任何动静（PLAN §10-7 的体感修复）。
        intent_running_trace = _trace_event(
            trace,
            {
                "phase": "intent",
                "step": "intent",
                "status": "running",
                "detail": "正在理解问题…",
            },
            trace_enabled,
        )
        if intent_running_trace:
            yield intent_running_trace
        intent_started = time.perf_counter()
        query_analysis, plan = await analyze_query(
            query,
            include_web=include_web,
            document_ids=document_ids,
            previous_messages=previous_messages,
        )
        intent = retrieval_plan_to_intent_decision(plan)
        # 观测：意图段耗时 + 走规则还是 LLM（阶段 2 的缓存 key 改造要看这个比例）
        intent_meta = {
            "route": getattr(plan, "analysis_route", "unknown"),
            "category": intent.category,
            "answer_mode": intent.answer_mode,
            "question_type": plan.question_type,
        }
        if plan.retrieval_query and plan.retrieval_query != query:
            intent_meta["retrieval_query"] = plan.retrieval_query[:80]
        record(recorder.steps, "intent", (time.perf_counter() - intent_started) * 1000, **intent_meta)

        # 路由审计：记录对话行为、任务类型和策略判定，便于持续收集
        # "other/澄清" 样本，而不是靠事后猜为什么走错。
        logger.info(
            "问答路由 act=%s type=%s category=%s reason=%s query=%s",
            plan.dialogue_act,
            plan.question_type,
            intent.category,
            plan.reason,
            query[:60],
        )
        run_info["intent_category"] = intent.category
        run_info["answer_mode"] = intent.answer_mode
        # 链路事件：意图识别结果（问题类型 / 回答模式 / 检索策略）
        intent_trace = _trace_event(
            trace,
            {
                "phase": "intent",
                "step": "intent",
                "status": "ok",
                "detail": (
                    f"意图：{intent.category} · 回答模式：{intent.answer_mode}"
                ),
                "meta": {
                    "category": intent.category,
                    "answer_mode": intent.answer_mode,
                    "question_type": plan.question_type,
                    "use_local_docs": plan.use_local_docs,
                    "use_academic_search": plan.use_academic_search,
                    "use_wiki": plan.use_wiki,
                    "use_full_document": plan.use_full_document,
                    "use_general_web": plan.use_general_web,
                    "route": getattr(plan, "route", "rag"),
                },
            },
            trace_enabled,
        )
        if intent_trace:
            yield intent_trace

        needs_query_vectors = not plan.use_full_document and (
            plan.use_local_docs or plan.use_academic_search
        )
        if not needs_query_vectors:
            embed_task.cancel()

        # 贴链接/发图片是明确的轻工具动作：不能因为"未绑定文献、需要全文"被
        # 澄清分支拦下（1C2）。先判定，澄清分支跳过它们，后续直接进轻工具通道。
        effective_document_ids = document_ids or conversation.document_ids or None
        image_attachments = await _attachments_are_images(
            current_user.id, effective_document_ids
        )
        url_in_query = query_has_url(query)
        quick_tools_candidate = (
            settings.quick_tools_enabled
            and (
                image_attachments
                or url_in_query
                or getattr(plan, "route", "rag") == "quick_tools"
                or (needs_quick_tools(query) and not plan.use_full_document)
            )
        )

        # 策略层判定指代不明：先向用户澄清，不强行回答或空检索
        if plan.needs_clarification and not quick_tools_candidate:
            embed_task.cancel()
            clarification_text = (
                query_analysis.clarification_question
                or "你的问题指代不明确，请先说明具体文献、方法或对比对象，我再继续回答。"
            )
            # 澄清话术落库为助手消息，刷新会话后历史不丢
            try:
                async with AsyncSessionLocal() as _clarify_db:
                    await add_message(
                        _clarify_db,
                        conversation_id,
                        "assistant",
                        f"> 🤔 **需要澄清**：{clarification_text}",
                        request_id=effective_request_id,
                        meta={"mode": "chat", "trace": trace or []},
                    )
            except Exception:
                logger.exception("保存澄清消息失败")
            yield "data: [CLARIFY] " + json.dumps(clarification_text, ensure_ascii=False) + "\n\n"
            run_payload = await _complete_despite_cancellation(
                _finalize_qa_run(run_info, STATUS_COMPLETED)
            )
            yield f"data: [RUN] {json.dumps(run_payload, ensure_ascii=False)}\n\n"
            yield "data: [DONE]\n\n"
            await stop_signal_service.unregister(effective_request_id)
            return

        effective_retrieval_query = plan.retrieval_query or query
        use_knowledge_base = (
            plan.use_local_docs
            or plan.use_academic_search
            or plan.use_general_web
        )

        # 推荐请求统一走主链路推荐分支（含 qa_runs 记录）。
        # 必须同时具备推荐语义：模型偶尔会把"你能帮我做什么"这类能力询问
        # 误判成 recommendation，若直接进推荐分支，外部学术源抖动时会向用户
        # 展示"没有挑出合适的推荐论文"，与用户问题完全无关。
        is_recommendation_turn = (
            plan.dialogue_act == "domain"
            and plan.question_type == "recommendation"
            and (is_recommendation_request(query) or plan.use_academic_search)
        )
        if is_recommendation_turn and not document_ids:
            embed_task.cancel()
            from app.services.recommendation_service import _extract_user_topic

            # 推荐前置条件：必须有明确主题、上文推荐上下文，或用户已设置研究方向。
            # 三者都没有时先澄清，不拿空主题去调用外部学术源。
            explicit_topic = _extract_user_topic(query)
            has_context = _has_recommendation_context(query, previous_messages)
            if not (explicit_topic or has_context or current_user.research_direction):
                clarify_text = (
                    "你想让我推荐哪个方向的论文？可以直接说具体主题，"
                    "例如“小目标检测”；也可以在个人资料里设置研究方向后说“按我的方向推荐”。"
                )
                await add_message(
                    db,
                    conversation_id,
                    "assistant",
                    f"> 🤔 **需要澄清**：{clarify_text}",
                    request_id=effective_request_id,
                )
                run_payload = await _complete_despite_cancellation(
                    _finalize_qa_run(run_info, STATUS_COMPLETED)
                )
                yield "data: [CLARIFY] " + json.dumps(clarify_text, ensure_ascii=False) + "\n\n"
                yield f"data: [RUN] {json.dumps(run_payload, ensure_ascii=False)}\n\n"
                yield "data: [DONE]\n\n"
                await stop_signal_service.unregister(effective_request_id)
                return

            prefer_recent = is_recent_request(query)
            if settings.recommendation_llm_intent_detection_enabled and settings.llm_api_key:
                intent_result = await classify_recommendation_intent(query)
                prefer_recent = intent_result["intent"] == "recommend_recent"
            yield "data: [STATUS] 正在挑选推荐论文...\n\n"
            # 实时轨迹（2026-11-14 用户反馈）：推荐检索最长实测 20s+，此前
            # 全程只有一行 [STATUS]，界面停在意图行像卡死——补一条 running
            # 轨迹行，筛选完成后原地更新为 ok 并带上漏斗数据
            rec_trace_running = _trace_event(
                trace,
                {
                    "phase": "recommendation",
                    "step": "recommend",
                    "status": "running",
                    "detail": "正在检索并筛选推荐论文…",
                },
                trace_enabled,
            )
            if rec_trace_running:
                yield rec_trace_running
            # 追问式推荐（"还是这句话，很难推荐文章"）：优先用原子分析结合历史
            # 解析出的主题作 hint，否则关键词提取只能拿到"推荐/文章"这类废词。
            recommendation_hint = (
                plan.retrieval_query
                if plan.retrieval_query and plan.retrieval_query != query
                else _build_contextual_recommendation_hint(query, previous_messages)
            )
            # 显式主题才强制刷新外部检索；泛化请求优先服务方向缓存，
            # 避免外部源抖动时把方向默认推荐也打空。
            recommendation_stats: dict[str, Any] = {}
            # 2026-11-15 用户拍板：推荐默认只看中科院一二区；用户说"放宽"
            # 等关键词时本次放开，避免严格后直接空手而归。
            q1q2_only = not _is_q1q2_relax_request(query)
            recommendations = await get_recommended_papers(
                db,
                current_user.id,
                research_direction=current_user.research_direction,
                user_hint=recommendation_hint,
                limit=5,
                strict=False,
                prefer_recent=prefer_recent,
                q1q2_only=q1q2_only,
                refresh=bool(explicit_topic or has_context),
                stats=recommendation_stats,
            )
            # 推荐筛选完成：轨迹行原地收尾，展开可见各漏斗阶段流失数
            # 注意：服务把漏斗字段直接写进 stats（stats 即 funnel），
            # 早期误读 stats["funnel"] 导致轨迹数字恒为 0（2026-11-15 修）
            rec_funnel = recommendation_stats
            rec_trace_ok = _trace_event(
                trace,
                {
                    "phase": "recommendation",
                    "step": "recommend",
                    "status": "ok",
                    "detail": (
                        f"推荐筛选完成：候选 {rec_funnel.get('search_results', 0)} 篇"
                        f" → 入选 {len(recommendations)} 篇"
                    ),
                    "meta": {
                        "funnel": rec_funnel,
                        "selected": len(recommendations),
                        "empty_reason": recommendation_stats.get("empty_reason"),
                    },
                },
                trace_enabled,
            )
            if rec_trace_ok:
                yield rec_trace_ok
            run_payload = await _complete_despite_cancellation(
                _finalize_qa_run(run_info, STATUS_COMPLETED)
            )
            yield f"data: [RUN] {json.dumps(run_payload, ensure_ascii=False)}\n\n"
            async for chunk in _stream_recommendations_for_conversation(
                conversation_id,
                query,
                current_user,
                recommendations,
                prefer_recent=prefer_recent,
                empty_reason=recommendation_stats.get("empty_reason"),
                trace=trace,
            ):
                yield chunk
            await stop_signal_service.unregister(effective_request_id)
            return

        local_items: list[Any] = []
        web_papers: list[dict[str, Any]] = []
        general_web_results: list[dict[str, Any]] = []
        deep_reading_context: str | None = None
        doc_title: str | None = None

        # 快速问答的轻工具通道（2026-11-18 用户拍板）：动作类小需求
        # （导出引用/存笔记/读全文/列文献/读链接/看图）在快速问答里直接做掉，
        # 不切模式、不弹确认；预算与轮次都很小，避免把秒级问答拖成工作模式。
        if quick_tools_candidate:
            embed_task.cancel()
            logger.info(
                "quick tools branch user=%s query=%s url=%s image=%s",
                current_user.id,
                query[:60],
                url_in_query,
                image_attachments,
            )
            async for chunk in _agent_event_stream(
                confirm_gate=confirm_gate,
                conversation_id=conversation_id,
                query=query,
                current_user=current_user,
                effective_request_id=effective_request_id,
                skip_user_message=True,  # 用户消息已在问答分支保存
                stop_signal=stop_signal,
                request=request,
                recorder=recorder,
                trace_enabled=trace_enabled,
                intro_detail=(
                    "快速处理中（轻工具：导出引用 / 笔记 / 全文 / 列表 / 读链接 / 看图）"
                ),
                preset=get_mode_preset("chat_tools"),
                document_ids=effective_document_ids,
            ):
                yield chunk
            return

        # 升级建议（不自动切换）：命中开放式/跨文献信号时只下发提示帧，
        # 由前端弹按钮、用户决定是否切到工作模式（带同一会话上下文继续）。
        if settings.agent_escalate_suggest_enabled and not plan.use_full_document:
            should_escalate, escalate_signals = should_escalate_to_agent(
                query=query, plan=plan, document_ids=effective_document_ids
            )
            # 2D：意图模型判定"需要多步规划"时也发建议（正则信号作为补充）
            if not should_escalate and getattr(plan, "route", "rag") == "suggest_agent":
                should_escalate = True
                escalate_signals = ["intent_route"]
            if should_escalate:
                signal_labels = "、".join(
                    _ESCALATION_SIGNAL_LABELS.get(s, s) for s in escalate_signals
                )
                record(
                    recorder.steps,
                    "escalation_suggest",
                    0,
                    signals=",".join(escalate_signals),
                    auto_switch=False,
                )
                suggest_payload = json.dumps(
                    {"signals": escalate_signals, "reason": signal_labels},
                    ensure_ascii=False,
                )
                yield "data: [SUGGEST] " + suggest_payload + '\n\n'

        if plan.use_full_document:
            # 精读：绕过向量检索，直接重解析原文件取完整全文
            yield "data: [STATUS] 正在读取文献全文...\n\n"
            deep_reading_context, doc_title = await retrieve_full_document(
                db, effective_document_ids or [], current_user.id
            )
            full_doc_trace = _trace_event(
                trace,
                {
                    "phase": "retrieval",
                    "step": "full_document",
                    "status": "ok" if deep_reading_context else "failed",
                    "detail": (
                        f"精读：已读取《{doc_title}》全文"
                        if deep_reading_context
                        else "精读：未能读取全文，将按常规方式回答"
                    ),
                    "meta": {
                        "document_ids": [
                            str(doc_id) for doc_id in (effective_document_ids or [])
                        ],
                        "chars": len(deep_reading_context or ""),
                    },
                },
                trace_enabled,
            )
            if full_doc_trace:
                yield full_doc_trace
            yield "data: [STATUS] 正在生成精读分析...\n\n"
        elif plan.use_local_docs or plan.use_academic_search:
            try:
                # 实时进度：检索段实测 11.5s（含未命中缓存的学术抓取），
                # 先发 running 让上方进度框马上出现"正在检索"这一行，
                # 随后的 [STATUS] 才会更新到这一行而不是上一步
                retrieval_running_trace = _trace_event(
                    trace,
                    {
                        "phase": "retrieval",
                        "step": "retrieval",
                        "status": "running",
                        "detail": (
                            "正在检索本地文献与联网论文…"
                            if plan.use_academic_search
                            else "正在检索本地文献…"
                        ),
                    },
                    trace_enabled,
                )
                if retrieval_running_trace:
                    yield retrieval_running_trace
                if plan.use_academic_search:
                    yield "data: [STATUS] 正在检索本地文档与相关论文...\n\n"
                else:
                    yield "data: [STATUS] 正在检索本地文档...\n\n"
                retrieve_start = time.perf_counter()
                # 问题类型驱动检索参数：实验数字类问题放宽单篇片段上限，
                # 让含指标数值的实验章节片段进入上下文（golden_seed 实测
                # chunk_recall 0.36→0.50、MRR 0.79→0.88）；其余类型维持保守值，
                # 避免 Wiki/概念页被挤出。
                type_max_chunks = 8 if plan.question_type == "experiment_detail" else 3
                # 检索 query 与投机 embedding 文本不一致（LLM 解析了指代）时重嵌
                if effective_retrieval_query != query:
                    embed_task.cancel()
                    embed_started = time.perf_counter()
                    embed_task = asyncio.ensure_future(
                        embed_texts([effective_retrieval_query])
                    )
                    embed_task.add_done_callback(_consume_embed_failure)
                try:
                    query_vectors = await embed_task
                except Exception:
                    # embedding 故障不再致命：传 None 交给检索层统一降级为
                    # 关键词模式（降级状态经 retrieval_status 带出，见下）
                    logger.warning(
                        "投机 embedding 失败，检索将降级为关键词模式: query=%s",
                        effective_retrieval_query[:60],
                    )
                    query_vectors = None
                # 观测：embedding 与意图分析并行，耗时从任务创建算起才对得上墙钟
                record(
                    recorder.steps,
                    "embed",
                    (time.perf_counter() - embed_started) * 1000,
                    degraded=query_vectors is None,
                    parallel_with_intent=True,
                )
                retrieval_status: dict[str, Any] = {}
                local_items, web_papers = await retrieve_context(
                    db,
                    effective_retrieval_query,
                    user_id=current_user.id,
                    research_direction=current_user.research_direction,
                    document_ids=effective_document_ids,
                    include_web=plan.use_academic_search,
                    include_wiki=plan.use_wiki,
                    max_chunks_per_doc=type_max_chunks,
                    rewrite_query=rewrite_query,
                    stop_signal=stop_signal,
                    query_vectors=query_vectors,
                    retrieval_status=retrieval_status,
                )
                run_info["retrieve_ms"] = int((time.perf_counter() - retrieve_start) * 1000)
                # 观测：检索段（含本地向量 + 学术源并行抓取），源级耗时在
                # source_statuses[].elapsed_ms 里，这里只记整段
                # 观测：检索段（本地向量 + 学术源并行抓取）。chunks/wiki 分开记，
                # 附命中标题供前端展开查看（count_local_items 返回 (chunks, wiki) 元组）
                ret_chunks, ret_wiki = count_local_items(local_items)
                record(
                    recorder.steps,
                    "retrieve",
                    run_info["retrieve_ms"],
                    chunks=ret_chunks,
                    wiki=ret_wiki,
                    web_papers=len(web_papers),
                    academic=bool(plan.use_academic_search),
                    titles=build_context_titles(local_items, web_papers, [])[:5],
                )
                degraded_reasons: list[str] = []
                if retrieval_status.get("embedding_degraded"):
                    degraded_reasons.append("embedding")
                if retrieval_status.get("rerank_degraded"):
                    degraded_reasons.append("rerank")
                if degraded_reasons:
                    # 降级对用户可见（按来源选择说明）并写入观测记录。
                    # rerank_degraded 由精排服务在失败/冷却时置位（P0-1）。
                    run_info["retrieval_degraded"] = True
                    run_info["degraded_reasons"] = degraded_reasons
            except Exception:
                yield "data: [ERROR] 检索失败，请稍后重试\n\n"
                run_info["error_stage"] = "retrieval"
                run_payload = await _complete_despite_cancellation(
                    _finalize_qa_run(
                        run_info, STATUS_RETRIEVAL_FAILED, error="检索失败，请稍后重试"
                    )
                )
                yield f"data: [RUN] {json.dumps(run_payload, ensure_ascii=False)}\n\n"
                yield "data: [DONE]\n\n"
                await stop_signal_service.unregister(effective_request_id)
                return
            # 联网触发阈值（PLAN 3.2）：策略层只开了本地检索、但本地证据
            # top1 相关性低于阈值时，自动补一轮学术联网检索。默认关闭
            # （RAG_WEB_TRIGGER_SCORE=0），阈值待实测分数分布后由用户定。
            if (
                settings.rag_web_trigger_score > 0
                and include_web
                and plan.use_local_docs
                and not plan.use_academic_search
                and not plan.use_full_document
            ):
                trigger_started = time.perf_counter()
                top1 = top_text_relevance(
                    [getattr(c, "content", "") for c in local_items], effective_retrieval_query
                )
                if top1 < settings.rag_web_trigger_score:
                    yield "data: [STATUS] 本地证据不足，正在联网补充检索...\n\n"
                    try:
                        trigger_storage_state = await load_storage_state(
                            db, user_id=current_user.id, source=SOURCE_XMOL
                        )
                    except Exception:
                        trigger_storage_state = None
                    web_papers = web_papers + await _retrieve_academic(
                        effective_retrieval_query,
                        limit=3,
                        research_direction=current_user.research_direction,
                        storage_state=trigger_storage_state,
                        user_id=current_user.id,
                        # 自动补检只是兜底，不访问用户本人的 X-MOL 浏览器账号
                        browser_source=None,
                    )
                    record(
                        recorder.steps,
                        "web_trigger",
                        (time.perf_counter() - trigger_started) * 1000,
                        status="degraded",
                        top1_score=top1,
                        threshold=settings.rag_web_trigger_score,
                        added_papers=len(web_papers),
                    )
                    trigger_trace = _trace_event(
                        trace,
                        {
                            "phase": "retrieval",
                            "step": "web_trigger",
                            "status": "ok",
                            "detail": f"本地证据不足（top1={top1} < {settings.rag_web_trigger_score}），已自动联网补充",
                            "meta": {"top1": top1, "threshold": settings.rag_web_trigger_score},
                        },
                        trace_enabled,
                    )
                    if trigger_trace:
                        yield trigger_trace
                    _fill_retrieval_stats(
                        run_info,
                        local_items,
                        web_papers,
                        general_web_results,
                        use_knowledge_base=use_knowledge_base,
                        deep_reading_context=deep_reading_context,
                    )
        else:
            embed_task.cancel()
        if plan.use_general_web:
            yield "data: [STATUS] 正在联网检索资料...\n\n"
            general_web_started = time.perf_counter()
            general_web_results = await retrieve_general_web_results(
                effective_retrieval_query, limit=3
            )
            record(
                recorder.steps,
                "general_web",
                (time.perf_counter() - general_web_started) * 1000,
                results=len(general_web_results),
            )
        if use_knowledge_base and not plan.use_full_document:
            yield "data: [STATUS] 正在生成回答...\n\n"
        # show_citations 由策略计划决定；联网网页检索到结果时始终展示来源
        show_citations = plan.show_citations or bool(general_web_results)
        _fill_retrieval_stats(
            run_info,
            local_items,
            web_papers,
            general_web_results,
            use_knowledge_base=use_knowledge_base,
            deep_reading_context=deep_reading_context,
        )
        # 统一链路事件：检索结果概览（含各通道命中数与降级状态）。
        # 命中标题随 meta 下发，供前端轨迹展开查看（2026-11-14 用户反馈）；
        # 在 web_trigger 补检之后计算，联网补充的论文也能进标题列表
        retrieval_title_preview = build_context_titles(local_items, web_papers, [])[:5]
        retrieval_trace = _trace_event(
            trace,
            {
                "phase": "retrieval",
                "step": "retrieval",
                "status": "degraded" if run_info.get("retrieval_degraded") else "ok",
                "detail": (
                    f"检索完成：本地 {run_info.get('chunks_count', 0)} 块 · "
                    f"Wiki {run_info.get('wiki_count', 0)} 页 · "
                    f"联网论文 {run_info.get('web_papers_count', 0)} 篇 · "
                    f"网页 {run_info.get('general_web_count', 0)} 条"
                ),
                "meta": {
                    "chunks_count": run_info.get("chunks_count", 0),
                    "wiki_count": run_info.get("wiki_count", 0),
                    "web_papers_count": run_info.get("web_papers_count", 0),
                    "general_web_count": run_info.get("general_web_count", 0),
                    "retrieve_ms": run_info.get("retrieve_ms"),
                    "embedding_degraded": bool(run_info.get("retrieval_degraded")),
                    "titles": retrieval_title_preview,
                },
            },
            trace_enabled,
        )
        if retrieval_trace:
            yield retrieval_trace
        # 证据准入闸门（PLAN 3.1）：证据全为 metadata 级（只有题录、无摘要正文）时
        # 不硬答，明说只找到候选文献。宁可不回答，也不在没有依据的情况下编造。
        if (
            use_knowledge_base
            and not plan.use_full_document
            and not deep_reading_context
            and _evidence_all_metadata_only(local_items, web_papers, general_web_results)
        ):
            gate_text = (
                "只找到了候选文献（仅有标题等基本信息，未能获取摘要或正文），"
                "暂时无法给出有依据的回答。建议：\n"
                "- 换一个更具体的问法再试；\n"
                "- 或在文献库上传相关文献后针对它们提问。\n\n"
                "找到的候选文献：\n"
                + "\n".join(
                    f"- {p.get('title', '')}" for p in web_papers[:5] if p.get("title")
                )
            )
            record(
                recorder.steps,
                "evidence_gate",
                0,
                status="degraded",
                metadata_only_papers=len(web_papers),
            )
            gate_trace = _trace_event(
                trace,
                {
                    "phase": "retrieval",
                    "step": "evidence_gate",
                    "status": "degraded",
                    "detail": "证据全为题录级（无摘要/正文），跳过生成，明示不足",
                    "meta": {"candidates": len(web_papers)},
                },
                trace_enabled,
            )
            if gate_trace:
                yield gate_trace
            try:
                async with AsyncSessionLocal() as _gate_db:
                    await add_message(
                        _gate_db,
                        conversation_id,
                        "assistant",
                        gate_text,
                        request_id=effective_request_id,
                        meta={"mode": "chat", "trace": trace or [], "evidence_gate": "metadata_only"},
                    )
            except Exception:
                logger.exception("保存证据不足说明失败")
            run_info["no_context"] = True
            run_payload = await _complete_despite_cancellation(
                _finalize_qa_run(run_info, STATUS_COMPLETED)
            )
            yield f"data: [RUN] {json.dumps(run_payload, ensure_ascii=False)}\n\n"
            yield "data: [DONE]\n\n"
            await stop_signal_service.unregister(effective_request_id)
            return
        # 统一链路事件：生成开始（模式与模型对用户可见）
        generation_trace = _trace_event(
            trace,
            {
                "phase": "generation",
                "step": "generation",
                "status": "running",
                "detail": f"生成回答（{intent.answer_mode} · {settings.llm_model}）",
                "meta": {"answer_mode": intent.answer_mode, "model": settings.llm_model},
            },
            trace_enabled,
        )
        if generation_trace:
            yield generation_trace
        # 仅对 knowledge 类且无历史对话的独立问答做缓存；上下文相关问题不缓存
        cache_key: str | None = None
        if (
            settings.qa_cache_enabled
            and intent.category == "knowledge"
            and not previous_messages
        ):
            cache_key = build_qa_cache_key(
                current_user.research_direction, query, web=plan.use_general_web
            )

    # 数据库会话关闭后，开始流式输出
    try:
        yield "data: [START]\n\n"
        # 缓存命中：假流式输出缓存内容，省去一次 LLM 调用
        if cache_key:
            cached = await get_search_cache().get_json(cache_key)
            if cached and cached.get("answer"):
                cached_answer_text: str = cached["answer"]
                for i in range(0, len(cached_answer_text), 8):
                    yield f"data: {json.dumps(cached_answer_text[i:i+8], ensure_ascii=False)}\n\n"
                try:
                    async with AsyncSessionLocal() as _cache_db:
                        await add_message(
                            _cache_db,
                            conversation_id,
                            "assistant",
                            cached_answer_text,
                            request_id=effective_request_id,
                            meta={"mode": "chat", "trace": trace or [], "cache_hit": True},
                        )
                except Exception:
                    logger.exception("保存缓存回答失败")
                run_info["cache_hit"] = True
                run_payload = await _complete_despite_cancellation(
                    _finalize_qa_run(run_info, STATUS_CACHED)
                )
                yield f"data: [RUN] {json.dumps(run_payload, ensure_ascii=False)}\n\n"
                yield "data: [DONE]\n\n"
                return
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
            research_direction=current_user.research_direction,
            doc_title=doc_title,
            show_citations=show_citations,
            cache_key=cache_key,
            run_info=run_info,
            intent_category=intent.category,
            question_type=plan.question_type,
            reasoning_effort=preset.reasoning_effort,
            dialogue_act=getattr(plan, "dialogue_act", None),
            answer_depth=getattr(plan, "answer_depth", None),
            retrieval_notice=(
                _degraded_notice(run_info.get("degraded_reasons"))
                if run_info.get("retrieval_degraded")
                else None
            ),
            trace=trace,
            pipeline_recorder=recorder,
        ):
            yield chunk
    finally:
        # 断连/停止导致的取消不能阻止停止信号清理；屏蔽取消等待清理完成
        await _complete_despite_cancellation(
            stop_signal_service.unregister(effective_request_id)
        )


@router.get("/stream")
async def chat_stream(
    request: Request,
    query: str = Query(..., min_length=1, max_length=2000),
    document_ids: list[UUID] | None = Query(None),
    include_web: bool = Query(True, description="是否启用联网搜索"),
    rewrite_query: bool = Query(False, description="是否启用 RAG 查询改写"),
    request_id: str | None = Query(None, description="前端生成的唯一请求 ID，用于停止生成"),
    skip_user_message: bool = Query(False, description="重试时跳过重复保存用户消息"),
    mode: str = Query("chat", description="问答模式：chat 快速问答 / deep 深度研究 / agent 智能体"),
    trace: bool = Query(False, description="是否下发统一链路事件（新版前端启用）"),
    skill: str | None = Query(None, max_length=60, description="斜杠技能名（/name 菜单选中时携带）"),
    regenerate: bool = Query(False, description="重新生成：把上一条回答标记为已废弃后再生成"),
    confirm_gate: bool = Query(True, description="变更前确认：改你东西的动作（代码/命令/入库/归类）先弹确认条"),
    paper_limit: int | None = Query(None, ge=3, le=20, description="深度研究：精选篇数（旧客户端兼容）"),
    deep_range: str | None = Query(None, description="深度研究：时间范围 2y/5y/all（旧客户端兼容）"),
    deep_top_venues: bool | None = Query(None, description="深度研究：仅顶刊顶会（旧客户端兼容）"),
    deep_screen_mode: str | None = Query(None, description="深度研究：survey/dataset（旧客户端兼容）"),
    current_user: User = Depends(get_current_user),
) -> StreamingResponse:
    """向后兼容的 SSE 流式接口：自动创建新会话并保存问答记录。

    数据库会话仅在创建会话、保存用户消息和检索上下文期间使用，流式生成前已关闭。
    """
    effective_request_id = request_id or str(uuid4())

    # 限流检查：按用户 ID
    await check_stream_rate_limit(request, str(current_user.id))
    await check_daily_chat_quota(
        request, str(current_user.id), is_admin=current_user.role == "admin"
    )

    # 注册停止信号（响应建立前），随后进入统一流水线
    async with AsyncSessionLocal() as db:
        conversation = await create_conversation(
            db,
            current_user.id,
            title=query[:500],
            document_ids=document_ids,
        )
    stop_signal = await stop_signal_service.register(
        effective_request_id, conversation.id, current_user.id
    )
    return _build_sse_response(
        _qa_event_stream(
            request=request,
            conversation_id=conversation.id,
            query=query,
            current_user=current_user,
            document_ids=document_ids,
            include_web=include_web,
            rewrite_query=rewrite_query,
            effective_request_id=effective_request_id,
            skip_user_message=skip_user_message,
            stop_signal=stop_signal,
            mode=mode,
            trace_enabled=trace,
            skill=skill,
            regenerate=regenerate,
            confirm_gate=confirm_gate,
            paper_limit=paper_limit,
            deep_range=deep_range,
            deep_top_venues=deep_top_venues,
            deep_screen_mode=deep_screen_mode,
        ),
        effective_request_id,
    )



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


@router.post("/conversations/{conversation_id}/confirm")
async def confirm_tool_execution(
    request: Request,
    conversation_id: UUID,
    request_id: str = Query(..., description="SSE 连接的 X-Request-Id"),
    seq: int = Query(0, description="待确认工具调用的序号"),
    allow: bool = Query(True, description="true 允许 / false 拒绝"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> Response:
    """用户对智能体重型工具（run_code）的执行确认。"""
    conversation = await get_conversation(db, conversation_id, current_user.id)
    if conversation is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    from app.services.rate_limit_service import check_stop_rate_limit

    await check_stop_rate_limit(request, str(current_user.id))
    service = get_confirm_signal_service()
    resolved = service.resolve(f"{request_id}:{seq}", allow)
    if not resolved:
        # 序号缺失/不一致时兜底：该请求下只有一个待确认项就认它
        resolved = service.resolve_any(request_id, allow) is not None
    if not resolved:
        # 工作流确认节点（F3 桥接）：聊天确认条的 key 映射到引擎的
        # {run_id}:{node_id}，转发 resolve 让后台 run 继续/失败
        flow_target = pop_flow_confirm_target(f"{request_id}:{seq}")
        if flow_target is not None:
            resolved = service.resolve(flow_target, allow)
    if not resolved:
        raise HTTPException(status_code=404, detail="未找到对应的确认请求或已处理")
    logger.info(
        "tool confirm user=%s request_id=%s seq=%d allow=%s",
        current_user.id, request_id, seq, allow,
    )
    return Response(status_code=204)


# 绑定窗口直接打开登录页（2026-11-14 实测：/login 是可用的登录表单页；
# 打开首页要用户自己找入口，远程弹窗里操作步骤多容易失败）
XLOM_LOGIN_URL = "https://www.x-mol.com/login"


@router.post("/webauth/session")
async def create_webauth_session(
    current_user: User = Depends(get_current_user),
) -> dict:
    """创建远程登录会话（X-MOL 绑定，批次 6a-1）：打开登录页，返回会话 ID。"""
    manager = get_remote_login_manager()
    if not manager.allowed(XLOM_LOGIN_URL):
        raise HTTPException(status_code=400, detail="目标站点不在允许列表")
    session = await manager.create(current_user.id, XLOM_LOGIN_URL)
    return {"session_id": session.id, "ttl_s": 300}


@router.get("/webauth/xmol/status")
async def webauth_xmol_status(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    """查询 X-MOL 绑定状态（不返回任何凭证内容）。"""
    return await get_binding_status(db, user_id=current_user.id, source=SOURCE_XMOL)


@router.delete("/webauth/xmol")
async def webauth_xmol_unbind(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    """解绑：删除登录态，并关闭该用户可能仍在进行的远程登录会话。"""
    removed = await delete_auth(db, user_id=current_user.id, source=SOURCE_XMOL)
    await get_remote_login_manager().close_user(current_user.id)
    return {"ok": True, "removed": removed}


@router.websocket("/webauth/{session_id}")
async def webauth_ws(
    websocket: WebSocket,
    session_id: str,
    current_user: User = Depends(get_current_user_ws),
) -> None:
    """远程登录画面流：服务端推 JPEG 帧，客户端回传 click/drag/type 事件。

    每次推帧顺带做登录检测；识别到登录成功后导出 storage_state、加密入库，
    推 `login_ok` 并关闭会话（批次 6a-2）。
    """
    manager = get_remote_login_manager()
    session = manager.get(session_id, current_user.id)
    if session is None:
        await websocket.close(code=4404)
        return
    await websocket.accept()

    async def _reader() -> None:
        try:
            while True:
                raw = await websocket.receive_text()
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                await session.dispatch(msg if isinstance(msg, dict) else {})
        except Exception:
            pass

    reader_task = asyncio.ensure_future(_reader())
    try:
        while not session.expired():
            frame = await session.frame()
            login = await session.login_state()
            if frame:
                await websocket.send_json(
                    {
                        "type": "frame",
                        "image": base64.b64encode(frame).decode("ascii"),
                        "url": login["url"],
                        "logged_in": login["logged_in"],
                        "closed": False,
                    }
                )
            if login["logged_in"]:
                stored = await session.storage_state()
                saved = False
                if stored:
                    try:
                        async with AsyncSessionLocal() as db:
                            await save_storage_state(
                                db,
                                user_id=current_user.id,
                                source=SOURCE_XMOL,
                                state=stored,
                            )
                        saved = True
                    except Exception:
                        logger.exception(
                            "webauth storage_state save failed user=%s",
                            current_user.id,
                        )
                if saved:
                    await websocket.send_json(
                        {"type": "login_ok", "source": SOURCE_XMOL}
                    )
                else:
                    await websocket.send_json(
                        {
                            "type": "login_error",
                            "message": "登录态保存失败，请稍后重试",
                        }
                    )
                break
            await asyncio.sleep(0.4)
        else:
            await websocket.send_json({"type": "expired"})
    except Exception:
        pass
    finally:
        reader_task.cancel()
        await manager.close_session(session_id)


@router.post("/conversations/{conversation_id}/rename")
async def rename_conversation(
    conversation_id: UUID,
    title: str = Form(..., min_length=1, max_length=200),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    """会话重命名（侧栏重命名入口）。"""
    conversation = await get_conversation(db, conversation_id, current_user.id)
    if conversation is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    conversation.title = title.strip()[:200]
    await db.commit()
    return {"ok": True, "title": conversation.title}


@router.post("/conversations/{conversation_id}/auto-title")
async def auto_conversation_title(
    conversation_id: UUID,
    query: str = Query(..., min_length=1, max_length=2000, description="该会话首条提问"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    """首轮回答结束后由前端调用：给默认标题的会话生成短标题（幂等）。

    已有正式标题时直接返回现状、不调模型；标题生成失败回退截断提问。
    """
    conversation = await get_conversation(db, conversation_id, current_user.id)
    if conversation is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    title = await ensure_conversation_title(conversation_id, query)
    return {"title": title or conversation.title, "generated": title is not None}


@router.get("/conversations/{conversation_id}/stream/resume")
async def resume_stream(
    conversation_id: UUID,
    request_id: str = Query(..., description="原 SSE 连接的 X-Request-Id"),
    last_event_id: int = Query(0, ge=0, description="客户端已收到的最后事件序号"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> StreamingResponse:
    """SSE 断线续传：从 last_event_id 之后回放事件（不重跑 LLM）。"""
    conversation = await get_conversation(db, conversation_id, current_user.id)
    if conversation is None:
        raise HTTPException(status_code=404, detail="会话不存在")

    async def _replay() -> AsyncGenerator[str, None]:
        cursor = last_event_id
        last_growth = time.monotonic()
        deadline = time.monotonic() + 600
        while True:
            frames = read_after(request_id, cursor)
            for seq, frame in frames:
                cursor = seq
                last_growth = time.monotonic()
                yield f"id: {seq}\n{frame}"
            if frames and ("[DONE]" in frames[-1][1] or "[ERROR]" in frames[-1][1]):
                break
            if time.monotonic() > deadline or time.monotonic() - last_growth > 25:
                break  # 生成早已结束/停止：无新帧超 25s 即收尾
            await asyncio.sleep(0.3)

    return StreamingResponse(
        _replay(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/conversations/{conversation_id}/ask")
async def answer_ask_user(
    request: Request,
    conversation_id: UUID,
    request_id: str = Query(..., description="SSE 连接的 X-Request-Id"),
    seq: int = Query(0, description="ask_user 调用序号"),
    choice: str = Query(..., min_length=1, max_length=100, description="用户选择的选项"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> Response:
    """用户回答智能体的 ask_user 提问（回路批次4）。"""
    conversation = await get_conversation(db, conversation_id, current_user.id)
    if conversation is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    from app.services.rate_limit_service import check_stop_rate_limit

    await check_stop_rate_limit(request, str(current_user.id))
    resolved = get_user_reply_service().resolve(f"{request_id}:ask:{seq}", choice)
    if not resolved:
        raise HTTPException(status_code=404, detail="未找到对应的提问或已处理")
    logger.info(
        "ask answered user=%s request_id=%s seq=%d choice=%s",
        current_user.id, request_id, seq, choice[:40],
    )
    return Response(status_code=204)


@router.get("/skills")
async def list_agent_skills(
    current_user: User = Depends(get_current_user),
) -> dict:
    """斜杠菜单数据源：已安装技能目录 + workflow 目录 + DAG 流程目录。"""
    from app.services.chat_workflow_bridge import flow_catalog
    from app.services.skill_registry import get_skill_registry

    return {
        "skills": get_skill_registry().catalog(),
        "workflows": workflow_catalog(),
        "flows": flow_catalog(),
    }


@router.get("/conversations/{conversation_id}/messages/{message_id}/export")
async def export_report_message(
    conversation_id: UUID,
    message_id: UUID,
    format: str = Query("md", description="导出格式：md / docx"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> Response:
    """深度研究报告导出（PLAN 阶段 5.3）：产物不入库，仅提供可下载文件。"""
    # 廉价校验前置：非法格式不必查库
    if format not in {"md", "docx"}:
        raise HTTPException(status_code=400, detail="不支持的导出格式，仅支持 md / docx")

    conversation = await get_conversation(db, conversation_id, current_user.id)
    if conversation is None:
        raise HTTPException(status_code=404, detail="会话不存在")

    result = await db.execute(
        select(Message).where(
            Message.id == message_id,
            Message.conversation_id == conversation_id,
        )
    )
    message = result.scalar_one_or_none()
    if message is None or message.role != "assistant":
        raise HTTPException(status_code=404, detail="消息不存在")

    content = str(message.content or "")
    if not content.strip():
        raise HTTPException(status_code=404, detail="消息内容为空")

    # 文件名：取消息首行标题，剥离 Markdown 标记与路径字符
    first_line = next((ln for ln in content.splitlines() if ln.strip()), "深度研究报告")
    stem = _re.sub(r"[#*`\[\]()\s]+", "", first_line)[:40] or "深度研究报告"
    suffix = ".md" if format == "md" else ".docx"
    filename = stem + suffix
    quoted = _re.sub(r'"', "", filename)

    if format == "md":
        return Response(
            content=content.encode("utf-8"),
            media_type="text/markdown; charset=utf-8",
            headers={
                "Content-Disposition": (
                    f"attachment; filename=\"report{suffix}\"; "
                    f"filename*=UTF-8''{quote(quoted)}"
                )
            },
        )

    docx_bytes = markdown_to_docx(content, title=None)
    return Response(
        content=docx_bytes,
        media_type=(
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        ),
        headers={
            "Content-Disposition": (
                f"attachment; filename=\"report{suffix}\"; "
                f"filename*=UTF-8''{quote(quoted)}"
            )
        },
    )


@router.delete("/conversations/{conversation_id}")
async def delete_chat_conversation(
    request: Request,
    conversation_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> Response:
    """删除指定会话及其消息，并清理该会话绑定的临时文档。"""
    from app.services.document_service import delete_temp_docs_for_conversation

    # 先校验会话归属，再清理临时文档：删除临时文档会删除磁盘文件，
    # 未通过归属校验前不能触发任何删除动作
    conversation = await get_conversation(db, conversation_id, current_user.id)
    if conversation is None:
        raise HTTPException(status_code=404, detail="会话不存在")

    # 清理临时文档（CASCADE 也会处理记录，但主动清理可以删除磁盘文件）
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
    # 保存文件
    from app.services.document_parser import DocumentParseError, extract_paper_metadata
    from app.services.document_service import create_document_record

    upload_dir = _Path(settings.upload_dir)
    stored_filename = f"{_uuid.uuid4()}.{file_type}"
    file_path = upload_dir / stored_filename
    from app.services.upload_service import UploadValidationError, save_upload_file

    try:
        stored_upload = await save_upload_file(
            file,
            file_path,
            file_type=file_type,
            allowed_extensions=_ALLOWED_EXTENSIONS,
            max_size_bytes=settings.max_upload_size_bytes,
        )
    except UploadValidationError as exc:
        status_code = (
            status.HTTP_413_REQUEST_ENTITY_TOO_LARGE
            if "size limit" in str(exc)
            else status.HTTP_400_BAD_REQUEST
        )
        raise HTTPException(status_code=status_code, detail=str(exc)) from exc
    # 提取标题元数据
    try:
        extracted = extract_paper_metadata(file_path, file_type)
    except DocumentParseError as exc:
        file_path.unlink(missing_ok=True)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The uploaded file could not be parsed.",
        ) from exc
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
        file_size=stored_upload.size,
        file_type=file_type,
        research_direction=current_user.research_direction,
        is_temporary=True,
        conversation_id=conversation_id,
    )

    # 临时文档直接标记为 completed，无需经过 Celery 流水线。
    # 全文分析在提问时由 retrieve_full_document() 重解析原文件，无需提前分块或 embedding。
    document.status = "completed"
    # 附件落库到会话：刷新/换会话后追问仍能看到；删除会话时 delete_temp_docs_for_conversation
    # 会按 conversation_id 清理临时文档与磁盘文件。
    current_ids = list(conversation.document_ids or [])
    if document.id not in current_ids:
        conversation.document_ids = [*current_ids, document.id]
    await db.commit()

    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content={
            "document_id": str(document.id),
            "file_name": display_file_name,
            "status": "completed",
        },
    )



# ---------------------------------------------------------------------------
# 会话工作区文件（2026-11-19）：右侧「文件」tab——ZCode 式文件列表与预览。
# 沙箱持久工作区按 <user>/<conversation> 保存模型生成过的全部文件；这里列出、
# 预览（文本/图片）与真实渲染（pptx 等文档）。
# ---------------------------------------------------------------------------


def _workspace_of(current_user: User, conversation_id: UUID) -> str:
    return f"{current_user.id}/{conversation_id}"


@router.get("/conversations/{conversation_id}/workspace-files")
async def list_conversation_workspace_files(
    conversation_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """列出会话工作区第一层文件（右侧「文件」tab 的数据源）。"""
    conversation = await get_conversation(db, conversation_id, current_user.id)
    if conversation is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    from app.services.artifact_render_service import workspace_files

    data = await workspace_files(_workspace_of(current_user, conversation_id))
    return JSONResponse(data)


@router.get("/conversations/{conversation_id}/workspace-file")
async def read_conversation_workspace_file(
    conversation_id: UUID,
    name: str = Query(..., min_length=1, max_length=200),
    max_chars: int = Query(20000, ge=1000, le=60000),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """读取工作区文件内容：文本返回正文、图片返回 base64。"""
    conversation = await get_conversation(db, conversation_id, current_user.id)
    if conversation is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    if not is_safe_artifact_filename(name):
        raise HTTPException(status_code=404, detail="文件不存在")
    from app.services.artifact_render_service import read_workspace_file

    data = await read_workspace_file(
        _workspace_of(current_user, conversation_id), name, max_chars=max_chars
    )
    return JSONResponse(data)


@router.get("/conversations/{conversation_id}/workspace-thumbs")
async def conversation_workspace_thumbs(
    conversation_id: UUID,
    name: str = Query(..., min_length=1, max_length=200),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """工作区文档（pptx/docx/xlsx/pdf）逐页缩略图（懒渲染，文件 tab 预览）。"""
    conversation = await get_conversation(db, conversation_id, current_user.id)
    if conversation is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    if not is_safe_artifact_filename(name):
        raise HTTPException(status_code=404, detail="文件不存在")
    ext = "." + (name.rsplit(".", 1)[-1].lower() if "." in name else "")
    if ext not in {".pptx", ".docx", ".xlsx", ".pdf"}:
        return JSONResponse({"ok": False, "error": "该类型不支持页面渲染"})
    from app.services.artifact_render_service import (
        render_document_pages,
        workspace_files,
        workspace_thumb_dir,
    )

    listing = await workspace_files(_workspace_of(current_user, conversation_id))
    entry = next(
        (f for f in (listing.get("files") or []) if str(f.get("name")) == name),
        None,
    )
    if entry is None:
        return JSONResponse({"ok": False, "error": "文件不存在（可能已被清理）"})
    cache_dir = workspace_thumb_dir(
        current_user.id, conversation_id, name, int(entry.get("mtime") or 0)
    )
    result = await render_document_pages(
        workspace=_workspace_of(current_user, conversation_id),
        filename=name,
        cache_dir=cache_dir,
    )
    if not result.get("ok"):
        return JSONResponse({"ok": False, "error": str(result.get("error") or "渲染失败")})
    base = f"/chat/conversations/{conversation_id}/workspace-thumb"
    urls = [
        {"page": int(p["page"]), "url": f"{base}?name={name}&page={int(p['page'])}"}
        for p in result["pages"]
    ]
    return JSONResponse(
        {
            "ok": True,
            "total_pages": int(result.get("total_pages") or len(urls)),
            "cached": bool(result.get("cached")),
            "urls": urls,
        }
    )


@router.get("/conversations/{conversation_id}/workspace-thumb")
async def conversation_workspace_thumb_png(
    conversation_id: UUID,
    name: str = Query(..., min_length=1, max_length=200),
    page: int = Query(1, ge=1, le=200),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """已缓存的单页缩略图（先调 workspace-thumbs 触发渲染）。"""
    conversation = await get_conversation(db, conversation_id, current_user.id)
    if conversation is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    if not is_safe_artifact_filename(name):
        raise HTTPException(status_code=404, detail="文件不存在")
    from app.services.artifact_render_service import (
        cached_thumbs,
        workspace_files,
        workspace_thumb_dir,
    )

    listing = await workspace_files(_workspace_of(current_user, conversation_id))
    entry = next(
        (f for f in (listing.get("files") or []) if str(f.get("name")) == name),
        None,
    )
    if entry is None:
        raise HTTPException(status_code=404, detail="文件不存在")
    cache_dir = workspace_thumb_dir(
        current_user.id, conversation_id, name, int(entry.get("mtime") or 0)
    )
    pages = cached_thumbs(cache_dir)
    target = next((p for p in pages if int(p.stem[1:] or 0) == page), None)
    if target is None:
        raise HTTPException(status_code=404, detail="缩略图未生成")
    return FileResponse(target, media_type="image/png")
