"""RAG 服务：检索相关分块并调用 LLM 生成回答。"""

import asyncio
import json
import logging
import re
from collections.abc import AsyncGenerator
from typing import Any
from uuid import UUID

import httpx
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.constants import TOP_VENUES
from app.models.document_chunk import DocumentChunk
from app.models.wiki_page import WikiPage
from app.services import search_service
from app.services.embedding_service import embed_text, embed_texts
from app.services.http_client import get_async_client
from app.services.stop_signal_service import StopSignal

logger = logging.getLogger(__name__)
settings = get_settings()


def _positive_int_setting(name: str, default: int) -> int:
    """读取正整数配置；测试替换 settings 时安全回退。"""
    value = getattr(settings, name, default)
    return value if isinstance(value, int) and value > 0 else default


def _similarity_setting(name: str, default: float) -> float:
    """读取 0 到 1 之间的相似度配置；非法值安全回退。"""
    value = getattr(settings, name, default)
    return float(value) if isinstance(value, int | float) and 0 < value <= 1 else default

SYSTEM_PROMPT = """你是实验室管理系统的智能学术助手，擅长计算机视觉与目标检测领域。

回答策略（必须严格遵守）：
1. 优先结合下面提供的本地文献资料和联网搜索结果回答。
2. 如果本地文献资料不足或为空，请主要基于联网搜索结果和你的专业知识回答，不要拒绝回答或只回复"未能检索到相关信息""无法回答"等。
3. 如果完全没有参考资料，请基于你的专业知识直接回答。
4. 对于网络文献，优先参考顶刊顶会（如 CVPR/ICCV/ECCV/NeurIPS/ICML/ICLR 等）的结果。

格式要求（必须严格遵守）：
1. 整体结构：先给出核心结论，再分点展开，最后总结。
2. 标题：仅使用 2-3 个 ## 二级标题，不要滥用标题；每个标题必须独占一行，标题后必须空一行再接正文或列表。小标题使用 **加粗文本** 而非 ###。
3. 列表：分点说明使用 "- " 无序列表，流程或排名使用 "1. " 有序列表。
   每个列表项必须独占一行，多个列表项不能写在同一行。
4. 段落：每个段落之间用空行分隔，段落与列表、列表与列表之间也用空行分隔。
5. 引用：回答正文中**不要出现任何引用标记**（如 [1]、[2]），系统会在回答下方单独列出引用来源。
6. 禁止：不要输出思考过程、不要使用 <response> / <think> 标签、不要使用 Markdown 四级及以下标题、不要在回答正文中输出"【引用来源】"。

示例格式：

## 核心创新

该工作提出了一种面向工业表面缺陷检测的实时无锚框检测器。其核心思想是通过全局与局部特征互补增强，配合边界框精化机制提升检测精度。

**全局特征增强模块**用于捕捉缺陷与背景之间的全局上下文关系。

**局部特征增强模块**聚焦于缺陷区域的局部细节特征。

**框细化模块**对初步预测的边界框进行精细化调整。

## 实验效果

- 在 PVEL-AD 数据集上达到 92.0% mAP，超出次优方法 2.2%。
- 模型参数量仅 11.65M，推理速度 46.1 FPS。

{context_section}

用户问题：{query}"""

GENERAL_PROMPT = """你是实验室管理系统的智能学术助手，性格友好、简洁。请直接回答用户的问题，不要检索文献，不要编造引用。

格式要求：
- 回答简洁自然，像日常对话一样。
- 可以适当使用 Markdown 列表或加粗，但不要使用 [1] 等引用标记。
- 不要输出思考过程。

用户问题：{query}"""

NO_CONTEXT_PROMPT = """你是实验室管理系统的智能学术助手，擅长计算机视觉与目标检测领域。请基于你的专业知识回答用户问题。

回答策略：
- 本次未检索到本地文献或联网结果，请直接基于你的知识回答。
- 不要编造引用或虚构文献来源。
- 如果问题超出你的知识范围，请说明并给出可能的解决思路。

格式要求：
- 直接给出答案，不输出思考过程。
- 可以适当使用 Markdown 列表或加粗。
- 不要使用 [1] 等引用标记。

用户问题：{query}"""

QUERY_REWRITE_PROMPT = """你是学术检索优化助手。请针对用户的原始问题，生成 {count} 个更适合学术文献检索的查询变体。

原始问题：{query}

要求：
- 每个变体单独一行，不要编号。
- 保留核心专业术语（中英文均可）。
- 如果原始问题已经非常适合检索，可原样返回作为第一个变体。
- 不要解释，只输出变体。

变体："""


async def rewrite_query_for_rag(
    query: str, count: int = 3, stop_signal: StopSignal | None = None
) -> list[str]:
    """为 RAG 生成检索优化的查询变体。失败时回退到原始查询。"""
    if stop_signal and stop_signal.is_set():
        return [query]

    if not settings.llm_api_key:
        return [query]

    prompt = QUERY_REWRITE_PROMPT.format(query=query, count=count)
    try:
        client = get_async_client()
        response = await client.post(
            f"{settings.llm_base_url}/chat/completions",
            headers={"Authorization": f"Bearer {settings.llm_api_key}"},
            json={
                "model": settings.llm_model,
                "messages": [{"role": "user", "content": prompt}],
                "stream": False,
                "temperature": settings.rag_rewrite_temperature,
                "max_tokens": 200,
            },
        )
        response.raise_for_status()
        data = response.json()
        content = data.get("choices", [{}])[0].get("message", {}).get("content", "").strip()
        variants = [line.strip("-* ").strip() for line in content.splitlines() if line.strip()]
        variants = [v for v in variants if v]
        if variants:
            return variants[:count]
    except Exception as exc:
        logger.warning("RAG 查询改写失败: %s", exc)

    return [query]


def _format_local_context(items: list[Any], start: int = 1) -> tuple[str, int]:
    """将检索到的分块/wiki 页面格式化为本地上下文，按文献/来源合并编号。

    同一篇文献的多个 chunk 共享同一个引用编号，避免 [1][2][3] 全部指向同一文献。

    Returns:
        (格式化后的上下文字符串, 下一个可用的引用编号)
    """
    from collections import OrderedDict

    # 按来源分组：DocumentChunk 按 document_id 分组，WikiPage 单独成组
    sources: OrderedDict[str, dict[str, Any]] = OrderedDict()

    def _source_key(item: Any) -> str:
        if isinstance(item, DocumentChunk):
            return f"doc:{item.document_id}"
        if isinstance(item, WikiPage):
            return f"wiki:{item.id}"
        return f"other:{id(item)}"

    for item in items:
        key = _source_key(item)
        if key not in sources:
            sources[key] = {
                "items": [],
                "type": "chunk" if isinstance(item, DocumentChunk) else "wiki",
            }
        sources[key]["items"].append(item)

    parts = []
    i = start
    for source in sources.values():
        first_item = source["items"][0]
        if source["type"] == "chunk":
            meta = first_item.chunk_metadata or {}
            doc_title = meta.get("doc_title", "未知文献")
            page = meta.get("page", "")
            page_info = f" (第{page}页)" if page else ""
            # 合并同一文献的多个 chunk 内容
            contents = []
            for chunk in source["items"]:
                chunk_meta = chunk.chunk_metadata or {}
                chunk_page = chunk_meta.get("page", "")
                chunk_page_info = f" [第{chunk_page}页]" if chunk_page else ""
                chunk_max_chars = _positive_int_setting("rag_context_chunk_max_chars", 1600)
                content = chunk.content[:chunk_max_chars]
                if len(chunk.content) > chunk_max_chars:
                    content += "\n[片段已截断]"
                contents.append(f"{content}{chunk_page_info}")
            combined = "\n\n".join(contents)
            parts.append(f"[{i}] [{doc_title}{page_info}]\n{combined}")
        else:
            wiki = first_item
            combined = "\n\n".join(p.content[:1500] for p in source["items"])
            parts.append(f"[{i}] [Wiki] {wiki.title}\n{combined}")
        i += 1

    return "\n\n".join(parts) if parts else "", i


def _limit_context_text(text: str, max_chars: int) -> str:
    """将上下文裁剪到字符预算内，避免弱相关资料挤占模型窗口。"""
    if len(text) <= max_chars:
        return text
    marker = "\n\n[上下文已截断]"
    return text[: max(0, max_chars - len(marker))].rstrip() + marker


def _rank_fused_context(
    results: list[tuple[list[Any], list[Any], list[dict[str, Any]]]],
    *,
    local_limit: int,
    web_limit: int,
) -> tuple[list[Any], list[dict[str, Any]]]:
    """用倒数排名融合合并多查询结果，并限制最终上下文数量。

    查询改写会带来多个候选排序。直接拼接会放大低相关资料；RRF 会优先保留
    在原始查询和改写查询中都排名靠前的条目，且不依赖数据库返回额外评分字段。
    """
    rrf_k = 60
    local_scores: dict[str, float] = {}
    local_items: dict[str, Any] = {}
    web_scores: dict[str, float] = {}
    web_items: dict[str, dict[str, Any]] = {}

    for chunks, wiki_pages, papers in results:
        for rank, item in enumerate([*chunks, *wiki_pages], start=1):
            key = f"{type(item).__name__}:{item.id}"
            local_items.setdefault(key, item)
            local_scores[key] = local_scores.get(key, 0.0) + 1 / (rrf_k + rank)

        for rank, paper in enumerate(papers, start=1):
            key = str(paper.get("paper_id") or paper.get("url") or paper.get("title", ""))
            if not key:
                continue
            web_items.setdefault(key, paper)
            web_scores[key] = web_scores.get(key, 0.0) + 1 / (rrf_k + rank)

    ranked_local = sorted(local_items, key=lambda key: (-local_scores[key], key))
    ranked_web = sorted(web_items, key=lambda key: (-web_scores[key], key))
    return (
        [local_items[key] for key in ranked_local[:local_limit]],
        [web_items[key] for key in ranked_web[:web_limit]],
    )


def _paper_url(paper: dict[str, Any]) -> str:
    """为论文构造可点击 URL；优先使用已有 url 字段，否则按来源拼接。

    仅返回 http/https 或相对路径形式的安全 URL，避免 XSS。
    """
    url = paper.get("url")
    if url:
        return _safe_url(url)
    source = paper.get("source", "")
    pid = paper.get("paper_id", "")
    if source == "arxiv" and pid:
        return f"https://arxiv.org/abs/{pid}"
    if source == "semantic_scholar" and pid:
        return f"https://www.semanticscholar.org/paper/{pid}"
    if source == "openalex" and pid:
        return f"https://openalex.org/works/{pid}"
    return ""


def _safe_url(url: str) -> str:
    """校验 URL 是否安全可点击。

    只允许 http/https 协议，或本应用内部相对路径。其它协议（如 javascript:）
    返回空字符串，防止前端点击执行恶意脚本。
    """
    if not url:
        return ""
    url = url.strip()
    # 允许本站相对路径（本地文献、wiki）
    if url.startswith("/") and not url.startswith("//"):
        return url
    lower = url.lower()
    if lower.startswith("http://") or lower.startswith("https://"):
        return url
    return ""


def _format_web_context(papers: list[dict[str, Any]], start: int = 1) -> tuple[str, int]:
    """将联网搜索结果格式化为上下文。

    Returns:
        (格式化后的上下文字符串, 下一个可用的引用编号)
    """
    if not papers:
        return "", start
    parts = []
    i = start
    for paper in papers:
        title = paper.get("title", "")
        abstract = paper.get("abstract", "")[:500]
        authors = paper.get("authors", "")
        url = _paper_url(paper)
        parts.append(f"[{i}] {title}\n作者：{authors}\n摘要：{abstract}\n链接：{url}")
        i += 1
    return "\n\n".join(parts), i


def _extract_search_keywords(query: str) -> list[str]:
    """从查询中提取关键词，支持中英文。

    - 中文：提取长度 >= 2 的连续中文字符
    - 英文：按非字母数字字符分词，保留长度 >= 3 的词
    - 去除常见无意义停用词
    """
    # 简单停用词，避免关键词匹配过于宽泛
    stop_words = {
        "the", "and", "for", "are", "but", "not", "you", "all", "can", "had",
        "her", "was", "one", "our", "out", "day", "get", "has", "him", "his",
        "how", "its", "may", "new", "now", "old", "see", "two", "who", "use",
        "way", "many", "any", "say", "man", "try", "ask", "end", "why", "let",
        "put", "own", "tell", "very", "when", "much", "would", "there", "their",
        "what", "your", "about", "could", "other", "after", "first", "never",
        "these", "think", "where", "being", "every", "great", "might", "shall",
        "still", "those", "while", "this", "that", "with", "from", "they", "have",
        "were", "said", "each", "which", "will", "them", "than", "been", "time",
        "more", "some", "into", "just", "like", "over", "also", "back", "only",
        "know", "take", "year", "good", "come", "make", "well", "work", "life",
        "even", "here", "look", "down", "most", "long", "last", "find", "give",
        "does", "made", "part", "such", "keep", "call", "came", "need", "feel",
        "seem", "turn", "hand", "high", "sure", "upon", "head", "help", "home",
        "side", "move", "both", "once", "same", "must", "name", "left", "done",
        "open", "case", "show", "live", "play", "went", "told", "seen", "hear",
        "talk", "soon", "read", "stop", "face", "fact", "land", "line", "kind",
        "next", "word",
        # 中文停用词
        "的", "了", "在", "是", "我", "有", "和", "就", "不", "人", "都", "一",
        "一个", "上", "也", "很", "到", "说", "要", "去", "你", "会", "着", "没有",
        "看", "好", "自己", "这", "那", "我们", "你们", "他们", "它们", "之", "与",
        "及", "等", "或", "但", "而", "因为", "所以", "如果", "虽然",
    }

    query_lower = query.lower()

    # 中文词：长度 >= 2 的连续中文字符
    chinese_tokens = re.findall(r"[一-鿿]{2,}", query_lower)
    # 英文/数字词：长度 >= 3
    english_tokens = re.findall(r"[a-z0-9]{3,}", query_lower)

    keywords: list[str] = []
    seen: set[str] = set()
    for token in chinese_tokens + english_tokens:
        if token in stop_words or token in seen:
            continue
        seen.add(token)
        keywords.append(token)

    return keywords


async def retrieve_chunks(
    db: AsyncSession,
    query: str,
    user_id: UUID,
    top_k: int | None = None,
    research_direction: str | None = None,
    document_ids: list[UUID] | None = None,
    similarity_threshold: float = 0.3,
    query_vector: list[float] | None = None,
    max_chunks_per_doc: int = 3,
) -> list[DocumentChunk]:
    """检索与查询最相关的文献分块。

    Args:
        db: 数据库会话
        query: 查询文本
        user_id: 当前用户 ID（权限过滤）
        top_k: 返回最大数量
        research_direction: 研究方向过滤，None 表示不限制
        document_ids: 限定检索的文献范围，None 表示不限
        similarity_threshold: 余弦相似度阈值（0-1，越大越严格）
        query_vector: 可选的预计算查询向量；未提供时实时生成
        max_chunks_per_doc: 单篇文献最多保留的分块数
    """
    from app.models.document import Document

    top_k = top_k or settings.top_k
    if query_vector is None:
        query_vector = await embed_text(query)

    # 计算余弦距离：cosine_distance = 1 - cosine_similarity
    # 阈值 0.3 对应距离 0.7
    distance_threshold = 1.0 - similarity_threshold

    # 先取一个更大的候选池，便于后续按文档去重并保留高质量结果
    candidate_limit = top_k * 3

    stmt = (
        select(
            DocumentChunk,
            (1 - DocumentChunk.embedding.cosine_distance(query_vector)).label("similarity"),
        )
        .join(Document)
        .where(Document.user_id == user_id)
        .where(DocumentChunk.embedding.cosine_distance(query_vector) <= distance_threshold)
        .order_by(DocumentChunk.embedding.cosine_distance(query_vector))
        .limit(candidate_limit)
    )

    if research_direction:
        stmt = stmt.where(Document.research_direction == research_direction)

    if document_ids:
        stmt = stmt.where(Document.id.in_(document_ids))

    result = await db.execute(stmt)
    rows = result.all()

    # 去重：每篇文档最多保留 max_chunks_per_doc 个最相关的分块，
    # 再按全局相似度取前 top_k 个，兼顾召回率与上下文长度
    doc_chunk_counts: dict[UUID, int] = {}
    deduped_chunks: list[DocumentChunk] = []
    for row in rows:
        chunk = row[0]
        count = doc_chunk_counts.get(chunk.document_id, 0)
        if count >= max_chunks_per_doc:
            continue
        doc_chunk_counts[chunk.document_id] = count + 1
        deduped_chunks.append(chunk)
        if len(deduped_chunks) >= top_k:
            break

    return deduped_chunks


async def retrieve_wiki_pages(
    db: AsyncSession,
    query: str,
    user_id: UUID | None = None,
    limit: int = 3,
    similarity_threshold: float | None = None,
    query_vector: list[float] | None = None,
    research_direction: str | None = None,
) -> list[WikiPage]:
    """检索 wiki 页面：优先使用向量检索，回退到关键词匹配。

    Args:
        db: 数据库会话
        query: 查询文本
        user_id: 当前用户 ID（目前未参与过滤，预留）
        limit: 返回最大数量
        query_vector: 可选的预计算查询向量；未提供时实时生成
        research_direction: 研究方向过滤，None 表示不限制
    """
    # 尝试向量检索
    try:
        if query_vector is None:
            query_vector = await embed_text(query)
        threshold = (
            similarity_threshold
            if similarity_threshold is not None
            else _similarity_setting("rag_wiki_similarity_threshold", 0.35)
        )
        distance_threshold = 1.0 - threshold
        stmt = (
            select(WikiPage)
            .where(
                WikiPage.status == "completed",
                WikiPage.page_type.in_(["source", "entity", "topic"]),
                WikiPage.embedding.isnot(None),
                WikiPage.embedding.cosine_distance(query_vector) <= distance_threshold,
            )
            .order_by(WikiPage.embedding.cosine_distance(query_vector))
            .limit(limit)
        )
        if research_direction:
            stmt = stmt.where(WikiPage.research_direction == research_direction)

        result = await db.execute(stmt)
        vector_results = list(result.scalars().all())
        if vector_results:
            return vector_results
    except Exception:
        logger.debug("Wiki 向量检索失败，回退到关键词匹配")

    # 回退：关键词匹配
    keywords = _extract_search_keywords(query)
    if not keywords:
        return []

    filters = []
    for kw in keywords:
        filters.append(WikiPage.title.ilike(f"%{kw}%"))
        filters.append(WikiPage.content.ilike(f"%{kw}%"))

    stmt = (
        select(WikiPage)
        .where(
            WikiPage.status == "completed",
            WikiPage.page_type.in_(["source", "entity", "topic"]),
            or_(*filters),
        )
        .order_by(WikiPage.updated_at.desc())
        .limit(limit)
    )
    if research_direction:
        stmt = stmt.where(WikiPage.research_direction == research_direction)

    result = await db.execute(stmt)
    return list(result.scalars().all())


async def retrieve_web_papers(
    query: str, limit: int = 3, research_direction: str | None = None
) -> list[dict[str, Any]]:
    """联网搜索：学术搜索 + 通用搜索（SearXNG/DuckDuckGo）。"""
    try:
        try:
            academic_papers = await _retrieve_academic(query, limit, research_direction)
        except Exception as exc:
            logger.warning("学术搜索异常: %s", exc)
            academic_papers = []

        # 学术结果足够时不混入通用网页；仅在学术来源不足时用网页搜索补位。
        general_papers: list[dict[str, Any]] = []
        if len(academic_papers) < limit:
            try:
                general_papers = await search_service.search_web_general(
                    query, limit=limit - len(academic_papers)
                )
            except Exception as exc:
                logger.warning("通用搜索异常: %s", exc)

        all_papers: list[dict[str, Any]] = []
        seen = set()
        for paper in academic_papers + general_papers:
            pid = paper.get("paper_id", "") or paper.get("url", "")
            if pid and pid in seen:
                continue
            seen.add(pid)
            all_papers.append(paper)
        return all_papers[:limit]
    except Exception:
        logger.exception("联网搜索失败")
        return []


async def _retrieve_academic(
    query: str, limit: int = 3, research_direction: str | None = None
) -> list[dict[str, Any]]:
    """学术搜索部分。"""
    if research_direction and research_direction in TOP_VENUES:
        top_results = await search_service.search_top_papers(
            query, research_direction, limit=limit
        )
        all_papers = []
        seen_ids: set[str] = set()
        for paper in top_results.get("papers", []):
            pid = paper.get("paper_id", "")
            if pid and pid not in seen_ids:
                seen_ids.add(pid)
                all_papers.append(paper)
        if len(all_papers) < limit:
            general_results = await search_service.search_papers(
                query, limit=limit - len(all_papers)
            )
            for paper in general_results.get("papers", []):
                pid = paper.get("paper_id", "")
                if pid and pid not in seen_ids:
                    seen_ids.add(pid)
                    all_papers.append(paper)
        return all_papers[:limit]
    results = await search_service.search_papers(query, limit=limit)
    return results.get("papers", [])

async def retrieve_context(
    db: AsyncSession,
    query: str,
    user_id: UUID,
    top_k: int | None = None,
    research_direction: str | None = None,
    document_ids: list[UUID] | None = None,
    include_web: bool = False,
    rewrite_query: bool = False,
    stop_signal: StopSignal | None = None,
) -> tuple[list[Any], list[dict[str, Any]]]:
    """同时检索本地文献、wiki 页面和联网搜索结果。

    查询嵌入只生成一次，并复用于本地文献与 wiki 向量检索；
    本地检索与 wiki 检索并行执行以降低延迟。

    Args:
        include_web: 是否启用联网搜索。默认 False；开启时会并发检索顶刊顶会/通用学术 API。
                     知识库检索结果仅作为辅助参考，不应因本地资料不足而拒绝回答。
        rewrite_query: 是否启用查询改写。默认 False；开启时会生成多个检索变体并合并结果。
        stop_signal: 可选的取消信号，设置后提前终止检索。

    Returns:
        (本地上下文列表, 联网搜索结果列表)
    """
    try:
        return await _retrieve_context_internal(
            db,
            query,
            user_id,
            top_k=top_k,
            research_direction=research_direction,
            document_ids=document_ids,
            include_web=include_web,
            rewrite_query=rewrite_query,
            stop_signal=stop_signal,
        )
    except Exception as exc:
        logger.warning("检索上下文失败，将使用空上下文继续回答: %s", exc)
        return [], []


async def _retrieve_context_internal(
    db: AsyncSession,
    query: str,
    user_id: UUID,
    top_k: int | None = None,
    research_direction: str | None = None,
    document_ids: list[UUID] | None = None,
    include_web: bool = False,
    rewrite_query: bool = False,
    stop_signal: StopSignal | None = None,
) -> tuple[list[Any], list[dict[str, Any]]]:
    """retrieve_context 的内部实现，负责实际的检索逻辑。"""
    if stop_signal and stop_signal.is_set():
        return [], []

    queries = [query]
    if rewrite_query and settings.rag_query_rewrite_enabled:
        queries = await rewrite_query_for_rag(
            query, count=settings.rag_rewrite_variants, stop_signal=stop_signal
        )
        # 确保原始查询排在第一位且一定参与检索
        queries = [query] + [q for q in queries if q != query]

    local_items: list[Any] = []
    web_papers: list[dict[str, Any]] = []
    target_k = top_k or settings.top_k

    # 限制查询改写后的并发检索数量，避免同时发起过多外部 API 请求
    _retrieve_semaphore = asyncio.Semaphore(2)

    # 并行生成所有查询变体的 embedding，减少多次 API 调用带来的串行延迟
    if stop_signal and stop_signal.is_set():
        return [], []
    query_vectors = await embed_texts(queries)

    async def _retrieve_for_query(
        q: str, qv: list[float]
    ) -> tuple[list[Any], list[Any], list[dict[str, Any]]]:
        """对单个查询并行检索本地文献、wiki 和联网论文。"""
        if stop_signal and stop_signal.is_set():
            return [], [], []
        async with _retrieve_semaphore:
            chunks_coro = retrieve_chunks(
                db,
                q,
                user_id,
                top_k=target_k,
                research_direction=research_direction,
                document_ids=document_ids,
                query_vector=qv,
            )
            wiki_coro = retrieve_wiki_pages(
                db,
                q,
                limit=settings.top_k,
                query_vector=qv,
                research_direction=research_direction,
            )
            web_coro = (
                retrieve_web_papers(q, limit=3, research_direction=research_direction)
                if include_web
                else _empty_papers()
            )

            chunks, wiki_pages, papers = await asyncio.gather(chunks_coro, wiki_coro, web_coro)
            return chunks, wiki_pages, papers if include_web else []

    # 并行执行所有查询变体的检索，降低多查询改写时的总延迟
    results = await asyncio.gather(
        *(_retrieve_for_query(q, qv) for q, qv in zip(queries, query_vectors, strict=False))
    )

    if stop_signal and stop_signal.is_set():
        return [], []

    context_item_limit = _positive_int_setting("rag_context_max_items", target_k)
    local_items, web_papers = _rank_fused_context(
        results,
        local_limit=context_item_limit,
        web_limit=min(context_item_limit, 4),
    )

    return local_items, web_papers


async def _empty_papers() -> list[dict[str, Any]]:
    """用于在禁用联网搜索时占位并行 gather 的空协程。"""
    return []


async def stream_answer(
    query: str,
    local_items: list[Any],
    web_papers: list[dict[str, Any]],
    previous_messages: list[dict[str, str]] | None = None,
    use_knowledge_base: bool = True,
    stop_signal: StopSignal | None = None,
) -> AsyncGenerator[str, None]:
    """流式生成回答。

    当 LLM_API_KEY 为空时，返回伪流式回答，用于本地验证。

    Args:
        query: 当前问题。
        local_items: 本地检索结果。
        web_papers: 联网检索结果。
        previous_messages: 历史消息，每项包含 role 与 content；会被 prepend 到当前请求中。
        use_knowledge_base: 是否基于检索到的资料回答。False 时使用通用闲聊 prompt。
        stop_signal: 可选的取消信号，设置后提前终止生成。
    """
    if stop_signal and stop_signal.is_set():
        return

    local_context, next_idx = _format_local_context(local_items)
    context_max_chars = _positive_int_setting("rag_context_max_chars", 12000)
    local_budget = int(context_max_chars * 0.75)
    local_context = _limit_context_text(local_context, local_budget)
    web_context, _ = _format_web_context(web_papers, start=next_idx)
    web_context = _limit_context_text(
        web_context, max(0, context_max_chars - len(local_context))
    )

    # 仅在有资料时才附加参考上下文
    parts = []
    if local_context:
        parts.append(f"【本地文献资料】\n{local_context}")
    if web_context:
        parts.append(f"【联网搜索结果】\n{web_context}")
    context_section = "\n\n".join(parts) if parts else ""

    if not settings.llm_api_key:
        if use_knowledge_base and (local_items or web_papers):
            demo_text = (
                f"（本地演示模式）根据检索到的 {len(local_items)} 段本地文献和 "
                f"{len(web_papers)} 篇联网论文，问题「{query}」的答案是：\n\n"
                "由于未配置 LLM_API_KEY，当前返回的是占位回答。"
                "配置真实 API Key 后即可看到基于上下文的生成结果。"
            )
        else:
            demo_text = f"（本地演示模式）{query}\n\n由于未配置 LLM_API_KEY，当前返回的是占位回答。"
        # 模拟流式，每 4 个字符输出一次
        for i in range(0, len(demo_text), 4):
            yield demo_text[i : i + 4]
        return

    if use_knowledge_base and context_section:
        prompt = SYSTEM_PROMPT.format(
            context_section=context_section,
            query=query,
        )
    elif use_knowledge_base:
        # 需要检索但无本地/联网资料：基于专业知识回答，不拒绝
        prompt = NO_CONTEXT_PROMPT.format(query=query)
    else:
        prompt = GENERAL_PROMPT.format(query=query)

    history_messages = [
        {"role": msg["role"], "content": msg["content"]}
        for msg in (previous_messages or [])
        if msg.get("role") in ("user", "assistant") and msg.get("content")
    ]

    payload = {
        "model": settings.llm_model,
        "messages": [
            {
                "role": "system",
                "content": (
                    "你是一个专业的学术助手。请严格遵循以下规则："
                    "1. 直接给出答案，不输出任何思考过程、推理步骤或内心独白；"
                    "2. 不使用  response、think 等 XML 标签包裹内容；"
                    "3. 用标准 Markdown 格式组织回答（标题、列表、表格等）。"
                ),
            },
            *history_messages,
            {"role": "user", "content": prompt},
        ],
        "stream": True,
        "temperature": 0.3,
        "max_tokens": settings.rag_max_tokens,
    }

    client = get_async_client()
    last_exc: Exception | None = None
    for attempt in range(3):
        try:
            async with client.stream(
                "POST",
                f"{settings.llm_base_url}/chat/completions",
                headers={"Authorization": f"Bearer {settings.llm_api_key}"},
                json=payload,
                follow_redirects=True,
            ) as response:
                try:
                    response.raise_for_status()
                except httpx.HTTPStatusError as exc:
                    error_text = await exc.response.aread()
                    logger.error(
                        "LLM API 返回错误: status=%s body=%s",
                        exc.response.status_code,
                        error_text.decode()[:500],
                    )
                    # 5xx 类错误可重试，4xx 类错误直接返回
                    if exc.response.status_code >= 500:
                        last_exc = exc
                        await asyncio.sleep(min(2**attempt, 4))
                        continue
                    yield f"（LLM 服务暂时不可用，状态码: {exc.response.status_code}，请检查配置）"
                    return

                async for line in response.aiter_lines():
                    if stop_signal and await stop_signal.check():
                        logger.debug("stream_answer 收到停止信号，提前结束")
                        break
                    line = line.strip()
                    if not line or line == "data: [DONE]":
                        continue
                    if line.startswith("data: "):
                        line = line[6:]
                    try:
                        data: dict[str, Any] = json.loads(line)
                    except Exception:
                        continue
                    delta = data.get("choices", [{}])[0].get("delta", {})
                    content = delta.get("content")
                    # reasoning_content 是供应商返回的内部推理，不属于面向用户的回答。
                    # 无论 content 是否暂时为空，都不能把它回传或持久化到会话记录中。
                    if content:
                        yield content
            # 流式请求成功完成，直接结束
            break
        except httpx.ConnectError as exc:
            logger.warning("无法连接到 LLM 服务 (attempt %d/3): %s", attempt + 1, exc)
            last_exc = exc
            await asyncio.sleep(min(2**attempt, 4))
        except httpx.TimeoutException as exc:
            logger.warning("LLM 请求超时 (attempt %d/3): %s", attempt + 1, exc)
            last_exc = exc
            await asyncio.sleep(min(2**attempt, 4))
        except httpx.NetworkError as exc:
            logger.warning("LLM 网络错误 (attempt %d/3): %s", attempt + 1, exc)
            last_exc = exc
            await asyncio.sleep(min(2**attempt, 4))
        except httpx.HTTPStatusError as exc:
            # 已在内部处理可重试状态码，此处为兜底
            logger.error("LLM HTTP 错误: %s", exc)
            yield f"（LLM 服务暂时不可用，状态码: {exc.response.status_code}，请检查配置）"
            return
        except Exception:
            logger.exception("LLM 调用未知错误")
            yield "（调用 AI 服务时出错，请稍后重试）"
            return
    else:
        # 全部重试失败
        if isinstance(last_exc, httpx.ConnectError):
            yield "（无法连接到 AI 服务，请检查网络配置和 LLM_BASE_URL）"
        elif isinstance(last_exc, httpx.TimeoutException):
            yield "（AI 服务响应超时，请稍后重试）"
        else:
            yield "（调用 AI 服务时出错，请稍后重试）"
        return

    # 流结束后不再附加【引用来源】文本，引用由前端单独渲染
    citations = build_citations_list(local_items, web_papers)
    if citations:
        logger.debug("生成 %d 条引用", len(citations))


def build_citations_list(
    local_items: list[Any],
    web_papers: list[dict[str, Any]] | None = None,
    start: int = 1,
) -> list[dict[str, Any]]:
    """从本地检索结果和联网搜索结果构建统一编号引用列表。

    同一篇文献的多个 chunk 只生成一条引用。
    返回结构化字典列表，便于前端渲染可点击链接。
    """
    citations: list[dict[str, Any]] = []
    i = start

    # 本地文献 / Wiki 引用：按文档/来源去重
    seen_doc_ids: set[UUID] = set()
    seen_wiki_ids: set[UUID] = set()
    for item in local_items:
        if isinstance(item, DocumentChunk):
            if item.document_id in seen_doc_ids:
                continue
            seen_doc_ids.add(item.document_id)
            meta = item.chunk_metadata or {}
            doc_title = meta.get("doc_title", "未知文献")
            page = meta.get("page", "")
            citations.append(
                {
                    "number": i,
                    "type": "local",
                    "title": doc_title,
                    "url": f"/documents/{item.document_id}",
                    "page": page,
                    "document_id": str(item.document_id),
                }
            )
            i += 1
        elif isinstance(item, WikiPage):
            if item.id in seen_wiki_ids:
                continue
            seen_wiki_ids.add(item.id)
            citations.append(
                {
                    "number": i,
                    "type": "wiki",
                    "title": item.title,
                    "url": f"/wiki/{item.page_type}/{item.slug}",
                    "page": None,
                }
            )
            i += 1

    # 联网论文引用
    for paper in web_papers or []:
        url = _paper_url(paper)
        if not url:
            logger.warning("联网论文 %s 没有可用链接", paper.get("paper_id", ""))
        citations.append(
            {
                "number": i,
                "type": "web",
                "title": paper.get("title", ""),
                "url": url,
                "page": None,
            }
        )
        i += 1

    return citations


def format_citation_text(citation: dict[str, Any]) -> str:
    """将结构化引用格式化为人类可读的文本。"""
    if citation["type"] == "local":
        page = citation.get("page")
        page_info = f" 第{page}页" if page else ""
        return f"[{citation['number']}] 《{citation['title']}》{page_info}"
    if citation["type"] == "wiki":
        return f"[{citation['number']}] Wiki: [[{citation['title']}]]"
    return f"[{citation['number']}] Web: {citation['title']}"


def format_citations_text(citations: list[dict[str, Any]]) -> list[str]:
    """将结构化引用列表格式化为文本列表（兼容旧数据）。"""
    return [format_citation_text(c) for c in citations]
