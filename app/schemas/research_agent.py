"""Schemas for the bounded literature research agent."""

from typing import Any

from pydantic import BaseModel, Field


class ResearchAgentRequest(BaseModel):
    """A read-only research request.  The agent never accepts tool names from clients."""

    topic: str = Field(..., min_length=2, max_length=500)
    include_web: bool = True
    max_steps: int = Field(default=3, ge=2, le=4)


class ResearchAgentResponse(BaseModel):
    id: str
    status: str
    topic: str
    plan: list[dict[str, Any]]
    steps: list[dict[str, Any]]
    evidence_assessment: dict[str, Any] = Field(default_factory=dict)
    report: str | None = None
    citations: list[dict[str, Any]] = Field(default_factory=list)
    total_ms: int | None = None
    error: str | None = None
