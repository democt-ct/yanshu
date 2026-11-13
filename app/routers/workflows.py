"""DAG 工作流路由：定义列表、触发运行、状态查询、SSE 与断点续跑。"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_user
from app.models.user import User
from app.services import workflow_engine
from app.services.confirm_signal_service import get_confirm_signal_service
from app.services.workflow_store import WorkflowStore
from app.templating import templates

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/workflows", tags=["workflows"])

TERMINAL_STATUSES = {"succeeded", "failed", "canceled"}
_STATUS_LABELS = {
    "pending": "等待中",
    "running": "执行中",
    "succeeded": "已完成",
    "failed": "失败",
    "canceled": "已取消",
}
_NODE_STATUS_LABELS = {
    "pending": "等待",
    "running": "执行中",
    "ok": "完成",
    "failed": "失败",
    "skipped": "跳过",
}


class RunRequest(BaseModel):
    input: dict[str, Any] = Field(default_factory=dict)


class ConfirmRequest(BaseModel):
    node_id: str
    allow: bool


def _iso(value) -> str | None:
    return value.isoformat() if value else None


def _run_payload(run) -> dict[str, Any]:
    return {
        "id": str(run.id),
        "workflow_key": run.workflow_key,
        "status": run.status,
        "status_label": _STATUS_LABELS.get(run.status, run.status),
        "input": run.input_data or {},
        "context": run.context or {},
        "error": run.error,
        "started_at": _iso(run.started_at),
        "finished_at": _iso(run.finished_at),
        "created_at": _iso(run.created_at),
    }


def _step_payload(step) -> dict[str, Any]:
    return {
        "node_id": step.node_id,
        "status": step.status,
        "status_label": _NODE_STATUS_LABELS.get(step.status, step.status),
        "attempts": step.attempts,
        "output": step.output,
        "error": step.error,
        "started_at": _iso(step.started_at),
        "finished_at": _iso(step.finished_at),
    }


async def _load_owned_run(store: WorkflowStore, run_id: UUID, user: User):
    run = await store.get_run(run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="运行记录不存在")
    if run.user_id != user.id and user.role != "admin":
        raise HTTPException(status_code=403, detail="无权访问该运行记录")
    return run


@router.get("", response_class=HTMLResponse)
async def workflows_index(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """工作流首页：可用定义 + 最近运行。"""
    definitions = list(workflow_engine.get_definitions().values())
    store = WorkflowStore()
    runs = await store.list_runs(current_user.id, limit=20)
    return templates.TemplateResponse(
        request,
        "workflows/index.html",
        {
            "user": current_user,
            "definitions": definitions,
            "runs": runs,
            "status_labels": _STATUS_LABELS,
        },
    )


@router.post("/{key}/run")
async def start_run(
    key: str,
    payload: RunRequest,
    current_user: User = Depends(get_current_user),
) -> JSONResponse:
    """创建并启动一次运行，立即返回 run_id（执行在后台）。"""
    definition = workflow_engine.get_definition(key)
    if definition is None:
        raise HTTPException(status_code=404, detail="工作流不存在")

    store = WorkflowStore()
    run_id = await store.create_run(
        user_id=current_user.id,
        workflow_key=definition.key,
        input_data=payload.input,
        node_ids=[node.id for node in definition.nodes],
    )
    workflow_engine.launch_run(run_id, definition, current_user.id, store=store)
    return JSONResponse({"run_id": str(run_id)}, status_code=202)


@router.get("/runs/{run_id}", response_class=HTMLResponse)
async def run_detail(
    run_id: UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """运行详情页：节点状态、输出、续跑/取消入口。"""
    store = WorkflowStore()
    run = await _load_owned_run(store, run_id, current_user)
    steps = await store.get_steps(run_id)
    definition = workflow_engine.get_definition(run.workflow_key)
    return templates.TemplateResponse(
        request,
        "workflows/detail.html",
        {
            "user": current_user,
            "run": run,
            "run_payload": _run_payload(run),
            "steps": steps,
            "definition": definition,
            "node_types": {node.id: node.type for node in definition.nodes}
            if definition
            else {},
            "node_labels": {node.id: node.label or node.id for node in definition.nodes}
            if definition
            else {},
            "status_labels": _STATUS_LABELS,
            "node_status_labels": _NODE_STATUS_LABELS,
        },
    )


@router.get("/runs/{run_id}/state")
async def run_state(
    run_id: UUID,
    current_user: User = Depends(get_current_user),
) -> JSONResponse:
    """轮询用状态快照（SSE 不可用时的降级入口）。"""
    store = WorkflowStore()
    run = await _load_owned_run(store, run_id, current_user)
    steps = await store.get_steps(run_id)
    return JSONResponse(
        {
            "run": _run_payload(run),
            "steps": [_step_payload(step) for step in steps],
            "active": workflow_engine.is_running(run_id),
        }
    )


@router.get("/runs/{run_id}/stream")
async def run_stream(
    run_id: UUID,
    request: Request,
    current_user: User = Depends(get_current_user),
) -> StreamingResponse:
    """SSE：状态有变化就推一次快照，终态发 [DONE]。"""
    store = WorkflowStore()
    await _load_owned_run(store, run_id, current_user)

    async def event_source():
        last_snapshot: str | None = None
        while True:
            if await request.is_disconnected():
                break
            run = await store.get_run(run_id)
            if run is None:
                yield "data: [ERROR] 运行记录不存在\n\n"
                break
            steps = await store.get_steps(run_id)
            snapshot = json.dumps(
                {
                    "type": "snapshot",
                    "run": _run_payload(run),
                    "steps": [_step_payload(step) for step in steps],
                    "active": workflow_engine.is_running(run_id),
                },
                ensure_ascii=False,
                sort_keys=True,
            )
            if snapshot != last_snapshot:
                yield f"data: {snapshot}\n\n"
                last_snapshot = snapshot
            if run.status in TERMINAL_STATUSES and not workflow_engine.is_running(run_id):
                yield "data: [DONE]\n\n"
                break
            await asyncio.sleep(0.4)

    return StreamingResponse(
        event_source(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/runs/{run_id}/resume")
async def resume_run(
    run_id: UUID,
    current_user: User = Depends(get_current_user),
) -> JSONResponse:
    """断点续跑：跳过已 ok 的节点，从第一个失败/未执行节点继续。"""
    store = WorkflowStore()
    run = await _load_owned_run(store, run_id, current_user)
    if run.status == "running" and workflow_engine.is_running(run_id):
        raise HTTPException(status_code=409, detail="该运行仍在执行中")
    definition = workflow_engine.get_definition(run.workflow_key)
    if definition is None:
        raise HTTPException(status_code=404, detail="工作流定义已不存在")

    await store.prepare_resume(run_id)
    workflow_engine.launch_run(run_id, definition, run.user_id, store=store)
    return JSONResponse({"run_id": str(run_id), "status": "resumed"})


@router.post("/runs/{run_id}/cancel")
async def cancel_run(
    run_id: UUID,
    current_user: User = Depends(get_current_user),
) -> JSONResponse:
    """取消运行：先落库为 canceled，再取消进程内任务。"""
    store = WorkflowStore()
    run = await _load_owned_run(store, run_id, current_user)
    if run.status in TERMINAL_STATUSES:
        return JSONResponse({"run_id": str(run_id), "status": run.status})
    workflow_engine.cancel_run(run_id)
    await store.update_run(run_id, status="canceled", error="用户取消")
    return JSONResponse({"run_id": str(run_id), "status": "canceled"})


@router.post("/runs/{run_id}/confirm")
async def confirm_node(
    run_id: UUID,
    payload: ConfirmRequest,
    current_user: User = Depends(get_current_user),
) -> JSONResponse:
    """人工确认节点：允许/拒绝。没有等待中的节点时返回 resolved=false。"""
    store = WorkflowStore()
    await _load_owned_run(store, run_id, current_user)
    resolved = get_confirm_signal_service().resolve(
        f"{run_id}:{payload.node_id}", payload.allow
    )
    return JSONResponse({"resolved": resolved, "allow": payload.allow})
