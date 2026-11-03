"""流水线记录的查询（观测页用）。

写入在 `app.services.pipeline_observability`，这里只负责读：
最近若干次任务的列表 + 每次任务的步骤明细。
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.pipeline import PipelineRun, PipelineStep

# 阶段名的中文标签：时间线、列表页、邮件/日志共用一份
STAGE_LABELS: dict[str, str] = {
    "intent": "意图判断",
    "embed": "向量化",
    "local_retrieve": "本地检索",
    "academic_search": "学术检索",
    "browser_search": "浏览器检索",
    "retrieve": "检索",
    "general_web": "联网检索",
    "llm_generate": "生成回答",
    "llm_validate": "答案校验",
    "persist": "保存消息",
    # 深度研究三段
    "plan": "规划",
    "write": "撰写",
    # 深度研究文献筛选（PLAN 阶段 5.2）
    "screening": "文献筛选",
    "escalation": "升级判定",
    # 智能体工具调用（PLAN 模块 C：stage = 工具名，与 agent_tools.TOOL_LABELS 对应）
    "search_knowledge": "检索知识库",
    "list_documents": "列出文献",
    "search_web_papers": "联网搜论文",
    "read_document": "精读文献",
    "save_note": "保存笔记",
    "run_code": "执行代码",
}

KIND_LABELS: dict[str, str] = {
    "qa": "问答",
    "deep_search": "深度检索",
    "agent": "智能体",
    "doc_gen": "文档生成",
}

RUN_STATUS_LABELS: dict[str, str] = {
    "running": "进行中",
    "completed": "完成",
    "stopped": "已停止",
    "failed": "失败",
}


def stage_label(stage: str | None) -> str:
    if not stage:
        return "—"
    return STAGE_LABELS.get(stage, stage)


async def list_pipeline_runs(
    db: AsyncSession,
    *,
    user_id: uuid.UUID | None = None,
    kind: str | None = None,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """最近的流水线任务（含步骤明细），按创建时间倒序。"""
    stmt = select(PipelineRun).order_by(PipelineRun.created_at.desc()).limit(limit)
    if user_id is not None:
        stmt = stmt.where(PipelineRun.user_id == user_id)
    if kind:
        stmt = stmt.where(PipelineRun.kind == kind)
    runs = list((await db.execute(stmt)).scalars().all())
    if not runs:
        return []

    run_ids = [run.id for run in runs]
    step_rows = (
        await db.execute(
            select(PipelineStep)
            .where(PipelineStep.run_id.in_(run_ids))
            .order_by(PipelineStep.run_id, PipelineStep.seq)
        )
    ).scalars()
    steps_by_run: dict[uuid.UUID, list[PipelineStep]] = {}
    for step in step_rows:
        steps_by_run.setdefault(step.run_id, []).append(step)

    return [
        {
            "run": run,
            "steps": steps_by_run.get(run.id, []),
            "slowest_ms": max((s.ms for s in steps_by_run.get(run.id, [])), default=0),
        }
        for run in runs
    ]


async def get_pipeline_timeline_by_request(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    request_id: str,
) -> dict[str, Any] | None:
    """按 SSE 请求 ID 取一次任务的时间线（qa_runs 详情页用）。

    用户隔离与列表页同一口径：user_id 必须匹配；同一 request_id 理论上只有
    一条 run（重试会换新 request_id），取最新一条兜底。
    """
    stmt = (
        select(PipelineRun)
        .where(PipelineRun.request_id == request_id, PipelineRun.user_id == user_id)
        .order_by(PipelineRun.created_at.desc())
        .limit(1)
    )
    run = (await db.execute(stmt)).scalar_one_or_none()
    if run is None:
        return None
    steps = list(
        (
            await db.execute(
                select(PipelineStep)
                .where(PipelineStep.run_id == run.id)
                .order_by(PipelineStep.seq)
            )
        ).scalars()
    )
    return {"run": run, "steps": steps}


async def pipeline_summary(db: AsyncSession, *, days: int = 7) -> dict[str, Any]:
    """粗粒度聚合：成功率、各阶段平均耗时、最常失败的环节。"""
    since = datetime.now(UTC) - timedelta(days=days)
    rows = list(
        (
            await db.execute(
                select(PipelineRun)
                .where(PipelineRun.created_at >= since)
                .order_by(PipelineRun.created_at.desc())
                .limit(500)
            )
        )
        .scalars()
        .all()
    )
    if not rows:
        return {"days": days, "total": 0, "failed": 0, "stage_avg_ms": {}, "error_stages": {}}

    failed = sum(1 for run in rows if run.status == "failed")
    stage_totals: dict[str, list[int]] = {}
    error_stages: dict[str, int] = {}
    run_ids = [run.id for run in rows]
    steps = (
        await db.execute(
            select(PipelineStep).where(PipelineStep.run_id.in_(run_ids))
        )
    ).scalars()
    for step in steps:
        stage_totals.setdefault(step.stage, []).append(step.ms)
        if step.status in {"failed", "timeout"}:
            error_stages[step.stage] = error_stages.get(step.stage, 0) + 1

    return {
        "days": days,
        "total": len(rows),
        "failed": failed,
        "stage_avg_ms": {
            stage: int(sum(vals) / len(vals)) for stage, vals in stage_totals.items() if vals
        },
        "error_stages": error_stages,
    }
