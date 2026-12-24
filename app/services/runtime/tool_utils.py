"""Reusable LLM HTTP/SSE callers, result container, and tool-output formatters.

Extracted from legacy ``app/services/agent_loop.py`` so Runtime v2, workflows,
subagents, and evals share one lightweight module with zero v1 loop dependency.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

from app.config import get_settings
from app.services.agentlens_observability import llm_span as _agentlens_llm_span
from app.services.tool_render import source_status_note

LLM_TIMEOUT_S = 180.0
SUMMARY_TIMEOUT_S = 60.0
LLM_RETRY_BACKOFF_S = 1.5
RETRYABLE_STATUS = {429, 500, 502, 503, 504, 529}
TOOL_MESSAGE_MAX_CHARS = 12000
RESULT_PREVIEW_MAX_CHARS = 20_000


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
    tool_results: list[dict[str, Any]] = field(default_factory=list)
    llm_error: str | None = None
    disabled_tools: list[str] = field(default_factory=list)
    usage: dict[str, int] = field(default_factory=dict)
    llm_ms: int = 0
    turn_state: dict[str, Any] = field(default_factory=dict)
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
            break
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
    """非流式 LLM 调用（AgentLens 打点包装）。"""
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
    """流式 LLM 调用实现：内容 token 经 on_token 实时回调，返回与非流式同构的消息。"""
    settings = get_settings()
    if not settings.llm_api_key:
        raise AgentLLMError("LLM API key is not configured")
    if on_token is None:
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
                        if on_token is not None and not has_tool_calls:
                            await on_token(token)
            if reasoning_buffer and on_reasoning is not None:
                await on_reasoning("".join(reasoning_buffer), reasoning_chars)
                reasoning_buffer.clear()
            content = "".join(content_parts)
            if not content.strip() and not has_tool_calls:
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
    """流式 LLM 调用（AgentLens 打点包装）。"""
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


def _args_summary(arguments: dict[str, Any]) -> str:
    """把工具调用参数压成一行摘要（SSE 实时行展示用，不进模型上下文）。"""
    parts: list[str] = []
    for key, value in (arguments or {}).items():
        text = str(value).replace("\n", " ")[:60] if key == "code" else str(value)[:40]
        parts.append(f"{key}={text}")
    summary = ", ".join(parts[:4])
    return summary[:140]


def _tool_message_content(payload: Any) -> str:
    """把工具结果序列化为回喂模型的 JSON，保证合法且不超上限。"""
    text = json.dumps(payload, ensure_ascii=False)
    if len(text) <= TOOL_MESSAGE_MAX_CHARS:
        return text
    budget = TOOL_MESSAGE_MAX_CHARS - 600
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


def _clip_text(text: str, limit: int) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "…"


def _result_preview(tool_name: str, payload: Any) -> str:
    """把工具结果压成一段可读摘要，供聊天里的工具卡展开查看。"""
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
