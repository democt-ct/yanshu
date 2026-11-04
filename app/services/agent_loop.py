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
- 轮数耗尽 / 时间预算见底：强制进入"只许作答"的总结轮（不带工具清单），
  总结轮失败 → 抛 AgentLLMError；
- 预算用尽时总结轮也无法进行：final_text 为空，stopped_reason 如实记录。
"""

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

from app.config import get_settings
from app.services.agent_tools import TOOL_REGISTRY, ToolContext, execute_tool

logger = logging.getLogger(__name__)

LLM_TIMEOUT_S = 180.0
# 总结轮只给一次机会且受总预算约束：超时即降级出结果，绝不无限重试。
# （用户体验硬规则：总等待时间必须有明确上界，超过 5 分钟的结果没有价值。）
SUMMARY_TIMEOUT_S = 60.0
# 预算见底阈值：剩余时间 ≤ 此值即收走工具只许作答。75s（PLAN 模块 C 实测
# 校准）：推理型模型无工具作答一轮需要 30-60s+，60s 阈值下作答/总结轮屡次
# ReadTimeout（自动升级路径 3/3 复现）。
BUDGET_FORCED_REMAINING_S = 75.0
LLM_RETRY_BACKOFF_S = 1.5
RETRYABLE_STATUS = {429, 500, 502, 503, 504}
# 回喂模型的单条工具结果上限：超限降级为预览并显式告知，绝不无提示腰斩
# （模型必须知道证据被截断了，否则会把半篇论文当完整证据）。
TOOL_MESSAGE_MAX_CHARS = 12000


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
    # final_answer / rounds_exhausted / budget_forced / llm_error
    tool_results: list[dict[str, Any]] = field(default_factory=list)
    llm_error: str | None = None
    # 成本观测（PLAN-PPT 批次3）：全循环 LLM 用量累计 {"prompt_tokens", "completion_tokens"}
    usage: dict[str, int] = field(default_factory=dict)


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


async def chat_complete(
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None = None,
    *,
    max_tokens: int = 8192,
    temperature: float = 0.3,
    timeout_s: float = LLM_TIMEOUT_S,
    usage_sink: dict[str, int] | None = None,
) -> dict[str, Any]:
    """非流式 LLM 调用：网络/超时/可重试状态码各重试一次，其余直接失败。"""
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
                return _parse_llm_message(data)
            last_error = f"HTTP {resp.status_code}"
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


async def run_agent_loop(
    ctx: ToolContext,
    *,
    system_prompt: str,
    user_message: str,
    tool_names: list[str],
    max_rounds: int = 6,
    total_budget_s: float = 240.0,
    max_tokens: int = 8192,
    on_step: Callable[[list[dict[str, Any]]], Awaitable[None]] | None = None,
    before_tool: Callable[[str, dict[str, Any], dict[str, Any]], Awaitable[bool]] | None = None,
    confirm_tools: set[str] | None = None,
    pause_tracker: dict[str, float] | None = None,
    artifact_verifier: Callable[[list[dict[str, Any]]], Awaitable[list[str]]] | None = None,
    interactive_tools: dict[str, Callable[[dict[str, Any], dict[str, Any]], Awaitable[dict[str, Any]]]] | None = None,
) -> AgentLoopResult:
    """执行一次 agent 循环。

    本函数不向调用方抛 LLM 失败：AgentLLMError 在循环内捕获并记录在
    result.llm_error，已产生的工具轨迹完整保留，供调用方降级使用。

    on_step：工具开始/结束时回调当前轨迹快照（供前端轮询实时展示进度）；
    回调自身的异常只记日志，绝不影响循环。

    before_tool + confirm_tools：重型工具执行前确认钩子（PLAN-PPT 批次2）——
    名单内工具在执行前 await before_tool(name, args, step)，False = 用户未确认，
    工具记失败"未确认跳过"，循环继续不中断。
    pause_tracker：{"total": 秒} 累加器——确认等待等"非执行耗时"计入此处，
    从总预算时钟中扣除（用户思考不烧执行预算）。
    """
    started = time.perf_counter()
    result = AgentLoopResult(final_text="")
    usage_sink = {"prompt_tokens": 0, "completion_tokens": 0}
    tools = _tool_payload(tool_names)
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_message},
    ]

    async def emit() -> None:
        if on_step is None:
            return
        try:
            await on_step([dict(step) for step in result.steps])
        except Exception:
            logger.warning("agent_loop on_step callback failed", exc_info=True)

    all_tools_failed_streak = 0
    budget_forced = False
    summary_forced = False

    def elapsed_s() -> float:
        paused = pause_tracker.get("total", 0.0) if pause_tracker else 0.0
        return time.perf_counter() - started - paused

    for round_no in range(1, max_rounds + 1):
        result.rounds_used = round_no
        # 总时长硬上限：到点立即停手，不再调用 LLM（由调用方降级出结果），
        # 保证用户等待时间有明确上界。
        if elapsed_s() >= total_budget_s:
            result.stopped_reason = "budget_exceeded"
            logger.info(
                "agent_loop user=%s budget_exceeded rounds=%d steps=%d elapsed=%.0fs",
                ctx.user_id,
                result.rounds_used,
                len(result.steps),
                elapsed_s(),
            )
            break
        if not budget_forced and total_budget_s - elapsed_s() <= BUDGET_FORCED_REMAINING_S:
            # 时间预算见底：收走工具，只允许作答
            budget_forced = True
            messages.append(
                {
                    "role": "system",
                    "content": "时间预算即将耗尽，请立即基于已有信息输出最终结果，不要再调用工具。",
                }
            )
        use_tools = None if budget_forced else tools

        try:
            message = await chat_complete(
                messages, tools=use_tools, max_tokens=max_tokens, usage_sink=usage_sink
            )
        except AgentLLMError as exc:
            result.stopped_reason = "llm_error"
            result.llm_error = str(exc)
            result.messages = messages
            logger.warning(
                "agent_loop user=%s llm_error rounds=%d steps=%d error=%s",
                ctx.user_id,
                result.rounds_used,
                len(result.steps),
                exc,
            )
            return result
        messages.append(message)
        calls = message.get("tool_calls") or []

        # 预算见底轮模型仍幻觉 tool_calls（实测 MiniMax 推理模型偶发）：
        # 拒绝执行——否则这批调用会烧光剩余时间，强制总结轮只剩十几秒必然
        # ReadTimeout（自动升级路径两次实测）。跳过执行直接进下一轮/强制总结，
        # 把剩余预算留给作答。
        if calls and budget_forced:
            logger.info(
                "agent_loop user=%s budget_forced_tool_calls_ignored rounds=%d tools=%d",
                ctx.user_id,
                result.rounds_used,
                len(calls),
            )
            messages.append(
                {
                    "role": "system",
                    "content": "时间预算已耗尽，本次工具调用被拒绝。请立即基于已有信息输出最终结果。",
                }
            )
            continue

        if not calls:
            result.final_text = str(message.get("content") or "")
            result.stopped_reason = (
                "budget_forced" if budget_forced else "final_answer"
            )
            break

        round_ok = False
        # 并行执行本轮全部工具调用（PLAN 阶段 4.2）：结果必须按 tool_call_id
        # 严格回喂——按原始 calls 顺序组装 tool 消息，保证每个结果只回给它
        # 自己的调用，杜绝"题目与摘要混淆"式的错配。
        parsed_calls: list[tuple[dict[str, Any], str, dict[str, Any], dict[str, Any]]] = []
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
            step = {
                "idx": len(result.steps) + 1,
                "round": round_no,
                "tool": name,
                "status": "running",
                # 参数摘要：聊天 SSE 实时展示用（"正在调用 search_web_papers(query=…, limit 5)"）
                "args_summary": _args_summary(arguments),
            }
            result.steps.append(step)
            parsed_calls.append((call, name, arguments, step))
        if len(parsed_calls) > 1:
            await emit()  # 一次播报整组并行调用

        # 单工具预算（PLAN 阶段 4.3）：最多占 1/3 总时间，防慢工具吃光预算
        tool_deadline_s = max(1.0, total_budget_s / 3.0)

        async def _run_one(
            call: dict[str, Any],
            name: str,
            arguments: dict[str, Any],
            step: dict[str, Any],
            _solo: int = len(parsed_calls),
            _deadline: float = tool_deadline_s,
        ) -> tuple[dict[str, Any], dict[str, Any]]:
            t0 = time.perf_counter()
            if _solo == 1:
                await emit()  # 单调用保持原有的"正在调用 X"即时播报
            if interactive_tools and name in interactive_tools:
                # 交互工具（ask_user 等）：钩子全权接管，返回即 outcome，不走执行层（回路批次4）
                outcome = await interactive_tools[name](arguments, step)
                step.update({
                    "status": "ok" if outcome["ok"] else "failed",
                    "ok": outcome["ok"],
                    "elapsed_ms": int((time.perf_counter() - t0) * 1000),
                })
                return call, outcome
            if before_tool is not None and confirm_tools and name in confirm_tools:
                allowed = await before_tool(name, arguments, step)
                if not allowed:
                    step.update({"status": "failed", "ok": False, "elapsed_ms": 0})
                    return call, {
                        "ok": False,
                        "error": "用户未确认，本次工具调用已跳过",
                    }
            try:
                outcome = await asyncio.wait_for(
                    execute_tool(name, arguments, ctx), timeout=_deadline
                )
            except TimeoutError:
                outcome = {"ok": False, "error": f"工具执行超过 {_deadline:.0f}s 被终止"}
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
                }
            )
            return call, outcome

        outcomes = await asyncio.gather(
            *(_run_one(call, name, arguments, step) for call, name, arguments, step in parsed_calls)
        )
        await emit()
        for (_call, name, _args, step), (call_ref, outcome) in zip(
            parsed_calls, outcomes, strict=True
        ):
            if call_ref is not _call:  # 防御：错配立即暴露而不是静默喂错
                raise RuntimeError("tool_call 结果与调用顺序错配")
            payload = outcome.get("result") if outcome["ok"] else {"error": outcome.get("error")}
            if outcome["ok"] and isinstance(payload, dict):
                step["result_count"] = _result_count(name, payload)
                result.tool_results.append({"tool": name, "result": payload})
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call_ref.get("id"),
                    "content": _tool_message_content(payload),
                }
            )
            if outcome["ok"]:
                round_ok = True

        all_tools_failed_streak = 0 if round_ok else all_tools_failed_streak + 1
        if all_tools_failed_streak >= 2:
            messages.append(
                {
                    "role": "system",
                    "content": "检测到工具连续调用失败，请停止重试同类操作：改用其他工具，或直接基于已有资料给出结论。",
                }
            )
    else:
        # 轮数耗尽且模型始终未停手 → 一次强制总结（带剩余时间上限，失败即降级）
        summary_forced = True
        messages.append(
            {
                "role": "system",
                "content": "已达到最大工具调用轮数，请立即输出最终结果，不要再调用工具。",
            }
        )
        remaining_s = total_budget_s - elapsed_s()
        if remaining_s < 20:
            result.stopped_reason = "budget_exceeded"
            result.messages = messages
            logger.info(
                "agent_loop user=%s budget_exceeded_no_summary rounds=%d steps=%d",
                ctx.user_id,
                result.rounds_used,
                len(result.steps),
            )
            return result
        try:
            message = await chat_complete(
                messages,
                tools=None,
                max_tokens=max_tokens,
                timeout_s=min(SUMMARY_TIMEOUT_S, remaining_s),
                usage_sink=usage_sink,
            )
            result.final_text = str(message.get("content") or "")
            result.stopped_reason = "rounds_exhausted"
        except AgentLLMError as exc:
            result.stopped_reason = "llm_error"
            result.llm_error = str(exc)
            result.messages = messages
            logger.warning(
                "agent_loop user=%s llm_error_in_summary rounds=%d steps=%d error=%s",
                ctx.user_id,
                result.rounds_used,
                len(result.steps),
                exc,
            )
            return result

    if summary_forced and budget_forced:
        result.stopped_reason = "budget_forced"

    result.messages = messages
    result.usage = dict(usage_sink)
    elapsed_ms = int((time.perf_counter() - started) * 1000)
    logger.info(
        "agent_loop user=%s rounds=%d steps=%d stopped=%s elapsed_ms=%d",
        ctx.user_id,
        result.rounds_used,
        len(result.steps),
        result.stopped_reason,
        elapsed_ms,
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


def _tool_message_content(payload: Any) -> str:
    """把工具结果序列化为回喂模型的 JSON，保证合法且不超上限。

    超限时降级为 {"truncated": true, "preview": ...}——预览本身也是合法
    JSON 字符串的一部分，模型能明确知道"结果被截断了，这只是前一部分"。
    """
    text = json.dumps(payload, ensure_ascii=False)
    if len(text) <= TOOL_MESSAGE_MAX_CHARS:
        return text
    budget = TOOL_MESSAGE_MAX_CHARS - 400
    degraded = {
        "truncated": True,
        "notice": (
            f"原始结果超过 {TOOL_MESSAGE_MAX_CHARS} 字符已截断，以下为前部分内容"
            "的纯文本预览；如需完整内容请缩小范围重试（如减少 limit / max_chars）。"
        ),
        "original_chars": len(text),
        "preview": text[:budget],
    }
    return json.dumps(degraded, ensure_ascii=False)


def _result_count(tool_name: str, payload: dict[str, Any]) -> int | None:
    for key in ("matches", "papers", "documents"):
        value = payload.get(key)
        if isinstance(value, list):
            return len(value)
    if tool_name == "save_note":
        return 1
    return None
