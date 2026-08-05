"""评测 Celery 任务。

评测包含 embedding 与可选 LLM 调用，属于长任务，必须在 worker 中执行；
任务使用独立引擎（NullPool）+ 独立事件循环，模式与 document_tasks 一致。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.services import eval_service
from app.tasks.celery_app import celery_app
from app.tasks.document_tasks import _create_task_engine
from eval.runner import run_evaluation

logger = logging.getLogger(__name__)


def _make_progress_cb(
    session_factory: async_sessionmaker[AsyncSession],
    run_id: str,
) -> Callable[[int], Awaitable[None]]:
    """构造进度回调：每次更新独立短会话，失败不阻断评测。"""

    async def _progress(progress: int) -> None:
        try:
            async with session_factory() as db:
                await eval_service.update_eval_run(db, UUID(run_id), progress=progress)
        except Exception:
            logger.warning("评测进度更新失败: %s", run_id)

    return _progress


async def _run_evaluation_async(run_id: str) -> dict:
    """执行评测：状态流转 → 运行 → 写入指标。"""
    engine = _create_task_engine()
    session_factory = async_sessionmaker(
        bind=engine,
        autocommit=False,
        autoflush=False,
        expire_on_commit=False,
        class_=AsyncSession,
    )
    try:
        async with session_factory() as db:
            run = await eval_service.get_eval_run(db, UUID(run_id))
            if run is None:
                raise ValueError(f"评测记录不存在: {run_id}")
            dataset_key = run.dataset
            include_qa = run.include_qa
            top_k = run.top_k
            max_chunks_per_doc = run.max_chunks_per_doc
            created_by = run.created_by
            await eval_service.update_eval_run(
                db, run.id, status=eval_service.STATUS_RUNNING, progress=0
            )

        async with session_factory() as db:
            report = await run_evaluation(
                db,
                dataset_key,
                include_qa=include_qa,
                user_id=created_by,
                progress_cb=_make_progress_cb(session_factory, run_id),
                top_k=top_k,
                max_chunks_per_doc=max_chunks_per_doc,
            )

        async with session_factory() as db:
            await eval_service.update_eval_run(
                db,
                UUID(run_id),
                status=eval_service.STATUS_COMPLETED,
                progress=100,
                metrics=report,
                total_queries=report["summary"]["total_queries"],
            )
        return {"run_id": run_id, "status": "completed"}
    except Exception as exc:
        logger.exception("评测失败: %s", run_id)
        try:
            async with session_factory() as db:
                await eval_service.update_eval_run(
                    db,
                    UUID(run_id),
                    status=eval_service.STATUS_FAILED,
                    error=str(exc),
                )
        except Exception:
            logger.exception("评测失败状态写入异常: %s", run_id)
        return {"run_id": run_id, "status": "failed", "error": str(exc)}
    finally:
        await engine.dispose()


@celery_app.task(bind=True, max_retries=1, default_retry_delay=10)
def run_evaluation_task(self, run_id: str) -> dict:
    """Celery 评测任务入口。"""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        return loop.run_until_complete(_run_evaluation_async(run_id))
    finally:
        loop.close()
