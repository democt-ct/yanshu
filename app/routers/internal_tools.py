"""内部工具桥（P1）：供 DSH agent 运行时通过 MCP 代理回调用（非公网路由）。

鉴权：短期 JWT（Authorization: Bearer），用户身份来自 token；工具白名单只含
只读工具，写操作（run_code/入库等）后续再放，且必须走审批。
"""

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_user
from app.models.user import User
from app.services.agent_tools import TOOL_REGISTRY, ToolContext, execute_tool

router = APIRouter(prefix="/internal/tools", tags=["internal"])

# P1 只开放只读工具；参数校验/超时/错误包装复用 execute_tool
READONLY_TOOLS = (
    "search_knowledge",
    "list_documents",
    "search_web_papers",
    "read_document",
    "export_citation",
)


@router.get("/manifest")
async def tool_manifest(current_user: User = Depends(get_current_user)) -> dict:
    """返回只读工具清单（MCP 代理启动时拉取，注册成同名工具）。"""
    tools = []
    for name in READONLY_TOOLS:
        spec = TOOL_REGISTRY.get(name)
        if spec is None:
            continue
        tools.append(
            {
                "name": spec.name,
                "description": spec.description,
                "inputSchema": spec.parameters,
            }
        )
    return {"tools": tools}


@router.post("/{tool_name}")
async def call_tool(
    tool_name: str,
    arguments: dict,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    """执行一个只读工具；身份只来自 token，参数里不允许 user_id。"""
    if tool_name not in READONLY_TOOLS:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="工具不存在"
        )
    if any(key in arguments for key in ("user_id", "group_id", "token")):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="参数中不允许出现身份字段",
        )
    ctx = ToolContext(
        db=db,
        user_id=current_user.id,
        research_direction=current_user.research_direction,
    )
    return await execute_tool(tool_name, arguments, ctx)
