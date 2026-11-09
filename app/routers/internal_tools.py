"""内部工具桥（P1/P2）：供 DSH agent 运行时通过 MCP 代理回调用（非公网路由）。

鉴权：短期 JWT（Authorization: Bearer），用户身份来自 token；写工具：
- save_note / save_to_library：直接执行；
- run_code：执行前把"请确认"事件投递给聊天 SSE（request_id 在 token 的 rid claim），
  等用户允许/拒绝后继续；无聊天通道时直接拒绝。
"""


from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import get_db
from app.dependencies import get_current_user, get_tool_claims
from app.models.user import User
from app.services.agent_tools import TOOL_REGISTRY, ToolContext, execute_tool
from app.services.confirm_signal_service import get_confirm_signal_service
from app.services.tool_gate_service import get_tool_gate
from app.services.user_reply_service import get_user_reply_service

router = APIRouter(prefix="/internal/tools", tags=["internal"])

READONLY_TOOLS = (
    "search_knowledge",
    "list_documents",
    "search_web_papers",
    "read_document",
    "export_citation",
    "load_skill",
    "read_skill_file",
)
WRITE_TOOLS = ("save_note", "save_to_library", "run_code")
INTERACTIVE_TOOLS = ("ask_user",)
ALLOWED_TOOLS = READONLY_TOOLS + WRITE_TOOLS + INTERACTIVE_TOOLS

# 单任务 ask_user 次数上限（与本地回退路径一致）
MAX_ASK_PER_REQUEST = 2
# DSH 侧 MCP 工具调用超时 180s，提问等待留出余量
ASK_WAIT_TIMEOUT_S = 150.0


@router.get("/manifest")
async def tool_manifest(current_user: User = Depends(get_current_user)) -> dict:
    """返回可用工具清单（MCP 代理启动时拉取，注册成同名工具）。"""
    tools = []
    for name in ALLOWED_TOOLS:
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


def _args_summary(arguments: dict) -> str:
    parts = []
    for key, value in (arguments or {}).items():
        text = str(value).replace("\n", " ")[:60] if key == "code" else str(value)[:40]
        parts.append(f"{key}={text}")
    return ", ".join(parts[:4])[:140]


async def _confirm_run_code(request_id: str, arguments: dict) -> bool:
    """投递确认事件并等待用户允许；无聊天通道按拒绝处理。

    同一请求内不重复打扰：首次询问得到决定后记入 gate，此后
    - 已允许 → 自动放行（模型重试/多段代码不再每次弹卡）；
    - 已拒绝或超时未确认 → 自动跳过（不再各烧一轮等待时间）。
    """
    gate = get_tool_gate()
    decision = gate.get_run_code_decision(request_id)
    seq = gate.next_seq(request_id)
    summary = _args_summary(arguments)
    base = {
        "phase": "agent",
        "step": f"confirm:{seq}",
        "meta": {"idx": seq, "tool": "run_code", "args_summary": summary},
    }
    if decision == "allowed":
        gate.publish(
            request_id,
            {**base, "status": "ok", "detail": "本次请求已允许过代码执行，自动放行"},
        )
        return True
    if decision == "denied":
        gate.publish(
            request_id,
            {**base, "status": "failed", "detail": "此前代码执行未获确认，已自动跳过"},
        )
        return False
    if not gate.publish(
        request_id,
        {
            **base,
            "status": "running",
            "detail": f"即将在沙箱执行代码（{summary}），是否允许？",
        },
    ):
        return False
    confirm_service = get_confirm_signal_service()
    allowed = await confirm_service.wait(
        f"{request_id}:{seq}", timeout_s=get_settings().agent_confirm_timeout_s
    )
    gate.set_run_code_decision(request_id, "allowed" if allowed else "denied")
    gate.publish(
        request_id,
        {
            **base,
            "status": "ok" if allowed else "failed",
            "detail": "已允许，正在执行…" if allowed else "已拒绝执行",
        },
    )
    return allowed


async def _ask_user_via_chat(request_id: str, arguments: dict) -> dict:
    """向用户提问并等待选择：帧经 gate 推给聊天 SSE，用户点选项后回填。

    无聊天通道 / 超时 → 回"请自行判断继续"（与本地 loop 的降级语义一致）；
    单任务最多问 2 次。
    """
    question = str(arguments.get("question") or "").strip()[:200]
    options = [
        str(o).strip()[:60]
        for o in (arguments.get("options") or [])[:4]
        if str(o).strip()
    ]
    if not question or len(options) < 2:
        return {
            "tool": "ask_user",
            "ok": False,
            "error": "ask_user 需要 question 和至少 2 个 options",
        }
    gate = get_tool_gate()
    if gate.bump_ask_count(request_id) > MAX_ASK_PER_REQUEST:
        return {
            "tool": "ask_user",
            "ok": False,
            "error": "本次任务提问次数已达上限（2 次），请基于现有信息自行判断继续",
        }
    seq = gate.next_seq(request_id)
    base = {
        "phase": "agent",
        "step": f"ask:{seq}",
        "meta": {"options": options, "idx": seq},
    }
    if not gate.publish(request_id, {**base, "status": "running", "detail": question}):
        return {
            "tool": "ask_user",
            "ok": False,
            "error": "缺少聊天通道，无法询问用户，请基于现有信息自行判断",
        }
    reply_service = get_user_reply_service()
    answer = await reply_service.wait(
        f"{request_id}:ask:{seq}", timeout_s=ASK_WAIT_TIMEOUT_S
    )
    if answer is None:
        gate.publish(
            request_id,
            {**base, "status": "degraded", "detail": "用户未响应，已基于现有信息自行继续"},
        )
        return {
            "tool": "ask_user",
            "ok": True,
            "result": {
                "user_reply": None,
                "note": "用户未响应，请基于现有信息自行判断并继续任务",
            },
        }
    gate.publish(
        request_id, {**base, "status": "ok", "detail": f"用户选择：{answer}"}
    )
    return {"tool": "ask_user", "ok": True, "result": {"user_reply": answer}}


@router.post("/{tool_name}")
async def call_tool(
    tool_name: str,
    arguments: dict,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    claims: dict = Depends(get_tool_claims),
) -> dict:
    """执行一个工具；身份只来自 token，参数里不允许 user_id/group_id。"""
    if tool_name not in ALLOWED_TOOLS:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="工具不存在")
    if any(key in arguments for key in ("user_id", "group_id", "token")):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="参数中不允许出现身份字段",
        )

    if tool_name == "run_code":
        request_id = str(claims.get("rid") or "")
        if not request_id:
            return {
                "tool": tool_name,
                "ok": False,
                "error": "缺少聊天请求标识，无法请求用户确认，已跳过执行",
            }
        if not await _confirm_run_code(request_id, arguments):
            return {
                "tool": tool_name,
                "ok": False,
                "error": "用户未确认，本次工具调用已跳过",
            }

    if tool_name == "ask_user":
        request_id = str(claims.get("rid") or "")
        if not request_id:
            return {
                "tool": tool_name,
                "ok": False,
                "error": "缺少聊天请求标识，无法询问用户，请自行判断继续",
            }
        return await _ask_user_via_chat(request_id, arguments)

    ctx = ToolContext(
        db=db,
        user_id=current_user.id,
        research_direction=current_user.research_direction,
    )
    return await execute_tool(tool_name, arguments, ctx)
