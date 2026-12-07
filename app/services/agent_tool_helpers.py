"""Agent 工具层的纯辅助函数：检索结果裁剪、多词合并、轮询去重。"""

from __future__ import annotations

import contextlib
from collections.abc import Callable
from typing import Any

# 单条文本字段的输出截断，避免把整段 chunk 塞进模型上下文。
MAX_TEXT_CHARS = 800
MAX_ABSTRACT_CHARS = 300

# 多 query 检索（P0-2）：一次工具调用可带多条检索词，避免模型逐条换词重试。
MAX_QUERIES_PER_CALL: dict[str, int] = {
    "search_knowledge": 5,
    "search_web_papers": 3,
    "search_web": 5,
}


def _clip(text: Any, limit: int) -> str:
    value = str(text or "").strip()
    return value if len(value) <= limit else value[:limit] + "…"


def summarize_item(item: Any) -> dict[str, Any]:
    """把 DocumentChunk / WikiPage 序列化为紧凑 dict。"""
    module = type(item).__module__
    name = type(item).__name__
    if name == "DocumentChunk" or "document_chunk" in module:
        meta = getattr(item, "chunk_metadata", None) or {}
        doc_id = str(getattr(item, "document_id", "") or "")
        chunk_index = getattr(item, "chunk_index", None)
        page_num = meta.get("page_num") if meta.get("page_num") is not None else meta.get("page")
        version = meta.get("version") or meta.get("doc_version")
        category = meta.get("doc_category")
        block_type = meta.get("block_type") or meta.get("kind") or "text"
        from app.services.citation_guard_service import build_citation_anchor

        payload = {
            "type": "chunk",
            "document_id": doc_id,
            "doc_title": _clip(meta.get("doc_title"), 200) or "(untitled)",
            "chunk_index": chunk_index,
            "block_type": str(block_type),
            "citation_anchor": build_citation_anchor(doc_id, chunk_index, page_num),
            "content": _clip(getattr(item, "content", ""), MAX_TEXT_CHARS),
        }
        if page_num is not None and str(page_num).strip():
            payload["page_num"] = page_num
        if version is not None and str(version).strip():
            payload["version"] = str(version).strip()
        if category is not None and str(category).strip():
            payload["doc_category"] = str(category).strip()
        similarity = getattr(item, "similarity", None)
        if similarity is not None:
            with contextlib.suppress(TypeError, ValueError):
                payload["score"] = round(float(similarity), 3)
        return payload
    if name == "WikiPage" or "wiki_page" in module:
        return {
            "type": "wiki",
            "title": getattr(item, "title", ""),
            "slug": getattr(item, "slug", ""),
            "content": _clip(getattr(item, "content", ""), MAX_TEXT_CHARS),
        }
    return {"type": "unknown", "summary": _clip(item, MAX_TEXT_CHARS)}


def summarize_paper(paper: dict[str, Any]) -> dict[str, Any]:
    """把学术搜索结果精简为标题/年份/来源/摘要/链接（带分区与影响因子）。"""
    return {
        "title": _clip(paper.get("title"), 200),
        "year": paper.get("year"),
        "venue": paper.get("venue") or paper.get("source"),
        "cas_zone": paper.get("cas_zone"),
        "jcr_quartile": paper.get("jcr_quartile"),
        "impact_factor": paper.get("impact_factor"),
        "abstract": _clip(paper.get("abstract"), MAX_ABSTRACT_CHARS),
        "url": paper.get("url"),
    }


def merge_query_terms(
    query: Any, queries: Any, *, cap: int, min_chars: int = 1
) -> list[str]:
    """把 `query` / `queries` 合成去重后的检索词（保序、单条≤500 字）。"""
    raw: list[str] = []
    if isinstance(queries, (list, tuple)):
        raw.extend(str(item) for item in queries)
    if query:
        raw.append(str(query))
    merged: list[str] = []
    seen: set[str] = set()
    for item in raw:
        text = item.strip()[:500]
        key = text.casefold()
        if not text or len(text) < min_chars or key in seen:
            continue
        seen.add(key)
        merged.append(text)
    return merged[:cap]


def round_robin_merge(
    groups: list[list[Any]], *, limit: int, key_fn: Callable[[Any], str]
) -> list[Any]:
    """按轮询合并多组结果（各来源第一条优先，再第二轮），按 key 去重。"""
    merged: list[Any] = []
    seen: set[str] = set()
    index = 0
    while len(merged) < limit and any(index < len(group) for group in groups):
        for group in groups:
            if index >= len(group):
                continue
            item = group[index]
            key = key_fn(item)
            if key and key in seen:
                continue
            if key:
                seen.add(key)
            merged.append(item)
            if len(merged) >= limit:
                break
        index += 1
    return merged


def item_identity(item: Any) -> str:
    """本地检索结果的去重键：chunk 用「文献 id + 块号」，wiki 用 slug。"""
    module = type(item).__module__
    name = type(item).__name__
    if name == "DocumentChunk" or "document_chunk" in module:
        return f"chunk:{getattr(item, 'document_id', '')}:{getattr(item, 'chunk_index', '')}"
    if name == "WikiPage" or "wiki_page" in module:
        return f"wiki:{getattr(item, 'slug', '') or getattr(item, 'title', '')}"
    return f"other:{str(item)[:80]}"


def paper_identity(paper: dict[str, Any]) -> str:
    """学术结果的去重键：DOI / URL / 标题三选一（小写）。"""
    for key in ("doi", "url", "title"):
        value = str(paper.get(key) or "").strip().lower()
        if value:
            return f"{key}:{value}"
    return ""
