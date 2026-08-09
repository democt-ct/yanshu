"""Read-only literature research agent API."""

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_user
from app.models.research_run import ResearchRun
from app.models.user import User
from app.schemas.research_agent import ResearchAgentRequest, ResearchAgentResponse
from app.services.research_agent_service import run_research_agent
from app.templating import templates

router = APIRouter(prefix="/research-agent", tags=["research-agent"])


def _serialize(run: ResearchRun) -> ResearchAgentResponse:
    return ResearchAgentResponse(
        id=str(run.id), status=run.status, topic=run.topic, plan=run.plan or [],
        steps=run.steps or [], evidence_assessment=run.evidence_assessment or {},
        report=run.report, citations=run.citations or [],
        total_ms=run.total_ms, error=run.error,
    )


@router.get("", response_class=HTMLResponse)
async def research_agent_page(
    request: Request,
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """Render the visible, user-triggered literature research workflow."""
    return templates.TemplateResponse(request, "research_agent/index.html", {"user": current_user})


@router.post("/run", response_model=ResearchAgentResponse)
async def start_research_agent(
    payload: ResearchAgentRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> ResearchAgentResponse:
    run = await run_research_agent(
        db, topic=payload.topic, user_id=current_user.id,
        research_direction=current_user.research_direction,
        include_web=payload.include_web, max_steps=payload.max_steps,
    )
    return _serialize(run)
