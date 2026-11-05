"""Agent 运行接口的请求/响应模型。"""

from typing import Any

from pydantic import BaseModel, Field


class AgentRunRequest(BaseModel):
    """一次 agent 循环的输入。"""

    message: str = Field(min_length=1, max_length=2000, description="任务描述")
    # 批次5：不传则跟随配置（安全天花板 100 轮 / 墙钟 300s）；显式传参做评测对照
    max_rounds: int | None = Field(default=None, ge=1, le=200)
    total_budget_s: float | None = Field(default=None, ge=30.0, le=600.0)


class AgentRunResponse(BaseModel):
    """一次 agent 循环的结果与轨迹。"""

    answer: str
    stopped_reason: str
    rounds_used: int
    steps: list[dict[str, Any]] = Field(default_factory=list)
    llm_error: str | None = None
