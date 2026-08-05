"""评测总入口：组合检索评测与可选问答评测，输出统一报告。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from eval.datasets import load_dataset
from eval.qa_runner import run_qa_eval
from eval.retrieval_runner import run_retrieval_eval

settings = get_settings()

# 评测使用固定的匿名用户 ID：检索按研究方向过滤共享文献库，不依赖具体用户。
EVAL_USER_ID = UUID("00000000-0000-0000-0000-00000000e7a1")

ProgressCb = Callable[[int], Awaitable[None]]


async def _notify(callback: ProgressCb | None, progress: int) -> None:
    if callback is not None:
        await callback(progress)


async def run_evaluation(
    db: AsyncSession,
    dataset_key: str,
    *,
    include_qa: bool = False,
    user_id: UUID | str | None = None,
    progress_cb: ProgressCb | None = None,
    top_k: int = 5,
    max_chunks_per_doc: int = 3,
) -> dict[str, Any]:
    """运行一次完整评测并返回报告（含 Wiki 使用对比指标）。"""
    dataset = load_dataset(dataset_key)
    effective_user_id = user_id if user_id is not None else EVAL_USER_ID

    await _notify(progress_cb, 5)
    retrieval = await run_retrieval_eval(
        db,
        dataset,
        effective_user_id,
        top_k=top_k,
        max_chunks_per_doc=max_chunks_per_doc,
    )
    await _notify(progress_cb, 65)

    qa: dict[str, Any] | None = None
    if include_qa:
        qa = await run_qa_eval(
            db,
            dataset,
            effective_user_id,
            top_k=top_k,
            max_chunks_per_doc=max_chunks_per_doc,
        )
    await _notify(progress_cb, 100)

    summary = {
        "dataset": dataset_key,
        "total_queries": retrieval["total_queries"],
        "golden_queries": retrieval["golden_queries"],
        "wiki_usage_rate": retrieval["wiki_usage_rate"],
        "include_qa": include_qa,
        "generated_at": datetime.now(UTC).isoformat(),
        "environment": {
            "llm_model": settings.llm_model,
            "embedding_model": settings.embedding_model,
            "top_k": retrieval["top_k"],
            "max_chunks_per_doc": retrieval["max_chunks_per_doc"],
        },
    }
    return {
        "summary": summary,
        "retrieval": retrieval,
        "qa": qa,
    }
