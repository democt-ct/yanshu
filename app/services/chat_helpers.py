"""对话链路公共辅助（从 routers/chat.py 拆出——chat 拆分第一批）。

全部为无状态函数或轻依赖函数；路由与流编排仍在 routers/chat（第二批迁移）。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re as _re
import time
import uuid as _uuid
from collections.abc import Coroutine
from typing import Any
from uuid import UUID, uuid4

from app.config import get_settings
from app.models.user import User
from app.services.qa_run_service import (
    build_context_titles,
    count_local_items,
    record_qa_run,
)

logger = logging.getLogger(__name__)
settings = get_settings()
_FILE_NAME_INVALID_CHARS = _re.compile(r'[\/:*?"<>|]')
_MAX_DISPLAY_NAME_LENGTH = 150


def _chat_build_display_file_name(title: str | None, file_type: str, fallback: str) -> str:
    if title:
        clean = _FILE_NAME_INVALID_CHARS.sub(" ", title)
        clean = _re.sub(r"\s+", " ", clean).strip()[:_MAX_DISPLAY_NAME_LENGTH].strip()
        if clean:
            return f"{clean}.{file_type}"
    return fallback or f"{_uuid.uuid4()}.{file_type}"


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
    """将早期对话压缩为结构化实体记忆卡（主题/方法/数据集/结论/未决问题）。

    以系统消息形式注入后续上下文（生成与查询理解共用）。失败时静默返回
    None，调用方退回简单截断。推理型模型（商汤）reasoning 先耗预算，
    max_tokens 需预留 content 空间。
    """
    import json as _json

    if not old_messages or not settings.llm_api_key:
        return None

    from app.services.http_client import get_async_client

    # 将所有早期消息都纳入压缩；用字符预算保护，避免单次 LLM 调用输入过长
    lines = [
        f"{'用户' if m['role'] == 'user' else 'AI'}: {m['content'][:400]}"
        for m in old_messages
    ]
    conversation_text = "\n".join(lines)
    if len(conversation_text) > 6000:
        conversation_text = conversation_text[:6000] + "\n[早期对话已截断]"
    prompt = (
        "你是实验室问答的对话记忆整理器。请把下面的早期对话整理成结构化记忆卡，"
        "只输出 JSON（不要 markdown 代码块）：\n"
        '{'
        '\n  "topic": "这段对话讨论的主题（一句话）",'
        '\n  "methods": ["讨论过的具体方法/模型名（保留原文）"],'
        '\n  "datasets": ["提到的数据集名"],'
        '\n  "conclusions": ["已达成的结论或事实，优先保留具体数值"],'
        '\n  "open_questions": ["尚未解决的问题"],'
        '\n  "summary": "300字以内的连贯摘要，保留关键数值"'
        '\n}'
        '\n\n'
        "规则：只依据对话内容，不要杜撰；没有的维度留空数组。\n\n"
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
                "temperature": 0.2,
                # 推理型模型（商汤）reasoning 先耗预算，需预留 content 空间
                "max_tokens": 1500,
            },
            timeout=15.0,
        )
        resp.raise_for_status()
        content = resp.json()["choices"][0]["message"]["content"].strip()
        if not content:
            return None

        card_text = f"【早期对话记忆】\n{content}"
        # 结构化卡片优先；JSON 解析失败时退化为平铺文本摘要（不丢信息）
        try:
            cleaned = _re.sub(
                r"^```(?:json)?\s*|\s*```$", "", content
            )
            card = _json.loads(cleaned)
            if isinstance(card, dict) and card.get("topic"):
                parts = [f"主题：{card['topic']}"]
                if card.get("methods"):
                    parts.append("讨论方法：" + "、".join(map(str, card["methods"])))
                if card.get("datasets"):
                    parts.append("数据集：" + "、".join(map(str, card["datasets"])))
                if card.get("conclusions"):
                    parts.append("已确认结论：" + "；".join(map(str, card["conclusions"])))
                if card.get("open_questions"):
                    parts.append("未决问题：" + "；".join(map(str, card["open_questions"])))
                if card.get("summary"):
                    parts.append(f"摘要：{card['summary']}")
                card_text = "【早期对话记忆】\n" + "\n".join(parts)
        except (_json.JSONDecodeError, ValueError):
            logger.warning("对话记忆卡 JSON 解析失败，退化为平铺摘要")
        return {"role": "system", "content": card_text}
    except Exception as exc:
        logger.warning("早期对话压缩失败: %s", exc)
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


def _has_recommendation_context(
    query: str,
    previous_messages: list[dict[str, str]] | None,
) -> bool:
    """判断推荐请求是否依赖上文（"再来几篇""这个方向"等），而非全新主题。"""
    query_lower = query.strip().lower()
    if not any(cue in query_lower for cue in _CONTEXTUAL_RECOMMENDATION_CUES):
        return False
    return any(
        msg.get("role") == "user" and (msg.get("content") or "").strip()
        for msg in (previous_messages or [])
    )


# RAG 检索的上下文指代信号：比推荐 hint 更窄，只收录明显的省略/指代表达，
# 避免"缺陷检测相关论文"这类自包含查询被历史词污染向量检索。


async def _complete_despite_cancellation(coro: Coroutine[Any, Any, Any]) -> Any:
    """等待协程完成，即使当前任务被取消（用于停止/断连后的落库与清理）。

    asyncio.shield 保证内部任务在取消后继续运行；取消请求被记住，
    待协程完成后重新抛出 CancelledError，不吞掉取消语义。
    """
    task = asyncio.ensure_future(coro)
    was_cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            # 当前任务被取消：内部任务仍在运行，继续等待其完成
            was_cancelled = True
    result = task.result()
    if was_cancelled:
        raise asyncio.CancelledError
    return result


async def _new_qa_run_info(
    effective_request_id: str,
    conversation_id: UUID,
    query: str,
    include_web: bool,
    current_user: User,
) -> dict[str, Any]:
    """构造问答运行记录的基础字段（t0 供耗时计算，写库前剔除）。"""
    return {
        "t0": time.perf_counter(),
        "request_id": effective_request_id,
        "user_id": current_user.id,
        "conversation_id": conversation_id,
        "research_direction": current_user.research_direction,
        "query": query,
        "include_web": include_web,
        "cache_hit": False,
        "no_context": False,
    }


async def _finalize_qa_run(
    run_info: dict[str, Any],
    final_status: str,
    error: str | None = None,
) -> dict[str, Any]:
    """汇总运行信息并写入问答运行记录（写库失败不影响回答）。

    Returns:
        SSE [RUN] 事件负载（run_id 与关键指标），在 [DONE] 前下发给前端。
    """
    t0 = run_info.pop("t0", None)
    validated = bool(run_info.pop("validated", False))
    issues = run_info.pop("issues", None)
    # LLM 用量：Agent 循环与快速问答（流式 usage）都以 {"prompt_tokens",
    # "completion_tokens"} 的形式放在 run_info["tokens"]；这里映射到 qa_runs 列。
    # 此前该键被 filter_qa_run_fields 当非表字段静默丢弃，导致成本观测永远是空的。
    usage = run_info.pop("tokens", None)
    if isinstance(usage, dict):
        prompt_tokens = int(usage.get("prompt_tokens") or 0)
        completion_tokens = int(usage.get("completion_tokens") or 0)
        if prompt_tokens:
            run_info["prompt_tokens"] = prompt_tokens
        if completion_tokens:
            run_info["completion_tokens"] = completion_tokens
    total_ms = int((time.perf_counter() - t0) * 1000) if t0 else None
    run_id = uuid4()
    fields = {
        **run_info,
        "id": run_id,
        "status": final_status,
        "error": error,
        "total_ms": total_ms,
        "validation_passed": (not issues) if validated else None,
        "validation_issues": issues or None,
    }
    await record_qa_run(fields)
    return {
        "run_id": str(run_id),
        "status": final_status,
        "total_ms": total_ms,
        "retrieve_ms": fields.get("retrieve_ms"),
        "chunks_count": fields.get("chunks_count", 0),
        "wiki_count": fields.get("wiki_count", 0),
        "web_papers_count": fields.get("web_papers_count", 0),
        "cache_hit": bool(fields.get("cache_hit")),
        "retrieval_degraded": bool(fields.get("retrieval_degraded")),
        "validation_passed": fields["validation_passed"],
        # 上下文用量徽章（前端输入区旁展示；Agent 路径为累计用量）
        "context_note": fields.get("context_note"),
        # 上下文明细（输入框下方徽章展开面板用）
        "context_tokens": fields.get("context_tokens"),
        "rounds": fields.get("rounds"),
        "system_prompt_tokens": fields.get("system_prompt_tokens"),
        "tool_schema_tokens": fields.get("tool_schema_tokens"),
        "history_tokens": fields.get("history_tokens"),
        "prompt_tokens": fields.get("prompt_tokens"),
        "completion_tokens": fields.get("completion_tokens"),
        # 安全交付与执行体检卡（引用核查 / 沙箱自愈 / 锚点原文映射）
        "delivery_card": fields.get("delivery_card"),
    }


def summarize_agent_tool_results(tool_results: list[dict[str, Any]] | None) -> dict[str, Any]:
    """把 Agent 工具结果汇总成与问答同口径的观测字段（P0-4）。

    问答链路的命中数来自最终上下文列表；Agent 没有统一上下文，只能按工具结果
    回算：search_knowledge 的 chunk/wiki、search_web_papers 的论文。按条目去重，
    避免同一篇文献被多轮检索重复计数。返回字段名与 qa_runs 列一致。
    """
    chunks = 0
    wikis = 0
    web_papers = 0
    titles: list[str] = []
    seen: set[str] = set()

    def _mark(key: str, title: str) -> bool:
        """首次出现的条目才计数；返回是否首次。"""
        if key in seen:
            return False
        seen.add(key)
        titles.append(title)
        return True

    for item in tool_results or []:
        if not isinstance(item, dict):
            continue
        payload = item.get("result")
        if not isinstance(payload, dict):
            continue
        tool = str(item.get("tool") or "")
        if tool == "search_knowledge":
            for match in payload.get("matches") or []:
                if not isinstance(match, dict):
                    continue
                if match.get("type") == "chunk":
                    doc_id = str(match.get("document_id") or "")
                    key = f"doc:{doc_id}:{match.get('chunk_index')}"
                    title = str(match.get("doc_title") or "").strip() or "未知文献"
                    if _mark(key, f"文献《{title}》"):
                        chunks += 1
                elif match.get("type") == "wiki":
                    title = str(match.get("title") or match.get("slug") or "").strip()
                    if not title:
                        continue
                    if _mark(f"wiki:{match.get('slug') or title}", f"知识库《{title}》"):
                        wikis += 1
        elif tool == "search_web_papers":
            for paper in payload.get("papers") or []:
                if not isinstance(paper, dict):
                    continue
                title = str(paper.get("title") or "").strip()
                if not title:
                    continue
                if _mark(f"web:{title.lower()}", f"论文《{title}》"):
                    web_papers += 1

    # titles 与命中数分开统计：同一文献多块只保留一个标题，但块数按真实块计。
    return {
        "chunks_count": chunks,
        "wiki_count": wikis,
        "web_papers_count": web_papers,
        "context_titles": titles[:10],
    }


def _fill_retrieval_stats(
    run_info: dict[str, Any],
    local_items: list[Any],
    web_papers: list[dict[str, Any]],
    general_web_results: list[dict[str, Any]],
    *,
    use_knowledge_base: bool,
    deep_reading_context: str | None,
) -> None:
    """检索完成后回填命中计数、上下文标题与 no_context 标记。"""
    chunks_n, wiki_n = count_local_items(local_items)
    run_info.update(
        chunks_count=chunks_n,
        wiki_count=wiki_n,
        web_papers_count=len(web_papers),
        general_web_count=len(general_web_results),
        context_titles=build_context_titles(local_items, web_papers, general_web_results),
    )
    run_info["no_context"] = bool(
        use_knowledge_base
        and not (local_items or web_papers or general_web_results)
        and not deep_reading_context
    )


def _sse_research_event(payload: dict[str, Any]) -> str:
    return f"data: [RESEARCH] {json.dumps(payload, ensure_ascii=False)}\n\n"


def _slim_trace_for_storage(payload: dict[str, Any]) -> dict[str, Any]:
    """落库用瘦身：实时输出每帧都带尾部，历史只需保留最后一段。

    SSE 帧仍用原始 payload（实时刷新要完整），只把写进消息 meta 的副本截短，
    避免一条长任务消息的 trace 被几十帧输出撑大。
    """
    meta = payload.get("meta")
    if not isinstance(meta, dict) or not meta.get("output_tail"):
        return payload
    slim = dict(payload)
    slim_meta = dict(meta)
    slim_meta["output_tail"] = str(meta.get("output_tail") or "")[-800:]
    slim["meta"] = slim_meta
    return slim


def _trace_event(
    trace: list[dict[str, Any]], payload: dict[str, Any], enabled: bool
) -> str | None:
    """统一链路事件：记录并返回 SSE 帧；未启用 trace 时不发（兼容旧前端）。"""
    if not enabled:
        return None
    trace.append(_slim_trace_for_storage(payload))
    return f"data: [TRACE] {json.dumps(payload, ensure_ascii=False)}\n\n"


def _evidence_all_metadata_only(
    local_items: list[Any],
    web_papers: list[dict[str, Any]],
    general_web_results: list[dict[str, Any]],
) -> bool:
    """证据准入闸门（阶段 3.1）：是否"只找到候选文献、没有任何可引用内容"。

    metadata 级证据 = 只有标题/作者/DOI 的论文条目（无摘要、无正文、无 Wiki）。
    这种证据只够"发现论文"，不够支撑结论——照常生成就是在编造。
    """
    if local_items or general_web_results:
        return False
    if not web_papers:
        return False
    return not any(str(p.get("abstract") or "").strip() for p in web_papers)


# ---------------------------------------------------------------------------
# 断点续跑（2026-11-19）：中断/停止轮的成果摘要 + 下一轮装配注入。
# 背景：智能体被断线或手动停止后，落库正文只有一句"已中断"，之前已精读的
# 文献要点、子智能体结论全部丢失——用户重发等于从头再跑 8 分钟。
# ---------------------------------------------------------------------------

# 摘要总量上限：够模型直接续写，不至于挤占新一轮上下文预算
_PROGRESS_SUMMARY_MAX_CHARS = 3000
# 每篇已精读文献带入的开头片段：摘要/引言通常在最前，足够续写引用
_PROGRESS_DOC_HEAD_CHARS = 400

# 「继续上一轮」类指令（P2）：只有这类话才把上一轮台账注入，避免旧关键词
# 污染新话题。
_CONTINUATION_RE = _re.compile(
    r"(继续|接着|往下|续写|接着做|继续上面|继续之前|继续刚才|从存档继续|continue)",
    _re.IGNORECASE,
)


def resume_ledger_note(query: str, last_meta: Any) -> str | None:
    """上一轮已检索过的关键词提示（P2）：让「继续」不必从零重搜。

    只在用户明确说「继续/接着…」且上一条助手消息带 `turn_state` 时返回；
    新话题返回 None——把旧关键词当成这轮的约束比漏注入更糟。
    """
    if not isinstance(last_meta, dict) or not _CONTINUATION_RE.search(query or ""):
        return None
    ledger = last_meta.get("turn_state")
    if not isinstance(ledger, dict):
        return None
    searched = [
        str(term) for term in (ledger.get("searched_queries") or []) if str(term).strip()
    ]
    if not searched:
        return None
    try:
        evidence = int(ledger.get("evidence_total") or 0)
    except (TypeError, ValueError):
        evidence = 0
    return (
        f"上一轮已经检索过的关键词（不要重复检索；已有证据 {evidence} 条）："
        + "、".join(searched[-8:])
    )


def build_agent_progress_summary(
    tool_results: list[dict[str, Any]] | None,
) -> str | None:
    """把中断轮已获得的工具结果整理成给下一轮模型看的进度摘要。

    只收"可直接复用的成果"：已精读文献（标题/ID/开头片段）、子智能体结论、
    检索发现的文献清单、已产出文件。返回 None 表示没有可复用内容（不落库）。
    """
    read_docs: list[tuple[str, str, int, str]] = []  # (title, document_id, chars, head)
    seen_docs: set[str] = set()
    subagent_notes: list[str] = []
    web_titles: list[str] = []
    seen_web: set[str] = set()
    local_titles: list[str] = []
    seen_local: set[str] = set()
    artifact_files: list[str] = []
    seen_artifacts: set[str] = set()

    for item in tool_results or []:
        if not isinstance(item, dict):
            continue
        payload = item.get("result")
        if not isinstance(payload, dict):
            continue
        tool = str(item.get("tool") or "")
        if tool == "read_document" and payload.get("found"):
            doc_id = str(payload.get("document_id") or "")
            if not doc_id or doc_id in seen_docs:
                continue  # 同篇重复精读（含缓存命中）只记一次
            seen_docs.add(doc_id)
            head = str(payload.get("full_text") or "").strip()
            read_docs.append(
                (
                    str(payload.get("title") or "未知文献"),
                    doc_id,
                    int(payload.get("chars") or len(head)),
                    head[:_PROGRESS_DOC_HEAD_CHARS],
                )
            )
        elif tool == "spawn_subagent":
            label = str(payload.get("title") or "子任务")
            summary = str(payload.get("summary") or "").strip()
            if summary and "没有给出结论" not in summary:
                subagent_notes.append(f"【{label}】{summary[:800]}")
        elif tool == "search_web_papers":
            for paper in payload.get("papers") or []:
                if not isinstance(paper, dict):
                    continue
                title = str(paper.get("title") or "").strip()
                url = str(paper.get("url") or "").strip()
                key = title.lower() or url
                if not key or key in seen_web:
                    continue
                seen_web.add(key)
                web_titles.append(f"- {title}" + (f"（{url}）" if url else ""))
        elif tool == "search_knowledge":
            for match in payload.get("matches") or []:
                if not isinstance(match, dict) or match.get("type") != "chunk":
                    continue
                title = str(match.get("doc_title") or "").strip()
                if not title or title in seen_local:
                    continue
                seen_local.add(title)
                local_titles.append(f"- 《{title}》")
        elif tool in ("run_code", "run_shell"):
            for art in payload.get("artifacts") or []:
                if not isinstance(art, dict):
                    continue
                name = str(art.get("filename") or "").strip()
                if not name or name in seen_artifacts:
                    continue
                seen_artifacts.add(name)
                artifact_files.append(f"- {name}（可用 list_artifacts / read_artifact 读回）")

    sections: list[str] = []
    if read_docs:
        lines = [
            f"- 《{title}》（document_id={doc_id}，已读 {chars} 字）开头：{head}"
            for title, doc_id, chars, head in read_docs
        ]
        sections.append("已精读的文献（要点可直接引用）：\n" + "\n".join(lines))
    if subagent_notes:
        sections.append("子智能体已完成的结论：\n" + "\n".join(subagent_notes))
    if local_titles:
        sections.append("本地库检索命中的文献：\n" + "\n".join(local_titles[:10]))
    if web_titles:
        sections.append("联网检索发现的论文：\n" + "\n".join(web_titles[:10]))
    if artifact_files:
        sections.append("已生成的文件：\n" + "\n".join(artifact_files))
    if not sections:
        return None

    summary = "\n\n".join(sections)
    if len(summary) > _PROGRESS_SUMMARY_MAX_CHARS:
        summary = summary[:_PROGRESS_SUMMARY_MAX_CHARS] + "\n…（超长截断）"
    return summary


# 注入摘要时加在消息 content 里的标记头：模型一眼认出这是上一轮的存档
_PROGRESS_INJECT_HEADER = "[上一轮中断前进度存档｜以下成果已完成，直接复用，不必重新检索或精读]"


def inject_progress_summaries(
    messages: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """装配历史消息时，把最近一条带进度存档的中断消息补上摘要正文。

    输入元素形如 {id, role, content, meta}；只处理最近一条
    meta.progress_summary 非空的 assistant 消息（更早的中断存档随轮次变旧，
    交给既有压缩机制归并）。返回新列表，不修改入参。
    """
    enriched = [dict(m) for m in messages]
    for m in reversed(enriched):
        meta = m.get("meta") if isinstance(m.get("meta"), dict) else {}
        summary = str(meta.get("progress_summary") or "").strip()
        if m.get("role") == "assistant" and summary:
            m["content"] = (
                f"{str(m.get('content') or '').rstrip()}\n\n"
                f"{_PROGRESS_INJECT_HEADER}\n{summary}"
            )
            break
    return enriched
