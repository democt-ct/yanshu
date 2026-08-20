"""检索评测：对比开启/关闭 Wiki 知识库时的上下文召回质量。

每道题分别以「无 Wiki（仅文献分块）」与「有 Wiki（分块 + 知识库页）」两种模式
调用生产检索链路 `retrieve_context`，输出两种模式的条目组成、延迟与黄金指标。
黄金指标仅在数据集条目提供 expected_chunk_ids / expected_wiki_page_ids 时计算。
"""

from __future__ import annotations

import logging
import time
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.wiki_page import WikiPage
from app.services.rag_service import retrieve_context
from eval.metrics import mean, mrr_at_k, ndcg_at_k, recall_at_k, safe_div

logger = logging.getLogger(__name__)

DEFAULT_TOP_K = 8
DEFAULT_MAX_CHUNKS_PER_DOC = 5


def _item_id(item: Any) -> str:
    return str(getattr(item, "id", ""))


def _is_wiki(item: Any) -> bool:
    return isinstance(item, WikiPage)


def _chunk_title(item: Any) -> str:
    metadata = getattr(item, "chunk_metadata", None) or {}
    return str(
        metadata.get("doc_title")
        or metadata.get("document_id")
        or getattr(item, "document_id", "")
    )


def _wiki_title(item: Any) -> str:
    return str(getattr(item, "title", ""))


async def _retrieve_variant(
    db: AsyncSession,
    query: str,
    user_id: UUID,
    research_direction: str | None,
    *,
    include_wiki: bool,
    top_k: int,
    max_chunks_per_doc: int,
) -> dict[str, Any]:
    """按指定模式跑一次生产检索链路，返回分块/Wiki 条目与耗时。"""
    start = time.perf_counter()
    local_items, _ = await retrieve_context(
        db,
        query,
        user_id,
        top_k=top_k,
        max_chunks_per_doc=max_chunks_per_doc,
        research_direction=research_direction,
        include_web=False,
        include_wiki=include_wiki,
    )
    elapsed_ms = int((time.perf_counter() - start) * 1000)
    chunks = [item for item in local_items if not _is_wiki(item)]
    wikis = [item for item in local_items if _is_wiki(item)]
    return {
        "chunks": chunks,
        "wikis": wikis,
        "elapsed_ms": elapsed_ms,
    }


def _golden_agg(
    records: list[dict[str, Any]],
    *,
    chunk_ids_key: str,
    wiki_ids_key: str | None = None,
    combined_key: str | None = None,
) -> dict[str, Any] | None:
    """对含黄金标注的条目聚合 Recall/MRR/NDCG（无黄金标注时返回 None）。"""
    golden = [r for r in records if r.get("has_golden")]
    chunk_golden = [r for r in records if r.get("has_chunk_gold")]
    wiki_golden = [r for r in records if r.get("has_wiki_gold")]
    doc_golden = [r for r in records if r.get("has_doc_gold")]
    if not golden:
        return None

    result: dict[str, Any] = {}
    chunk_recalls = [r["metrics"][chunk_ids_key]["recall"] for r in chunk_golden]
    chunk_mrrs = [r["metrics"][chunk_ids_key]["mrr"] for r in chunk_golden]
    chunk_ndcgs = [r["metrics"][chunk_ids_key]["ndcg"] for r in chunk_golden]
    result["chunk_recall_at_k"] = round(mean(chunk_recalls), 4)
    result["chunk_mrr_at_k"] = round(mean(chunk_mrrs), 4)
    result["chunk_ndcg_at_k"] = round(mean(chunk_ndcgs), 4)
    result["chunk_golden_queries"] = len(chunk_golden)

    if wiki_ids_key:
        wiki_recalls = [r["metrics"][wiki_ids_key]["recall"] for r in wiki_golden]
        wiki_mrrs = [r["metrics"][wiki_ids_key]["mrr"] for r in wiki_golden]
        wiki_ndcgs = [r["metrics"][wiki_ids_key]["ndcg"] for r in wiki_golden]
        result["wiki_recall_at_k"] = round(mean(wiki_recalls), 4)
        result["wiki_mrr_at_k"] = round(mean(wiki_mrrs), 4)
        result["wiki_ndcg_at_k"] = round(mean(wiki_ndcgs), 4)
        result["wiki_golden_queries"] = len(wiki_golden)

    if combined_key:
        result["context_coverage_at_k"] = round(
            mean(r["metrics"][combined_key]["recall"] for r in golden), 4
        )
    if doc_golden:
        result["doc_recall_at_k"] = round(
            mean(r["metrics"]["doc_with"]["recall"] for r in doc_golden), 4
        )
        result["doc_golden_queries"] = len(doc_golden)
    return result


async def run_retrieval_eval(
    db: AsyncSession,
    dataset: list[dict[str, Any]],
    user_id: UUID | str,
    *,
    top_k: int = DEFAULT_TOP_K,
    max_chunks_per_doc: int = DEFAULT_MAX_CHUNKS_PER_DOC,
) -> dict[str, Any]:
    """对数据集逐题跑「无 Wiki / 有 Wiki」双模式检索并聚合指标。"""
    if isinstance(user_id, str):
        user_id = UUID(user_id)

    per_query: list[dict[str, Any]] = []
    for entry in dataset:
        query = entry["query"]
        direction = entry.get("research_direction")
        without = await _retrieve_variant(
            db,
            query,
            user_id,
            direction,
            include_wiki=False,
            top_k=top_k,
            max_chunks_per_doc=max_chunks_per_doc,
        )
        with_wiki = await _retrieve_variant(
            db,
            query,
            user_id,
            direction,
            include_wiki=True,
            top_k=top_k,
            max_chunks_per_doc=max_chunks_per_doc,
        )

        chunk_ids_without = [_item_id(c) for c in without["chunks"]]
        chunk_ids_with = [_item_id(c) for c in with_wiki["chunks"]]
        wiki_ids = [_item_id(w) for w in with_wiki["wikis"]]
        combined_without = chunk_ids_without
        combined_with = chunk_ids_with + wiki_ids

        gold_chunk = {str(i) for i in entry.get("expected_chunk_ids", [])}
        gold_wiki = {str(i) for i in entry.get("expected_wiki_page_ids", [])}
        gold_docs = {str(i) for i in entry.get("expected_doc_ids", [])}
        gold_all = gold_chunk | gold_wiki
        doc_ids_without = {
            str(getattr(c, "document_id", "")) for c in without["chunks"]
        }
        doc_ids_with = {
            str(getattr(c, "document_id", "")) for c in with_wiki["chunks"]
        }

        metrics: dict[str, Any] = {
            "doc_without": {
                "recall": recall_at_k(list(doc_ids_without), gold_docs, top_k),
            },
            "doc_with": {
                "recall": recall_at_k(list(doc_ids_with), gold_docs, top_k),
            },
            "chunks_without": {
                "recall": recall_at_k(chunk_ids_without, gold_chunk, top_k),
                "mrr": mrr_at_k(chunk_ids_without, gold_chunk, top_k),
                "ndcg": ndcg_at_k(chunk_ids_without, gold_chunk, top_k),
            },
            "chunks_with": {
                "recall": recall_at_k(chunk_ids_with, gold_chunk, top_k),
                "mrr": mrr_at_k(chunk_ids_with, gold_chunk, top_k),
                "ndcg": ndcg_at_k(chunk_ids_with, gold_chunk, top_k),
            },
            "wiki_with": {
                "recall": recall_at_k(wiki_ids, gold_wiki, top_k),
                "mrr": mrr_at_k(wiki_ids, gold_wiki, top_k),
                "ndcg": ndcg_at_k(wiki_ids, gold_wiki, top_k),
            },
            "combined_without": {
                "recall": recall_at_k(combined_without, gold_all, top_k),
                "mrr": mrr_at_k(combined_without, gold_all, top_k),
                "ndcg": ndcg_at_k(combined_without, gold_all, top_k),
            },
            "combined_with": {
                "recall": recall_at_k(combined_with, gold_all, top_k),
                "mrr": mrr_at_k(combined_with, gold_all, top_k),
                "ndcg": ndcg_at_k(combined_with, gold_all, top_k),
            },
        }

        per_query.append(
            {
                "id": entry["id"],
                "query": query,
                "research_direction": direction or "",
                "has_golden": bool(gold_all),
                "has_chunk_gold": bool(gold_chunk),
                "has_wiki_gold": bool(gold_wiki),
                "has_doc_gold": bool(gold_docs),
                "chunk_titles_without": [_chunk_title(c) for c in without["chunks"]],
                "chunk_titles_with": [_chunk_title(c) for c in with_wiki["chunks"]],
                "wiki_titles_with": [_wiki_title(w) for w in with_wiki["wikis"]],
                "wiki_used": bool(wiki_ids),
                "retrieve_ms_without": without["elapsed_ms"],
                "retrieve_ms_with": with_wiki["elapsed_ms"],
                "metrics": metrics,
            }
        )

    total = len(per_query)
    golden_queries = [r for r in per_query if r["has_golden"]]
    wiki_used_queries = [r for r in per_query if r["wiki_used"]]
    items_without = [
        len(r["chunk_titles_without"]) for r in per_query
    ]
    items_with = [
        len(r["chunk_titles_with"]) + len(r["wiki_titles_with"]) for r in per_query
    ]

    without_wiki = _golden_agg(
        per_query,
        chunk_ids_key="chunks_without",
        combined_key="combined_without",
    )
    with_wiki = _golden_agg(
        per_query,
        chunk_ids_key="chunks_with",
        wiki_ids_key="wiki_with",
        combined_key="combined_with",
    )

    delta: dict[str, float] = {}
    if without_wiki and with_wiki:
        for key in ("chunk_recall_at_k", "chunk_mrr_at_k", "chunk_ndcg_at_k"):
            delta[key] = round(with_wiki[key] - without_wiki[key], 4)
        if "doc_recall_at_k" in with_wiki and "doc_recall_at_k" in without_wiki:
            delta["doc_recall_at_k"] = round(
                with_wiki["doc_recall_at_k"] - without_wiki["doc_recall_at_k"], 4
            )
        delta["context_coverage_at_k"] = round(
            with_wiki["context_coverage_at_k"]
            - without_wiki["context_coverage_at_k"],
            4,
        )

    return {
        "top_k": top_k,
        "max_chunks_per_doc": max_chunks_per_doc,
        "total_queries": total,
        "golden_queries": len(golden_queries),
        "wiki_usage_rate": round(safe_div(len(wiki_used_queries), total), 4),
        "avg_items_without": round(mean(items_without), 2),
        "avg_items_with": round(mean(items_with), 2),
        "avg_retrieve_ms_without": round(
            mean(r["retrieve_ms_without"] for r in per_query), 1
        ),
        "avg_retrieve_ms_with": round(
            mean(r["retrieve_ms_with"] for r in per_query), 1
        ),
        "without_wiki": without_wiki,
        "with_wiki": with_wiki,
        "delta": delta,
        "per_query": per_query,
    }
