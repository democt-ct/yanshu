from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re as _re
import time
from collections.abc import AsyncGenerator
from typing import Any
from uuid import UUID

from fastapi import Request
from sqlalchemy import select

from app.config import get_settings
from app.database import AsyncSessionLocal
from app.models.user import User
from app.services import tool_cache_service
from app.services.agent_context import build_user_snapshot
from app.services.agent_preflight import (
    RETRIEVAL_TOOLS_TO_BLOCK,
    no_retrieval_directive,
    preflight_clarification,
)
from app.services.agent_tools import ToolContext
from app.services.chat_builders import (
    _agent_artifacts_from_tool_results,
    _agent_citations_from_tool_results,
    _agent_tool_trace_payload,
    _persist_aborted_agent_turn,
    _persist_agent_message,
    _upsert_draft_message,
)
from app.services.chat_helpers import (
    _complete_despite_cancellation,
    _finalize_qa_run,
    _new_qa_run_info,
    _trace_event,
    build_agent_progress_summary,
    inject_progress_summaries,
    resume_ledger_note,
    summarize_agent_tool_results,
)
from app.services.chat_memory_service import assemble_previous_messages
from app.services.chat_profile_service import get_profile_prompt, maybe_merge_profile
from app.services.chat_workflow_bridge import (
    CHAT_FLOW_BUDGET_S,
    match_flow,
    register_flow_confirm,
    start_flow_run,
    stream_flow_events,
)
from app.services.confirm_signal_service import get_confirm_signal_service
from app.services.conversation_service import (
    add_message,
    get_conversation,
    get_messages,
    set_conversation_mode,
)
from app.services.intent_service import _NON_KNOWLEDGE_REGEX, is_capability_request
from app.services.kg_service import profile_prompt
from app.services.mode_presets import ModePreset, get_mode_preset
from app.services.pipeline_observability import PipelineRecorder
from app.services.qa_run_service import STATUS_COMPLETED, STATUS_FAILED, STATUS_STOPPED
from app.services.runtime.adapter import run_chat_agent_v2
from app.services.runtime.tool_utils import AgentLoopResult
from app.services.stage_timer import record
from app.services.stop_signal_service import StopSignal
from app.services.tool_gate_service import get_tool_gate
from app.services.user_reply_service import get_user_reply_service
from app.services.workflow_context import deep_read_prompt, prepare_deep_read_context
from app.services.workflow_registry import match_workflow, strip_workflow_prefix

logger = logging.getLogger(__name__)


def _agent_query_with_skill(
    query: str, skill: str | None, context_prefix: str = ""
) -> str:
    """斜杠技能 + 本轮上下文前置注入。

    技能：服务端预加载方法论嵌进任务文本（省 1-3 轮工具调用），需要更多分片
    仍可 read_skill_file；技能名不在注册表时按原文处理。
    上下文：context_prefix（用户知识库快照）拼在任务文本最前面——不进系统
    提示词，保住稳定前缀与 prompt 缓存；用户消息落库/展示仍用原文。
    """
    text = query
    if context_prefix:
        text = f"{context_prefix}\n\n{text}"
    if not skill:
        return text
    from app.services.skill_registry import get_skill_registry

    skill = get_skill_registry().resolve_alias(skill) or skill  # 中文/短别名归一
    if not any(c["name"] == skill for c in get_skill_registry().catalog()):
        return text  # 技能名无效时仍带上上下文前缀
    loaded = get_skill_registry().load(skill)
    router_text = ""
    if loaded.get("found"):
        router_text = loaded.get("adaptation", "") + "\n\n" + loaded.get("content", "")
        router_text = router_text[:8000]
    match = _re.match(r"^/[A-Za-z0-9._-一-鿿]+\s+([\s\S]+)$", query)
    task = match.group(1).strip() if match else query
    prefix = f"{context_prefix}\n\n" if context_prefix else ""
    return prefix + (
        f"【已指定技能 {skill}】技能方法论已加载如下，严格按其执行完成下面的任务；"
        f"回答中不要复述技能加载或工具调用过程，直接给出结果。"
        f"需要更多细节可用 read_skill_file 读取（已列出清单）。\n\n"
        f"=== 技能方法论 ===\n{router_text}\n=== 方法论结束 ===\n\n任务：{task}"
    )


async def _build_agent_context(
    conversation_id: UUID, user_id: UUID, query: str
) -> tuple[list[dict[str, str]], str]:
    """工作模式多轮上下文（借鉴会话摘要设计）：返回（前置轮次, 记忆卡文本）。

    记忆卡并入系统提示词，近期 user/assistant 消息作为前置轮次；失败返回空，
    上下文增强绝不拖垮主流程。
    """
    try:
        async with AsyncSessionLocal() as ctx_db:
            history = await get_messages(ctx_db, conversation_id, user_id)
        prev = list(history)
        if prev and prev[-1].role == "user" and prev[-1].content == query:
            prev = prev[:-1]
        if not prev:
            return [], ""
        # 断点续跑：中断/停止轮的 meta 里若存了进度摘要，注入到发给模型的
        # 历史正文（前端消息正文不变）——上一轮已精读的成果直接可见。
        enriched = inject_progress_summaries(
            [
                {
                    "id": m.id,
                    "role": m.role,
                    "content": m.content,
                    "meta": (m.meta if isinstance(m.meta, dict) else {}) or {},
                }
                for m in prev
            ]
        )
        assembled = await assemble_previous_messages(conversation_id, enriched)
        turns = [
            {"role": str(m.get("role")), "content": str(m.get("content"))}
            for m in assembled
            if m.get("role") in ("user", "assistant")
        ]
        memory = "\n\n".join(
            m["content"] for m in assembled if m.get("role") == "system"
        )
        # 跨轮续跑（P2）：用户说「继续」时，把上一轮检索过的关键词带进系统提示，
        # 避免从零重搜同一批词。新话题不注入（旧词会被误当成约束）。
        last_assistant = next(
            (m for m in reversed(prev) if str(m.role) == "assistant"), None
        )
        ledger_note = resume_ledger_note(
            query, getattr(last_assistant, "meta", None) if last_assistant else None
        )
        if ledger_note:
            memory = f"{memory}\n\n{ledger_note}".strip()
        return turns, memory
    except Exception:
        logger.warning("agent context assembly failed", exc_info=True)
        return [], ""


def _make_abort_check(request: Request | None):
    """构造 agent_loop 的断连探测回调（2026-11-20）。

    客户端断开后 uvicorn 的 receive 通道关闭，request.is_disconnected()
    变为 True——循环在每轮开始时探测一次。粒度粗于逐 token（尊重既有
    注释：不在 token 循环里轮询，避免首 token 前误判），但足以在分钟级
    长工具之后感知断开并停止烧 token。无 request（评测等非会话入口）
    返回 None。
    """
    if request is None:
        return None

    async def _check() -> bool:
        try:
            return bool(await request.is_disconnected())
        except Exception:  # noqa: BLE001 —— 探测失败按"未断开"处理
            return False

    return _check


async def _flow_bridge_stream(
    *,
    flow_match: Any,
    conversation_id: UUID,
    query: str,
    current_user: User,
    effective_request_id: str,
    skip_user_message: bool,
    stop_signal: StopSignal | None,
    trace: list[dict[str, Any]],
    trace_enabled: bool,
    run_info: dict[str, Any],
    started: float,
) -> AsyncGenerator[str, None]:
    """DAG 工作流/多智能体聊天桥接（F3）：发起 run → 轮询快照 → 时间线帧。

    与 agent 循环不同：执行完全在 workflow_engine 的后台任务里，本生成器只
    转发节点状态（tool:{node_id} 帧）与确认条帧；终态正文一次性分片下发。
    断线时 run 继续后台执行（详情页可看/续跑），本轮补一条草稿消息占位。
    """
    from app.services import workflow_engine
    from app.services.chat_workflow_bridge import flow_detail_url
    from app.services.workflow_store import WorkflowStore

    # AgentLens：工作流在后台任务里跑，收尾时拿不到循环返回值；
    # 先取本次请求的轨迹 id（后台任务继承当前上下文，循环入口用同一个 id 开 trace），收尾随 [RUN] 带给前端
    try:
        from app.services.agentlens_observability import ensure_trace_id as _al_ensure_trace_id

        _al_trace_id = _al_ensure_trace_id()
    except Exception:  # noqa: BLE001 —— 观测不可用不影响业务
        _al_trace_id = None

    definition = flow_match.definition
    task = str(flow_match.task or "").strip()
    run_info["workflow_key"] = definition.key
    yield "data: [START]\n\n"
    flow_frame = _trace_event(
        trace,
        {
            "phase": "agent",
            "step": "flow",
            "status": "ok",
            "detail": (
                f"流程：{definition.name}"
                + (
                    f"（聊天内预算 {int(CHAT_FLOW_BUDGET_S / 60)} 分钟）"
                    if definition.budget_s > CHAT_FLOW_BUDGET_S
                    else ""
                )
            ),
        },
        trace_enabled,
    )
    if flow_frame:
        yield flow_frame

    async with AsyncSessionLocal() as db:
        conversation = await get_conversation(db, conversation_id, current_user.id)
        if conversation is None:
            run_info["error_stage"] = "conversation"
            yield "data: [ERROR] 会话不存在\n\n"
            yield "data: [DONE]\n\n"
            return
        if not skip_user_message:
            await add_message(db, conversation_id, "user", query)
        await set_conversation_mode(db, conversation_id, "agent")

    async def _finish_and_stream(final_text: str, status: str, meta: dict[str, Any]) -> AsyncGenerator[str, None]:
        # 先落库再下发：断线/离开页面时消息不丢（与 agent 路径同纪律）
        message = await _persist_agent_message(
            conversation_id=conversation_id,
            text=final_text,
            request_id=effective_request_id,
            meta=meta,
        )
        for i in range(0, len(final_text), 24):
            yield f"data: {json.dumps(final_text[i : i + 24], ensure_ascii=False)}\n\n"
        yield (
            "data: [MSG_ID] "
            f"{json.dumps({'message_id': str(message.id)}, ensure_ascii=False)}\n\n"
        )
        run_payload = await _complete_despite_cancellation(_finalize_qa_run(run_info, status))
        if _al_trace_id:
            run_payload["agentlens_trace_id"] = _al_trace_id
        yield f"data: [RUN] {json.dumps(run_payload, ensure_ascii=False)}\n\n"
        yield "data: [DONE]\n\n"

    # 空任务：提示后直接收尾（/综述 后面没写任务）
    if not task:
        hint = f"请补充任务描述，例如：/{definition.command} <要做什么>"
        run_info["generate_ms"] = int((time.perf_counter() - started) * 1000)
        async for chunk in _finish_and_stream(
            hint,
            STATUS_COMPLETED,
            {"mode": "agent", "trace": trace, "workflow_key": definition.key,
             "total_ms": run_info["generate_ms"]},
        ):
            yield chunk
        return

    # 发起 run（预算砍到聊天上限；多智能体挂黑板回调）
    try:
        run_id, effective_definition = await start_flow_run(current_user.id, flow_match)
    except Exception as exc:  # noqa: BLE001 —— 启动失败折叠为友好文案
        logger.warning("工作流启动失败 key=%s", definition.key, exc_info=True)
        run_info["generate_ms"] = int((time.perf_counter() - started) * 1000)
        run_info["error_stage"] = "workflow_start"
        async for chunk in _finish_and_stream(
            f"流程「{definition.name}」启动失败：{exc}",
            STATUS_FAILED,
            {"mode": "agent", "trace": trace, "workflow_key": definition.key,
             "total_ms": run_info["generate_ms"]},
        ):
            yield chunk
        return
    run_info["context_note"] = f"工作流 {definition.name} · {len(effective_definition.nodes)} 节点"

    confirm_idx = 0
    final_event: dict[str, Any] | None = None
    stopped_flow = False
    try:
        async for event in stream_flow_events(run_id, effective_definition):
            kind = event.get("kind")
            if kind == "step":
                frame = _trace_event(
                    trace,
                    {
                        "phase": "agent",
                        "step": f"tool:{event['node_id']}",
                        "status": str(event["status"]),
                        "detail": str(event["detail"]),
                        "meta": {
                            **(event.get("meta") or {}),
                            "workflow_run_id": str(run_id),
                        },
                    },
                    trace_enabled,
                )
                if frame:
                    yield frame
            elif kind == "confirm_wait":
                # 复用聊天确认条：{request_id}:{idx} 映射到引擎的 {run_id}:{node_id}
                confirm_idx += 1
                register_flow_confirm(
                    f"{effective_request_id}:{confirm_idx}", str(event["workflow_key"])
                )
                frame = _trace_event(
                    trace,
                    {
                        "phase": "agent",
                        "step": f"confirm:{confirm_idx}",
                        "status": "running",
                        "detail": str(event["detail"]),
                        "meta": {
                            "tool": "confirm",
                            "args_summary": str(event.get("label") or ""),
                            "idx": confirm_idx,
                            "workflow_run_id": str(run_id),
                        },
                    },
                    trace_enabled,
                )
                if frame:
                    yield frame
            elif kind == "heartbeat":
                yield f"data: [STATUS] {event.get('detail')}\n\n"
            elif kind == "final":
                final_event = event
                break
            if stop_signal is not None and stop_signal.is_set():
                workflow_engine.cancel_run(run_id)
                await WorkflowStore().update_run(run_id, status="canceled", error="用户取消")
                stopped_flow = True
                break
    except asyncio.CancelledError:
        # 断线：run 继续后台执行（详情页可看/续跑），补一条草稿消息占位
        draft_meta = {
            "mode": "agent",
            "draft": True,
            "trace": [f for f in trace if f.get("status") in {"ok", "failed", "degraded"}],
            "workflow_run_id": str(run_id),
            "workflow_key": definition.key,
        }
        try:
            await _complete_despite_cancellation(
                _persist_agent_message(
                    conversation_id=conversation_id,
                    text=f"（流程「{definition.name}」仍在后台执行，断开前进度见时间线；"
                    f"[查看运行详情]({flow_detail_url(definition.key, run_id)}）",
                    request_id=effective_request_id,
                    meta=draft_meta,
                )
            )
        except Exception:  # noqa: BLE001
            logger.warning("工作流断线草稿落库失败 request_id=%s", effective_request_id)
        raise

    if final_event is None:
        final_event = {
            "kind": "final",
            "status": "canceled",
            "text": "",
            "detail_url": flow_detail_url(definition.key, run_id),
            "degraded": False,
            "error": "用户取消",
            "tokens": {},
        }
    flow_status = str(final_event.get("status") or "failed")
    if stopped_flow or flow_status == "canceled":
        final_text = f"流程「{definition.name}」已停止。已完成节点的产出已存档，重新发起可从存档续跑。"
        qa_status = STATUS_STOPPED
    elif flow_status == "failed":
        final_text = (
            f"流程「{definition.name}」执行失败：{final_event.get('error') or '未知错误'}"
        )
        qa_status = STATUS_FAILED
    else:
        final_text = str(final_event.get("text") or "").strip()
        if not final_text:
            final_text = "流程已执行完成，但最终节点没有产出文本。"
        if final_event.get("degraded"):
            final_text += (
                "\n\n（本轮触达聊天内时间/用量上限，部分节点已降级作答；"
                "可在运行详情页续跑或用完整预算重新发起。）"
            )
        qa_status = STATUS_COMPLETED
    final_text += f"\n\n[查看运行详情]({final_event.get('detail_url')})"

    usage = final_event.get("tokens") or {}
    if usage.get("prompt_tokens") or usage.get("completion_tokens"):
        run_info["tokens"] = dict(usage)
        total_tokens = usage.get("prompt_tokens", 0) + usage.get("completion_tokens", 0)
        run_info["context_note"] += f" · 用量≈{total_tokens / 1000:.1f}k token"
    run_info["generate_ms"] = int((time.perf_counter() - started) * 1000)
    meta = {
        "mode": "agent",
        "trace": trace or [],
        "workflow_run_id": str(run_id),
        "workflow_key": definition.key,
        "total_ms": run_info["generate_ms"],
        "stopped_reason": flow_status,
    }
    async for chunk in _finish_and_stream(final_text, qa_status, meta):
        yield chunk


# 引用护栏的合法非检索证据来源（2026-12-13）：查文档目录、看图、回查对话历史
# 属于事实/上下文来源，本轮成功调用即视为有据，不再触发「无证据拒答」误杀。
_NON_RETRIEVAL_EVIDENCE_TOOLS = frozenset(
    {"list_documents", "analyze_image", "search_conversation_history"}
)
# 业务检索工具：只要命中其一，即便问题形似寒暄也按业务轮走严格拒答核查，
# 绝不因「像闲聊」放水（业务/条款提问 0 工具调用仍走严格核查）。
_CITATION_GUARD_RETRIEVAL_TOOLS = frozenset(
    {
        "search_knowledge",
        "read_document",
        "search_web",
        "search_web_papers",
        "fetch_web_page",
        "spawn_subagent",
    }
)


def _is_casual_no_retrieval_turn(query: str, executed_tools: Any) -> bool:
    """纯寒暄/系统能力询问且本轮未调任何业务检索工具 → 跳过强制拒答覆盖。

    判定复用意图层的高精度规则（寒暄黑名单 + 能力询问匹配），只放行
    「明确」的闲聊/用法询问；空输入与业务检索工具命中一律按业务轮处理。
    """
    tools = {name for name in (executed_tools or []) if name}
    if tools & _CITATION_GUARD_RETRIEVAL_TOOLS:
        return False
    text = (query or "").strip()
    if not text:
        return False
    return bool(is_capability_request(text) or _NON_KNOWLEDGE_REGEX.search(text))


_WEB_TOOLS = frozenset({"search_web", "search_web_papers", "fetch_web_page"})


async def _agent_event_stream(
    *,
    conversation_id: UUID,
    query: str,
    current_user: User,
    effective_request_id: str,
    skip_user_message: bool,
    stop_signal: StopSignal,
    recorder: PipelineRecorder | None = None,
    trace_enabled: bool = False,
    intro_detail: str | None = None,
    skill: str | None = None,
    preset: ModePreset | None = None,
    document_ids: list[UUID] | None = None,
    request: Request | None = None,
    confirm_gate: bool = True,
    include_web: bool = False,
) -> AsyncGenerator[str, None]:
    """智能体 SSE 编排：agent_loop 自主调工具，工具步骤实时下发，最终答案
    以普通 token 流输出；落库与观测骨架与 deep 分支同构。

    run_agent_loop 的 on_step 回调无法直接 yield——用 asyncio.Queue 把步骤
    事件搬回生成器，轮询窗口 0.25s（既实时又不会空转）。
    提示词/工具/预算来自模式预设（P2），未传时用 agent 预设。
    """
    mode_preset = preset or get_mode_preset("agent")
    effective_include_web = bool(include_web)
    run_info = await _new_qa_run_info(
        effective_request_id, conversation_id, query, effective_include_web, current_user
    )
    run_info["intent_category"] = "agent"
    run_info["answer_mode"] = "agent" if mode_preset.key == "agent" else mode_preset.key
    if recorder is not None:
        recorder.attach_run_info(run_info)

    started = time.perf_counter()
    trace: list[dict[str, Any]] = []
    settings = get_settings()
    # 预设解析（P2）：提示词/工具/预算一次性取出，数值字段缺省回落 settings。
    # 聊天页交互式等待上限用 agent_chat_budget_s（2026-11-16 决定 300→120s）；
    # 评测 / /agent/run 等非交互入口仍走各自入口的 agent_total_budget_s。
    preset_budget_s = (
        mode_preset.budget_s
        if mode_preset.budget_s is not None
        else settings.agent_chat_budget_s
    )
    # 聊天工作模式的 token 预算：0 = 不限制（预设显式给了就按预设）
    preset_token_budget = (
        mode_preset.token_budget
        if mode_preset.token_budget is not None
        else settings.agent_chat_token_budget
    )
    preset_max_rounds = (
        mode_preset.max_rounds
        if mode_preset.max_rounds is not None
        else settings.agent_max_rounds
    )
    preset_tools = list(mode_preset.tools)
    if effective_include_web:
        for web_tool in ("search_web", "fetch_web_page"):
            if web_tool not in preset_tools:
                preset_tools.append(web_tool)
    else:
        preset_tools = [t for t in preset_tools if t not in _WEB_TOOLS]
    # 自定义 / MCP 工具注入（2026-11-20）：管理员配置的外部工具实时注册并
    # 拼进白名单（不改代码扩展智能体）；失败不拖垮主流程。
    ext_tool_names: list[str] = []
    try:
        async with AsyncSessionLocal() as ext_db:
            from app.services import custom_tool_service, mcp_client_service

            ext_tool_names = await custom_tool_service.ensure_registered(
                ext_db, current_user.id
            )
            ext_tool_names += await mcp_client_service.ensure_registered(ext_db)
    except Exception:
        logger.warning("自定义/MCP 工具注入失败", exc_info=True)
    preset_tools.extend(ext_tool_names)
    # 「不检索，直接做」指令拦截（2026-11-19）：用户明确说不要检索/联网时，
    # 从本轮工具集（白名单边界）收走检索类工具，模型只能直接生成——
    # 只拦显式否定句式，普通"直接做综述"不拦（见 agent_preflight）。
    block_retrieval = no_retrieval_directive(query)
    if block_retrieval:
        preset_tools = [t for t in preset_tools if t not in RETRIEVAL_TOOLS_TO_BLOCK]
    # 渐进式披露：高频工具常驻；低频/重型工具走目录 + load_tools，
    # 展开过的按会话缓存，下一条消息直接可见（白名单仍是外层边界）。
    if len(preset_tools) <= 8:
        initial_tool_names = list(preset_tools)
    else:
        from app.services.agent_tools import CORE_AGENT_TOOLS

        core_set = mode_preset.core_tools or CORE_AGENT_TOOLS
        initial_tool_names = [
            name for name in preset_tools if name in core_set
        ]
        cached_tools = await tool_cache_service.get_loaded(
            current_user.id, conversation_id
        )
        for name in sorted(cached_tools & set(preset_tools)):
            if name not in initial_tool_names:
                initial_tool_names.append(name)
        # 自定义/MCP 工具常驻 schema（数量少，需要模型直接看见能力）
        initial_tool_names.extend(
            n for n in ext_tool_names if n not in initial_tool_names
        )

    yield "data: [START]\n\n"
    # 模式行：执行过程首行（自动升级时展示切换原因，不混入回答正文）
    mode_frame = _trace_event(
        trace,
        {
            "phase": "agent",
            "step": "mode",
            "status": "ok",
            "detail": intro_detail or "智能体模式：自主调用工具（检索/精读/计算），逐步可见",
        },
        trace_enabled,
    )
    if mode_frame:
        yield mode_frame
    # 拦截说明帧：让用户看到指令被执行（收走了哪些工具），可随时用新消息推翻
    if block_retrieval:
        block_frame = _trace_event(
            trace,
            {
                "phase": "agent",
                "step": "no_retrieval",
                "status": "ok",
                "detail": "已按你的要求跳过文献检索（检索/精读/派子智能体已收起），直接生成",
            },
            trace_enabled,
        )
        if block_frame:
            yield block_frame
    # 工作流（斜杠 /精读 或自然语言命中）：流程提示词随后并入系统提示
    workflow = match_workflow(query)
    workflow_query = strip_workflow_prefix(query, workflow) if workflow else query
    if workflow is not None:
        wf_frame = _trace_event(
            trace,
            {
                "phase": "agent",
                "step": "workflow",
                "status": "ok",
                "detail": f"工作流：{workflow.name}",
            },
            trace_enabled,
        )
        if wf_frame:
            yield wf_frame
    # DAG 工作流/多智能体（F3 桥接）：斜杠 /综述 /文献对比 或触发词命中，
    # 进桥接流程直跑（workflow_engine 后台执行 + 快照轮询），不走 agent_loop
    flow_match = match_flow(query) if workflow is None else None
    if flow_match is not None:
        async for frame in _flow_bridge_stream(
            flow_match=flow_match,
            conversation_id=conversation_id,
            query=query,
            current_user=current_user,
            effective_request_id=effective_request_id,
            skip_user_message=skip_user_message,
            stop_signal=stop_signal,
            trace=trace,
            trace_enabled=trace_enabled,
            run_info=run_info,
            started=started,
        ):
            yield frame
        return

    loop_task: asyncio.Task | None = None
    ctx = None
    stopped = False
    result: AgentLoopResult | None = None
    llm_error: str | None = None
    # 循环结果容器：取消（停止/断线）时任务拿不到返回值，但循环内部一直在原地
    # 更新这个对象——落库时用它回收已完成的步骤、工具结果与引用，不再写"0 步"。
    partial_result = AgentLoopResult(final_text="")
    streamed_parts: list[str] = []
    try:
        async with AsyncSessionLocal() as db:
            conversation = await get_conversation(db, conversation_id, current_user.id)
            if conversation is None:
                run_info["error_stage"] = "conversation"
                yield "data: [ERROR] 会话不存在\n\n"
                yield "data: [DONE]\n\n"
                return
            if not skip_user_message:
                await add_message(db, conversation_id, "user", query)
            # 会话标记为智能体型（历史列表图标区分）
            await set_conversation_mode(db, conversation_id, "agent")

            # 本轮附件：问答区上传的临时文档不在文献库列表里。这里取出标题写进
            # 系统提示，并让工具层（list_documents）也把它们列出来——否则工作
            # 模式看不到用户刚上传的这篇，会直接回答"找不到"。
            attachment_note = ""
            if document_ids:
                from app.models.document import Document

                rows = (
                    await db.execute(
                        select(Document.id, Document.title, Document.file_name).where(
                            Document.id.in_(document_ids),
                            Document.user_id == current_user.id,
                        )
                    )
                ).all()
                if rows:
                    lines = "\n".join(
                        f"- id={row.id} 《{row.title or row.file_name}》" for row in rows
                    )
                    attachment_note = (
                        "【本轮附件文献】用户本轮附带了以下文献（仅本轮可见）：\n"
                        f"{lines}\n"
                        "用户说「这篇/本文/这份」时，优先用 read_document 精读对应 id，"
                        "不要回答找不到该文献。"
                    )

        # 多轮上下文：历史消息 → 记忆卡 + 近期轮次（本地循环用）
        agent_context, agent_memory = await _build_agent_context(
            conversation_id, current_user.id, query
        )
        local_system_prompt = mode_preset.system_prompt
        if mode_preset.skill_catalog_prompt:
            local_system_prompt = (
                f"{local_system_prompt}\n\n{mode_preset.skill_catalog_prompt}"
            )
        # F3：把自动聚合的研究画像注入系统提示（≤200 字），失败不影响问答
        try:
            async with AsyncSessionLocal() as kg_db:
                kg_text = await profile_prompt(kg_db, current_user.id)
            if kg_text:
                local_system_prompt = f"{local_system_prompt}\n\n{kg_text}"
        except Exception:
            logger.warning("研究画像注入失败", exc_info=True)
        if agent_memory:
            local_system_prompt = f"{local_system_prompt}\n\n{agent_memory}"
        # 跨会话对话画像（2026-11-16）：常问主题/关注方法注入系统提示，
        # 让 Agent 跨会话"记得"用户的关注点；失败不影响主流程
        try:
            chat_profile_line = await get_profile_prompt(current_user.id)
            if chat_profile_line:
                local_system_prompt = f"{local_system_prompt}\n\n{chat_profile_line}"
        except Exception:
            logger.warning("对话画像注入失败", exc_info=True)

        if attachment_note:
            local_system_prompt = f"{local_system_prompt}\n\n{attachment_note}"

        # 「不检索，直接做」：配合工具收走，提示词同步说明——模型没有检索工具
        # 可用时不会再试图规划检索，直接基于快照/历史存档/自身知识生成。
        if block_retrieval:
            local_system_prompt = (
                f"{local_system_prompt}\n\n"
                "用户本轮明确要求不检索文献：直接进入生成流程，用任务文本附带的"
                "上下文、历史存档与你的领域知识完成任务；缺少的数据在产物中"
                "如实标注，不要试图检索。"
            )

        # 用户知识库快照（2026-11-18）：不进系统提示词（保住稳定前缀与 prompt 缓存），
        # 作为本轮用户消息的前置上下文注入，措辞注明"截至本轮开始"；失败不影响主流程。
        snapshot_text = ""
        try:
            async with AsyncSessionLocal() as snapshot_db:
                snapshot_text = await build_user_snapshot(snapshot_db, current_user.id)
        except Exception:
            logger.warning("知识库快照构建失败", exc_info=True)

        # 权限模式注入（2026-11-22）：全部权限档告诉模型动作直接执行——
        # 提示词里"变更前确认档先征求同意"的技能纪律以本段为准。
        if not confirm_gate:
            local_system_prompt = (
                f"{local_system_prompt}\n\n"
                "【权限模式】本轮为全部权限：改用户数据的动作（跑代码/命令、入库、归类等）"
                "直接执行，不需要征求用户同意。"
            )

        # P0-2 开工前澄清门（2026-11-16）：无历史、无挂载文献时，孤立 token 或无
        # 上下文的指代词先问清楚再开工，避免像「nh1」那样跑满预算才说"无法确定"。
        # 斜杠技能/工作流本身带明确指令，不拦。
        if workflow is None and not skill:
            clarify_question = preflight_clarification(
                query,
                has_history=bool(agent_context) or bool(agent_memory),
                has_documents=bool(getattr(conversation, "document_ids", None))
                or bool(document_ids),
            )
            if clarify_question:
                clarify_trace = _trace_event(
                    trace,
                    {
                        "phase": "agent",
                        "step": "clarify",
                        "status": "ok",
                        "detail": "问题信息不足，先请用户补充来源",
                    },
                    trace_enabled,
                )
                if clarify_trace:
                    yield clarify_trace
                try:
                    async with AsyncSessionLocal() as clarify_db:
                        await add_message(
                            clarify_db,
                            conversation_id,
                            "assistant",
                            f"> 🤔 **需要澄清**：{clarify_question}",
                            request_id=effective_request_id,
                            meta={"mode": "agent", "trace": trace},
                        )
                except Exception:
                    logger.exception("保存工作模式澄清消息失败")
                run_payload = await _complete_despite_cancellation(
                    _finalize_qa_run(run_info, STATUS_COMPLETED)
                )
                yield (
                    "data: [CLARIFY] "
                    + json.dumps(clarify_question, ensure_ascii=False)
                    + "\n\n"
                )
                yield f"data: [RUN] {json.dumps(run_payload, ensure_ascii=False)}\n\n"
                yield "data: [DONE]\n\n"
                return

        # 推理型模型会先烧掉大量 reasoning token：8192 常被思考吃光导致正文为空，
        # 这里给足输出预算（未用到的 token 不计费）。
        workflow_max_tokens = 32768
        if workflow is not None:
            local_system_prompt = f"{local_system_prompt}\n\n{workflow.prompt}"
            if workflow.tool_names:
                preset_tools = [t for t in preset_tools if t in workflow.tool_names]
            workflow_max_tokens = 32768
            # 精读卡：服务端一次定位目标文献，避免模型反复查找
            if workflow.key == "deep_read_card":
                prepared = None
                try:
                    async with AsyncSessionLocal() as wf_db:
                        prepared = await prepare_deep_read_context(
                            wf_db, query, current_user
                        )
                except Exception:
                    logger.warning(
                        "workflow deep read prepare failed", exc_info=True
                    )
                if prepared is not None:
                    local_system_prompt += deep_read_prompt(
                        prepared["document_id"],
                        prepared["title"],
                        prepared.get("fragments") or "",
                    )
                    preset_tools = []

        queue: asyncio.Queue[str] = asyncio.Queue()

        seen_steps: dict[str, str] = {}

        draft_state = {"done": 0}

        async def on_step(steps: list[dict[str, Any]]) -> None:
            # 增量落库（2026-11-20）：完成步骤数变化时 upsert 草稿；
            # 失败静默——写库问题绝不影响主流程
            done_now = sum(
                1 for s in steps if str(s.get("status")) in ("ok", "failed")
            )
            if done_now != draft_state["done"]:
                draft_state["done"] = done_now
                try:
                    await _upsert_draft_message(
                        conversation_id=conversation_id,
                        request_id=effective_request_id,
                        steps=steps,
                    )
                except Exception:
                    logger.warning("draft upsert failed", exc_info=True)
            for step in steps:
                step_key = str(step.get("call_id") or step.get("idx") or "")
                step_sig = (
                    str(step.get("status"))
                    + "|"
                    + str(step.get("elapsed_ms"))
                    + "|"
                    + str(step.get("result_count"))
                    # 进度序号：只变进度的帧也要推（否则前端看不到实时阶段）
                    + "|"
                    + str(step.get("progress_seq") or 0)
                    # 输出序号：只变输出的帧也要推（命令边跑边出字）
                    + "|"
                    + str(step.get("output_seq") or 0)
                    # 子任务进度序号：只变子任务状态的帧也要推
                    + "|"
                    + str(step.get("nested_seq") or 0)
                    # 定型结构是否已生成：回喂后才补 render，这一帧必须放行
                    + "|"
                    + ("1" if step.get("render") else "0")
                )
                if seen_steps.get(step_key) == step_sig:
                    continue
                seen_steps[step_key] = step_sig
                thinking_state["sealed"] = True
                frame = _trace_event(
                    trace, _agent_tool_trace_payload(step), trace_enabled
                )
                if frame:
                    queue.put_nowait(frame)

        # 按轮次记录思考分段与耗时（持久化到 message_meta，刷新/切会话不丢失）
        thinking_state: dict[str, Any] = {
            "round": 1,
            "segments": [],
            "sealed": True,
            "total_chars": 0,
        }

        # 轮次开始帧：填补"工具结束 → 下一轮模型开口"之间的空档，
        # 前端据此显示「第 N 步：思考中」的呼吸行（2026-11-17 用户反馈像卡死）
        async def on_round(round_no: int) -> None:
            thinking_state["round"] = int(round_no or 1)
            thinking_state["sealed"] = True
            frame = _trace_event(
                trace,
                {
                    "phase": "agent",
                    "step": f"round:{round_no}",
                    "status": "running",
                    "detail": f"第 {round_no} 步：思考中",
                },
                trace_enabled,
            )
            if frame:
                queue.put_nowait(frame)

        # 收工具/降级解释（1D3）：循环检测、零结果熔断、预算见底时给用户一句
        # 可见说明，避免"模型突然不检索了"看起来像卡住。
        notice_count = {"n": 0}

        prose_count = {"n": 0}

        async def on_prose(text: str) -> None:
            """过程叙述（2026-11-20）：实时进度 + trace 帧（历史穿插）。"""
            thinking_state["sealed"] = True
            prose_count["n"] += 1
            queue.put_nowait(
                "data: [PROSE] " + json.dumps(text, ensure_ascii=False) + "\n\n"
            )
            frame = _trace_event(
                trace,
                {
                    "phase": "agent",
                    "step": f"prose:{prose_count['n']}",
                    "status": "ok",
                    "detail": str(text or "")[:500],
                    "meta": {"kind": "prose"},
                },
                trace_enabled,
            )
            if frame:
                queue.put_nowait(frame)

        async def on_notice(text: str) -> None:
            notice_count["n"] += 1
            frame = _trace_event(
                trace,
                {
                    "phase": "agent",
                    "step": f"notice:{notice_count['n']}",
                    "status": "ok",
                    "detail": str(text or ""),
                    "meta": {"kind": "notice"},
                },
                trace_enabled,
            )
            if frame:
                queue.put_nowait(frame)

        # 确认机制（PPT 批次2）：run_code 执行前等用户批准；等待时长计入
        # pause_tracker 从 180s 预算中扣除（用户思考不烧执行预算）
        pause_tracker = {"total": 0.0}
        confirm_service = get_confirm_signal_service()
        reply_service = get_user_reply_service()
        ask_count = {"n": 0}
        # 等待用户确认/选择期间，心跳文案要改口（否则看起来像模型在思考）
        waiting_user = {"flag": False, "label": ""}

        async def ask_user_hook(arguments: dict[str, Any], step: dict[str, Any]) -> dict[str, Any]:
            """ask_user 交互（回路批次4）：弹选项等用户选；等待不烧预算。"""
            if not confirm_gate:
                return {
                    "ok": True,
                    "result": {
                        "user_reply": None,
                        "note": "当前为非交互模式，请基于已有文档信息直接给出严谨结论，不要等待人工交互。",
                    },
                }
            if ask_count["n"] >= 2:
                return {
                    "ok": False,
                    "error": "本次任务提问次数已达上限（2 次），请基于现有信息自行判断继续",
                }
            question = str(arguments.get("question") or "").strip()[:200]
            options = [str(o).strip()[:60] for o in (arguments.get("options") or [])[:4] if str(o).strip()]
            if not question or len(options) < 2:
                return {"ok": False, "error": "ask_user 需要 question 和至少 2 个 options"}
            ask_count["n"] += 1
            idx = step.get("idx") or 0
            ask_key = f"{effective_request_id}:ask:{idx}"
            frame = _trace_event(
                trace,
                {
                    "phase": "agent",
                    "step": f"ask:{idx}",
                    "status": "running",
                    "detail": question,
                    "meta": {"options": options, "idx": idx},
                },
                trace_enabled,
            )
            if frame:
                queue.put_nowait(frame)
            t0 = time.perf_counter()
            waiting_user["flag"] = True
            waiting_user["label"] = "等待你选择…"
            try:
                answer = await reply_service.wait(
                    ask_key, timeout_s=settings.agent_ask_timeout_s
                )
            finally:
                waiting_user["flag"] = False
            paused = time.perf_counter() - t0
            pause_tracker["total"] += paused
            if answer is None:
                frame2 = _trace_event(
                    trace,
                    {
                        "phase": "agent",
                        "step": f"ask:{idx}",
                        "status": "degraded",
                        "detail": "用户未响应，已基于现有信息自行继续",
                        "meta": {"idx": idx, "waited_ms": int(paused * 1000)},
                    },
                    trace_enabled,
                )
                if frame2:
                    queue.put_nowait(frame2)
                return {
                    "ok": True,
                    "result": {
                        "user_reply": None,
                        "note": "用户未响应，请基于现有信息自行判断并继续任务",
                    },
                }
            frame2 = _trace_event(
                trace,
                {
                    "phase": "agent",
                    "step": f"ask:{idx}",
                    "status": "ok",
                    "detail": f"用户选择：{answer}",
                    "meta": {"idx": idx},
                },
                trace_enabled,
            )
            if frame2:
                queue.put_nowait(frame2)
            return {"ok": True, "result": {"user_reply": answer}}

        _confirm_kinds = {
            "run_code": "代码执行",
            "run_shell": "命令执行",
            "save_to_library": "文献入库",
            "move_documents": "文献归类/转正",
        }

        async def before_tool(name: str, arguments: dict[str, Any], step: dict[str, Any]) -> bool:
            kind = _confirm_kinds.get(name)
            if kind is None:
                return True
            decision_key = f"{effective_request_id}:{name}"
            idx = step.get("idx") or 0
            confirm_key = f"{effective_request_id}:{idx}"
            # 请求级决定记忆：仅代码/命令生效（首次询问后同请求内不再打扰）；
            # 存库/归类属低频变更，每次都确认
            gate = get_tool_gate()
            decision = (
                gate.get_run_code_decision(decision_key)
                if name in ("run_code", "run_shell")
                else None
            )
            if decision == "allowed":
                frame = _trace_event(
                    trace,
                    {
                        "phase": "agent",
                        "step": f"confirm:{idx}",
                        "status": "ok",
                        "detail": f"本次请求已允许过{kind}执行，自动放行",
                        "meta": {"idx": idx},
                    },
                    trace_enabled,
                )
                if frame:
                    queue.put_nowait(frame)
                return True
            if decision == "denied":
                frame = _trace_event(
                    trace,
                    {
                        "phase": "agent",
                        "step": f"confirm:{idx}",
                        "status": "failed",
                        "detail": f"此前{kind}执行未获确认，已自动跳过",
                        "meta": {"idx": idx},
                    },
                    trace_enabled,
                )
                if frame:
                    queue.put_nowait(frame)
                return False
            frame = _trace_event(
                trace,
                {
                    "phase": "agent",
                    "step": f"confirm:{idx}",
                    "status": "running",
                    "detail": f"请求执行{kind}，等待你的确认",
                    "meta": {
                        "tool": name,
                        "args_summary": str(step.get("args_summary") or "")[:140],
                        "idx": idx,
                    },
                },
                trace_enabled,
            )
            if frame:
                queue.put_nowait(frame)
            t0 = time.perf_counter()
            waiting_user["flag"] = True
            waiting_user["label"] = f"等待你确认执行{kind}…"
            try:
                allowed = await confirm_service.wait(
                    confirm_key, timeout_s=settings.agent_confirm_timeout_s
                )
            finally:
                waiting_user["flag"] = False
            if name in ("run_code", "run_shell"):
                gate.set_run_code_decision(
                    decision_key, "allowed" if allowed else "denied"
                )
            paused = time.perf_counter() - t0
            pause_tracker["total"] += paused
            frame2 = _trace_event(
                trace,
                {
                    "phase": "agent",
                    "step": f"confirm:{idx}",
                    "status": "ok" if allowed else "failed",
                    "detail": (
                        f"已允许{kind}" if allowed else f"已拒绝{kind}（或超时未响应），跳过该工具"
                    ),
                    "meta": {"idx": idx, "waited_ms": int(paused * 1000)},
                },
                trace_enabled,
            )
            if frame2:
                queue.put_nowait(frame2)
            return allowed

        # 独立 DB 会话给工具层（save_note/run_code 本就自管会话，检索类工具
        # 只读）：循环与流式下发并行，队列桥接步骤事件。
        async with AsyncSessionLocal() as tool_db:
            ctx = ToolContext(
                db=tool_db,
                user_id=current_user.id,
                research_direction=current_user.research_direction,
                document_ids=list(document_ids) if document_ids else None,
                # 产物登记（2A）：把本次 run_code/run_shell 产物挂到会话与请求
                conversation_id=conversation_id,
                request_id=effective_request_id,
                # 工具管理（2026-11-20）：AI 对话式接入工具仅限管理员
                user_role=current_user.role,
                # 白名单边界（2026-12-24 单轨化 v2 补齐）：确保 load_tools 与执行层均受本轮约束
                allowed_tools=set(preset_tools),
                # 技能域白名单（2026-12-25）：通用底层 + 本场景专属域，禁止跨域串味
                allowed_skills=(
                    set(mode_preset.allowed_skills)
                    if mode_preset.allowed_skills
                    else None
                ),
                local_skill_paths=dict(mode_preset.skill_paths),
            )
            # 最终回答实时流式下发（2026-11-15 修复"不是流式 SSE"）：
            # agent_loop 的流式 LLM 每收到一个 token 就推进队列，前端边收边渲染；
            # 这里记录已发出的文本，收尾时只补发后处理新增的尾部（如产物链接）。
            # 容器在 try 之外初始化：断线取消时也要能拿到已流出的内容。
            streamed_parts.clear()

            async def _on_reasoning(delta: str, chars: int) -> None:
                # 思考内容按轮次分段累计（落库不丢）并附带 round 增量流式下发
                now = time.perf_counter()
                cur_round = int(thinking_state.get("round") or 1)
                segs: list[dict[str, Any]] = thinking_state["segments"]
                if not segs or thinking_state["sealed"] or segs[-1]["round"] != cur_round:
                    segs.append({"round": cur_round, "text": "", "t0": now, "ms": 0})
                    thinking_state["sealed"] = False
                if thinking_state["total_chars"] < 60000:
                    room = 60000 - thinking_state["total_chars"]
                    piece = delta[:room]
                    segs[-1]["text"] += piece
                    thinking_state["total_chars"] += len(piece)
                segs[-1]["ms"] = max(1, int((now - segs[-1]["t0"]) * 1000))
                payload = json.dumps(
                    {"delta": delta, "chars": chars, "round": cur_round},
                    ensure_ascii=False,
                )
                queue.put_nowait(f"data: [THINK] {payload}\n\n")

            async def _on_token(token: str) -> None:
                # P0-4 观测：记录首字耗时（此前 Agent 路径 first_token_ms 永远为空）
                if run_info.get("first_token_ms") is None:
                    _t0 = run_info.get("t0")
                    if _t0:
                        run_info["first_token_ms"] = int(
                            (time.perf_counter() - _t0) * 1000
                        )
                streamed_parts.append(token)
                queue.put_nowait(f"data: {json.dumps(token, ensure_ascii=False)}\n\n")

            _agent_coro = run_chat_agent_v2(
                ctx,
                system_prompt=local_system_prompt,
                user_message=_agent_query_with_skill(
                    workflow_query, skill, context_prefix=snapshot_text
                ),
                context_messages=agent_context or None,
                tool_names=preset_tools,
                mode_key=mode_preset.key,
                max_tokens=workflow_max_tokens,
                max_rounds=preset_max_rounds,
                total_budget_s=preset_budget_s,
                total_token_budget=preset_token_budget,
                on_step=on_step,
                on_round=on_round,
                on_notice=on_notice,
                on_prose=on_prose,
                before_tool=before_tool,
                confirm_tools=(
                    {"run_code", "run_shell", "save_to_library", "move_documents"}
                    if confirm_gate
                    else None
                ),
                interactive_tools={"ask_user": ask_user_hook},
                on_token=_on_token,
                on_reasoning=_on_reasoning,
                check_aborted=_make_abort_check(request),
                result_out=partial_result,
            )
            loop_task = asyncio.ensure_future(_agent_coro)
            _last_frame_at = time.perf_counter()
            while True:
                if stop_signal is not None and stop_signal.is_set():
                    stopped = True
                    loop_task.cancel()
                    with contextlib.suppress(
                        asyncio.CancelledError, Exception
                    ):  # noqa: BLE001 —— 停止路径不向外抛
                        await loop_task
                    break
                try:
                    frame = await asyncio.wait_for(queue.get(), timeout=0.25)
                except TimeoutError:
                    if loop_task.done():
                        while not queue.empty():
                            yield queue.get_nowait()
                        break
                    # 长等待心跳（2026-11-18）：模型首字可能要一两分钟，
                    # 每 10s 发一条状态，前端不至于看起来像卡死。
                    idle = time.perf_counter() - _last_frame_at
                    if idle >= 10:
                        if waiting_user["flag"]:
                            heartbeat = waiting_user["label"] or "等待你的操作…"
                        else:
                            heartbeat = f"模型生成中…已等待 {int(idle)}s"
                        yield f"data: [STATUS] {heartbeat}\n\n"
                        _last_frame_at = time.perf_counter()
                    continue
                yield frame
                _last_frame_at = time.perf_counter()
            if not stopped:
                try:
                    result = await loop_task
                except asyncio.CancelledError:
                    stopped = True
                except Exception as exc:  # noqa: BLE001 —— 循环异常按 LLM 失败降级
                    logger.exception("agent loop failed in chat stream")
                    llm_error = str(exc)

        # 交付前自检（回路批次2）：结果在流内亮一行
        self_checked = [
            r for r in (result.tool_results if result else [])
            if r.get("tool") == "run_code"
            and isinstance(r.get("result"), dict)
            and r["result"].get("self_check") == "passed"
        ]
        if self_checked:
            frame = _trace_event(
                trace,
                {
                    "phase": "agent",
                    "step": "self_check",
                    "status": "ok",
                    "detail": "自检通过：产物文件结构完整",
                },
                trace_enabled,
            )
            if frame:
                yield frame

        # 停止/取消时 result 拿不到返回值，回落到循环原地更新的容器：
        # 已完成的工具步骤、结果与引用都能保住，停止说明里不再写"0 步"。
        if result is None:
            result = partial_result

        # 工具轨迹 → 观测时间线（stage=工具名，meta 带参数摘要/结果数）。
        # 不清空既有步骤：自动升级路径在切换前已记入 escalation 行
        agent_steps = result.steps if result else []
        if recorder is not None and agent_steps:
            for step in agent_steps:
                record(
                    recorder.steps,
                    str(step.get("tool") or "unknown"),
                    float(step.get("elapsed_ms") or 0),
                    status=str(step.get("status") or "ok"),
                    round_no=step.get("round"),
                    args=str(step.get("args_summary") or "")[:140],
                    **({"result_count": step["result_count"]} if step.get("result_count") is not None else {}),
                )

        final_text = (result.final_text if result else "") or ""
        streamed_text = "".join(streamed_parts)
        # 断点续跑摘要：停止/断线轮已获得的成果（精读要点、子智能体结论、
        # 已产出文件）存进 meta，下一轮装配时注入模型上下文——重发可接着干。
        progress_summary = build_agent_progress_summary(
            result.tool_results if result else None
        )
        resume_hint = (
            "中断前的进度已存档，重新发送任务可从存档继续，不必从头检索。"
            if progress_summary
            else ""
        )
        client_gone = (
            result is not None and getattr(result, "stopped_reason", None) == "disconnected"
        )
        if client_gone:
            # 断连感知（2026-11-20）：循环自主探测到客户端断开而退出（非生成器
            # 取消）。走与手动停止一致的存档收尾，用户回来重发可从存档继续。
            done_count = sum(1 for s in agent_steps if s.get("status") == "ok")
            final_text = (
                f"检测到连接已断开，任务已自动暂停。本次共执行 {len(agent_steps)} 步工具调用"
                f"（成功 {done_count} 步），已获取的资料已存档。"
            )
            if resume_hint:
                final_text = f"{final_text}{resume_hint}"
            if streamed_text:
                final_text = streamed_text + "\n\n" + final_text
        elif stopped:
            done_count = sum(1 for s in agent_steps if s.get("status") == "ok")
            final_text = (
                f"已按停止键中断。本次共执行 {len(agent_steps)} 步工具调用"
                f"（成功 {done_count} 步），已获取的资料未生成结论。"
            )
            if resume_hint:
                final_text = f"{final_text}{resume_hint}"
            if streamed_text:
                # 中断前已实时显示的部分保留，停止说明接在后面
                final_text = streamed_text + "\n\n" + final_text
        elif not final_text.strip():
            final_text = (
                "智能体本轮未能生成结论"
                + (f"（模型服务异常：{llm_error}）" if llm_error else "")
                + "。已执行的工具步骤见上方时间线，可稍后重试。"
            )
            if progress_summary:
                final_text = f"{final_text}{resume_hint}"
            run_info["error_stage"] = "generation"

        # 声明式后置护栏与结构化交付体检卡（2026-12-04）：
        # 按 mode_preset.post_guards 驱动，消除 if mode == 'enterprise' 硬编码，
        # 同时汇总引用核查、沙箱自愈/熔断与锚点原文映射供前端渲染体检卡与右侧溯源。
        kb_matches: list[dict[str, Any]] = []
        anchor_map: dict[str, dict[str, Any]] = {}
        sandbox_attempts = 0
        sandbox_recovered = False
        sandbox_circuit_broken = False
        sandbox_breaker_reason: str | None = None
        sandbox_error_cats: list[str] = []
        sandbox_history: list[dict[str, Any]] = []
        has_code_comp = False
        has_non_retrieval_evidence = False
        sandbox_passed = False
        sandbox_seen_jobs: set[str] = set()

        for tr in (result.tool_results if result else []):
            tname = tr.get("tool")
            res_obj = tr.get("result")
            if tname == "search_knowledge" and isinstance(res_obj, dict):
                for m in (res_obj.get("matches") or []):
                    if not isinstance(m, dict):
                        continue
                    kb_matches.append(m)
                    raw_anchor = str(m.get("citation_anchor") or "").strip()
                    anchor_key = raw_anchor[1:-1] if raw_anchor.startswith("[") and raw_anchor.endswith("]") else raw_anchor
                    if anchor_key and anchor_key not in anchor_map:
                        anchor_map[anchor_key] = {
                            "doc_title": str(m.get("doc_title") or ""),
                            "document_id": str(m.get("document_id") or ""),
                            "page_num": m.get("page_num"),
                            "version": m.get("version"),
                            "block_type": m.get("block_type") or "text",
                            "content": str(m.get("content") or "")[:1200],
                        }
            elif tname == "read_document" and isinstance(res_obj, dict):
                # 精读锚点纳入证据池（2026-12-10）：企业模式要求模型读原文取证，
                # 引用核查必须认这条路径的锚点，否则必误报「未落地锚点」。
                for cc in (res_obj.get("cited_chunks") or [])[:40]:
                    if not isinstance(cc, dict) or not cc.get("anchor"):
                        continue
                    anchor = str(cc["anchor"])
                    key = (
                        anchor[1:-1]
                        if anchor.startswith("[") and anchor.endswith("]")
                        else anchor
                    )
                    if not key:
                        continue
                    kb_matches.append(
                        {
                            "citation_anchor": anchor,
                            "score": 1.0,
                            "doc_title": str(res_obj.get("title") or ""),
                            "document_id": str(res_obj.get("document_id") or ""),
                            "page_num": cc.get("page"),
                            "block_type": "read",
                            "content": str(cc.get("content") or "")[:1200],
                        }
                    )
                    if key not in anchor_map:
                        anchor_map[key] = {
                            "doc_title": str(res_obj.get("title") or ""),
                            "document_id": str(res_obj.get("document_id") or ""),
                            "page_num": cc.get("page"),
                            "version": None,
                            "block_type": "read",
                            "content": str(cc.get("content") or "")[:1200],
                        }
            elif tname in {"run_code", "run_shell", "job_status"} and isinstance(res_obj, dict):
                if res_obj.get("background") or (
                    tname == "job_status" and res_obj.get("status") != "done"
                ):
                    continue
                job_id = str(res_obj.get("job_id") or "")
                if tname == "job_status" and job_id:
                    if job_id in sandbox_seen_jobs:
                        continue
                    sandbox_seen_jobs.add(job_id)
                sandbox_attempts += 1
                succeeded = tr.get("ok", True) is not False and res_obj.get("exit_code") == 0
                if succeeded:
                    sandbox_passed = True
                    if tname == "run_code":
                        has_code_comp = True
                sc = res_obj.get("self_correction")
                diag = res_obj.get("diagnosis") if isinstance(res_obj.get("diagnosis"), dict) else {}
                step_entry: dict[str, Any] = {
                    "attempt": sandbox_attempts,
                    "tool": tname,
                    "job_id": job_id or None,
                    "exit_code": res_obj.get("exit_code"),
                    "status": "passed" if succeeded else "failed",
                }
                if isinstance(sc, dict):
                    step_entry["status"] = str(sc.get("status") or step_entry["status"])
                    if sc.get("recovered"):
                        sandbox_recovered = True
                    if sc.get("circuit_broken"):
                        sandbox_circuit_broken = True
                        sandbox_breaker_reason = sc.get("breaker_reason") or sandbox_breaker_reason
                    cat = sc.get("error_category") or diag.get("category")
                    if cat:
                        step_entry["error_category"] = str(cat)
                        if str(cat) not in sandbox_error_cats:
                            sandbox_error_cats.append(str(cat))
                if diag.get("stderr_summary"):
                    step_entry["stderr_summary"] = str(diag["stderr_summary"])[:300]
                elif res_obj.get("stderr"):
                    step_entry["stderr_summary"] = str(res_obj["stderr"])[:300]
                if diag.get("repair_hint"):
                    step_entry["repair_hint"] = str(diag["repair_hint"])[:200]
                if res_obj.get("stdout"):
                    step_entry["stdout_preview"] = str(res_obj["stdout"])[:200]
                sandbox_history.append(step_entry)
            elif tname in _NON_RETRIEVAL_EVIDENCE_TOOLS and tr.get("ok", True) is not False:
                # 查文档目录/看图/回查历史成功：合法事实/上下文来源，计为有据
                has_non_retrieval_evidence = True

        delivery_card: dict[str, Any] = {}
        if (
            "citation_guard" in mode_preset.post_guards
            and not client_gone
            and not stopped
            and not run_info.get("error_stage")
            and final_text.strip()
        ):
            from app.services.citation_guard_service import verify_answer_citations

            guard = verify_answer_citations(
                final_text,
                kb_matches,
                strict=True,
                has_code_computation=has_code_comp,
                has_non_retrieval_evidence=has_non_retrieval_evidence,
                skip_forced_abstain=_is_casual_no_retrieval_turn(
                    query,
                    [tr.get("tool") for tr in (result.tool_results if result else [])],
                ),
            )
            final_text = guard.final_answer
            delivery_card["citation"] = guard.to_dict()
            guard_frame = _trace_event(
                trace,
                {
                    "phase": "agent",
                    "step": "citation_guard",
                    "status": "ok" if guard.passed else "warn",
                    "detail": (
                        "引用与合规核查通过"
                        if guard.passed
                        else "；".join(guard.warnings[:3]) or "触发合规核查提示"
                    ),
                },
                trace_enabled,
            )
            if guard_frame:
                yield guard_frame

        if sandbox_attempts > 0:
            delivery_card["sandbox"] = {
                "attempts": sandbox_attempts,
                "passed": sandbox_passed,
                "recovered": sandbox_recovered,
                "repair_steps": sum(
                    1
                    for entry in sandbox_history
                    if entry.get("status") in {"failed", "retryable_error", "circuit_broken"}
                ),
                "circuit_broken": sandbox_circuit_broken,
                "breaker_reason": sandbox_breaker_reason,
                "error_categories": sandbox_error_cats,
                "history": sandbox_history,
            }
        if anchor_map:
            delivery_card["anchors"] = anchor_map
        if delivery_card:
            run_info["delivery_card"] = delivery_card

        # 引用卡：智能体工具结果 → 引用区 + 右侧资料栏（与深度研究同一通路）
        citations = _agent_citations_from_tool_results(
            result.tool_results if result else [], answer_text=final_text
        )
        run_info["context_titles"] = [
            str(c.get("title")) for c in citations[:10] if c.get("title")
        ]
        # 产物闭环（PPT批次1）：run_code 产物 → 下载卡 + 正文追加链接
        artifacts = _agent_artifacts_from_tool_results(
            result.tool_results if result else []
        )
        # 引用编号卫生（第三轮批次1）：回答里的 [n] 超出引用数量时观测标异常
        if citations:
            used = {int(n) for n in _re.findall(r"\[(\d+)\]", final_text)}
            if used and max(used) > len(citations):
                record(
                    recorder.steps if recorder is not None else [],
                    "citation_gate",
                    0,
                    status="degraded",
                    used_max=max(used),
                    available=len(citations),
                )
                logger.warning(
                    "agent citation mismatch user=%s used_max=%d available=%d",
                    current_user.id, max(used), len(citations),
                )
        # 成本观测（批次3）：全循环 LLM token 用量进观测（先可见不设限）
        usage = getattr(result, "usage", None) or {}
        if usage:
            run_info["tokens"] = dict(usage)
        # P0-4 观测：Agent 没有统一上下文列表，按工具结果回算命中数，让 qa_runs
        # 的 chunks/wiki/web 字段不再恒为 0（去重后计数）；context_titles 仍沿用
        # 下方引用卡口径，避免两处格式打架。
        if result is not None:
            _evidence = summarize_agent_tool_results(result.tool_results)
            for _key in ("chunks_count", "wiki_count", "web_papers_count"):
                run_info[_key] = _evidence.get(_key, 0)
        # 上下文徽章（Agent 口径）：按循环实际消息体估算上下文规模；
        # 网关折算 usage 可用时再附本轮累计 token
        _rounds = getattr(result, "rounds_used", None)
        _msg_chars = 0
        try:
            _msg_chars = sum(
                len(json.dumps(m, ensure_ascii=False)) for m in (result.messages or [])
            )
        except Exception:
            _msg_chars = 0
        _ctx_tokens = _msg_chars / 1.6
        _ctx_disp = f"{_ctx_tokens / 1000:.1f}k" if _ctx_tokens >= 1000 else f"{int(_ctx_tokens)}"
        run_info["context_tokens"] = int(_ctx_tokens)
        if _rounds is not None:
            run_info["rounds"] = int(_rounds)
        # 上下文明细：系统提示 / 工具定义 / 历史与检索（按字符/1.6 粗估 token）
        try:
            from app.services.agent_tools import TOOL_REGISTRY as _TOOL_REG

            _visible = set(initial_tool_names) | set(ctx.dynamic_tools)
            _tool_chars = sum(
                len(
                    json.dumps(
                        {
                            "name": _name,
                            "description": _TOOL_REG[_name].description,
                            "parameters": _TOOL_REG[_name].parameters,
                        },
                        ensure_ascii=False,
                    )
                )
                for _name in _visible
                if _name in _TOOL_REG
            )
            _sys_tokens = int(len(local_system_prompt) / 1.6)
            _tool_tokens = int(_tool_chars / 1.6)
            run_info["system_prompt_tokens"] = _sys_tokens
            run_info["tool_schema_tokens"] = _tool_tokens
            # 消息上下文 = 系统提示 + 历史/检索（工具 schema 随请求另发，单独列）
            run_info["history_tokens"] = max(0, int(_ctx_tokens) - _sys_tokens)
        except Exception:
            logger.warning("上下文明细计算失败", exc_info=True)
        if usage:
            _used = (usage.get("prompt_tokens") or 0) + (usage.get("completion_tokens") or 0)
            run_info["context_note"] = (
                f"上下文≈{_ctx_disp} token · 本轮累计 {_used / 1000:.1f}k"
            )
        elif _rounds is not None:
            run_info["context_note"] = f"上下文≈{_ctx_disp} token · {_rounds} 轮"

        # 产物追加为正文链接段（随 token 流下发并落库，历史可回看下载）
        if artifacts:
            lines = ["", "", "**产物下载**"]
            for art in artifacts:
                size_kb = art["size_bytes"] / 1024
                size_text = f"{size_kb:.0f} KB" if size_kb < 1024 else f"{size_kb / 1024:.1f} MB"
                lines.append(
                    f"- [{art['filename']}]({art['url']})（{size_text}）"
                )
            final_text += "\n".join(lines)

        # P0-2 预算提示：强停时告诉用户"可以继续"，避免把截断当成完整答案
        if (
            result is not None
            and result.stopped_reason
            in {"budget_forced", "budget_exceeded", "token_budget_forced"}
        ):
            final_text = final_text.rstrip() + (
                "\n\n（已达到本次任务的时间/用量上限，以上基于已获取的资料作答；"
                "发送「继续」可以接着完成剩余部分。）"
            )

        # P0-4 观测：generate_ms 只记 LLM 耗时（此前等于整段 Agent 墙钟，
        # 导致 pipeline_steps 的 llm_generate 与各工具步骤之和超过 total_ms）。
        _llm_ms = int(getattr(result, "llm_ms", 0) or 0) if result is not None else 0
        run_info["generate_ms"] = (
            _llm_ms if _llm_ms > 0 else int((time.perf_counter() - started) * 1000)
        )
        status = STATUS_STOPPED if (stopped or client_gone) else (
            STATUS_FAILED if run_info.get("error_stage") else STATUS_COMPLETED
        )
        meta = {
            "mode": "agent",
            "trace": trace or [],
            "pipeline_steps": [
                {
                    "stage": str(s.get("tool") or "unknown"),
                    "status": str(s.get("status") or "ok"),
                    "ms": s.get("elapsed_ms"),
                    "meta": {
                        "round": s.get("round"),
                        "args": s.get("args_summary"),
                        "result_count": s.get("result_count"),
                        "preview": str(s.get("result_preview") or "")[:240],
                    },
                }
                for s in agent_steps
            ],
            "stopped_reason": (
                "stopped" if stopped else (result.stopped_reason if result else "error")
            ),
            "total_ms": run_info["generate_ms"],
        }
        if usage:
            meta["tokens"] = dict(usage)
        if result is not None:
            # 批次5 观测三件套：轮数 / 停止原因 / token（循环收走的工具一并留痕）
            meta["rounds_used"] = result.rounds_used
            if result.disabled_tools:
                meta["disabled_tools"] = result.disabled_tools
            # 回合台账（P0-1）：实际执行次数 / 被拒次数 / 触发过的收工具原因。
            # 「继续」时据此告诉模型哪些已经搜过（P2 消费），观测页也可展示。
            if result.turn_state:
                meta["turn_state"] = result.turn_state
        # 正常完成 = 未被停止/未断连且循环产出了最终结论；只有未正常完成的轮才需要存档
        finished_normally = (
            not stopped
            and not client_gone
            and result is not None
            and bool((result.final_text or "").strip())
            and getattr(result, "stopped_reason", None) != "disconnected"
        )
        if progress_summary and not finished_normally:
            # 断点续跑：未正常产出结论（停止/断线/模型失败）但已有成果时的进度存档；
            # 正常完成的轮次结论就在正文里，不存档也不注入。
            meta["progress_summary"] = progress_summary
        _al_trace_id = getattr(result, "trace_id", None) or getattr(
            partial_result, "trace_id", None
        )
        if _al_trace_id:
            meta["agentlens_trace_id"] = _al_trace_id
        if artifacts:
            meta["artifacts"] = artifacts
        if delivery_card:
            meta["delivery_card"] = delivery_card
        persisted_thinking_segments = [
            {
                "round": int(seg["round"]),
                "text": str(seg["text"]).strip(),
                "ms": int(seg.get("ms") or 0),
            }
            for seg in thinking_state["segments"]
            if str(seg.get("text") or "").strip()
        ]
        if persisted_thinking_segments:
            meta["thinking_segments"] = persisted_thinking_segments
            meta["thinking"] = "\n\n".join(s["text"] for s in persisted_thinking_segments)
            meta["thinking_ms"] = sum(s["ms"] for s in persisted_thinking_segments)
        message = await _persist_agent_message(
            conversation_id=conversation_id,
            text=final_text,
            request_id=effective_request_id,
            meta=meta,
            citations=citations,
        )
        # 会话收尾：记忆卡有更新则合并进跨会话画像（幂等、失败静默）
        try:
            await maybe_merge_profile(current_user.id, conversation_id)
        except Exception:
            logger.warning("对话画像合并钩子失败", exc_info=True)
        # 先落库再下发最终答案：用户中途离开页面时消息不会丢，重进历史可回看
        # （此前先 yield 后落库，客户端断开会让整段结果消失——用户实测 PPT 场景）。
        # 流式已在循环中实时下发；这里只补发后处理新增的尾部（如产物下载链接）。
        # 非流式路径（未产生 token）保留原分片下发，兼容降级场景。
        if streamed_text:
            if final_text.startswith(streamed_text):
                tail = final_text[len(streamed_text):]
                if tail:
                    yield f"data: {json.dumps(tail, ensure_ascii=False)}\n\n"
            else:
                # 撞轮数上限等场景（2026-12-11 修复）：强制总结轮走非流式生成，
                # 产出与已流式正文不连续的全新 final_text——此前两个分支都不覆盖，
                # 最终结论被静默吞掉（已落库但 SSE 不下发，前端表现为"卡住没结论"）。
                # 这里整段补发；前面已有流式正文时前置换行分隔。
                payload = f"\n\n{final_text}" if streamed_text else final_text
                for i in range(0, len(payload), 24):
                    yield f"data: {json.dumps(payload[i:i + 24], ensure_ascii=False)}\n\n"
        else:
            for i in range(0, len(final_text), 24):
                yield f"data: {json.dumps(final_text[i:i + 24], ensure_ascii=False)}\n\n"
        if citations:
            yield f"data: [CITATIONS] {json.dumps(citations, ensure_ascii=False)}\n\n"
        if artifacts:
            yield f"data: [ARTIFACTS] {json.dumps(artifacts, ensure_ascii=False)}\n\n"
        yield (
            "data: [MSG_ID] "
            f"{json.dumps({'message_id': str(message.id)}, ensure_ascii=False)}\n\n"
        )
        if recorder is not None and recorder.collect():
            yield "data: [STEPS] " + json.dumps(
                {
                    "total_ms": int((time.perf_counter() - started) * 1000),
                    "steps": recorder.collect(),
                },
                ensure_ascii=False,
            ) + "\n\n"
        run_payload = await _complete_despite_cancellation(
            _finalize_qa_run(run_info, status)
        )
        # AgentLens 执行轨迹 id（新增字段，向后兼容）：前端据此显示「执行轨迹」抽屉；
        # 快速问答/工作流路径无 trace，不带此字段
        if _al_trace_id:
            run_payload["agentlens_trace_id"] = _al_trace_id
        yield f"data: [RUN] {json.dumps(run_payload, ensure_ascii=False)}\n\n"
        yield "data: [DONE]\n\n"
    except asyncio.CancelledError:
        # 断连/停止：已完成的轨迹同步进时间线后传播取消
        if loop_task is not None and not loop_task.done():
            loop_task.cancel()
        # 断线兜底：正常收尾不会执行，这里把已流出的正文、工具步骤与引用补落库，
        # 并把观测标成停止；用 _complete_despite_cancellation 保证取消后仍能写完。
        try:
            await _complete_despite_cancellation(
                _persist_aborted_agent_turn(
                    conversation_id=conversation_id,
                    request_id=effective_request_id,
                    text="".join(streamed_parts),
                    steps=partial_result.steps,
                    citations=_agent_citations_from_tool_results(
                        partial_result.tool_results
                    ),
                    trace=trace,
                    started=started,
                    run_info=run_info,
                    recorder=recorder,
                    tool_results=partial_result.tool_results,
                )
            )
        except asyncio.CancelledError:
            pass  # 落库已完成，继续走下面的 raise 传播取消
        except Exception:  # noqa: BLE001 —— 兜底落库失败不能掩盖取消
            logger.warning("断线兜底落库失败", exc_info=True)
        raise
    finally:
        if loop_task is not None and not loop_task.done():
            loop_task.cancel()
        # 展开过的工具写回会话缓存：下一条消息直接可见，不必重新 load_tools
        if ctx is not None and ctx.dynamic_tools:
            try:
                await tool_cache_service.add_loaded(
                    current_user.id, conversation_id, ctx.dynamic_tools
                )
            except Exception:
                logger.warning("工具加载缓存写入失败", exc_info=True)
