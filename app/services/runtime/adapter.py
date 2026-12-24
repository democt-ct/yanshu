"""研枢（Yanshu）业务工具/LLM 与 Runtime v2 微内核之间的适配层。"""

from __future__ import annotations

import inspect
import json
import time
import uuid
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from app.config import get_settings
from app.services.agent_tools import ToolContext, execute_tool, to_openai_tools
from app.services.agentlens_observability import (
    build_runtime_hook_observer,
    record_hook_span,
    tool_span,
    trace_scope,
)
from app.services.runtime.builtin_hooks import (
    AgentLensHook,
    ApprovalHook,
    ContextOffloadHook,
    SecurityPolicyHook,
    TurnBudgetConfig,
    TurnBudgetHook,
)
from app.services.runtime.hooks import RuntimeHook
from app.services.runtime.loop import run_agent
from app.services.runtime.postgres_store import PostgresCheckpointStore
from app.services.runtime.resume import submit_approval_and_resume
from app.services.runtime.scenario import build_scenario_pack
from app.services.runtime.store import CheckpointStore
from app.services.runtime.tool_utils import (
    AgentLoopResult,
    _args_summary,
    _clip_text,
    _result_count,
    _result_preview,
    _tool_message_content,
    chat_complete,
    chat_stream,
)
from app.services.runtime.types import (
    EventSink,
    HookDecision,
    LLMCaller,
    LLMResponse,
    RunState,
    RuntimeEvent,
    ToolCallItem,
    ToolExecutor,
    ToolResultItem,
)
from app.services.tool_render import build_tool_render

TokenCallback = Callable[[str], Awaitable[None]]
ReasoningCallback = Callable[[str, int], Awaitable[None]]
InteractiveToolHandler = Callable[[dict[str, Any], dict[str, Any]], Awaitable[dict[str, Any]]]


def build_yanshu_tool_schemas(tool_names: Sequence[str]) -> list[dict[str, Any]]:
    """按给定工具名顺序过滤 OpenAI function-calling schema（运行内保持静态稳态）。"""
    by_name = {
        spec["function"]["name"]: spec
        for spec in to_openai_tools()
        if isinstance(spec, dict) and isinstance(spec.get("function"), dict)
    }
    return [by_name[name] for name in tool_names if name in by_name]


def _parse_tool_calls(raw_calls: Any) -> list[ToolCallItem]:
    items: list[ToolCallItem] = []
    if not isinstance(raw_calls, list):
        return items
    for raw in raw_calls:
        if not isinstance(raw, dict):
            continue
        fn = raw.get("function") if isinstance(raw.get("function"), dict) else {}
        raw_args = fn.get("arguments")
        if isinstance(raw_args, dict):
            parsed_args = dict(raw_args)
            raw_str: str | None = json.dumps(raw_args, ensure_ascii=False)
        elif isinstance(raw_args, str):
            raw_str = raw_args
            try:
                loaded = json.loads(raw_args)
                parsed_args = loaded if isinstance(loaded, dict) else {}
            except json.JSONDecodeError:
                parsed_args = {}
        else:
            parsed_args = {}
            raw_str = None
        items.append(
            ToolCallItem(
                call_id=str(raw.get("id") or uuid.uuid4().hex),
                name=str(fn.get("name") or ""),
                arguments=parsed_args,
                raw_arguments=raw_str,
            )
        )
    return items


async def _emit_runtime_event(
    on_event: EventSink | None,
    event: RuntimeEvent,
) -> None:
    if on_event is None:
        return
    res = on_event(event)
    if inspect.isawaitable(res):
        await res


def build_yanshu_llm_caller(
    *,
    tool_schemas: list[dict[str, Any]],
    max_tokens: int = 8192,
    temperature: float = 0.3,
    on_token: TokenCallback | None = None,
    on_reasoning: ReasoningCallback | None = None,
    on_event: EventSink | None = None,
    state_ref: RunState | None = None,
    stream: bool = False,
) -> LLMCaller:
    """将研枢 chat_complete / chat_stream 适配为 Runtime v2 的 LLMCaller。"""
    use_stream = stream or on_token is not None or on_reasoning is not None

    async def _call(
        messages: list[dict[str, Any]], tools_enabled: bool
    ) -> LLMResponse:
        usage_sink: dict[str, int] = {"prompt_tokens": 0, "completion_tokens": 0}
        tools_arg = tool_schemas if (tools_enabled and tool_schemas) else None
        if use_stream:

            async def _token_cb(delta: str) -> None:
                if on_event is not None:
                    await _emit_runtime_event(
                        on_event,
                        RuntimeEvent(
                            type="llm_token",
                            data={"delta": delta},
                            run_id=state_ref.run_id if state_ref else "",
                            step_seq=state_ref.step_seq if state_ref else 0,
                            round_index=state_ref.round_index if state_ref else 0,
                        ),
                    )
                if on_token is not None:
                    await on_token(delta)

            async def _reasoning_cb(delta: str, chars: int) -> None:
                if on_event is not None:
                    await _emit_runtime_event(
                        on_event,
                        RuntimeEvent(
                            type="llm_reasoning",
                            data={"delta": delta, "chars": chars},
                            run_id=state_ref.run_id if state_ref else "",
                            step_seq=state_ref.step_seq if state_ref else 0,
                            round_index=state_ref.round_index if state_ref else 0,
                        ),
                    )
                if on_reasoning is not None:
                    await on_reasoning(delta, chars)

            raw_msg = await chat_stream(
                messages,
                tools=tools_arg,
                max_tokens=max_tokens,
                temperature=temperature,
                usage_sink=usage_sink,
                on_token=_token_cb,
                on_reasoning=_reasoning_cb,
            )
        else:
            raw_msg = await chat_complete(
                messages,
                tools=tools_arg,
                max_tokens=max_tokens,
                temperature=temperature,
                usage_sink=usage_sink,
            )
        return LLMResponse(
            content=str(raw_msg.get("content") or ""),
            tool_calls=_parse_tool_calls(raw_msg.get("tool_calls")),
            usage=usage_sink,
            reasoning_content=raw_msg.get("reasoning_content"),
            raw=raw_msg,
        )

    return _call


def build_yanshu_tool_executor(
    ctx: ToolContext,
    *,
    interactive_tools: dict[str, InteractiveToolHandler] | None = None,
    step_by_call_id: dict[str, dict[str, Any]] | None = None,
    raw_results_by_call_id: dict[str, dict[str, Any]] | None = None,
) -> ToolExecutor:
    """将研枢 execute_tool / 交互工具适配为 Runtime v2 的 ToolExecutor。"""

    async def _exec(call: ToolCallItem) -> ToolResultItem:
        async with tool_span(call.name, call.arguments) as span_rec:
            if interactive_tools and call.name in interactive_tools:
                step = (step_by_call_id or {}).get(call.call_id) or {
                    "tool": call.name,
                    "args_summary": _args_summary(call.arguments),
                }
                raw = await interactive_tools[call.name](dict(call.arguments), step)
            else:
                raw = await execute_tool(call.name, call.arguments, ctx)
            if span_rec is not None:
                span_rec.finish(raw)

        if raw_results_by_call_id is not None:
            raw_results_by_call_id[call.call_id] = dict(raw)
        ok = bool(raw.get("ok"))
        payload = raw.get("result") if ok else raw
        msg_payload = (
            payload if ok else {"error": raw.get("error") or "tool execution failed"}
        )
        content = _tool_message_content(msg_payload)
        result_count = (
            _result_count(call.name, payload)
            if ok and isinstance(payload, dict)
            else None
        )
        error = None if ok else str(raw.get("error") or "tool execution failed")
        return ToolResultItem(
            call_id=call.call_id,
            name=call.name,
            ok=ok,
            content=content,
            payload=payload,
            result_count=result_count,
            error=error,
        )

    return _exec


def build_yanshu_runtime_hooks(
    *,
    tool_names: Sequence[str],
    total_budget_s: float | None = None,
    token_budget: int | None = None,
    approval_tools: Iterable[str] | None = None,
    observer: Any = None,
) -> list[RuntimeHook]:
    """按研枢配置装配 Runtime v2 无状态 Hook 链。"""
    settings = get_settings()
    budget_s = (
        float(total_budget_s)
        if total_budget_s is not None
        else float(settings.agent_total_budget_s)
    )
    deadline_s = budget_s if budget_s > 0 else float("inf")
    reserve_s = float(settings.agent_summary_reserve_s)
    force_remaining = (
        min(reserve_s, max(10.0, deadline_s * 0.35))
        if deadline_s != float("inf")
        else reserve_s
    )
    token_cap = (
        int(token_budget)
        if token_budget is not None
        else int(settings.agent_total_token_budget)
    )
    budget_cfg = TurnBudgetConfig(
        deadline_s=deadline_s,
        force_answer_remaining_s=force_remaining,
        token_cap=max(0, token_cap),
        search_pool=int(settings.agent_search_pool),
        per_tool_limits={"search_knowledge": 5, "fetch_web_page": 24},
        no_progress_limit=int(settings.agent_no_progress_limit),
    )
    approval_set = (
        frozenset(approval_tools)
        if approval_tools is not None
        else frozenset({"run_code", "run_shell", "ask_user"})
    )
    return [
        SecurityPolicyHook(allowed_tools=frozenset(tool_names)),
        TurnBudgetHook(config=budget_cfg),
        ApprovalHook(approval_tools=approval_set),
        ContextOffloadHook(),
        AgentLensHook(observer=observer),
    ]


@dataclass(slots=True, kw_only=True)
class _AbortCheckHook(RuntimeHook):
    """客户端断连探测 Hook（优先级 5）。"""

    check_aborted: Callable[[], Awaitable[bool]]
    name: str = "abort_check"
    priority: int = 5

    async def before_llm(self, state: RunState) -> HookDecision:
        if await self.check_aborted():
            return HookDecision.stop("disconnected")
        return HookDecision.allow()

    async def before_tool(self, state: RunState, call: ToolCallItem) -> HookDecision:
        if await self.check_aborted():
            return HookDecision.stop("disconnected")
        return HookDecision.allow()


@dataclass(slots=True, kw_only=True)
class _ChatConfirmBridgeHook(RuntimeHook):
    """将聊天流式交互的 before_tool 确认弹窗桥接进 Runtime v2 Hook（优先级 30）。"""

    confirm_tools: frozenset[str]
    before_tool_cb: Callable[[str, dict[str, Any], dict[str, Any]], Awaitable[bool]]
    step_by_call_id: dict[str, dict[str, Any]]
    steps_sink: list[dict[str, Any]]
    name: str = "chat_confirm_bridge"
    priority: int = 30

    async def before_tool(self, state: RunState, call: ToolCallItem) -> HookDecision:
        if call.name not in self.confirm_tools:
            return HookDecision.allow()
        step = self.step_by_call_id.get(call.call_id)
        if step is None:
            step = {
                "idx": len(self.steps_sink) + 1,
                "round": state.round_index,
                "tool": call.name,
                "status": "running",
                "started_at": int(time.time() * 1000),
                "args_summary": _args_summary(call.arguments),
            }
            self.step_by_call_id[call.call_id] = step
            self.steps_sink.append(step)

        allowed = await self.before_tool_cb(call.name, dict(call.arguments), step)
        if allowed:
            return HookDecision.allow()
        return HookDecision.reject(
            f"用户取消或拒绝执行 {call.name}，不要再次尝试该操作；"
            "请改用其他方法或基于已有信息作答。"
        )


def _make_step_collector(
    steps: list[dict[str, Any]],
    downstream: EventSink | None = None,
) -> EventSink:
    async def _on_event(event: RuntimeEvent) -> None:
        if event.type in {"tool_result", "tool_rejected"}:
            steps.append(
                {
                    "round": event.round_index,
                    "call_id": event.data.get("call_id"),
                    "tool": event.data.get("name"),
                    "ok": bool(event.data.get("ok", False)),
                    **(
                        {"rejected": True, "reason": event.data.get("reason")}
                        if event.type == "tool_rejected"
                        else {}
                    ),
                }
            )
        await _emit_runtime_event(downstream, event)

    return _on_event


async def run_agent_v2(
    ctx: ToolContext,
    *,
    system_prompt: str,
    user_message: str,
    tool_names: Sequence[str],
    mode_key: str = "agent",
    max_rounds: int | None = None,
    total_budget_s: float | None = None,
    approval_tools: Iterable[str] | None = None,
    store: CheckpointStore | None = None,
    run_id: str | None = None,
    on_token: TokenCallback | None = None,
    on_reasoning: ReasoningCallback | None = None,
    on_event: EventSink | None = None,
    stream: bool = False,
) -> tuple[RunState, list[dict[str, Any]]]:
    """使用 Runtime v2 微内核执行一次研枢 Agent 任务并返回 (RunState, steps)。"""
    settings = get_settings()
    effective_rounds = (
        int(max_rounds) if max_rounds is not None else int(settings.agent_max_rounds)
    )
    initial_messages: list[dict[str, Any]] = []
    if system_prompt:
        initial_messages.append({"role": "system", "content": system_prompt})
    initial_messages.append({"role": "user", "content": user_message})

    pack = build_scenario_pack(mode_key)
    state = RunState(
        run_id=run_id or str(uuid.uuid4()),
        user_id=str(ctx.user_id),
        conversation_id=str(ctx.conversation_id) if ctx.conversation_id else None,
        mode_key=mode_key,
        scenario_id=pack.key,
        manifest_hash=pack.manifest_hash,
        messages=initial_messages,
    )
    steps: list[dict[str, Any]] = []
    hook_summary: dict[str, int] = {}
    base_sink = _make_step_collector(steps, on_event)

    async def combined_sink(event: RuntimeEvent) -> None:
        if event.type == "tool_rejected":
            hook_summary["reject"] = int(hook_summary.get("reject", 0)) + 1
            record_hook_span(
                f"tool_reject:{event.data.get('name', 'tool')}",
                stage="before_tool",
                action="reject",
                detail=dict(event.data),
                status="ERROR",
            )
        elif event.type == "paused":
            hook_summary["pause"] = int(hook_summary.get("pause", 0)) + 1
            record_hook_span(
                "approval:pause",
                stage="before_tool",
                action="pause",
                detail=dict(event.data),
            )
        await base_sink(event)

    tool_schemas = build_yanshu_tool_schemas(tool_names)
    llm_caller = build_yanshu_llm_caller(
        tool_schemas=tool_schemas,
        on_token=on_token,
        on_reasoning=on_reasoning,
        on_event=on_event,
        state_ref=state,
        stream=stream,
    )
    executor = build_yanshu_tool_executor(ctx)
    hooks = build_yanshu_runtime_hooks(
        tool_names=tool_names,
        total_budget_s=total_budget_s,
        approval_tools=approval_tools,
        observer=build_runtime_hook_observer(hook_summary),
    )
    checkpoint_store = store or PostgresCheckpointStore()
    with trace_scope(
        user_query=user_message,
        session_id=str(ctx.conversation_id) if ctx.conversation_id else None,
        scenario_id=pack.key,
        scenario_version=pack.manifest_hash,
    ) as al_scope:
        try:
            final_state = await run_agent(
                state,
                llm=llm_caller,
                tool_executor=executor,
                store=checkpoint_store,
                hooks=hooks,
                on_event=combined_sink,
                max_rounds=effective_rounds,
            )
        finally:
            al_scope.set_hook_summary(hook_summary)
    return final_state, steps


async def approve_and_resume_agent_v2(
    ctx: ToolContext,
    *,
    run_id: str,
    call_id: str,
    decision: str,
    reason: str | None = None,
    tool_names: Sequence[str],
    max_rounds: int | None = None,
    total_budget_s: float | None = None,
    approval_tools: Iterable[str] | None = None,
    store: CheckpointStore | None = None,
    on_token: TokenCallback | None = None,
    on_reasoning: ReasoningCallback | None = None,
    on_event: EventSink | None = None,
    stream: bool = False,
) -> tuple[RunState, list[dict[str, Any]]]:
    """回注人工审批决定并在 Runtime v2 上断点续跑指定 run_id。"""
    settings = get_settings()
    effective_rounds = (
        int(max_rounds) if max_rounds is not None else int(settings.agent_max_rounds)
    )
    steps: list[dict[str, Any]] = []
    combined_sink = _make_step_collector(steps, on_event)
    tool_schemas = build_yanshu_tool_schemas(tool_names)
    llm_caller = build_yanshu_llm_caller(
        tool_schemas=tool_schemas,
        on_token=on_token,
        on_reasoning=on_reasoning,
        on_event=on_event,
        stream=stream,
    )
    executor = build_yanshu_tool_executor(ctx)
    hooks = build_yanshu_runtime_hooks(
        tool_names=tool_names,
        total_budget_s=total_budget_s,
        approval_tools=approval_tools,
    )
    checkpoint_store = store or PostgresCheckpointStore()
    resumed_state = await submit_approval_and_resume(
        run_id,
        user_id=str(ctx.user_id),
        call_id=call_id,
        decision=decision,
        reason=reason,
        store=checkpoint_store,
        llm=llm_caller,
        tool_executor=executor,
        hooks=hooks,
        on_event=combined_sink,
        max_rounds=effective_rounds,
    )
    return resumed_state, steps


async def run_chat_agent_v2(
    ctx: ToolContext,
    *,
    system_prompt: str,
    user_message: str,
    tool_names: Sequence[str],
    mode_key: str = "agent",
    context_messages: Sequence[dict[str, Any]] | None = None,
    max_tokens: int = 8192,
    max_rounds: int | None = None,
    total_budget_s: float | None = None,
    total_token_budget: int | None = None,
    on_step: Callable[[list[dict[str, Any]]], Awaitable[None]] | None = None,
    on_round: Callable[[int], Awaitable[None]] | None = None,
    on_notice: Callable[[str], Awaitable[None]] | None = None,
    on_prose: Callable[[str], Awaitable[None]] | None = None,
    on_token: TokenCallback | None = None,
    on_reasoning: ReasoningCallback | None = None,
    before_tool: Callable[[str, dict[str, Any], dict[str, Any]], Awaitable[bool]] | None = None,
    confirm_tools: Iterable[str] | None = None,
    interactive_tools: dict[str, InteractiveToolHandler] | None = None,
    check_aborted: Callable[[], Awaitable[bool]] | None = None,
    result_out: AgentLoopResult | None = None,
    store: CheckpointStore | None = None,
    run_id: str | None = None,
    on_event: EventSink | None = None,
) -> AgentLoopResult:
    """聊天页 SSE 流式入口专用的 Runtime v2 适配编排器（返回兼容的 AgentLoopResult）。"""
    settings = get_settings()
    effective_rounds = (
        int(max_rounds) if max_rounds is not None else int(settings.agent_max_rounds)
    )
    initial_messages: list[dict[str, Any]] = []
    if system_prompt:
        initial_messages.append({"role": "system", "content": system_prompt})
    if context_messages:
        for msg in context_messages:
            if isinstance(msg, dict) and msg.get("role"):
                initial_messages.append(dict(msg))
    initial_messages.append({"role": "user", "content": user_message})

    pack = build_scenario_pack(mode_key)
    state = RunState(
        run_id=run_id or str(uuid.uuid4()),
        user_id=str(ctx.user_id),
        conversation_id=str(ctx.conversation_id) if ctx.conversation_id else None,
        mode_key=mode_key,
        scenario_id=pack.key,
        manifest_hash=pack.manifest_hash,
        messages=initial_messages,
    )
    result_sink = (
        result_out if result_out is not None else AgentLoopResult(final_text="")
    )
    step_by_call_id: dict[str, dict[str, Any]] = {}
    raw_results_by_call_id: dict[str, dict[str, Any]] = {}
    t0_by_call_id: dict[str, float] = {}

    def _format_raw_json(value: Any, limit: int) -> str:
        if value is None:
            return ""
        if isinstance(value, str):
            text = value
        else:
            try:
                text = json.dumps(value, ensure_ascii=False, indent=2, default=str)
            except (TypeError, ValueError):
                text = str(value)
        if len(text) > limit:
            return text[:limit] + "\n…（已截断）"
        return text

    def _ensure_step(call_id: str, name: str, round_idx: int, args: dict[str, Any]) -> dict[str, Any]:
        step_key = call_id or f"call-{len(result_sink.steps) + 1}"
        step = step_by_call_id.get(step_key)
        if step is None:
            step = {
                "call_id": step_key,
                "idx": len(result_sink.steps) + 1,
                "round": round_idx,
                "tool": name,
                "status": "running",
                "started_at": int(time.time() * 1000),
                "args_summary": _args_summary(args),
                "raw_args": _format_raw_json(args, 4000) if args else "",
            }
            step_by_call_id[step_key] = step
            result_sink.steps.append(step)
        return step

    async def _chat_event_sink(event: RuntimeEvent) -> None:
        if event.type == "round_start" and on_round is not None:
            await on_round(event.round_index)
        elif (
            event.type == "llm_response"
            and on_prose is not None
            and int(event.data.get("tool_calls") or 0) > 0
            and str(event.data.get("content") or "").strip()
        ):
            await on_prose(str(event.data["content"]).strip())
        elif event.type == "tool_start":
            call_id = str(event.data.get("call_id") or "")
            name = str(event.data.get("name") or "")
            args = event.data.get("arguments")
            _ensure_step(
                call_id,
                name,
                event.round_index,
                args if isinstance(args, dict) else {},
            )
            t0_by_call_id[call_id] = time.perf_counter()
            if on_step is not None:
                await on_step(result_sink.steps)
        elif event.type == "tool_result":
            call_id = str(event.data.get("call_id") or "")
            name = str(event.data.get("name") or "")
            ok = bool(event.data.get("ok", False))
            step = _ensure_step(call_id, name, event.round_index, {})
            t0 = t0_by_call_id.get(call_id)
            elapsed_ms = int((time.perf_counter() - t0) * 1000) if t0 is not None else 0
            raw_outcome = raw_results_by_call_id.get(call_id) or {"tool": name, "ok": ok}
            payload = raw_outcome.get("result") if ok else raw_outcome
            result_count = (
                _result_count(name, payload)
                if ok and isinstance(payload, dict)
                else None
            )
            step.update(
                {
                    "status": "ok" if ok else "failed",
                    "ok": ok,
                    "elapsed_ms": elapsed_ms,
                    "result_count": result_count,
                    "result_preview": _result_preview(
                        name,
                        payload if ok else {"error": raw_outcome.get("error") or ""},
                    ),
                    "raw_output": _format_raw_json(
                        payload if ok else {"ok": False, "error": raw_outcome.get("error") or ""},
                        8000,
                    ),
                }
            )
            if isinstance(payload, dict):
                render = build_tool_render(name, payload)
                if render is not None:
                    step["render"] = render
            result_sink.tool_results.append(raw_outcome)
            if on_step is not None:
                await on_step(result_sink.steps)
            notice = event.data.get("user_notice")
            if notice and on_notice is not None:
                await on_notice(str(notice))
        elif event.type == "tool_rejected":
            call_id = str(event.data.get("call_id") or "")
            name = str(event.data.get("name") or "")
            reason = str(event.data.get("reason") or "rejected")
            step = _ensure_step(call_id, name, event.round_index, {})
            step.update(
                {
                    "status": "failed",
                    "ok": False,
                    "elapsed_ms": 0,
                    "result_preview": _clip_text(f"未执行：{reason}", 400),
                    "raw_output": _format_raw_json({"ok": False, "rejected": True, "reason": reason}, 2000),
                }
            )
            if on_step is not None:
                await on_step(result_sink.steps)
            notice = event.data.get("user_notice")
            if notice and on_notice is not None:
                await on_notice(str(notice))
            chat_hook_summary["reject"] = int(chat_hook_summary.get("reject", 0)) + 1
            record_hook_span(
                f"tool_reject:{name}",
                stage="before_tool",
                action="reject",
                detail={"tool": name, "reason": reason},
                status="ERROR",
            )
        elif event.type == "paused":
            chat_hook_summary["pause"] = int(chat_hook_summary.get("pause", 0)) + 1
            record_hook_span(
                "approval:pause",
                stage="before_tool",
                action="pause",
                detail=dict(event.data),
            )

        await _emit_runtime_event(on_event, event)

    chat_hook_summary: dict[str, int] = {}
    tool_schemas = build_yanshu_tool_schemas(tool_names)
    llm_caller = build_yanshu_llm_caller(
        tool_schemas=tool_schemas,
        max_tokens=max_tokens,
        on_token=on_token,
        on_reasoning=on_reasoning,
        on_event=on_event,
        state_ref=state,
        stream=True,
    )
    executor = build_yanshu_tool_executor(
        ctx,
        interactive_tools=interactive_tools,
        step_by_call_id=step_by_call_id,
        raw_results_by_call_id=raw_results_by_call_id,
    )

    confirm_set = frozenset(confirm_tools) if confirm_tools else frozenset()
    hooks: list[RuntimeHook] = []
    if check_aborted is not None:
        hooks.append(_AbortCheckHook(check_aborted=check_aborted))
    base_hooks = build_yanshu_runtime_hooks(
        tool_names=tool_names,
        total_budget_s=total_budget_s,
        token_budget=total_token_budget,
        approval_tools=confirm_set if (before_tool is None and confirm_set) else (),
        observer=build_runtime_hook_observer(chat_hook_summary),
    )
    for h in base_hooks:
        if isinstance(h, ApprovalHook) and before_tool is not None and confirm_set:
            hooks.append(
                _ChatConfirmBridgeHook(
                    confirm_tools=confirm_set,
                    before_tool_cb=before_tool,
                    step_by_call_id=step_by_call_id,
                    steps_sink=result_sink.steps,
                )
            )
        else:
            hooks.append(h)

    checkpoint_store = store or PostgresCheckpointStore()
    with trace_scope(
        user_query=user_message,
        session_id=str(ctx.conversation_id) if ctx.conversation_id else None,
        result_out=result_sink,
        scenario_id=pack.key,
        scenario_version=pack.manifest_hash,
    ) as al_scope:
        try:
            final_state = await run_agent(
                state,
                llm=llm_caller,
                tool_executor=executor,
                store=checkpoint_store,
                hooks=hooks,
                on_event=_chat_event_sink,
                max_rounds=effective_rounds,
            )
        finally:
            al_scope.set_hook_summary(chat_hook_summary)
        result_sink.final_text = final_state.final_answer
        al_scope.finish(result_sink)
    result_sink.stopped_reason = final_state.stopped_reason or "final_answer"
    result_sink.rounds_used = final_state.round_index
    result_sink.messages = list(final_state.messages)
    result_sink.usage = {
        "prompt_tokens": int(final_state.usage_totals.get("prompt_tokens", 0)),
        "completion_tokens": int(final_state.usage_totals.get("completion_tokens", 0)),
    }
    result_sink.llm_ms = int(final_state.elapsed_s * 1000)
    tb_bucket = final_state.hook_state.get("turn_budget") or {}
    result_sink.disabled_tools = list(tb_bucket.get("disabled") or [])
    result_sink.turn_state = {
        **tb_bucket,
        "runtime": "v2",
        "run_id": final_state.run_id,
    }
    if str(final_state.status) == "FAILED":
        result_sink.llm_error = final_state.stopped_reason
    return result_sink
