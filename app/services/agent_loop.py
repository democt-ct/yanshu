"""通用 agent 循环引擎：模型决定调用什么工具，本模块负责安全与刹车。

设计目标：与具体业务无关，research agent、主聊天等场景共用。
循环每轮把工具清单与历史结果交给模型；模型要么发起 tool_calls（执行后
回喂），要么输出最终文本（循环结束）。

失败处理矩阵（每类失败都有明确策略，不允许异常裸穿循环）：
- LLM 网络/超时/429/5xx：单次调用内重试 1 次；重试用尽 → 抛 AgentLLMError，
  由调用方决定降级（已有证据则降级产出）或失败；
- 响应既无 content 又无 tool_calls：视为坏响应，同样计入 AgentLLMError；
- 工具调用失败：execute_tool 折叠为 {"error": ...} 回喂模型，模型可自行
  改道；连续 2 轮全部工具失败 → 注入 system 指引要求停止重试；
- 模型编造不存在的工具/坏 JSON 参数：execute_tool 返回结构化错误，同上回喂；
- 时间预算见底 / Token 总量耗尽 / 同参数重复调用（循环检测）：收走工具只许
  作答；安全轮数天花板（防实现 bug 的兜底，非业务限制）兜住极端情况；
- 预算用尽时总结轮也无法进行：final_text 为空，stopped_reason 如实记录。
"""

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from typing import Any

import httpx

from app.config import get_settings
from app.database import AsyncSessionLocal
from app.services.agent_tools import TOOL_REGISTRY, ToolContext, execute_tool
from app.services.agent_turn_state import EvidenceDelta, TurnBudget, TurnState
from app.services.agentlens_observability import (
    llm_span as _agentlens_llm_span,
)
from app.services.agentlens_observability import (
    tool_span as _agentlens_tool_span,
)
from app.services.agentlens_observability import (
    trace_scope as _agentlens_trace_scope,
)
from app.services.sandbox_self_correction import SandboxSelfCorrectionGuard
from app.services.tool_render import build_tool_render, source_status_note

logger = logging.getLogger(__name__)

LLM_TIMEOUT_S = 180.0
# 总结轮只给一次机会且受总预算约束：超时即降级出结果，绝不无限重试。
# （用户体验硬规则：总等待时间必须有明确上界，超过 5 分钟的结果没有价值。）
SUMMARY_TIMEOUT_S = 60.0
# 预算见底阈值：剩余时间 ≤ 此值即收走工具只许作答。75s（模块 C 实测
# 校准）：推理型模型无工具作答一轮需要 30-60s+，60s 阈值下作答/总结轮屡次
# ReadTimeout（自动升级路径 3/3 复现）。
BUDGET_FORCED_REMAINING_S = 75.0
LLM_RETRY_BACKOFF_S = 1.5
RETRYABLE_STATUS = {429, 500, 502, 503, 504, 529}
# 回喂模型的单条工具结果上限：超限降级为预览并显式告知，绝不无提示腰斩
# （模型必须知道证据被截断了，否则会把半篇论文当完整证据）。
TOOL_MESSAGE_MAX_CHARS = 12000
# 循环检测（批次5）：同工具+同参数在最近 LOOP_WINDOW 步内出现 ≥ LOOP_THRESHOLD
# 次 → 本次调用直接拒绝执行、收走该工具并提示换策略（批次5 的方向）。
LOOP_WINDOW = 6
LOOP_THRESHOLD = 3
# 单工具总量上限（2026-11-15 用户反馈）：本地知识库检索整个任务最多 5 次，
# 超出后结构化拒绝——生成类任务（思维导图/PPT/综述）不该逐分支反复搜本地库。
# 同域名抓取上限（2026-11-20）：fetch_web_page 对同一域名最多抓 N 次——
# 同参检测管不住不同 URL，实测模型会连续抓 10+ 个同站页面（解析全部失败）。
FETCH_DOMAIN_LIMIT = 3
TOOL_TOTAL_LIMITS: dict[str, int] = {
    "search_knowledge": 5,
    # 2026-11-19 用户实测：做 PPT 时模型会一轮抓 6-8 个网页、连续几十轮不停，
    # 300+ 次抓取仍不收手（参数都不同，同参循环检测拦不住）。给抓取类工具
    # 设总量上限，超限直接收回工具，逼模型基于已有资料作答/生成文件。
    "fetch_web_page": 24,
}
# 工具执行进度推送间隔：工具内部上报比这更频繁时只更新快照、不推帧，
# 避免联网检索多源完成时把 SSE 刷爆（完成帧永远不受此限制）。
PROGRESS_EMIT_INTERVAL_S = 0.4
# 命令/代码实时输出在步骤里保留的尾部长度（前端终端区显示；完整输出去结果摘要）
OUTPUT_TAIL_CHARS = 2000
# 检索类工具（2026-11-16 零结果熔断）：连续 N 轮执行成功但 evidence 全为 0
# → 收走这两个工具，命令模型基于已有信息作答，防止"换词瞎搜"烧穿预算。
RETRIEVAL_TOOLS = frozenset({"search_knowledge", "search_web_papers"})


class AgentLLMError(Exception):
    """LLM 调用重试后仍失败，或返回完全不可用的响应。"""


@dataclass
class AgentLoopResult:
    """一次 agent 循环的完整结果与轨迹。"""

    final_text: str
    steps: list[dict[str, Any]] = field(default_factory=list)
    messages: list[dict[str, Any]] = field(default_factory=list)
    rounds_used: int = 0
    stopped_reason: str = "final_answer"
    # final_answer / budget_forced（时间）/ token_budget_forced /
    # rounds_exhausted（安全天花板）/ budget_exceeded / llm_error /
    # llm_error_fallback（模型失败但有工具结果时收尾总结成功）
    tool_results: list[dict[str, Any]] = field(default_factory=list)
    llm_error: str | None = None
    # 循环检测收走的工具（观测用；模型后续轮看不到它们）
    disabled_tools: list[str] = field(default_factory=list)
    # 成本观测（PPT 批次3）：全循环 LLM 用量累计 {"prompt_tokens", "completion_tokens"}
    usage: dict[str, int] = field(default_factory=dict)
    # LLM 墙钟耗时累计（毫秒，2026-11-16）：含失败/收尾调用与重试等待，
    # 与 elapsed_ms（总耗时）分开观测，供调用方判断"时间花在模型还是工具上"。
    llm_ms: int = 0
    # 回合台账快照（P0-1）：各工具实际执行次数 / 被拒次数 / 触发过的收工具原因。
    # 只做观测与「继续」时的上下文装配，不参与判定。
    turn_state: dict[str, Any] = field(default_factory=dict)
    # AgentLens trace id（观测包装填入；AgentLens 停用/服务端未开时为 None）
    trace_id: str | None = None


def _parse_llm_message(data: dict[str, Any]) -> dict[str, Any]:
    """从 chat/completions 响应中提取 assistant 消息（保留 tool_calls 原始结构）。"""
    try:
        choice = data["choices"][0]
        message = choice["message"]
    except (KeyError, IndexError, TypeError) as exc:
        raise AgentLLMError(f"malformed LLM response: {type(exc).__name__}") from exc
    content = message.get("content")
    calls = message.get("tool_calls") or []
    if not str(content or "").strip() and not calls:
        # 推理型模型的 reasoning token 会计入输出预算：finish_reason=length
        # 说明预算被思考挤占，调用方可据此加量重试。
        raise AgentLLMError(
            f"LLM returned neither content nor tool_calls "
            f"(finish_reason={choice.get('finish_reason')})"
        )
    return {
        "role": "assistant",
        "content": content or "",
        **({"tool_calls": calls} if calls else {}),
    }


def _accumulate_usage(sink: dict[str, int] | None, data: dict[str, Any]) -> None:
    """把响应 usage 累计进 sink（成本观测；缺字段静默跳过）。"""
    if sink is None:
        return
    usage = data.get("usage") or {}
    try:
        sink["prompt_tokens"] += int(usage.get("prompt_tokens") or 0)
        sink["completion_tokens"] += int(usage.get("completion_tokens") or 0)
    except (TypeError, ValueError):
        pass


async def _chat_complete_impl(
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None = None,
    *,
    max_tokens: int = 8192,
    temperature: float = 0.3,
    timeout_s: float = LLM_TIMEOUT_S,
    usage_sink: dict[str, int] | None = None,
) -> dict[str, Any]:
    """非流式 LLM 调用实现：网络/超时/可重试状态码各重试一次，其余直接失败。"""
    settings = get_settings()
    if not settings.llm_api_key:
        raise AgentLLMError("LLM API key is not configured")
    payload: dict[str, Any] = {
        "model": settings.llm_model,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
    }
    if tools:
        payload["tools"] = tools

    last_error = "unknown"
    for attempt in (1, 2):
        try:
            async with httpx.AsyncClient(timeout=timeout_s) as client:
                resp = await client.post(
                    f"{settings.llm_base_url}/chat/completions",
                    headers={"Authorization": f"Bearer {settings.llm_api_key}"},
                    json=payload,
                )
            if resp.status_code == 200:
                data = resp.json()
                _accumulate_usage(usage_sink, data)
                try:
                    return _parse_llm_message(data)
                except AgentLLMError as exc:
                    # 推理型模型的 reasoning token 也占输出预算：finish_reason=length
                    # 且没有可用内容时，加倍 max_tokens 重试一次。
                    if (
                        "finish_reason=length" in str(exc)
                        and max_tokens < 32768
                        and attempt == 1
                    ):
                        max_tokens = min(max_tokens * 2, 32768)
                        payload["max_tokens"] = max_tokens
                        continue
                    raise
            last_error = f"HTTP {resp.status_code}: {resp.text[:300]}"
            if resp.status_code in RETRYABLE_STATUS and attempt == 1:
                await asyncio.sleep(LLM_RETRY_BACKOFF_S)
                continue
            break  # 4xx 等不可重试错误
        except (httpx.TimeoutException, httpx.ConnectError, httpx.HTTPError) as exc:
            last_error = f"{type(exc).__name__}"
            if attempt == 1:
                await asyncio.sleep(LLM_RETRY_BACKOFF_S)
                continue
    raise AgentLLMError(last_error)


async def chat_complete(
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None = None,
    *,
    max_tokens: int = 8192,
    temperature: float = 0.3,
    timeout_s: float = LLM_TIMEOUT_S,
    usage_sink: dict[str, int] | None = None,
) -> dict[str, Any]:
    """非流式 LLM 调用（AgentLens 打点包装）。

    有活动 trace 时记一条 llm span（model/token 从响应 usage 回填）；
    AgentLens 停用或无活动 trace 时零开销直通实现，打点异常不影响业务。
    """
    async with _agentlens_llm_span(
        model=get_settings().llm_model, messages=messages, tools=tools
    ) as llm_rec:
        if llm_rec is None:
            return await _chat_complete_impl(
                messages,
                tools,
                max_tokens=max_tokens,
                temperature=temperature,
                timeout_s=timeout_s,
                usage_sink=usage_sink,
            )
        span_sink: dict[str, int] = {"prompt_tokens": 0, "completion_tokens": 0}
        try:
            result = await _chat_complete_impl(
                messages,
                tools,
                max_tokens=max_tokens,
                temperature=temperature,
                timeout_s=timeout_s,
                usage_sink=span_sink,
            )
        finally:
            llm_rec.record_usage(span_sink)
            _merge_usage(span_sink, usage_sink)
        llm_rec.finish_message(result)
        return result


async def _chat_stream_impl(
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None = None,
    *,
    max_tokens: int = 8192,
    temperature: float = 0.3,
    timeout_s: float = LLM_TIMEOUT_S,
    usage_sink: dict[str, int] | None = None,
    on_token: Callable[[str], Awaitable[None]] | None = None,
    on_reasoning: Callable[[str, int], Awaitable[None]] | None = None,
) -> dict[str, Any]:
    """流式 LLM 调用实现：内容 token 经 on_token 实时回调，返回与非流式同构的消息。

    OpenAI 兼容协议：tool_calls 增量按 index 合并；一旦出现 tool_call 增量，
    停止向 on_token 回传后续内容（工具轮的中间叙述不进最终回答）。
    已向用户发出 token 后不再重试（避免重复文本），由调用方降级处理。
    """
    settings = get_settings()
    if not settings.llm_api_key:
        raise AgentLLMError("LLM API key is not configured")
    if on_token is None:
        # 无流式消费方（评测/多智能体/单测）退回非流式调用，行为与改造前一致
        return await chat_complete(
            messages,
            tools=tools,
            max_tokens=max_tokens,
            temperature=temperature,
            timeout_s=timeout_s,
            usage_sink=usage_sink,
        )
    payload: dict[str, Any] = {
        "model": settings.llm_model,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
        "stream": True,
        # 流式响应默认不带 usage，显式要求最后一块带（成本观测）
        "stream_options": {"include_usage": True},
    }
    if tools:
        payload["tools"] = tools

    last_error = "unknown"
    for attempt in (1, 2):
        content_parts: list[str] = []
        reasoning_chars = 0
        reasoning_buffer: list[str] = []
        last_reasoning_at = 0.0
        tool_calls: dict[int, dict[str, Any]] = {}
        has_tool_calls = False
        finish_reason: str | None = None
        try:
            async with httpx.AsyncClient(
                timeout=timeout_s
            ) as client, client.stream(
                "POST",
                f"{settings.llm_base_url}/chat/completions",
                headers={"Authorization": f"Bearer {settings.llm_api_key}"},
                json=payload,
            ) as resp:
                if resp.status_code != 200:
                    body = (await resp.aread())[:300]
                    last_error = f"HTTP {resp.status_code}: {body!r}"
                    if resp.status_code in RETRYABLE_STATUS and attempt == 1:
                        await asyncio.sleep(LLM_RETRY_BACKOFF_S)
                        continue
                    raise AgentLLMError(last_error)
                async for line in resp.aiter_lines():
                    line = line.strip()
                    if not line.startswith("data: "):
                        continue
                    raw = line[6:]
                    if raw == "[DONE]":
                        break
                    try:
                        data = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    if data.get("usage"):
                        _accumulate_usage(usage_sink, data)
                    choices = data.get("choices") or []
                    if not choices:
                        continue
                    choice = choices[0]
                    if choice.get("finish_reason"):
                        finish_reason = str(choice["finish_reason"])
                    delta = choice.get("delta") or {}
                    reasoning_delta = (
                        delta.get("reasoning_content")
                        or delta.get("reasoning")
                        or ""
                    )
                    if reasoning_delta and on_reasoning is not None:
                        reasoning_chars += len(str(reasoning_delta))
                        reasoning_buffer.append(str(reasoning_delta))
                        now = time.monotonic()
                        if now - last_reasoning_at >= 0.3:
                            last_reasoning_at = now
                            await on_reasoning(
                                "".join(reasoning_buffer), reasoning_chars
                            )
                            reasoning_buffer.clear()
                    for call_delta in delta.get("tool_calls") or []:
                        index = int(call_delta.get("index") or 0)
                        slot = tool_calls.setdefault(
                            index,
                            {
                                "id": "",
                                "type": "function",
                                "function": {"name": "", "arguments": ""},
                            },
                        )
                        has_tool_calls = True
                        if call_delta.get("id"):
                            slot["id"] = str(call_delta["id"])
                        function = call_delta.get("function") or {}
                        if function.get("name"):
                            slot["function"]["name"] += str(function["name"])
                        if function.get("arguments"):
                            slot["function"]["arguments"] += str(function["arguments"])
                    token = delta.get("content")
                    if token:
                        content_parts.append(token)
                        # 重试只发生在尚未发出任何 token 时（见 except 分支），
                        # 因此每次尝试都可以安全实时下发
                        if on_token is not None and not has_tool_calls:
                            await on_token(token)
            # 流结束：把最后不足一个节流窗口的思考增量补发出去
            if reasoning_buffer and on_reasoning is not None:
                await on_reasoning("".join(reasoning_buffer), reasoning_chars)
                reasoning_buffer.clear()
            content = "".join(content_parts)
            if not content.strip() and not has_tool_calls:
                # 推理型模型把预算烧在 reasoning 上：加倍 max_tokens 再试一次
                if finish_reason == "length" and max_tokens < 32768 and attempt == 1:
                    max_tokens = min(max_tokens * 2, 32768)
                    payload["max_tokens"] = max_tokens
                    continue
                raise AgentLLMError(
                    f"LLM returned neither content nor tool_calls "
                    f"(finish_reason={finish_reason})"
                )
            message: dict[str, Any] = {"role": "assistant", "content": content}
            if has_tool_calls:
                message["tool_calls"] = [tool_calls[i] for i in sorted(tool_calls)]
            return message
        except (httpx.TimeoutException, httpx.ConnectError, httpx.HTTPError) as exc:
            last_error = f"{type(exc).__name__}"
            if attempt == 1 and not content_parts and not has_tool_calls:
                await asyncio.sleep(LLM_RETRY_BACKOFF_S)
                continue
            raise AgentLLMError(last_error) from exc
    raise AgentLLMError(last_error)


async def chat_stream(
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None = None,
    *,
    max_tokens: int = 8192,
    temperature: float = 0.3,
    timeout_s: float = LLM_TIMEOUT_S,
    usage_sink: dict[str, int] | None = None,
    on_token: Callable[[str], Awaitable[None]] | None = None,
    on_reasoning: Callable[[str, int], Awaitable[None]] | None = None,
) -> dict[str, Any]:
    """流式 LLM 调用（AgentLens 打点包装）。

    有活动 trace 时记一条 llm span（model/token 从流式 usage 回填）；
    无 on_token 时实现内部会转调 chat_complete，由观测模块的 llm 深度计数
    保证一次逻辑调用只记一条 span。AgentLens 停用时零开销直通。
    """
    async with _agentlens_llm_span(
        model=get_settings().llm_model, messages=messages, tools=tools
    ) as llm_rec:
        if llm_rec is None:
            return await _chat_stream_impl(
                messages,
                tools,
                max_tokens=max_tokens,
                temperature=temperature,
                timeout_s=timeout_s,
                usage_sink=usage_sink,
                on_token=on_token,
                on_reasoning=on_reasoning,
            )
        span_sink: dict[str, int] = {"prompt_tokens": 0, "completion_tokens": 0}
        try:
            result = await _chat_stream_impl(
                messages,
                tools,
                max_tokens=max_tokens,
                temperature=temperature,
                timeout_s=timeout_s,
                usage_sink=span_sink,
                on_token=on_token,
                on_reasoning=on_reasoning,
            )
        finally:
            llm_rec.record_usage(span_sink)
            _merge_usage(span_sink, usage_sink)
        llm_rec.finish_message(result)
        return result


def _merge_usage(source: dict[str, int], target: dict[str, int] | None) -> None:
    """把打点用的局部 usage sink 合并回调用方的累计 sink（观测口径不变）。"""
    if target is None:
        return
    try:
        target["prompt_tokens"] = int(target.get("prompt_tokens") or 0) + int(
            source.get("prompt_tokens") or 0
        )
        target["completion_tokens"] = int(target.get("completion_tokens") or 0) + int(
            source.get("completion_tokens") or 0
        )
    except Exception:  # noqa: BLE001 —— 成本观测失败不影响业务
        pass


def _tool_payload(tool_names: list[str]) -> list[dict[str, Any]]:
    """按白名单导出工具 schema；白名单之外的注册表成员不可见。"""
    return [
        {
            "type": "function",
            "function": {
                "name": TOOL_REGISTRY[name].name,
                "description": TOOL_REGISTRY[name].description,
                "parameters": TOOL_REGISTRY[name].parameters,
            },
        }
        for name in tool_names
        if name in TOOL_REGISTRY
    ]


def _summary_reserve_s(budget_s: float) -> float:
    """预算见底前为"总结作答"预留的秒数（随总预算缩放）。

    2026-11-16：固定 75s 对 120s 交互预算会在第 45s 就收走全部工具，小预算
    任务更是一开局就变"只许作答"。改为 min(配置上限, max(10s, 预算*35%))：
    300s→75s、120s→42s、30s→10.5s，既保证大任务留足作答时间，又让小预算
    能被完整使用。纯函数：只依赖配置与入参预算。
    """
    try:
        configured = float(get_settings().agent_summary_reserve_s)
    except (TypeError, ValueError):
        # 配置缺失/被测试替身为非数值时退回历史默认值
        configured = BUDGET_FORCED_REMAINING_S
    return min(configured, max(10.0, float(budget_s) * 0.35))


async def run_agent_loop(
    ctx: ToolContext,
    *,
    system_prompt: str,
    user_message: str,
    tool_names: list[str],
    initial_tool_names: list[str] | None = None,
    allowed_tools: set[str] | None = None,
    max_rounds: int | None = None,
    total_budget_s: float | None = None,
    total_token_budget: int | None = None,
    max_tokens: int = 8192,
    on_step: Callable[[list[dict[str, Any]]], Awaitable[None]] | None = None,
    before_tool: Callable[[str, dict[str, Any], dict[str, Any]], Awaitable[bool]] | None = None,
    confirm_tools: set[str] | None = None,
    pause_tracker: dict[str, float] | None = None,
    artifact_verifier: Callable[[list[dict[str, Any]]], Awaitable[list[str]]] | None = None,
    interactive_tools: dict[str, Callable[[dict[str, Any], dict[str, Any]], Awaitable[dict[str, Any]]]] | None = None,
    context_messages: list[dict[str, str]] | None = None,
    on_token: Callable[[str], Awaitable[None]] | None = None,
    on_reasoning: Callable[[str, int], Awaitable[None]] | None = None,
    on_round: Callable[[int], Awaitable[None]] | None = None,
    on_notice: Callable[[str], Awaitable[None]] | None = None,
    on_prose: Callable[[str], Awaitable[None]] | None = None,
    check_aborted: Callable[[], Awaitable[bool]] | None = None,
    result_out: AgentLoopResult | None = None,
) -> AgentLoopResult:
    """执行一次 agent 循环（AgentLens 观测包装）。

    进入时开 AgentLens trace（user_query=本次任务，session_id=会话 id），
    循环内 LLM/工具调用经 contextvar 自动挂到该 trace，退出时写 output 与
    状态；AgentLens 停用/服务端未开时零开销直通，打点异常不影响业务。
    业务异常（含取消）原样上抛，trace 标 ERROR；子智能体嵌套调用不另开
    trace，span 归入父 trace 的 spawn_subagent 节点下。
    """
    with _agentlens_trace_scope(
        user_query=user_message,
        session_id=str(ctx.conversation_id) if ctx.conversation_id else None,
        result_out=result_out,
    ) as al_scope:
        result = await _run_agent_loop_impl(
            ctx,
            system_prompt=system_prompt,
            user_message=user_message,
            tool_names=tool_names,
            initial_tool_names=initial_tool_names,
            allowed_tools=allowed_tools,
            max_rounds=max_rounds,
            total_budget_s=total_budget_s,
            total_token_budget=total_token_budget,
            max_tokens=max_tokens,
            on_step=on_step,
            before_tool=before_tool,
            confirm_tools=confirm_tools,
            pause_tracker=pause_tracker,
            artifact_verifier=artifact_verifier,
            interactive_tools=interactive_tools,
            context_messages=context_messages,
            on_token=on_token,
            on_reasoning=on_reasoning,
            on_round=on_round,
            on_notice=on_notice,
            on_prose=on_prose,
            check_aborted=check_aborted,
            result_out=result_out,
        )
        if al_scope is not None:
            al_scope.finish(result)
        return result


async def _run_agent_loop_impl(
    ctx: ToolContext,
    *,
    system_prompt: str,
    user_message: str,
    tool_names: list[str],
    initial_tool_names: list[str] | None = None,
    allowed_tools: set[str] | None = None,
    max_rounds: int | None = None,
    total_budget_s: float | None = None,
    total_token_budget: int | None = None,
    max_tokens: int = 8192,
    on_step: Callable[[list[dict[str, Any]]], Awaitable[None]] | None = None,
    before_tool: Callable[[str, dict[str, Any], dict[str, Any]], Awaitable[bool]] | None = None,
    confirm_tools: set[str] | None = None,
    pause_tracker: dict[str, float] | None = None,
    artifact_verifier: Callable[[list[dict[str, Any]]], Awaitable[list[str]]] | None = None,
    interactive_tools: dict[str, Callable[[dict[str, Any], dict[str, Any]], Awaitable[dict[str, Any]]]] | None = None,
    context_messages: list[dict[str, str]] | None = None,
    on_token: Callable[[str], Awaitable[None]] | None = None,
    on_reasoning: Callable[[str, int], Awaitable[None]] | None = None,
    on_round: Callable[[int], Awaitable[None]] | None = None,
    on_notice: Callable[[str], Awaitable[None]] | None = None,
    on_prose: Callable[[str], Awaitable[None]] | None = None,
    check_aborted: Callable[[], Awaitable[bool]] | None = None,
    result_out: AgentLoopResult | None = None,
) -> AgentLoopResult:
    """执行一次 agent 循环。

    本函数不向调用方抛 LLM 失败：AgentLLMError 在循环内捕获并记录在
    result.llm_error，已产生的工具轨迹完整保留，供调用方降级使用。

    轮次语义（批次5，约定"轮次不应硬性受限"）：不设业务轮数上限，
    用三重止损兜底——墙钟预算（到点只许作答）、Token 总量上限（到量只许
    作答）、循环检测（同参数重复调用收走工具）。`max_rounds` 仅作防实现
    bug 的安全天花板，缺省读配置（默认 100）。

    on_step：工具开始/结束时回调当前轨迹快照（供前端轮询实时展示进度）；
    回调自身的异常只记日志，绝不影响循环。

    on_round：每轮调用模型前回调轮次号（聊天界面用来显示"第 N 步思考中"，
    填补工具结束到下一轮开口之间的空档）；同样失败不影响循环。

    before_tool + confirm_tools：重型工具执行前确认钩子（PPT 批次2）——
    名单内工具在执行前 await before_tool(name, args, step)，False = 用户未确认，
    工具记失败"未确认跳过"，循环继续不中断。
    pause_tracker：{"total": 秒} 累加器——确认等待等"非执行耗时"计入此处，
    从总预算时钟中扣除（用户思考不烧执行预算）。
    """
    started = time.perf_counter()
    settings = get_settings()
    # 渐进式工具披露：allowed_tools 是策略边界（load_tools 不能越权）；
    # initial_tool_names 是开局可见的工具，其余目录外工具按需展开。
    if allowed_tools is not None and ctx.allowed_tools is None:
        ctx.allowed_tools = set(allowed_tools)
    visible_tools = set(
        initial_tool_names if initial_tool_names is not None else tool_names
    )
    # 子智能体共享状态：本次运行内所有 spawn_subagent 调用共用一份计数与 Token
    # 预算（并行/总数上限见 agent_tools）；子智能体自身不带这个工具，不会递归派活。
    if "spawn_subagent" in set(tool_names or ()):
        ctx.subagent_state = {"active": 0, "spawned": 0, "tokens_used": 0}
    # None = 跟随配置（安全天花板 / 墙钟预算）；显式传参用于评测对照
    # 0 或负数 = 不限制（2026-11-18 起解除聊天工作模式的硬截断）；
    # 防空转仍由轮次上限、无进展熔断、同参重复拦截兜底。
    safety_rounds = int(max_rounds) if max_rounds else int(settings.agent_max_rounds)
    raw_budget_s = (
        float(total_budget_s)
        if total_budget_s is not None
        else float(settings.agent_total_budget_s)
    )
    budget_s = float("inf") if raw_budget_s <= 0 else raw_budget_s
    # 单次循环的 token 上限：多智能体按角色分配预算时由调用方传入；0 = 不限制
    raw_token_cap = (
        int(total_token_budget)
        if total_token_budget is not None
        else int(settings.agent_total_token_budget)
    )
    token_cap = 0 if raw_token_cap <= 0 else raw_token_cap
    # 预算见底阈值：按总预算缩放（300s→75s / 120s→42s / 30s→10.5s），小预算
    # 不再第一轮就被收光工具；BUDGET_FORCED_REMAINING_S 保留为兼容上限
    # （历史单测通过打桩该常量控制阈值，不删）。
    budget_forced_remaining_s = min(
        _summary_reserve_s(budget_s), float(BUDGET_FORCED_REMAINING_S)
    )
    # 零结果熔断阈值：连续 N 轮检索全零 → 收走检索工具（配置异常时回退默认 2）
    try:
        no_progress_limit = int(settings.agent_no_progress_limit)
    except (TypeError, ValueError):
        no_progress_limit = 2
    # 任务级检索次数池（P0-3）：所有检索工具共享；0 = 不限制。
    # 用 isinstance 而不是 int()：测试替身是 MagicMock，int(MagicMock) 会返回 1。
    raw_search_pool = getattr(settings, "agent_search_pool", 0)
    search_pool = raw_search_pool if isinstance(raw_search_pool, int) else 0
    # result_out：调用方传入的结果容器。取消（停止/断线）时任务拿不到返回值，
    # 靠这个对象原地更新的快照回收已完成的步骤与工具结果，避免落库写成"0 步"。
    result = result_out if result_out is not None else AgentLoopResult(final_text="")
    usage_sink = {"prompt_tokens": 0, "completion_tokens": 0}
    messages: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
    # 会话上下文（多轮）：记忆卡已由调用方并入 system_prompt，这里只放
    # 近期的 user/assistant 轮次，让自研循环也能"接着上文说"
    if context_messages:
        messages.extend(
            {"role": str(m.get("role") or "user"), "content": str(m.get("content") or "")}
            for m in context_messages
            if str(m.get("content") or "").strip()
            and str(m.get("role") or "") in ("user", "assistant")
        )
    messages.append({"role": "user", "content": user_message})

    async def emit() -> None:
        if on_step is None:
            return
        try:
            await on_step([dict(step) for step in result.steps])
        except Exception:
            logger.warning("agent_loop on_step callback failed", exc_info=True)

    async def _notice(text: str) -> None:
        """给用户看的解释帧（收工具/降级原因）：只展示，不改变循环决策。"""
        if on_notice is None:
            return
        try:
            await on_notice(text)
        except Exception:
            logger.warning("agent_loop on_notice callback failed", exc_info=True)

    # LLM 墙钟耗时累计（2026-11-16）：每次 LLM 调用（含失败/收尾）都计时，
    # 结束时写入 result.llm_ms，供调用方观测"时间花在模型还是工具上"。
    llm_ms_total = 0.0

    async def timed_llm(awaitable: Awaitable[dict[str, Any]]) -> dict[str, Any]:
        """执行一次 LLM 调用并累计墙钟耗时（内部重试等待也计入）。"""
        nonlocal llm_ms_total
        llm_started = time.perf_counter()
        try:
            return await awaitable
        finally:
            llm_ms_total += (time.perf_counter() - llm_started) * 1000.0

    summary_forced = False
    # 回合状态（P0-1）：预算时钟 + 调用台账 + 证据 + 停止判定，唯一事实源。
    # 此前散在这里的计数器（同参重复 / 单工具总量 / 同域名抓取 / 零结果轮数 /
    # 连续失败 / budget_forced 标记 / 已提示集合）全部收进 TurnState，
    # 循环不再自己维护计数。
    state = TurnState(
        TurnBudget(
            max_steps=safety_rounds,
            deadline_s=budget_s,
            force_answer_remaining_s=budget_forced_remaining_s,
            token_cap=token_cap,
            search_pool=search_pool,
            per_tool_limits=dict(TOOL_TOTAL_LIMITS),
            loop_window=LOOP_WINDOW,
            loop_threshold=LOOP_THRESHOLD,
            fetch_domain_limit=FETCH_DOMAIN_LIMIT,
            no_progress_limit=no_progress_limit,
            retrieval_tools=RETRIEVAL_TOOLS,
        ),
        started=started,
        pause_tracker=pause_tracker,
    )

    def elapsed_s() -> float:
        return state.elapsed_s()

    # 沙箱代码/命令共用一个自愈状态机，防止 run_code 熔断后改用 shell 绕过。
    sandbox_guard = SandboxSelfCorrectionGuard()
    sandbox_guard_jobs: set[str] = set()

    # 台账状态行在消息里的位置：每轮原地替换，不在上下文里叠加多份
    state_line_idx: int | None = None

    for round_no in range(1, state.budget.max_steps + 1):
        result.rounds_used = round_no
        # 客户端断连探测（2026-11-20）：每个工具完成点之间的轮次开头查一次。
        # 此前只在 SSE 写帧时感知断开，长工具执行期间（分钟级）用户断线
        # 不触发取消——任务继续烧 token 且 stopped_reason 语义失真。
        # 探测粒度 = 每轮一次（非逐 token），避免旧注释提到的首 token 前误判。
        if check_aborted is not None:
            try:
                if await check_aborted():
                    result.stopped_reason = "disconnected"
                    logger.info(
                        "agent_loop user=%s client_disconnected rounds=%d steps=%d",
                        ctx.user_id,
                        result.rounds_used,
                        len(result.steps),
                    )
                    await _notice("检测到连接已断开，任务已暂停；重新发送可从进度存档继续。")
                    break
            except Exception:  # noqa: BLE001 —— 探测失败绝不影响循环
                logger.debug("check_aborted probe failed", exc_info=True)
        # 轮次判定（时间）：到点停手 / 快见底收工具，全部由 TurnState 出结论。
        # 循环只负责把结论落到 stopped_reason 与消息序列，不再自己算阈值。
        decision = state.begin_round()
        if decision.stop:
            result.stopped_reason = decision.reason
            logger.info(
                "agent_loop user=%s %s rounds=%d steps=%d elapsed=%.0fs",
                ctx.user_id,
                decision.reason,
                result.rounds_used,
                len(result.steps),
                elapsed_s(),
            )
            break
        if decision.force_answer and decision.model_notice:
            messages.append({"role": "system", "content": decision.model_notice})
            if decision.notice:
                await _notice(decision.notice)
        # 每轮重建工具清单：load_tools 展开的工具从下一轮起出现
        active_tools = _tool_payload(sorted(visible_tools | ctx.dynamic_tools))
        use_tools = None if state.forced else [
            tool for tool in active_tools
            if tool["function"]["name"] not in state.disabled
        ]

        # 台账状态行（P0-3）：模型每轮都知道"已搜几次、还剩多少证据、哪些词搜过"。
        # 原地替换上一条，避免每轮往上下文里叠加一份。
        state_line = state.state_line()
        if state_line:
            if state_line_idx is None:
                messages.append({"role": "system", "content": state_line})
                state_line_idx = len(messages) - 1
            else:
                messages[state_line_idx] = {"role": "system", "content": state_line}

        # 轮次开始：先把"正在思考"播报出去，工具之间不再是一段黑屏
        if on_round is not None:
            try:
                await on_round(round_no)
            except Exception:  # noqa: BLE001 —— 展示回调失败不影响循环
                logger.warning("agent_loop on_round callback failed", exc_info=True)

        # 长任务上下文保护：较早的工具结果剪成短占位（最近几条保留全文）
        pruned = _prune_old_tool_results(messages)
        if pruned:
            logger.info(
                "agent_loop user=%s tool_results_pruned=%d round=%d",
                ctx.user_id,
                pruned,
                round_no,
            )

        try:
            # 流式调用（2026-11-15 用户反馈）：最终回答的 token 实时回传，
            # 工具轮（有 tool_calls）不会把中间叙述混进回答。
            # 单轮超时不超过剩余预算（2026-11-16）：剩余越少给得越短，最少
            # 保 5s 让它有机会作答；绝不因模型/网络慢而越过用户等待上界。
            message = await timed_llm(
                chat_stream(
                    messages,
                    tools=use_tools,
                    max_tokens=max_tokens,
                    timeout_s=min(
                        LLM_TIMEOUT_S, max(5.0, budget_s - elapsed_s())
                    ),
                    usage_sink=usage_sink,
                    on_token=on_token,
                    on_reasoning=on_reasoning,
                )
            )
        except AgentLLMError as exc:
            result.llm_error = str(exc)
            # 已有工具结果时尝试一次收尾总结：模型调用偶发失败不该让用户只看到
            # "未能生成结论"（实测循环检测后出现过，证据其实已经拿到）。
            if result.tool_results:
                remaining_s = budget_s - elapsed_s()
                if remaining_s >= 20:
                    messages.append(
                        {
                            "role": "system",
                            "content": (
                                "上一次模型调用失败。请基于已有工具结果直接输出最终结论，"
                                "不要再调用工具。"
                            ),
                        }
                    )
                    try:
                        summary = await timed_llm(
                            chat_complete(
                                messages,
                                tools=None,
                                max_tokens=max_tokens,
                                timeout_s=min(
                                    SUMMARY_TIMEOUT_S, max(5.0, remaining_s)
                                ),
                                usage_sink=usage_sink,
                            )
                        )
                        text = str(summary.get("content") or "").strip()
                        if text:
                            result.final_text = text
                            result.stopped_reason = "llm_error_fallback"
                            result.messages = messages
                            result.usage = dict(usage_sink)
                            result.llm_ms = int(llm_ms_total)
                            logger.info(
                                "agent_loop user=%s llm_error_fallback rounds=%d steps=%d",
                                ctx.user_id,
                                result.rounds_used,
                                len(result.steps),
                            )
                            return result
                    except AgentLLMError:
                        pass
            result.stopped_reason = "llm_error"
            result.messages = messages
            result.llm_ms = int(llm_ms_total)
            logger.warning(
                "agent_loop user=%s llm_error rounds=%d steps=%d error=%s",
                ctx.user_id,
                result.rounds_used,
                len(result.steps),
                exc,
            )
            return result
        messages.append(message)
        # 需要插在本轮工具结果之后的系统提示。绝不能插在 assistant(tool_calls)
        # 与 tool 结果之间：OpenAI 兼容接口（实测 MiniMax）会报
        # "tool call result does not follow tool call"。
        post_tool_notices: list[dict[str, Any]] = []

        # Token 总量止损（批次5）：prompt+completion 合计到量即收工具只许作答，
        # 防单次任务烧穿；不影响已经在途的这一轮工具结果回喂。
        total_tokens = usage_sink["prompt_tokens"] + usage_sink["completion_tokens"]
        token_decision = state.after_llm(total_tokens)
        if token_decision is not None:
            if token_decision.model_notice:
                post_tool_notices.append(
                    {"role": "system", "content": token_decision.model_notice}
                )
            if token_decision.notice:
                await _notice(token_decision.notice)
        calls = message.get("tool_calls") or []
        # 过程叙述（2026-11-20）：工具轮附带的文字说明（"我先检索…"）推给
        # 前端做实时进度、同时落 trace——历史里与工具行穿插展示。
        prose_text = str(message.get("content") or "").strip()
        if calls and prose_text and on_prose is not None:
            try:
                await on_prose(prose_text)
            except Exception:  # noqa: BLE001 —— 展示回调失败不影响循环
                logger.warning("agent_loop on_prose callback failed", exc_info=True)

        # 预算见底轮模型仍幻觉 tool_calls（实测 MiniMax 推理模型偶发）：
        # 拒绝执行——否则这批调用会烧光剩余时间，强制总结轮只剩十几秒必然
        # ReadTimeout（自动升级路径两次实测）。跳过执行直接进下一轮/强制总结，
        # 把剩余预算留给作答。
        if calls and state.forced:
            logger.info(
                "agent_loop user=%s budget_forced_tool_calls_ignored rounds=%d tools=%d reason=%s",
                ctx.user_id,
                result.rounds_used,
                len(calls),
                state.forced,
            )
            # 每个 tool_call 都必须有一条 tool 结果，否则下一轮消息序列非法
            for call in calls:
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call.get("id"),
                        "content": json.dumps(
                            {"ok": False, "error": "预算已耗尽，本次工具调用被拒绝"},
                            ensure_ascii=False,
                        ),
                    }
                )
            messages.append(
                {
                    "role": "system",
                    "content": (
                        "Token 预算已耗尽" if state.forced == "token" else "时间预算已耗尽"
                    )
                    + "，本次工具调用被拒绝。请立即基于已有信息输出最终结果。",
                }
            )
            continue

        if not calls:
            result.final_text = str(message.get("content") or "")
            result.stopped_reason = state.final_reason()
            break

        round_ok = False
        # 工具执行不并行：工具共享同一个 AsyncSession（ctx.db），并发调用会触发
        # "session is provisioning a new connection" 报错（2026-11-15 实测
        # list_documents 首轮失败）。按本轮原始顺序串行执行，保证每个 tool_call
        # 都拿到结果且不破坏消息序列。
        # 准入判定下沉到 TurnState（P0-1）：已收回 / 同参重复 / 同域名抓取 /
        # 单工具总量四种情况统一在这里判，被拒的调用不执行、不计入用量，
        # 只回一条结构化失败给模型（附替代动作）。
        parsed_calls: list[
            tuple[dict[str, Any], str, dict[str, Any], dict[str, Any], str | None]
        ] = []
        for call in calls:
            function = call.get("function", {}) or {}
            name = str(function.get("name") or "")
            raw_args = function.get("arguments") or "{}"
            try:
                arguments = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                if not isinstance(arguments, dict):
                    arguments = {"_error": "arguments must be a JSON object"}
            except json.JSONDecodeError:
                arguments = {"_error": f"arguments is not valid JSON: {raw_args[:120]}"}
            admission = state.admit(name, arguments)
            if admission.user_notice:
                await _notice(admission.user_notice)
            if admission.model_notice:
                post_tool_notices.append(
                    {"role": "system", "content": admission.model_notice}
                )
            step = {
                "idx": len(result.steps) + 1,
                "round": round_no,
                "tool": name,
                "status": "running",
                # 开始时间（毫秒时间戳）：前端工具卡用自己的时钟显示已耗时，
                # 不依赖首帧到达时刻，网络抖动不会让计时从 0 重来。
                "started_at": int(time.time() * 1000),
                # 参数摘要：聊天 SSE 实时展示用（"正在调用 search_web_papers(query=…, limit 5)"）
                "args_summary": _args_summary(arguments),
            }
            result.steps.append(step)
            parsed_calls.append((call, name, arguments, step, admission.reason))

        # 单工具预算：优先用 ToolSpec 声明的超时（分层超时，批次5）；
        # 未声明的退回 1/3 总时间，防慢工具吃光预算。
        fallback_deadline_s = max(1.0, budget_s / 3.0)

        async def _run_one(
            call: dict[str, Any],
            name: str,
            arguments: dict[str, Any],
            step: dict[str, Any],
            blocked_reason: str | None = None,
            _solo: int = len(parsed_calls),
            _fallback: float = fallback_deadline_s,
        ) -> tuple[dict[str, Any], dict[str, Any]]:
            t0 = time.perf_counter()
            if blocked_reason:
                # 循环检测/单工具超限：不执行、不烧预算，按结构化失败回喂
                step.update(
                    {
                        "status": "failed",
                        "ok": False,
                        "elapsed_ms": 0,
                        "result_preview": _clip_text(f"未执行：{blocked_reason}", 400),
                    }
                )
                await emit()  # 并行批次里也要立刻翻成"失败"，不能等慢工具
                return call, {"ok": False, "error": blocked_reason}
            spec = TOOL_REGISTRY.get(name)
            deadline = (
                float(spec.timeout) if spec is not None and spec.timeout else _fallback
            )
            if _solo == 1:
                await emit()  # 单调用保持原有的"正在调用 X"即时播报
            if interactive_tools and name in interactive_tools:
                # 交互工具（ask_user 等）：钩子全权接管，返回即 outcome，不走执行层（回路批次4）
                outcome = await interactive_tools[name](arguments, step)
                step.update({
                    "status": "ok" if outcome["ok"] else "failed",
                    "ok": outcome["ok"],
                    "elapsed_ms": int((time.perf_counter() - t0) * 1000),
                    "result_preview": _result_preview(name, outcome.get("result")),
                })
                await emit()
                return call, outcome
            if before_tool is not None and confirm_tools and name in confirm_tools:
                allowed = await before_tool(name, arguments, step)
                if not allowed:
                    step.update(
                        {
                            "status": "failed",
                            "ok": False,
                            "elapsed_ms": 0,
                            "result_preview": "已跳过：你未确认本次执行",
                        }
                    )
                    await emit()
                    return call, {
                        "ok": False,
                        "error": "用户未确认，本次工具调用已跳过",
                    }
            # 并行轮（同一轮多个工具调用）：每个工具用独立 AsyncSession，
            # 共享会话并发会报 "session is provisioning a new connection"
            # （2026-11-15 实测）；单调用轮复用 ctx.db，避免多余连接开销。
            tool_ctx = ctx
            own_db = None
            if _solo > 1:
                try:
                    own_db = AsyncSessionLocal()
                    tool_ctx = replace(ctx, db=own_db)
                except Exception:  # noqa: BLE001 —— 建会话失败退回共享会话
                    own_db = None
                    tool_ctx = ctx
            # 执行进度：工具调用 ctx.progress 时只更新本步骤的一句话，按
            # PROGRESS_EMIT_INTERVAL_S 节流推帧（完成帧不受节流）。
            last_progress_emit = {"ts": 0.0}

            async def _progress(progress_text: str) -> None:
                step["progress"] = str(progress_text or "")[:80]
                step["progress_seq"] = int(step.get("progress_seq") or 0) + 1
                now = time.perf_counter()
                if now - last_progress_emit["ts"] < PROGRESS_EMIT_INTERVAL_S:
                    return
                last_progress_emit["ts"] = now
                await emit()

            # 实时输出（命令/代码执行）：保留尾部一段，按同一节流推帧；
            # 前端据此把工具卡渲染成"边跑边出"的终端。
            last_output_emit = {"ts": 0.0}

            async def _output(stream_name: str, chunk: str) -> None:
                if not chunk:
                    return
                tail = str(step.get("output_tail") or "") + chunk
                step["output_tail"] = tail[-OUTPUT_TAIL_CHARS:]
                step["output_seq"] = int(step.get("output_seq") or 0) + 1
                now = time.perf_counter()
                if now - last_output_emit["ts"] < PROGRESS_EMIT_INTERVAL_S:
                    return
                last_output_emit["ts"] = now
                await emit()

            # 子智能体进度：父卡里显示"子任务 1/2 · 检索中"，同样节流推帧。
            last_nested_emit = {"ts": 0.0}

            async def _nested(children: list[dict[str, Any]]) -> None:
                step["children"] = [dict(child) for child in children][:8]
                step["nested_seq"] = int(step.get("nested_seq") or 0) + 1
                # 子任务完成/失败必须立刻推帧，不能被节流吞掉（否则收尾时
                # 卡片还显示"进行中"）；纯 running 进度才节流。
                terminal = any(
                    str(child.get("status")) in ("ok", "failed") for child in children
                )
                now = time.perf_counter()
                if (
                    not terminal
                    and now - last_nested_emit["ts"] < PROGRESS_EMIT_INTERVAL_S
                ):
                    return
                last_nested_emit["ts"] = now
                await emit()

            tool_ctx = replace(
                tool_ctx, progress=_progress, output=_output, nested=_nested
            )
            diagnosed_sandbox = False
            try:
                async with _agentlens_tool_span(name, arguments) as tool_rec:
                    try:
                        outcome = await asyncio.wait_for(
                            execute_tool(name, arguments, tool_ctx), timeout=deadline
                        )
                    except TimeoutError:
                        outcome = {"ok": False, "error": f"工具执行超过 {deadline:.0f}s 被终止"}
                    result_payload = (
                        outcome.get("result")
                        if isinstance(outcome.get("result"), dict)
                        else {}
                    )
                    is_background_submission = (
                        name == "run_shell" and bool(result_payload.get("background"))
                    )
                    job_id = str(result_payload.get("job_id") or "")
                    is_new_job_completion = (
                        name == "job_status"
                        and result_payload.get("status") == "done"
                        and bool(job_id)
                        and job_id not in sandbox_guard_jobs
                    )
                    if (
                        name in {"run_code", "run_shell"} and not is_background_submission
                    ) or is_new_job_completion:
                        outcome = sandbox_guard.apply(outcome)
                        diagnosed_sandbox = True
                        if is_new_job_completion:
                            sandbox_guard_jobs.add(job_id)
                    if tool_rec is not None:
                        tool_rec.finish(outcome)
            finally:
                if own_db is not None:
                    with contextlib.suppress(Exception):
                        await own_db.close()
            if diagnosed_sandbox and sandbox_guard.circuit_broken:
                state.disabled.update({"run_code", "run_shell"})
                diag = outcome.get("diagnosis") or {}
                await _notice(
                    "沙箱代码/命令自愈已触发熔断"
                    f"（{sandbox_guard.breaker_reason}，错因：{diag.get('category', 'unknown')}），"
                    "已停止重试并收走 run_code / run_shell，请人工核对报错现场"
                )
            if (
                artifact_verifier is not None
                and name == "run_code"
                and outcome["ok"]
                and isinstance(outcome.get("result"), dict)
                and outcome["result"].get("artifacts")
            ):
                problems = await artifact_verifier(outcome["result"]["artifacts"])
                if problems:
                    outcome = {
                        "ok": False,
                        "error": "产物自检未通过：" + "；".join(problems) + "。请修正代码后重试",
                    }
                else:
                    outcome["result"]["self_check"] = "passed"  # 交付前自检（回路批次2）
            elapsed_ms = int((time.perf_counter() - t0) * 1000)
            step.update(
                {
                    "status": "ok" if outcome["ok"] else "failed",
                    "ok": outcome["ok"],
                    "elapsed_ms": elapsed_ms,
                    "result_preview": _result_preview(
                        name,
                        outcome.get("result")
                        if outcome["ok"]
                        else {"error": outcome.get("error")},
                    ),
                }
            )
            # 单工具完成立刻推帧：同轮并行时不再等最慢的那个才显示完成
            await emit()
            return call, outcome

        # 本轮工具并行执行（阶段 4.2）：多调用轮每个工具独立会话（见
        # _run_one），结果按原调用顺序严格回喂——保证每个结果只回给它自己的调用。
        if len(parsed_calls) > 1:
            await emit()  # 一次播报整组并行调用
        outcomes = await asyncio.gather(
            *(
                _run_one(call, name, arguments, step, blocked_reason)
                for call, name, arguments, step, blocked_reason in parsed_calls
            )
        )
        await emit()
        # 证据增量（P0-1）：只统计"本轮实际执行成功"的检索类工具；非检索工具
        # 成功执行（read_document / read_artifact 等）视为本轮有产出证据。
        round_delta = EvidenceDelta()
        for (_call, name, args, step, _reason), (call_ref, outcome) in zip(
            parsed_calls, outcomes, strict=True
        ):
            if call_ref is not _call:  # 防御：错配立即暴露而不是静默喂错
                raise RuntimeError("tool_call 结果与调用顺序错配")
            payload = outcome.get("result") if outcome["ok"] else {"error": outcome.get("error")}
            # 展示定型（1A）：实时工具卡与历史轨迹共用这一份结构，前端只按
            # render.type 套模板；失败也定型为 error，避免前端自己猜。
            step["render"] = build_tool_render(name, payload, ok=outcome["ok"])
            count: int | None = None
            if outcome["ok"] and isinstance(payload, dict):
                count = _result_count(name, payload)
                step["result_count"] = count
                result.tool_results.append({"tool": name, "result": payload})
            elif name in {"run_code", "run_shell", "job_status"} and isinstance(
                outcome.get("result"), dict
            ):
                # 沙箱失败也要保留给交付体检卡；ok=False 防止被当作计算成功。
                result.tool_results.append(
                    {
                        "tool": name,
                        "result": outcome["result"],
                        "ok": False,
                        "error": outcome.get("error"),
                    }
                )
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call_ref.get("id"),
                    "content": _tool_message_content(payload),
                }
            )
            # 只有真正执行过的调用才记账（被拒的调用在上面就已返回，不走这里）
            delta = state.record(
                name, args, ok=outcome["ok"], payload=payload, result_count=count
            )
            round_delta.retrieval_attempted |= delta.retrieval_attempted
            round_delta.evidence += delta.evidence
            round_delta.other |= delta.other
            if outcome["ok"]:
                round_ok = True

        # 定型结构（render）与 result_count 在回喂循环里才生成：这里补一帧，
        # 保证最后一轮工具卡也能拿到结构化结果，而不是等下一次事件。
        await emit()

        # 轮末结算（P0-1）：零结果熔断与连续失败提示由 TurnState 判定，
        # 循环只负责把说明追加到本轮工具结果之后（不能插在 tool_call 与结果之间）。
        for note in state.end_round(round_delta, round_ok=round_ok):
            if note.model_notice:
                post_tool_notices.append(
                    {"role": "system", "content": note.model_notice}
                )
            if note.notice:
                await _notice(note.notice)
        if state.no_progress_tripped and not state.notified.intersection(
            {"no_progress"}
        ):
            state.notified.add("no_progress")
            logger.warning(
                "agent_loop user=%s no_progress rounds=%d steps=%d limit=%d disabled=%s",
                ctx.user_id,
                round_no,
                len(result.steps),
                no_progress_limit,
                sorted(RETRIEVAL_TOOLS),
            )

        # 工具结果全部回喂之后，再补本轮的系统提示（保证 tool 结果紧跟 tool_call）
        if post_tool_notices:
            messages.extend(post_tool_notices)
    else:
        # 安全轮数天花板（防实现 bug 的兜底，正常任务不应触达）：
        # 一次强制总结（带剩余时间上限，失败即降级）
        summary_forced = True
        messages.append(
            {
                "role": "system",
                "content": "已达到安全轮数上限（防异常循环的兜底值），请立即输出最终结果，不要再调用工具。",
            }
        )
        await _notice("已达到安全轮数上限，停止继续调用工具，准备总结作答。")
        remaining_s = budget_s - elapsed_s()
        if remaining_s < 20:
            result.stopped_reason = "budget_exceeded"
            result.messages = messages
            result.llm_ms = int(llm_ms_total)
            logger.info(
                "agent_loop user=%s budget_exceeded_no_summary rounds=%d steps=%d",
                ctx.user_id,
                result.rounds_used,
                len(result.steps),
            )
            return result
        try:
            # 强制总结同样受剩余预算约束（2026-11-16）：超时上限取默认值与
            # 剩余时间的较小者，最少保 5s，失败即降级不重试。
            message = await timed_llm(
                chat_complete(
                    messages,
                    tools=None,
                    max_tokens=max_tokens,
                    timeout_s=min(SUMMARY_TIMEOUT_S, max(5.0, remaining_s)),
                    usage_sink=usage_sink,
                )
            )
            result.final_text = str(message.get("content") or "")
            result.stopped_reason = "rounds_exhausted"
        except AgentLLMError as exc:
            result.stopped_reason = "llm_error"
            result.llm_error = str(exc)
            result.messages = messages
            result.llm_ms = int(llm_ms_total)
            logger.warning(
                "agent_loop user=%s llm_error_in_summary rounds=%d steps=%d error=%s",
                ctx.user_id,
                result.rounds_used,
                len(result.steps),
                exc,
            )
            return result

    if summary_forced and state.forced:
        result.stopped_reason = "budget_forced"

    result.messages = messages
    result.usage = dict(usage_sink)
    result.llm_ms = int(llm_ms_total)
    result.disabled_tools = sorted(state.disabled)
    result.turn_state = state.snapshot()
    elapsed_ms = int((time.perf_counter() - started) * 1000)
    logger.info(
        "agent_loop user=%s rounds=%d steps=%d stopped=%s elapsed_ms=%d llm_ms=%d disabled=%s",
        ctx.user_id,
        result.rounds_used,
        len(result.steps),
        result.stopped_reason,
        elapsed_ms,
        result.llm_ms,
        result.disabled_tools,
    )
    return result


def _args_summary(arguments: dict[str, Any]) -> str:
    """把工具调用参数压成一行摘要（SSE 实时行展示用，不进模型上下文）。"""
    parts: list[str] = []
    for key, value in (arguments or {}).items():
        # 代码只露开头，避免整段贴进界面
        text = str(value).replace("\n", " ")[:60] if key == "code" else str(value)[:40]
        parts.append(f"{key}={text}")
    summary = ", ".join(parts[:4])
    return summary[:140]


TOOL_PRUNE_TRIGGER_CHARS = 60000  # 工具消息总字符超限才剪枝（≈37k token，正常任务不触发）
TOOL_PRUNE_KEEP_RECENT = 8        # 保留最近几条工具结果全文
TOOL_PRUNE_HEAD_CHARS = 4000      # 被剪枝结果保留的开头字符数
TOOL_PRUNE_TAIL_CHARS = 1000      # 被剪枝结果保留的结尾字符数（结论/数字常在尾部）
TOOL_PRUNE_MARKER = "早期工具结果已裁剪"  # 幂等标记：已剪过的结果不再处理


def _prune_old_tool_results(messages: list[dict[str, Any]]) -> int:
    """把较早的工具结果替换为「头 + 尾」占位（长任务上下文保护）。

    只在总量真的超限时才动（阈值 ≈37k token），不是每轮都砍；保留开头与结尾
    各一段——旧实现只留开头 400 字、把尾部（结论、数字、链接）整段丢掉，
    模型等于"忘了刚查到什么"，只能重新搜一遍。完整原文仍在消息 meta 里。
    返回剪枝条数。
    """
    tool_idx = [i for i, m in enumerate(messages) if m.get("role") == "tool"]
    if len(tool_idx) <= TOOL_PRUNE_KEEP_RECENT:
        return 0
    total_chars = sum(len(str(messages[i].get("content") or "")) for i in tool_idx)
    if total_chars <= TOOL_PRUNE_TRIGGER_CHARS:
        return 0
    pruned = 0
    for i in tool_idx[: -TOOL_PRUNE_KEEP_RECENT]:
        content = str(messages[i].get("content") or "")
        if len(content) <= TOOL_PRUNE_HEAD_CHARS + TOOL_PRUNE_TAIL_CHARS:
            continue
        if TOOL_PRUNE_MARKER in content:
            continue  # 幂等：已剪过的结果不再重复处理
        head = content[:TOOL_PRUNE_HEAD_CHARS]
        tail = content[-TOOL_PRUNE_TAIL_CHARS:]
        messages[i]["content"] = (
            head
            + f"\n…[{TOOL_PRUNE_MARKER}，原 {len(content)} 字；中段省略。"
            "这些结果已经用上了，不要重复抓取/检索同一来源，请基于已有信息作答]…\n"
            + tail
        )
        pruned += 1
    return pruned


def _tool_message_content(payload: Any) -> str:
    """把工具结果序列化为回喂模型的 JSON，保证合法且不超上限。

    超限时降级为 {truncated, head, tail}——保留开头与结尾两段，中段省略。
    只留开头（旧行为）会把结论、数字、链接全丢掉，模型以为没拿到内容，
    于是重搜同一个关键词；这里显式告诉模型"是截断，不是没有"。
    """
    text = json.dumps(payload, ensure_ascii=False)
    if len(text) <= TOOL_MESSAGE_MAX_CHARS:
        return text
    budget = TOOL_MESSAGE_MAX_CHARS - 600  # 留给字段名与说明
    head_chars = int(budget * 0.65)
    tail_chars = int(budget * 0.30)
    degraded = {
        "truncated": True,
        "notice": (
            f"原始结果超过 {TOOL_MESSAGE_MAX_CHARS} 字符，已截断：下面是开头与结尾两段，"
            "中段省略。需要细节请缩小范围重试（如减少 limit / max_chars），"
            "不要重新搜同一个关键词。"
        ),
        "original_chars": len(text),
        "head": text[:head_chars],
        "tail": text[-tail_chars:],
    }
    return json.dumps(degraded, ensure_ascii=False)


def _result_count(tool_name: str, payload: dict[str, Any]) -> int | None:
    if tool_name == "list_artifacts":
        value = payload.get("count")
        return int(value) if isinstance(value, int) else None
    for key in ("matches", "papers", "documents", "results"):
        value = payload.get(key)
        if isinstance(value, list):
            return len(value)
    if tool_name == "save_note":
        return 1
    return None


# 结果摘要上限：只用于聊天卡片展开，不参与模型上下文，不必太长
# 工具结果展示上限（只用于 UI 展开，不回喂模型）：给足全量，前端内滚动查看
RESULT_PREVIEW_MAX_CHARS = 20_000


def _clip_text(text: str, limit: int) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "…"


def _result_preview(tool_name: str, payload: Any) -> str:
    """把工具结果压成一段可读摘要，供聊天里的工具卡展开查看。

    只做展示（不回喂模型）：列表类工具给前 6 条标题，代码/命令给退出码与
    输出尾部，网页/文档给正文开头；认不出的结构退化为 JSON 截断。
    """
    if not isinstance(payload, dict):
        return _clip_text(str(payload or ""), 400)
    error = str(payload.get("error") or "").strip()
    if error:
        return _clip_text("失败：" + error, 400)

    for key in ("matches", "papers", "documents", "pages", "results", "items"):
        items = payload.get(key)
        if not isinstance(items, list):
            continue
        if not items:
            # 检索类工具明确返回空：直接给结论，别把原始 JSON 甩给用户；
            # 若是来源失败导致的空结果，必须把原因一并说出来（1D4）。
            status = source_status_note(payload)
            return "结果为空（0 条）" + (f"；{status}" if status else "")
        lines: list[str] = []
        for idx, item in enumerate(items[:6], 1):
            if isinstance(item, dict):
                title = str(
                    item.get("title")
                    or item.get("doc_title")
                    or item.get("filename")
                    or item.get("name")
                    or item.get("summary")
                    or ""
                ).strip()
                extra = item.get("year") or item.get("venue") or item.get("type") or ""
                if not extra and item.get("slug"):
                    extra = "wiki"
            else:
                title, extra = str(item).strip(), ""
            if not title:
                continue
            lines.append(f"{idx}. {title}" + (f"（{extra}）" if extra else ""))
        if not lines:
            continue
        if len(items) > 6:
            lines.append(f"…共 {len(items)} 条")
        status = source_status_note(payload)
        if status:
            lines.append(status)
        return _clip_text("\n".join(lines), RESULT_PREVIEW_MAX_CHARS)

    if tool_name == "list_artifacts":
        items = payload.get("artifacts") or []
        if not isinstance(items, list) or not items:
            return "还没有生成过产物"
        lines = [
            f"{idx}. {str(item.get('filename') or '').strip()}"
            for idx, item in enumerate(items[:6], 1)
            if isinstance(item, dict) and str(item.get("filename") or "").strip()
        ]
        if len(items) > 6:
            lines.append(f"…共 {len(items)} 个")
        return _clip_text("\n".join(lines), RESULT_PREVIEW_MAX_CHARS)

    if tool_name == "spawn_subagent":
        title = str(payload.get("title") or "子任务").strip()
        summary = str(payload.get("summary") or "").strip()
        return _clip_text(
            f"{title}：{summary}" if summary else f"{title}：（没有给出结论）",
            1200,
        )

    if tool_name == "job_status":
        if str(payload.get("status") or "") == "done":
            stdout = str(payload.get("stdout") or "").strip()
            code = payload.get("exit_code")
            parts = [f"退出码 {code}" if code is not None else "后台任务完成"]
            if stdout:
                parts.append(_clip_text(stdout[-400:], 400))
            return _clip_text("\n".join(parts), RESULT_PREVIEW_MAX_CHARS)
        return "后台任务运行中（可稍后再查或等待）"

    if tool_name == "run_shell" and payload.get("background"):
        return f"后台执行中（job {str(payload.get('job_id') or '')[:8]}）；用 job_status 查看结果"

    if tool_name in ("run_code", "run_shell"):
        code = payload.get("exit_code")
        parts = [f"退出码 {code}" if code is not None else "已执行"]
        stdout = str(payload.get("stdout") or "").strip()
        if stdout:
            parts.append(_clip_text(stdout[-400:], 400))
        stderr = str(payload.get("stderr") or "").strip()
        if stderr:
            parts.append("stderr：" + _clip_text(stderr[-300:], 300))
        artifacts = payload.get("artifacts") or []
        if isinstance(artifacts, list):
            names = [
                str(a.get("filename"))
                for a in artifacts
                if isinstance(a, dict) and a.get("filename")
            ]
            if names:
                parts.append("产物：" + "、".join(names[:5]))
        return _clip_text("\n".join(parts), RESULT_PREVIEW_MAX_CHARS)

    if tool_name == "read_document" and payload.get("title"):
        body = str(payload.get("full_text") or "").strip()
        head = _clip_text(body[:400], 400)
        return _clip_text(f"{payload['title']}\n{head}".strip(), RESULT_PREVIEW_MAX_CHARS)

    for key in ("stdout", "text", "content", "answer", "user_reply", "note"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return _clip_text(value, RESULT_PREVIEW_MAX_CHARS)

    return _clip_text(json.dumps(payload, ensure_ascii=False), RESULT_PREVIEW_MAX_CHARS)
