"""多智能体路由：任务发起、角色时间线、黑板与最终稿。"""

from __future__ import annotations

import logging
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_user
from app.models.user import User
from app.services import multi_agent_service, workflow_engine
from app.services.workflow_store import WorkflowStore
from app.templating import templates

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/agents", tags=["agents"])

_STATUS_LABELS = {
    "pending": "等待中",
    "running": "执行中",
    "succeeded": "已完成",
    "failed": "失败",
    "canceled": "已取消",
}
TERMINAL_STATUSES = {"succeeded", "failed", "canceled"}


class RunRequest(BaseModel):
    task: str = Field(min_length=1, max_length=4000)


def _iso(value) -> str | None:
    return value.isoformat() if value else None


async def _load_owned_run(store: WorkflowStore, run_id: UUID, user: User):
    run = await store.get_run(run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="运行记录不存在")
    if run.user_id != user.id and user.role != "admin":
        raise HTTPException(status_code=403, detail="无权访问该运行记录")
    return run


@router.get("", response_class=HTMLResponse)
async def agents_index(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    runs = await multi_agent_service.list_runs(current_user.id, limit=20)
    return templates.TemplateResponse(
        request,
        "agents/index.html",
        {"user": current_user, "runs": runs, "status_labels": _STATUS_LABELS},
    )


@router.post("/run")
async def start_run(
    payload: RunRequest,
    current_user: User = Depends(get_current_user),
) -> JSONResponse:
    try:
        run_id = await multi_agent_service.start_run(current_user.id, payload.task)
    except multi_agent_service.MultiAgentError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return JSONResponse({"run_id": str(run_id)}, status_code=202)


@router.get("/runs/{run_id}", response_class=HTMLResponse)
async def run_detail(
    run_id: UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    store = WorkflowStore()
    run = await _load_owned_run(store, run_id, current_user)
    steps = await store.get_steps(run_id)
    entries = await multi_agent_service.list_entries(run_id)
    definition = multi_agent_service.get_definition()
    return templates.TemplateResponse(
        request,
        "agents/detail.html",
        {
            "user": current_user,
            "run": run,
            "timeline": multi_agent_service.role_timeline(definition, steps),
            "entries": entries,
            "final_text": multi_agent_service.final_draft(run),
            "status_labels": _STATUS_LABELS,
            "kind_labels": multi_agent_service.KIND_LABELS,
        },
    )


@router.get("/runs/{run_id}/state")
async def run_state(
    run_id: UUID,
    current_user: User = Depends(get_current_user),
) -> JSONResponse:
    store = WorkflowStore()
    run = await _load_owned_run(store, run_id, current_user)
    steps = await store.get_steps(run_id)
    entries = await multi_agent_service.list_entries(run_id)
    definition = multi_agent_service.get_definition()
    return JSONResponse(
        {
            "run": {
                "id": str(run.id),
                "status": run.status,
                "status_label": _STATUS_LABELS.get(run.status, run.status),
                "degraded": bool(run.degraded),
                "error": run.error,
                "started_at": _iso(run.started_at),
                "finished_at": _iso(run.finished_at),
            },
            "timeline": multi_agent_service.role_timeline(definition, steps),
            "entries": [
                {
                    "kind": entry.kind,
                    "kind_label": multi_agent_service.KIND_LABELS.get(entry.kind, entry.kind),
                    "agent": entry.agent,
                    "round": entry.round,
                    "text": str((entry.content or {}).get("text") or ""),
                }
                for entry in entries
            ],
            "final_text": multi_agent_service.final_draft(run),
            "active": workflow_engine.is_running(run_id),
        }
    )


@router.post("/runs/{run_id}/resume")
async def resume_run(
    run_id: UUID,
    current_user: User = Depends(get_current_user),
) -> JSONResponse:
    store = WorkflowStore()
    run = await _load_owned_run(store, run_id, current_user)
    if run.status == "running" and workflow_engine.is_running(run_id):
        raise HTTPException(status_code=409, detail="该运行仍在执行中")
    definition = multi_agent_service.get_definition()
    await store.prepare_resume(run_id)
    workflow_engine.launch_run(
        run_id,
        definition,
        run.user_id,
        store=store,
        on_node_output=multi_agent_service.write_blackboard,
    )
    return JSONResponse({"run_id": str(run_id), "status": "resumed"})


@router.post("/runs/{run_id}/cancel")
async def cancel_run(
    run_id: UUID,
    current_user: User = Depends(get_current_user),
) -> JSONResponse:
    store = WorkflowStore()
    run = await _load_owned_run(store, run_id, current_user)
    if run.status in TERMINAL_STATUSES:
        return JSONResponse({"run_id": str(run_id), "status": run.status})
    workflow_engine.cancel_run(run_id)
    await store.update_run(run_id, status="canceled", error="用户取消")
    return JSONResponse({"run_id": str(run_id), "status": "canceled"})
