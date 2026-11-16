"""流水线观测数据的周期清理任务。

`pipeline_runs` / `pipeline_steps` 每次问答写 1+N 行，没有清理会一直涨
（PLAN §10-2）。保留期由 `PIPELINE_RETENTION_DAYS` 控制，默认 30 天。
"""

import asyncio
import logging

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.config import get_settings
from app.database import create_fresh_engine
from app.models.pipeline import PipelineRun
from app.tasks.celery_app import celery_app

logger = logging.getLogger(__name__)
settings = get_settings()


async def _purge_async() -> dict[str, int]:
    """删除保留期之外的流水线记录，返回删除行数。"""
    from datetime import UTC, datetime, timedelta

    retention_days = max(1, settings.pipeline_retention_days)
    cutoff = datetime.now(UTC) - timedelta(days=retention_days)
    # 每次任务独立 NullPool engine：避免全局连接池跨事件循环复用
    engine = create_fresh_engine()
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with session_factory() as db:
            # steps 对 run 有 ON DELETE CASCADE，删 run 即连带删除；
            # 先 count 只为日志可读。
            matched_runs = await db.scalar(
                select(func.count()).select_from(PipelineRun).where(PipelineRun.created_at < cutoff)
            )
            result = await db.execute(
                delete(PipelineRun).where(PipelineRun.created_at < cutoff)
            )
            await db.commit()
            purged = result.rowcount or 0
    finally:
        await engine.dispose()
    logger.info(
        "pipeline retention: removed %s runs (cutoff=%s, matched=%s, retention_days=%s)",
        purged,
        cutoff.isoformat(),
        matched_runs,
        retention_days,
    )
    return {"runs": purged}


@celery_app.task(name="app.tasks.pipeline_tasks.purge_pipeline_history")
def purge_pipeline_history() -> dict[str, int]:
    """清理超过保留期的流水线记录（每天一次，见 beat_schedule）。"""
    return asyncio.run(_purge_async())
