"""评测路由：评测集概览、触发评测、运行记录列表与详情。"""

from __future__ import annotations

import logging
import os
from uuid import UUID

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import get_db
from app.dependencies import get_current_user
from app.models.user import User
from app.services import agent_eval, eval_service
from app.tasks.eval_tasks import run_evaluation_task
from app.templating import templates
from eval import datasets

logger = logging.getLogger(__name__)
settings = get_settings()

router = APIRouter(prefix="/eval", tags=["eval"])

_PER_PAGE = 20


@router.get("", response_class=HTMLResponse)
async def eval_index(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """评测首页：评测集概览 + 触发表单 + 最近运行记录。"""
    dataset_list = datasets.list_datasets()
    creator = None if current_user.role == 'admin' else current_user.id
    runs, total = await eval_service.list_eval_runs(
        db, page=1, per_page=_PER_PAGE, created_by=creator
    )
    return templates.TemplateResponse(
        request,
        "eval/index.html",
        {
            "user": current_user,
            "dataset_list": dataset_list,
            "runs": runs,
            "total": total,
            "page": 1,
            "total_pages": max(1, (total + _PER_PAGE - 1) // _PER_PAGE),
            "status_labels": eval_service.STATUS_LABELS,
            "llm_key_configured": bool(settings.llm_api_key),
            "agentlens_public_url": (
                os.getenv("AGENTLENS_PUBLIC_URL") or "/agentlens"
            ).strip().rstrip("/"),
            "notice": None,
        },
    )


@router.post("/runs", response_class=HTMLResponse)
async def create_eval_run(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    name: str = Form(""),
    dataset: str = Form(...),
    include_qa: str | None = Form(None),
    top_k: int = Form(5, ge=1, le=20),
    max_chunks_per_doc: int = Form(3, ge=1, le=10),
) -> HTMLResponse:
    """创建评测并投递 Celery 任务；HTMX 表单，返回运行记录列表片段。"""
    try:
        datasets.resolve_dataset(dataset)
    except KeyError:
        raise HTTPException(status_code=400, detail="评测数据集不存在") from None

    run = await eval_service.create_eval_run(
        db,
        name=name.strip() or f"评测-{dataset}",
        dataset=dataset,
        include_qa=include_qa in ("on", "true", "1"),
        top_k=top_k,
        max_chunks_per_doc=max_chunks_per_doc,
        user_id=current_user.id,
    )
    run_evaluation_task.delay(str(run.id))
    logger.info("评测已创建并投递: run_id=%s dataset=%s user=%s", run.id, dataset, current_user.id)

    runs, total = await eval_service.list_eval_runs(db, page=1, per_page=_PER_PAGE)
    return templates.TemplateResponse(
        request,
        "eval/runs_list.html",
        {
            "runs": runs,
            "total": total,
            "page": 1,
            "total_pages": max(1, (total + _PER_PAGE - 1) // _PER_PAGE),
            "status_labels": eval_service.STATUS_LABELS,
        },
    )


@router.get("/runs/htmx", response_class=HTMLResponse)
async def eval_runs_fragment(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    page: int = Query(1, ge=1),
) -> HTMLResponse:
    """运行记录列表片段（有活动任务时前端轮询刷新）。"""
    creator = None if current_user.role == 'admin' else current_user.id
    runs, total = await eval_service.list_eval_runs(
        db, page=page, per_page=_PER_PAGE, created_by=creator
    )
    return templates.TemplateResponse(
        request,
        "eval/runs_list.html",
        {
            "runs": runs,
            "total": total,
            "page": page,
            "total_pages": max(1, (total + _PER_PAGE - 1) // _PER_PAGE),
            "status_labels": eval_service.STATUS_LABELS,
        },
    )


@router.get("/runs/{run_id}", response_class=HTMLResponse)
async def eval_run_detail(
    request: Request,
    run_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """评测运行详情：Wiki 使用对比指标表 + 逐题明细。"""
    run = await eval_service.get_eval_run(db, run_id)
    # 归属校验：仅创建者与 admin 可见；404 不泄露记录存在性
    if run is None or (
        run.created_by != current_user.id and current_user.role != "admin"
    ):
        raise HTTPException(status_code=404, detail="评测记录不存在")
    return templates.TemplateResponse(
        request,
        "eval/detail.html",
        {
            "user": current_user,
            "run": run,
            "status_labels": eval_service.STATUS_LABELS,
        },
    )


@router.get("/runs/{run_id}/json")
async def eval_run_detail_json(
    run_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    """评测报告 JSON（完整指标，供导出/简历口径核对）。"""
    run = await eval_service.get_eval_run(db, run_id)
    # 归属校验：仅创建者与 admin 可见；404 不泄露记录存在性
    if run is None or (
        run.created_by != current_user.id and current_user.role != "admin"
    ):
        raise HTTPException(status_code=404, detail="评测记录不存在")
    if run.metrics is None:
        return {"run_id": str(run.id), "status": run.status, "metrics": None}
    return {"run_id": str(run.id), "status": run.status, "metrics": run.metrics}


@router.get("/agent", response_class=HTMLResponse)
async def agent_eval_page(
    request: Request,
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """Agent 轨迹评测页：展示最近一次报告（mock/live）。"""
    return templates.TemplateResponse(
        request,
        "eval/agent.html",
        {"user": current_user, "report": agent_eval.load_latest_report()},
    )
