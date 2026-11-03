"""深度研究模式：一次规划 → 并行检索 → 压缩证据 → 流式撰写。

与 agent 循环的区别：不做"每轮重读全部上下文再决定下一步"的串行决策，
而是用一次 LLM 规划出全部检索查询，并行执行后一次性撰写。目标是把
"读上下文 + 决策"的轮次从 4+ 次压到 1 次，检索从串行压到并行。

失败处理：
- 规划 LLM 失败/解析失败 → 回退原句检索（联网侧会做翻译兜底）；
- 单路检索异常 → 返回空结果并记录来源状态，不影响其他通道；
- 无任何证据 → 由调用方落库明确失败文案；
- 撰写失败/超时 → 由调用方降级为证据清单。
"""

import asyncio
import json
import logging
import re
import time
from collections.abc import AsyncGenerator
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models.document_chunk import DocumentChunk
from app.models.wiki_page import WikiPage
from app.services.agent_loop import AgentLLMError, chat_complete
from app.services.rag_service import _stream_llm_with_retry, retrieve_context
from app.services.search_service import search_academic
from app.services.stop_signal_service import StopSignal

logger = logging.getLogger(__name__)

MAX_PLANNED_QUERIES = 3
MAX_LOCAL_DOCS = 8
MAX_LOCAL_CHUNKS_PER_DOC = 2
MAX_WIKI_PAGES = 3
MAX_PAPERS = 16
MAX_EVIDENCE_CHARS = 24000
RETRIEVAL_TIMEOUT_S = 30.0
PLAN_TIMEOUT_S = 20.0
PLAN_MAX_TOKENS = 600
REPORT_MAX_TOKENS = 8192

PLAN_SYSTEM_PROMPT = (
    "你是学术研究检索规划助手。针对用户给出的研究主题，生成 3 个互补的学术检索查询，"
    "覆盖不同侧面（方法、应用、对比）。查询使用英文关键词，适合学术搜索引擎。"
    '只输出 JSON，格式：{"queries": ["query 1", "query 2", "query 3"]}'
)

REPORT_SYSTEM_PROMPT = (
    "你是实验室知识管理系统的研究助手。基于给定的证据资料撰写一份研究综述。\n"
    "要求：\n"
    "1. 直接撰写综述正文，不输出任何思考过程、推理步骤或内心独白，不使用 think 标签；\n"
    "2. 只使用证据中的信息，禁止编造论文、数据或结论；\n"
    "3. 用 [编号] 标注引用，编号与证据段落一致；\n"
    "4. 按主题组织（现状、方法、对比、趋势），Markdown 格式；\n"
    "5. 证据不足时如实说明，不要强行下结论。"
)


# ---------------------------------------------------------------------------
# 规划
# ---------------------------------------------------------------------------


def parse_plan_queries(content: str) -> list[str]:
    """从模型输出中解析查询列表；容忍 ```json 包裹与前后说明文字。"""
    match = re.search(r"\{.*\}", content or "", re.DOTALL)
    if not match:
        return []
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError:
        return []
    queries = data.get("queries") if isinstance(data, dict) else None
    if not isinstance(queries, list):
        return []
    cleaned = [str(q).strip() for q in queries if str(q).strip()]
    return cleaned[:MAX_PLANNED_QUERIES]


async def plan_research(topic: str) -> dict[str, Any]:
    """生成检索查询；LLM 不可用或输出不可解析时回退原句。"""
    started = time.perf_counter()
    queries: list[str] = []
    fallback = True
    try:
        message = await chat_complete(
            [
                {"role": "system", "content": PLAN_SYSTEM_PROMPT},
                {"role": "user", "content": f"研究主题：{topic}"},
            ],
            max_tokens=PLAN_MAX_TOKENS,
            temperature=0.2,
            timeout_s=PLAN_TIMEOUT_S,
        )
        queries = parse_plan_queries(str(message.get("content") or ""))
        if queries:
            fallback = False
    except (AgentLLMError, Exception) as exc:  # noqa: BLE001 —— 规划失败必须可回退
        logger.warning("deep research planning failed, fallback to raw topic: %s", exc)
    if not queries:
        queries = [topic]
    return {
        "queries": queries,
        "fallback": fallback,
        "elapsed_ms": int((time.perf_counter() - started) * 1000),
    }


# ---------------------------------------------------------------------------
# 并行检索
# ---------------------------------------------------------------------------


async def retrieve_evidence(
    db: AsyncSession,
    *,
    topic: str,
    user_id: UUID,
    queries: list[str],
    research_direction: str | None,
) -> dict[str, Any]:
    """本地检索与多路联网检索并行执行；单路失败隔离。"""
    started = time.perf_counter()
    semaphore = asyncio.Semaphore(2)  # 联网并发限 2，避免学术源限流

    async def web_task(query: str) -> dict[str, Any]:
        async with semaphore:
            return await search_academic(query, limit=8, direction=research_direction)

    tasks: list[asyncio.Task] = [
        asyncio.ensure_future(
            retrieve_context(
                db,
                topic,
                user_id,
                research_direction=research_direction,
                include_web=False,
                include_wiki=True,
                top_k=10,
            )
        )
    ]
    tasks.extend(asyncio.ensure_future(web_task(query)) for query in queries)

    try:
        results = await asyncio.wait_for(
            asyncio.gather(*tasks, return_exceptions=True),
            timeout=RETRIEVAL_TIMEOUT_S,
        )
    except TimeoutError:
        for task in tasks:
            task.cancel()
        logger.warning("deep research retrieval timed out after %.0fs", RETRIEVAL_TIMEOUT_S)
        results = [TimeoutError("retrieval timeout")] * len(tasks)

    local_items: list[Any] = []
    web_papers: list[dict[str, Any]] = []
    source_stats: list[dict[str, Any]] = []

    local_result = results[0] if results else None
    if isinstance(local_result, Exception) or local_result is None:
        source_stats.append({"source": "local", "status": "failed"})
    else:
        local_items = list(local_result[0] or [])
        source_stats.append(
            {"source": "local", "status": "ok", "result_count": len(local_items)}
        )

    for query, result in zip(queries, results[1:], strict=False):
        if isinstance(result, Exception):
            source_stats.append({"source": "academic", "query": query, "status": "failed"})
            continue
        papers = list(result.get("papers") or [])
        web_papers.extend(papers)
        source_stats.append(
            {
                "source": "academic",
                "query": query,
                "status": "ok",
                "result_count": len(papers),
            }
        )

    return {
        "local_items": local_items,
        "web_papers": web_papers,
        "source_stats": source_stats,
        "elapsed_ms": int((time.perf_counter() - started) * 1000),
    }


# ---------------------------------------------------------------------------
# 证据压缩与上下文构造
# ---------------------------------------------------------------------------


def compress_evidence(
    local_items: list[Any],
    web_papers: list[dict[str, Any]],
) -> dict[str, Any]:
    """去重、限量、构造与引用编号严格对齐的上下文文本。"""
    blocks: list[str] = []
    citations: list[dict[str, Any]] = []
    total_chars = 0

    # 本地：同一文档最多 2 个 chunk，最多 8 篇；Wiki 最多 3 页
    seen_docs: dict[str, int] = {}
    seen_wiki: set[str] = set()
    for item in local_items:
        if total_chars >= MAX_EVIDENCE_CHARS:
            break
        if isinstance(item, DocumentChunk):
            doc_id = str(item.document_id)
            if seen_docs.get(doc_id, 0) >= MAX_LOCAL_CHUNKS_PER_DOC:
                continue
            if len(seen_docs) >= MAX_LOCAL_DOCS and doc_id not in seen_docs:
                continue
            content = str(item.content or "").strip()
            if not content:
                continue
            seen_docs[doc_id] = seen_docs.get(doc_id, 0) + 1
            number = len(citations) + 1
            meta = item.chunk_metadata or {}
            title = str(meta.get("doc_title") or "未知文献")
            blocks.append(f"[{number}] 本地文献《{title}》：{content[:1600]}")
            citations.append(
                {
                    "number": number,
                    "type": "local",
                    "evidence_level": "full_text",
                    "title": title,
                    "document_id": doc_id,
                }
            )
            total_chars += len(blocks[-1])
        elif isinstance(item, WikiPage):
            slug = str(item.slug or "")
            if slug in seen_wiki or len(seen_wiki) >= MAX_WIKI_PAGES:
                continue
            content = str(item.content or "").strip()
            if not content:
                continue
            seen_wiki.add(slug)
            number = len(citations) + 1
            title = str(item.title or slug)
            blocks.append(f"[{number}] 实验室 Wiki《{title}》：{content[:1200]}")
            citations.append(
                {
                    "number": number,
                    "type": "wiki",
                    "evidence_level": "curated_summary",
                    "title": title,
                }
            )
            total_chars += len(blocks[-1])

    # 公开论文：按 url/标题去重，只保留有摘要的，最多 16 篇
    seen_papers: set[str] = set()
    for paper in web_papers:
        if len([c for c in citations if c["type"] == "web"]) >= MAX_PAPERS:
            break
        if total_chars >= MAX_EVIDENCE_CHARS:
            break
        abstract = str(paper.get("abstract") or "").strip()
        if not abstract:
            continue
        key = str(paper.get("url") or paper.get("title") or "")
        if not key or key in seen_papers:
            continue
        seen_papers.add(key)
        number = len(citations) + 1
        title = str(paper.get("title") or "未命名论文")
        year = paper.get("year") or "—"
        venue = paper.get("venue") or ""
        blocks.append(f"[{number}] 公开论文《{title}》（{year} {venue}）：{abstract[:1200]}")
        citations.append(
            {
                "number": number,
                "type": "web",
                "evidence_level": "abstract",
                "title": title,
                "url": paper.get("url"),
            }
        )
        total_chars += len(blocks[-1])

    return {
        "context_text": "\n\n".join(blocks),
        "citations": citations,
        "stats": {
            "local_documents": len(seen_docs),
            "wiki_pages": len(seen_wiki),
            "public_abstracts": len([c for c in citations if c["type"] == "web"]),
            "chars": total_chars,
        },
    }


# ---------------------------------------------------------------------------
# 流式撰写
# ---------------------------------------------------------------------------


async def stream_report(
    topic: str,
    context_text: str,
    *,
    stop_signal: StopSignal | None = None,
) -> AsyncGenerator[str, None]:
    """流式撰写综述；token 由调用方直接下发 SSE。"""
    settings = get_settings()
    payload = {
        "model": settings.llm_model,
        "messages": [
            {"role": "system", "content": REPORT_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": f"研究主题：{topic}\n\n证据资料：\n{context_text}",
            },
        ],
        "max_tokens": REPORT_MAX_TOKENS,
        "temperature": 0.3,
        "stream": True,
        # 推理型模型在长证据上下文下会把输出预算耗在 reasoning_content，
        # 导致正文为空；与主问答链路保持同样的推理强度控制。
        "reasoning_effort": settings.rag_reasoning_effort,
    }
    async for token in _stream_llm_with_retry(payload, stop_signal):
        yield token


def build_fallback_report(
    citations: list[dict[str, Any]],
    *,
    reason: str,
) -> str:
    """撰写失败时的降级产出：说明 + 证据清单。"""
    lines = [
        f"> {reason}",
        "",
        "以下是本次已完成的检索结果，请基于原文进一步阅读：",
    ]
    for citation in citations[:20]:
        if citation["type"] == "web":
            lines.append(
                f"- [公开论文] {citation['title']} {citation.get('url') or ''}".rstrip()
            )
        else:
            label = "本地文献" if citation["type"] == "local" else "Wiki"
            lines.append(f"- [{label}] {citation['title']}")
    return "\n".join(lines)
