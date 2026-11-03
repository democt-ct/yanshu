"""Agent 路由：运行入口 + 沙箱产物访问（均仅本人可用）。"""

import logging
import re
from pathlib import Path
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import AsyncSessionLocal, get_db
from app.dependencies import get_current_user
from app.models.user import User
from app.schemas.agent import AgentRunRequest, AgentRunResponse
from app.services.agent_loop import run_agent_loop
from app.services.agent_tools import ToolContext

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/agent", tags=["agent"])

SAFE_NAME = re.compile(r"^[A-Za-z0-9._-]+$")
INLINE_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".csv": "text/csv",
    ".json": "application/json",
    ".txt": "text/plain",
    ".md": "text/markdown",
}

AGENT_SYSTEM_PROMPT = (
    "你是实验室知识管理系统的文献研究助手。可调用工具检索本地知识库、"
    "联网搜索学术论文、精读库内文献全文、做计算和保存笔记。\n"
    "工作原则：先检索再回答；证据不足就说明不足，不要编造；引用来源；"
    "涉及具体文献细节（方法/实验/数据）时优先精读原文而不是只看摘要。"
)

ALL_TOOLS = [
    "search_knowledge",
    "list_documents",
    "search_web_papers",
    "read_document",
    "save_note",
    # PLAN 阶段 4.4 白名单极简化：run_code 移出默认白名单（学术问答用不上，
    # 且是最宽的攻击面）；工具实现保留，明确需要时临时加入。
    # generate_document 待阶段 5.3 实现后加入。
]


@router.post("/run", response_model=AgentRunResponse)
async def run_agent(
    payload: AgentRunRequest,
    current_user: User = Depends(get_current_user),
) -> AgentRunResponse:
    """执行一次 agent 循环（评测 Runner 与后续聊天入口共用的执行层）。"""
    # 独立会话：工具读写不与任何请求级事务耦合；循环结束即释放。
    async with AsyncSessionLocal() as session:
        ctx = ToolContext(
            db=session,
            user_id=current_user.id,
            research_direction=current_user.research_direction,
        )
        result = await run_agent_loop(
            ctx,
            system_prompt=AGENT_SYSTEM_PROMPT,
            user_message=payload.message,
            tool_names=ALL_TOOLS,
            max_rounds=payload.max_rounds,
            total_budget_s=payload.total_budget_s,
        )
    if result.stopped_reason == "llm_error" and not result.steps:
        raise HTTPException(status_code=502, detail=f"模型服务暂不可用：{result.llm_error}")
    return AgentRunResponse(
        answer=result.final_text,
        stopped_reason=result.stopped_reason,
        rounds_used=result.rounds_used,
        steps=result.steps,
        llm_error=result.llm_error,
    )


@router.get("/artifacts/{user_id}/{run_id}/{filename}")
async def get_artifact(
    user_id: UUID,
    run_id: str,
    filename: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> FileResponse:
    if current_user.id != user_id:
        raise HTTPException(status_code=404, detail="文件不存在")
    if not SAFE_NAME.match(run_id) or not SAFE_NAME.match(filename) or ".." in filename:
        raise HTTPException(status_code=404, detail="文件不存在")

    path = (
        Path(get_settings().upload_dir)
        / "sandbox"
        / str(user_id)
        / run_id
        / filename
    )
    if not path.is_file():
        raise HTTPException(status_code=404, detail="文件不存在")
    media_type = INLINE_TYPES.get(path.suffix.lower(), "application/octet-stream")
    return FileResponse(path, media_type=media_type, filename=filename)
