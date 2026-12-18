"""Agent 路由：运行入口 + 沙箱产物访问（均仅本人可用）。"""

import logging
from pathlib import Path
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import AsyncSessionLocal, get_db
from app.dependencies import get_current_user
from app.models.user import User
from app.schemas.agent import AgentApprovalRequest, AgentRunRequest, AgentRunResponse
from app.services.agent_loop import run_agent_loop
from app.services.agent_tools import (
    AGENT_SYSTEM_PROMPT,
    RUN_ID_RE,
    ToolContext,
    is_safe_artifact_filename,
)
from app.services.agentlens_observability import start_trace_from_headers
from app.services.runtime.adapter import approve_and_resume_agent_v2, run_agent_v2
from app.services.runtime.types import RunStatus

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/agent", tags=["agent"])

# 产物路径段校验：run_id 是系统生成的 hex；文件名允许中文等 Unicode
# （规则与登记入口同源 is_safe_artifact_filename——2026-11-19 前两处都
# 只认 ASCII，中文产物登记被静默丢弃、下载永远 404）。
INLINE_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".csv": "text/csv",
    ".json": "application/json",
    ".txt": "text/plain",
    ".md": "text/markdown",
}

ALL_TOOLS = [
    "search_knowledge",
    "list_documents",
    "search_web_papers",
    "read_document",
    "save_note",
    # 阶段 4.4 白名单极简化：run_code 移出默认白名单（学术问答用不上，
    # 且是最宽的攻击面）；聊天 Agent 的白名单见 agent_tools.CHAT_AGENT_TOOLS
    # （决策 2：run_code 默认开）。generate_document 待阶段 5.3 实现后加入。
]


@router.post("/run", response_model=AgentRunResponse)
async def run_agent(
    request: Request,
    payload: AgentRunRequest,
    current_user: User = Depends(get_current_user),
) -> AgentRunResponse:
    """执行一次 agent 循环（支持通过 AGENT_RUNTIME_V2_ENABLED 灰度切换至 Runtime v2）。"""
    # AgentLens 缝合协议：评测器带来的 X-AgentLens-Trace-Id 优先作为本次轨迹 id（无则自动生成）
    start_trace_from_headers(request.headers)
    settings = get_settings()
    # 独立会话：工具读写不与任何请求级事务耦合；循环结束即释放。
    async with AsyncSessionLocal() as session:
        ctx = ToolContext(
            db=session,
            user_id=current_user.id,
            research_direction=current_user.research_direction,
        )
        if settings.agent_runtime_v2_enabled:
            state, steps = await run_agent_v2(
                ctx,
                system_prompt=AGENT_SYSTEM_PROMPT,
                user_message=payload.message,
                tool_names=ALL_TOOLS,
                max_rounds=payload.max_rounds,
                total_budget_s=payload.total_budget_s,
                approval_tools=payload.approval_tools,
            )
            if state.status == RunStatus.FAILED and not steps:
                raise HTTPException(
                    status_code=502,
                    detail=f"模型服务暂不可用：{state.stopped_reason}",
                )
            return AgentRunResponse(
                answer=state.final_answer,
                stopped_reason=(
                    "awaiting_approval"
                    if state.status == RunStatus.PAUSED
                    else (state.stopped_reason or "final_answer")
                ),
                rounds_used=state.round_index,
                steps=steps,
                llm_error=(
                    state.stopped_reason if state.status == RunStatus.FAILED else None
                ),
                run_id=state.run_id,
                status=str(state.status),
                pause_payload=state.pause_payload,
                runtime="v2",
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
        runtime="v1",
    )


@router.post("/runs/{run_id}/approve", response_model=AgentRunResponse)
async def approve_agent_run(
    run_id: str,
    payload: AgentApprovalRequest,
    current_user: User = Depends(get_current_user),
) -> AgentRunResponse:
    """Runtime v2 人工审批恢复入口：按 run_id 校验归属并从持久化断点续跑。"""
    try:
        UUID(run_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="无效的 run_id 格式") from exc

    async with AsyncSessionLocal() as session:
        ctx = ToolContext(
            db=session,
            user_id=current_user.id,
            research_direction=current_user.research_direction,
        )
        try:
            state, steps = await approve_and_resume_agent_v2(
                ctx,
                run_id=run_id,
                call_id=payload.call_id,
                decision=payload.decision,
                reason=payload.reason,
                tool_names=ALL_TOOLS,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="运行任务不存在") from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail="无权操作该运行任务") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    if state.status == RunStatus.FAILED and not steps:
        raise HTTPException(
            status_code=502,
            detail=f"模型服务暂不可用：{state.stopped_reason}",
        )
    return AgentRunResponse(
        answer=state.final_answer,
        stopped_reason=(
            "awaiting_approval"
            if state.status == RunStatus.PAUSED
            else (state.stopped_reason or "final_answer")
        ),
        rounds_used=state.round_index,
        steps=steps,
        llm_error=state.stopped_reason if state.status == RunStatus.FAILED else None,
        run_id=state.run_id,
        status=str(state.status),
        pause_payload=state.pause_payload,
        runtime="v2",
    )


@router.get("/artifacts/{user_id}/{run_id}/{filename}/preview")
async def preview_artifact(
    user_id: UUID,
    run_id: str,
    filename: str,
    current_user: User = Depends(get_current_user),
) -> JSONResponse:
    """产物结构预览（右侧面板用）：pptx 每页标题+要点；文本类开头内容。本人可见。"""
    if current_user.id != user_id:
        raise HTTPException(status_code=404, detail="文件不存在")
    if not RUN_ID_RE.match(run_id) or not is_safe_artifact_filename(filename):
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
    from app.services.agent_tools import extract_artifact_structure

    return JSONResponse(extract_artifact_structure(path))


# 可真实渲染预览的文档类型（沙箱 soffice）
RENDERABLE_EXTS = {".pptx", ".docx", ".xlsx", ".pdf"}


async def _artifact_row(db: AsyncSession, user_id: UUID, run_id: str, filename: str):
    """按登记表定位产物行（拿 conversation_id 推导沙箱工作区）。"""
    from sqlalchemy import select

    from app.models.artifact import Artifact

    return (
        await db.execute(
            select(Artifact).where(
                Artifact.user_id == user_id,
                Artifact.run_id == run_id,
                Artifact.filename == filename,
            )
        )
    ).scalars().first()


@router.get("/artifacts/{user_id}/{run_id}/{filename}/thumbs")
async def artifact_thumbs(
    user_id: UUID,
    run_id: str,
    filename: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """文档产物逐页缩略图（懒渲染）：首次调用让沙箱 soffice 渲染并缓存。

    右侧产物格用；失败返回 ok=false + 原因（前端回退到文字结构预览）。
    """
    if current_user.id != user_id:
        raise HTTPException(status_code=404, detail="文件不存在")
    if not RUN_ID_RE.match(run_id) or not is_safe_artifact_filename(filename):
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
    if path.suffix.lower() not in RENDERABLE_EXTS:
        return JSONResponse({"ok": False, "error": "该类型不支持页面渲染"})

    row = await _artifact_row(db, user_id, run_id, filename)
    if row is None or row.conversation_id is None:
        return JSONResponse({"ok": False, "error": "产物未关联会话，无法定位沙箱工作区"})

    from app.services.artifact_render_service import (
        render_cache_dir,
        render_document_pages,
    )

    cache_dir = render_cache_dir(
        user_id, run_id, filename, mtime=path.stat().st_mtime
    )
    result = await render_document_pages(
        workspace=f"{user_id}/{row.conversation_id}",
        filename=filename,
        cache_dir=cache_dir,
    )
    if not result.get("ok"):
        return JSONResponse({"ok": False, "error": str(result.get("error") or "渲染失败")})
    base = f"/agent/artifacts/{user_id}/{run_id}/"
    urls = [
        {"page": int(p["page"]), "url": f"{base}{filename}/thumbs/{int(p['page'])}.png"}
        for p in result["pages"]
    ]
    return JSONResponse(
        {
            "ok": True,
            "total_pages": int(result.get("total_pages") or len(urls)),
            "cached": bool(result.get("cached")),
            "urls": urls,
        }
    )


@router.get("/artifacts/{user_id}/{run_id}/{filename}/thumbs/{page}.png")
async def artifact_thumb_png(
    user_id: UUID,
    run_id: str,
    filename: str,
    page: int,
    current_user: User = Depends(get_current_user),
) -> FileResponse:
    """已缓存的单页缩略图（先调 /thumbs 触发渲染）。"""
    if current_user.id != user_id:
        raise HTTPException(status_code=404, detail="文件不存在")
    if not RUN_ID_RE.match(run_id) or not is_safe_artifact_filename(filename):
        raise HTTPException(status_code=404, detail="文件不存在")
    if page < 1 or page > 200:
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

    from app.services.artifact_render_service import cached_thumbs, render_cache_dir

    cache_dir = render_cache_dir(
        user_id, run_id, filename, mtime=path.stat().st_mtime
    )
    pages = cached_thumbs(cache_dir)
    target = next((p for p in pages if int(p.stem[1:] or 0) == page), None)
    if target is None:
        raise HTTPException(status_code=404, detail="缩略图未生成（先请求 /thumbs）")
    return FileResponse(target, media_type="image/png")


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
    if not RUN_ID_RE.match(run_id) or not is_safe_artifact_filename(filename):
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
