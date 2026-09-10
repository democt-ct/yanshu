"""评测运行的服务层：创建、查询与状态流转。"""

from __future__ import annotations

import logging
from typing import Any
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from uuid import UUID

from app.models.eval_run import EvalRun

logger = logging.getLogger(__name__)

STATUS_PENDING = "pending"
STATUS_RUNNING = "running"
STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"

STATUS_LABELS: dict[str, str] = {
    STATUS_PENDING: "排队中",
    STATUS_RUNNING: "运行中",
    STATUS_COMPLETED: "已完成",
    STATUS_FAILED: "失败",
}


async def create_eval_run(
    db: AsyncSession,
    *,
    name: str,
    dataset: str,
    include_qa: bool,
    user_id: UUID,
    top_k: int = 5,
    max_chunks_per_doc: int = 3,
) -> EvalRun:
    """创建评测运行记录（初始状态 pending）。"""
    run = EvalRun(
        name=name[:200],
        dataset=dataset,
        include_qa=include_qa,
        top_k=top_k,
        max_chunks_per_doc=max_chunks_per_doc,
        status=STATUS_PENDING,
        progress=0,
        created_by=user_id,
    )
    db.add(run)
    await db.commit()
    await db.refresh(run)
    return run


async def list_eval_runs(
    db: AsyncSession,
    *,
    page: int = 1,
    per_page: int = 20,
    created_by: UUID | None = None,
) -> tuple[list[EvalRun], int]:
    """分页列出评测运行记录（按创建时间倒序；created_by 非空时仅看本人）。"""
    count_stmt = select(func.count()).select_from(EvalRun)
    if created_by is not None:
        count_stmt = count_stmt.where(EvalRun.created_by == created_by)
    total = await db.scalar(count_stmt)
    total = int(total or 0)
    stmt = select(EvalRun).order_by(EvalRun.created_at.desc())
    if created_by is not None:
        stmt = stmt.where(EvalRun.created_by == created_by)
    stmt = (
        stmt
        .offset((page - 1) * per_page)
        .limit(per_page)
    )
    runs = list((await db.execute(stmt)).scalars().all())
    return runs, total


async def get_eval_run(db: AsyncSession, run_id: UUID) -> EvalRun | None:
    """按 ID 查询评测运行记录。"""
    return await db.get(EvalRun, run_id)


async def update_eval_run(
    db: AsyncSession,
    run_id: UUID,
    **fields: Any,
) -> EvalRun | None:
    """更新评测运行记录字段（状态/进度/指标/错误），返回更新后的记录。"""
    run = await get_eval_run(db, run_id)
    if run is None:
        logger.warning("评测记录不存在: %s", run_id)
        return None
    for key, value in fields.items():
        if hasattr(run, key):
            setattr(run, key, value)
    await db.commit()
    await db.refresh(run)
    return run
