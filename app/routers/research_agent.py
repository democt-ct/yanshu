"""Read-only literature research agent API."""

import asyncio
import logging
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import AsyncSessionLocal, get_db
from app.dependencies import get_current_user
from app.models.research_run import ResearchRun
from app.models.user import User
from app.schemas.research_agent import ResearchAgentRequest, ResearchAgentResponse
from app.services.research_agent_service import (
    create_research_agent_run,
    execute_research_agent_run,
    run_research_agent,
)

logger = logging.getLogger(__name__)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/research-agent", tags=["research-agent"])

# 持有后台任务引用，避免被 GC；完成后移除
_background_tasks: set[asyncio.Task] = set()


def _serialize(run: ResearchRun) -> ResearchAgentResponse:
    return ResearchAgentResponse(
        id=str(run.id), status=run.status, topic=run.topic, plan=run.plan or [],
        steps=run.steps or [], evidence_assessment=run.evidence_assessment or {},
        report=run.report, citations=run.citations or [],
        total_ms=run.total_ms, error=run.error,
    )


def _spawn_research_task(
    run_id: UUID,
    *,
    user_id: UUID,
    research_direction: str | None,
    include_web: bool,
) -> None:
    """后台执行 agent 研究：独立数据库会话，进度逐步落库供前端轮询。"""

    async def _execute() -> None:
        async with AsyncSessionLocal() as db:
            try:
                await execute_research_agent_run(
                    run_id,
                    db=db,
                    user_id=user_id,
                    research_direction=research_direction,
                    include_web=include_web,
                )
            except Exception:
                logger.exception("background research run failed run_id=%s", run_id)

    task = asyncio.create_task(_execute())
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


@router.get("", response_class=HTMLResponse)
async def research_agent_page(
    request: Request,
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """独立研究页已并入 AI 问答的「深度研究」模式；保留重定向兼容旧链接。"""
    return RedirectResponse(url="/chat", status_code=302)


@router.post("/run", response_model=ResearchAgentResponse)
async def start_research_agent(
    payload: ResearchAgentRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> ResearchAgentResponse:
    if payload.agent_mode:
        # agent 模式可能跑几分钟：创建记录后立即返回，前端轮询进度，
        # 避免同步等待被反代超时掐断（且用户全程可见执行到哪一步）。
        run = await create_research_agent_run(
            db,
            topic=payload.topic,
            user_id=current_user.id,
            research_direction=current_user.research_direction,
            include_web=payload.include_web,
        )
        _spawn_research_task(
            run.id,
            user_id=current_user.id,
            research_direction=current_user.research_direction,
            include_web=payload.include_web,
        )
        return _serialize(run)

    run = await run_research_agent(
        db, topic=payload.topic, user_id=current_user.id,
        research_direction=current_user.research_direction,
        include_web=payload.include_web, max_steps=payload.max_steps,
    )
    return _serialize(run)


@router.get("/runs/{run_id}", response_model=ResearchAgentResponse)
async def get_research_run(
    run_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> ResearchAgentResponse:
    run = await db.get(ResearchRun, run_id)
    if run is None or run.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="研究记录不存在")
    return _serialize(run)
