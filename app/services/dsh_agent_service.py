"""DSH agent 运行时适配（P1/P2）：调 lab-dsh 的 /run，把 NDJSON 事件转成
AgentLoopResult（与本地 run_agent_loop 同构），从而复用现有 SSE/落库/观测。

设计约束：
- 工具权限由 /internal/tools 按短期 JWT 校验；run_code 的确认事件经
  tool_gate 回投给聊天 SSE，用户点允许/拒绝后内部端点才继续。
- DSH 不可用时抛 DSHRuntimeError，由聊天层回退本地 loop。
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import httpx

from app.config import get_settings
from app.services.agent_loop import AgentLLMError, AgentLoopResult, _args_summary
from app.services.agent_tools import ToolContext
from app.services.tool_gate_service import get_tool_gate

logger = logging.getLogger(__name__)


class DSHRuntimeError(Exception):
    """DSH 运行时不可达/启动失败；调用方应回退本地 loop。"""


async def _health_ok(url: str) -> bool:
    try:
        async with httpx.AsyncClient(timeout=2.0) as client:
            resp = await client.get(f"{url.rstrip('/')}/health")
            return resp.status_code == 200
    except Exception:
        return False


def _short_tool_name(name: str) -> str:
    """mcp__lab__search_knowledge → search_knowledge（前端轨迹显示用）。"""
    if name.startswith("mcp__"):
        parts = name.split("__", 2)
        if len(parts) == 3:
            return parts[2]
    return name


def _result_count(tool_name: str, raw: Any) -> int | None:
    try:
        payload = json.loads(raw) if isinstance(raw, str) else raw
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None
    # /internal/tools 返回 execute_tool 包装 {tool, ok, result}
    inner = payload.get("result") if payload.get("tool") else payload
    if not isinstance(inner, dict):
        return None
    for key in ("matches", "papers", "documents"):
        value = inner.get(key)
        if isinstance(value, list):
            return len(value)
    return None


async def run_dsh_agent(
    ctx: ToolContext,
    *,
    system_prompt: str,
    user_message: str,
    tool_names: list[str],
    max_rounds: int | None = None,
    total_budget_s: float | None = None,
    max_tokens: int = 8192,
    on_step: Any = None,
    on_tool_frame: Any = None,
    before_tool: Any = None,
    confirm_tools: Any = None,
    pause_tracker: Any = None,
    artifact_verifier: Any = None,
    interactive_tools: Any = None,
) -> AgentLoopResult:
    """执行一次 DSH agent 任务。签名与 run_agent_loop 对齐，供聊天层无感切换。"""
    settings = get_settings()
    url = settings.dsh_runtime_url.rstrip("/")
    if not ctx.agent_token:
        raise DSHRuntimeError("缺少工具桥 token")
    if not await _health_ok(url):
        raise DSHRuntimeError("dsh-runtime 健康检查失败")

    budget = float(total_budget_s or settings.agent_total_budget_s)
    result = AgentLoopResult(final_text="")
    usage = {"prompt_tokens": 0, "completion_tokens": 0}
    steps_by_call: dict[str, dict[str, Any]] = {}
    session_id: str | None = None

    async def emit() -> None:
        if on_step is None:
            return
        try:
            await on_step([dict(step) for step in result.steps])
        except Exception:
            logger.warning("dsh on_step callback failed", exc_info=True)

    payload: dict[str, Any] = {
        "task": user_message,
        "token": ctx.agent_token,
        "timeout_s": int(budget),
        # 聊天层系统提示词：运行时以 --patch 覆盖 lab profile 的 personaPrefix，
        # 否则 DSH 只用 profile 里的短提示词，聊天侧约束（回答格式等）全部失效
        "systemPrompt": system_prompt,
    }
    if ctx.agent_session_id:
        payload["sessionId"] = ctx.agent_session_id
    headers = {}
    runtime_token = getattr(settings, "dsh_runtime_token", "") or ""
    if runtime_token:
        headers["X-Runtime-Token"] = runtime_token

    request_id = ctx.agent_request_id or ""
    gate_queue = get_tool_gate().register(request_id) if request_id else None
    line_queue: asyncio.Queue[str | None] = asyncio.Queue()

    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(connect=5.0, read=budget + 10, write=10.0, pool=5.0)
        ) as client, client.stream(
            "POST", f"{url}/run", json=payload, headers=headers
        ) as resp:
            if resp.status_code != 200:
                body = (await resp.aread()).decode("utf-8", "ignore")[:200]
                raise DSHRuntimeError(f"dsh-runtime HTTP {resp.status_code}: {body}")

            async def _pump() -> None:
                try:
                    async for raw_line in resp.aiter_lines():
                        await line_queue.put(raw_line)
                finally:
                    await line_queue.put(None)

            pump = asyncio.ensure_future(_pump())
            try:
                while True:
                    # 审批事件先推给聊天流（用户点允许/拒绝后端点才会继续）
                    if gate_queue is not None:
                        while not gate_queue.empty():
                            frame = gate_queue.get_nowait()
                            if on_tool_frame is not None:
                                await on_tool_frame(frame)
                    try:
                        line = await asyncio.wait_for(line_queue.get(), timeout=0.2)
                    except TimeoutError:
                        continue
                    if line is None:
                        break
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    kind = event.get("type")
                    if kind == "session":
                        session_id = str(event.get("sessionId") or "")
                        result.session_id = session_id or None
                    elif kind == "status":
                        phase = event.get("phase")
                        if phase == "step_end":
                            usage_event = event.get("usage") or {}
                            usage["prompt_tokens"] += int(
                                usage_event.get("inputTokens") or 0
                            )
                            usage["completion_tokens"] += int(
                                usage_event.get("outputTokens") or 0
                            )
                        result.rounds_used = max(
                            result.rounds_used, int(event.get("turn") or 0)
                        )
                    elif kind == "tool_call":
                        name = _short_tool_name(str(event.get("tool") or ""))
                        call_id = str(event.get("callId") or "")
                        step = {
                            "idx": len(result.steps) + 1,
                            "round": int(event.get("turn") or result.rounds_used or 1),
                            "tool": name,
                            "status": "running",
                            "args_summary": _args_summary(
                                event.get("input")
                                if isinstance(event.get("input"), dict)
                                else {}
                            ),
                        }
                        result.steps.append(step)
                        if call_id:
                            steps_by_call[call_id] = step
                        await emit()
                    elif kind == "tool_result":
                        step = steps_by_call.get(str(event.get("callId") or ""))
                        if step is not None:
                            ok = event.get("status") == "completed"
                            step.update({"status": "ok" if ok else "failed", "ok": ok})
                            count = _result_count(step["tool"], event.get("result"))
                            if count is not None:
                                step["result_count"] = count
                            if ok:
                                # 保留完整结果供产物卡/落库复用
                                try:
                                    payload_result = json.loads(event.get("result"))
                                except (json.JSONDecodeError, TypeError):
                                    payload_result = None
                                if (
                                    isinstance(payload_result, dict)
                                    and payload_result.get("tool") == step["tool"]
                                ):
                                    result.tool_results.append(
                                        {
                                            "tool": step["tool"],
                                            "result": payload_result.get("result"),
                                        }
                                    )
                            await emit()
                    elif kind == "text":
                        text = str(event.get("text") or "")
                        if text.strip():
                            result.final_text = text
                    elif kind == "final":
                        text = str(event.get("text") or "")
                        if text.strip():
                            result.final_text = text
                        reason = event.get("reason") or {}
                        kind_reason = str(reason.get("kind") or "completed")
                        result.stopped_reason = {
                            "completed": "final_answer",
                            "canceled": "stopped",
                            "max_tokens": "token_budget_forced",
                            "error": "llm_error",
                        }.get(kind_reason, kind_reason)
                    elif kind == "runtime_timeout":
                        result.stopped_reason = "budget_exceeded"
                    elif kind == "runtime_exit":
                        code = event.get("code")
                        if code not in (0, None) and result.stopped_reason == "final_answer":
                            result.stopped_reason = "llm_error"
                            result.llm_error = f"dsh exited {code}"
            finally:
                pump.cancel()
    except DSHRuntimeError:
        raise
    except (httpx.HTTPError, OSError) as exc:
        raise DSHRuntimeError(f"dsh-runtime 请求失败: {type(exc).__name__}") from exc
    finally:
        if request_id:
            get_tool_gate().unregister(request_id)

    if not result.final_text:
        raise AgentLLMError("DSH 未返回最终文本")
    result.usage = usage
    if steps_by_call:
        # 未收到结果的调用标记失败，前端不留 running
        for step in result.steps:
            if step.get("status") == "running":
                step.update({"status": "failed", "ok": False})
    logger.info(
        "dsh_agent user=%s session=%s steps=%d stopped=%s tokens=%s",
        ctx.user_id,
        session_id,
        len(result.steps),
        result.stopped_reason,
        usage,
    )
    return result
