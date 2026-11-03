"""问答观测路由：RAG 问答运行记录的列表、详情、在线指标页与用户反馈。"""

import logging
from uuid import UUID

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.constants import DIRECTION_LABELS
from app.database import get_db
from app.dependencies import get_current_user
from app.models.user import User
from app.services.pipeline_service import (
    KIND_LABELS,
    RUN_STATUS_LABELS,
    get_pipeline_timeline_by_request,
    list_pipeline_runs,
    pipeline_summary,
    stage_label,
)
from app.services.qa_run_service import (
    ALL_STATUSES,
    FEEDBACK_VALUES,
    STATUS_LABELS,
    compute_qa_metrics,
    get_qa_run,
    get_qa_run_by_request_id,
    list_qa_runs,
    record_feedback,
    serialize_qa_run,
)
from app.templating import templates

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/qa-runs", tags=["qa-runs"])

_PER_PAGE = 20


@router.post("/{run_id}/feedback")
async def submit_qa_feedback(
    run_id: UUID,
    feedback: str = Body(...),
    reason: str | None = Body(None),
    note: str | None = Body(None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    """记录用户对一次问答的反馈（helpful/unhelpful），仅本人可反馈。"""
    if feedback not in FEEDBACK_VALUES:
        raise HTTPException(status_code=422, detail="feedback 取值无效")
    run = await record_feedback(
        db,
        run_id,
        current_user.id,
        feedback=feedback,
        reason=reason,
        note=note,
    )
    if run is None:
        raise HTTPException(status_code=404, detail="问答记录不存在")
    logger.info(
        "问答反馈已记录 run_id=%s feedback=%s reason=%s",
        run_id,
        feedback,
        run.feedback_reason,
    )
    return {"id": str(run.id), "feedback": run.feedback}


@router.get("", response_class=HTMLResponse)
async def qa_runs_page(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    notice: str | None = Query(None),
) -> HTMLResponse:
    """问答运行记录页（首屏列表，筛选后走 HTMX 片段刷新）。

    与详情 JSON 同一隐私口径：仅本人可见。列表页此前未按用户过滤，
    会把其他用户的提问摘要展示出来，属于越权（PLAN §10-3）。
    """
    runs, total = await list_qa_runs(db, user_id=current_user.id, page=1, per_page=_PER_PAGE)
    return templates.TemplateResponse(
        request,
        "qa_runs/index.html",
        {
            "user": current_user,
            "runs": runs,
            "total": total,
            "page": 1,
            "total_pages": max(1, (total + _PER_PAGE - 1) // _PER_PAGE),
            "current_direction": None,
            "current_status": None,
            "current_validation_failed": False,
            "directions": DIRECTION_LABELS,
            "statuses": ALL_STATUSES,
            "status_labels": STATUS_LABELS,
            "notice": notice,
        },
    )


@router.get("/htmx", response_class=HTMLResponse)
async def qa_runs_htmx_fragment(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    direction: str | None = Query(None),
    status: str | None = Query(None),
    validation_failed: bool = Query(False),
    page: int = Query(1, ge=1),
) -> HTMLResponse:
    """HTMX 运行记录列表片段（筛选/分页刷新）。"""
    runs, total = await list_qa_runs(
        db,
        user_id=current_user.id,
        direction=direction or None,
        status=status or None,
        validation_failed=validation_failed,
        page=page,
        per_page=_PER_PAGE,
    )
    return templates.TemplateResponse(
        request,
        "qa_runs/list.html",
        {
            "runs": runs,
            "total": total,
            "page": page,
            "total_pages": max(1, (total + _PER_PAGE - 1) // _PER_PAGE),
            "current_direction": direction,
            "current_status": status,
            "current_validation_failed": validation_failed,
            "status_labels": STATUS_LABELS,
        },
    )


@router.get("/pipeline", response_class=HTMLResponse)
async def pipeline_runs_page(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    kind: str | None = Query(None),
    limit: int = Query(20, ge=5, le=100),
) -> HTMLResponse:
    """执行时间线：最近若干次任务与每步耗时，出错步骤高亮。

    与 qa_runs 的区别：qa_runs 记"一次问答的结果指标"，这里记"一次任务
    经过的每个节点多久、卡在哪"。深度检索/文档生成后续也写同一套表。
    """
    runs = await list_pipeline_runs(
        db, user_id=current_user.id, kind=kind or None, limit=limit
    )
    summary = await pipeline_summary(db, days=7)
    return templates.TemplateResponse(
        request,
        "qa_runs/pipeline.html",
        {
            "user": current_user,
            "runs": runs,
            "summary": summary,
            "current_kind": kind or "",
            "limit": limit,
            "kind_labels": KIND_LABELS,
            "run_status_labels": RUN_STATUS_LABELS,
            "stage_label": stage_label,
        },
    )


@router.get("/metrics", response_class=HTMLResponse)
async def qa_runs_metrics_page(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """问答在线指标页（近 7 天聚合）。"""
    metrics = await compute_qa_metrics(db, days=7)
    return templates.TemplateResponse(
        request,
        "qa_runs/metrics.html",
        {
            "user": current_user,
            "metrics": metrics,
            "direction_labels": DIRECTION_LABELS,
        },
    )


@router.get("/by-request/{request_id}", response_class=HTMLResponse)
async def qa_run_by_request(
    request: Request,
    request_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """按问答请求 ID 跳转观测详情；查不到回列表页并提示。"""
    run = await get_qa_run_by_request_id(db, request_id)
    if run is None:
        return RedirectResponse(
            url="/qa-runs?notice=未找到对应的观测记录", status_code=303
        )
    return RedirectResponse(url=f"/qa-runs/{run.id}", status_code=303)


@router.get("/by-request/{request_id}/json")
async def qa_run_by_request_json(
    request_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    """按问答请求 ID 返回观测详情 JSON（弹窗用）；仅本人可见。"""
    run = await get_qa_run_by_request_id(db, request_id)
    if run is None or run.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="观测记录不存在")
    return serialize_qa_run(run)


@router.get("/{run_id}/json")
async def qa_run_detail_json(
    run_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    """按运行 ID 返回观测详情 JSON（弹窗用）；仅本人可见。"""
    run = await get_qa_run(db, run_id)
    if run is None or run.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="观测记录不存在")
    return serialize_qa_run(run)


@router.get("/{run_id}", response_class=HTMLResponse)
async def qa_run_detail_page(
    request: Request,
    run_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """单条问答运行记录详情页。"""
    run = await get_qa_run(db, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="运行记录不存在")
    # 执行时间线（pipeline_runs.request_id 关联，f9b2c3d4e5a6 前的历史记录没有）
    timeline = None
    if run.request_id:
        timeline = await get_pipeline_timeline_by_request(
            db, user_id=current_user.id, request_id=run.request_id
        )
    return templates.TemplateResponse(
        request,
        "qa_runs/detail.html",
        {
            "user": current_user,
            "run": run,
            "status_labels": STATUS_LABELS,
            "direction_labels": DIRECTION_LABELS,
            "timeline": timeline,
            "kind_labels": KIND_LABELS,
            "run_status_labels": RUN_STATUS_LABELS,
            "stage_label": stage_label,
        },
    )
