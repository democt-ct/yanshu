"""Agent 运行接口的请求/响应模型。"""

from typing import Any

from pydantic import BaseModel, Field


class AgentRunRequest(BaseModel):
    """一次 agent 循环的输入。"""

    message: str = Field(min_length=1, max_length=2000, description="任务描述")
    max_rounds: int = Field(default=6, ge=1, le=10)
    total_budget_s: float = Field(default=240.0, ge=30.0, le=300.0)


class AgentRunResponse(BaseModel):
    """一次 agent 循环的结果与轨迹。"""

    answer: str
    stopped_reason: str
    rounds_used: int
    steps: list[dict[str, Any]] = Field(default_factory=list)
    llm_error: str | None = None
