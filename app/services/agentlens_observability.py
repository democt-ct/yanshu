"""AgentLens 观测钩子（阶段 4.1）：把 agent 循环的 LLM/工具调用上报到自托管
AgentLens 平台（http://127.0.0.1:8800，可用 AGENTLENS_ENDPOINT 覆盖）。

零侵入纪律（本模块存在的唯一理由）：
- 所有入口内部吞异常并降级为 no-op——SDK 缺失、服务端没开、网络失败、
  打点代码自身的 bug，都不允许影响 yanshu 业务（最多丢一条观测数据）；
- 无活动 trace 时所有 span 打点自动直通（no-op），评测/工具直调等路径零开销；
- 配置全部走环境变量：AGENTLENS_ENDPOINT（默认 http://127.0.0.1:8800）、
  AGENTLENS_ENABLED（默认开，"0/false/no/off" 关闭）。project_id 固定 "yanshu"。

与 yanshu 自有观测（stage_timer / pipeline_observability）的关系：
- 那套机制落 PostgreSQL 业务表并喂前端时间线（stage 语义），保持不动；
- 本模块把同一执行过程按 AgentLens 契约（trace + llm/tool/retrieval span 树）
  异步上报到独立平台，两边互不感知。

SDK：agentlens（agent-lens/sdk，仅标准库）。容器镜像未安装 SDK 时自动降级，
补装方式见 agent-lens 仓库 sdk/README.md（不需要改本文件）。
"""

from __future__ import annotations

import contextvars
import json
import logging
import os
import threading
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from typing import Any

logger = logging.getLogger("yanshu.agentlens")

DEFAULT_ENDPOINT = "http://127.0.0.1:8800"
PROJECT_ID = "yanshu"
_TRACE_HEADER = "x-agentlens-trace-id"

# 上报字段截断上限（字符）：防止大检索结果/长上下文撑爆上报队列与 SQLite。
# 只影响 AgentLens 面板展示，不影响回喂模型的消息体。
_MAX_INPUT_CHARS = 60_000
_MAX_OUTPUT_CHARS = 60_000
_MAX_QUERY_CHARS = 2_000

# 检索类工具 → span_type="retrieval"（其余工具 → "tool"）。
# 口径：对外部/库内证据源取证的调用算 retrieval；动作类（存笔记/跑代码/
# 导出/派子智能体）算 tool。
_RETRIEVAL_TOOLS = frozenset(
    {"search_knowledge", "search_web", "search_web_papers", "read_document", "fetch_web_page"}
)

# ── 单例 tracer（惰性创建；失败永久降级，进程内不再重试）────────────────
_tracer: Any = None
_tracer_state = "unchecked"  # unchecked / ok / disabled / no-sdk / error
_lock = threading.Lock()

# ── 请求上下文 ────────────────────────────────────────────────────────────
# 评测缝合协议：SSE 入口从 X-AgentLens-Trace-Id 读到的 trace_id。
_cv_preferred_trace_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "agentlens_preferred_trace_id", default=None
)
# 活动 trace 深度（TraceScope 嵌套计数）：>0 说明已在 trace 里（子智能体）。
_cv_trace_depth: contextvars.ContextVar[int] = contextvars.ContextVar(
    "agentlens_trace_depth", default=0
)
# 当前活动 trace 句柄（供 set_trace_hook_summary 写入 hook_summary）
_cv_active_trace_handle: contextvars.ContextVar[Any] = contextvars.ContextVar(
    "agentlens_active_trace_handle", default=None
)
# 活动 llm span 深度：chat_stream 降级内部会转调 chat_complete，用深度避免
# 一次逻辑调用被记成两条嵌套 llm span。
_cv_llm_depth: contextvars.ContextVar[int] = contextvars.ContextVar(
    "agentlens_llm_depth", default=0
)


def _enabled() -> bool:
    raw = (os.getenv("AGENTLENS_ENABLED") or "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def _endpoint() -> str:
    return (os.getenv("AGENTLENS_ENDPOINT") or "").strip() or DEFAULT_ENDPOINT


def _get_tracer() -> Any:
    """惰性单例；SDK 缺失/初始化失败 → 返回 None 并永久停用（不再逐请求尝试）。"""
    global _tracer, _tracer_state
    if _tracer_state == "ok":
        return _tracer
    if _tracer_state != "unchecked":
        return None
    with _lock:
        if _tracer_state != "unchecked":
            return _tracer if _tracer_state == "ok" else None
        if not _enabled():
            _tracer_state = "disabled"
            return None
        try:
            import agentlens  # 延迟导入：SDK 缺失时整个观测面静默停用

            _tracer = agentlens.Tracer(
                endpoint=_endpoint(),
                project_id=PROJECT_ID,
            )
            _tracer_state = "ok"
        except Exception as exc:  # noqa: BLE001 —— 观测不可用绝不能影响业务
            logger.info("AgentLens SDK 不可用，观测上报停用：%s", exc)
            _tracer, _tracer_state = None, "no-sdk"
        return _tracer


def _display_query(user_query: Any) -> Any:
    """面板展示用的问题原文。

    yanshu 会把知识库快照拼在用户消息前面（以「## 用户知识库快照」开头，空行后才是真正的问题），
    直接上报会让列表里满屏都是快照。这里只取最后一个空行分隔的段落；不是这种格式就原样返回。
    """
    with suppress(Exception):
        text = str(user_query or "").strip()
        if text.startswith("## 用户知识库快照"):
            parts = [p.strip() for p in text.split("\n\n") if p.strip()]
            if parts:
                return parts[-1]
    return user_query


def _clip_text(text: Any, limit: int) -> str | None:
    with suppress(Exception):
        value = str(text or "")
        if len(value) <= limit:
            return value or None
        return value[:limit] + f"…[截断，原 {len(value)} 字符]"
    return None


def _clip_structure(value: Any, limit: int = _MAX_INPUT_CHARS) -> Any:
    """JSON 结构截断：序列化超限时降级为头片段，保证上报 payload 有界。"""
    try:
        text = json.dumps(value, ensure_ascii=False, default=str)
    except Exception:  # noqa: BLE001 —— 不可序列化的输入直接给字符串摘要
        return _clip_text(value, 2_000)
    if len(text) <= limit:
        return value
    return {
        "truncated": True,
        "original_chars": len(text),
        "head": text[:limit],
    }


def start_trace_from_headers(headers: Any) -> str | None:
    """读 X-AgentLens-Trace-Id（评测缝合协议）；没有就自动生成一个。

    结果记入请求上下文：本次请求里 run_agent_loop 开 trace 时优先采用。
    返回 trace_id；任何异常返回 None（业务无感知）。
    """
    try:
        raw = headers.get(_TRACE_HEADER) if headers is not None else None
        tid = str(raw or "").strip()
        # 只接受十六进制/连字符形态（uuid4 hex 与带连字符变体都放行）
        if not tid or len(tid) > 64 or not all(c in "0123456789abcdefABCDEF-" for c in tid):
            tid = uuid.uuid4().hex
        _cv_preferred_trace_id.set(tid)
        return tid
    except Exception:  # noqa: BLE001 —— header 解析失败不影响业务
        return None


def ensure_trace_id() -> str | None:
    """返回本次请求的轨迹 id；上下文里没有就生成一个并记入。

    供拿不到循环返回值的收尾点使用（如工作流桥接的 [RUN] 事件）：
    后台任务创建时会复制当前上下文，循环入口会用同一个 id 开 trace。
    AgentLens 关闭或异常时返回 None（业务无感知）。
    """
    try:
        if not _enabled():
            return None
        tid = _cv_preferred_trace_id.get()
        if not tid:
            tid = uuid.uuid4().hex
            _cv_preferred_trace_id.set(tid)
        return tid
    except Exception:  # noqa: BLE001
        return None


class TraceScope:
    """run_agent_loop 的 trace 生命周期包装（with 语法，同步上下文管理器）。

    用法：
        with trace_scope(user_query=..., session_id=..., result_out=...) as scope:
            result = await _impl(...)
            scope.finish(result)

    - AgentLens 停用/不可用 → handle 为 None，全部方法 no-op；
    - 已在 trace 里（子智能体嵌套调用）→ 不另开 trace，span 归入父 trace；
    - 业务异常 → SDK 自动把 trace 标 ERROR 并原样上抛，本类不吞不拦。
    """

    __slots__ = (
        "_handle",
        "_result_out",
        "_depth_token",
        "_handle_token",
        "_user_query",
        "_session_id",
        "_scenario_id",
        "_scenario_version",
    )

    def __init__(
        self,
        *,
        user_query: str | None,
        session_id: str | None,
        result_out: Any = None,
        scenario_id: str | None = None,
        scenario_version: str | None = None,
    ) -> None:
        self._handle: Any = None
        self._result_out = result_out
        self._depth_token: contextvars.Token | None = None
        self._handle_token: contextvars.Token | None = None
        self._user_query = _clip_text(_display_query(user_query), _MAX_QUERY_CHARS)
        self._session_id = session_id
        self._scenario_id = scenario_id or None
        self._scenario_version = scenario_version or None

    def __enter__(self) -> TraceScope:
        tracer = _get_tracer()
        if tracer is None:
            return self
        depth = _cv_trace_depth.get()
        if depth > 0:
            return self  # 子智能体：不另开 trace
        try:
            try:
                handle = tracer.trace(
                    "agent_loop",
                    trace_id=_cv_preferred_trace_id.get(),
                    session_id=self._session_id,
                    user_query=self._user_query,
                    scenario_id=self._scenario_id,
                    scenario_version=self._scenario_version,
                )
            except TypeError:
                handle = tracer.trace(
                    "agent_loop",
                    trace_id=_cv_preferred_trace_id.get(),
                    session_id=self._session_id,
                    user_query=self._user_query,
                )
            handle.__enter__()
        except Exception as exc:  # noqa: BLE001 —— 开 trace 失败不影响业务
            logger.debug("AgentLens 开 trace 失败：%s", exc)
            return self
        self._handle = handle
        self._depth_token = _cv_trace_depth.set(depth + 1)
        self._handle_token = _cv_active_trace_handle.set(handle)
        if self._result_out is not None:
            with suppress(Exception):
                self._result_out.trace_id = handle.id
        return self

    def set_hook_summary(self, summary: dict[str, Any] | None) -> None:
        """写入本轮 Hook 实质治理动作汇总（空字典不写，异常静默）。"""
        if self._handle is None or not summary:
            return
        with suppress(Exception):
            clean = {k: v for k, v in summary.items() if v}
            if not clean:
                return
            if hasattr(self._handle, "set_hook_summary"):
                self._handle.set_hook_summary(clean)
            else:
                self._handle.hook_summary = clean

    def finish(self, result: Any) -> None:
        """正常结束时写 trace.output 与状态；任何失败静默跳过。"""
        if self._handle is None:
            return
        with suppress(Exception):
            result.trace_id = self._handle.id
        with suppress(Exception):
            output = _clip_text(getattr(result, "final_text", None), _MAX_OUTPUT_CHARS)
            if output:
                self._handle.output = output
            if getattr(result, "llm_error", None):
                self._handle.status = "ERROR"

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        if self._handle_token is not None:
            with suppress(Exception):
                _cv_active_trace_handle.reset(self._handle_token)
            self._handle_token = None
        if self._depth_token is not None:
            with suppress(Exception):
                _cv_trace_depth.reset(self._depth_token)
            self._depth_token = None
        if self._handle is None:
            return False
        try:
            # 取消/异常路径补写已有产物，面板能看到中断前产出
            if self._handle.output is None and self._result_out is not None:
                output = _clip_text(
                    getattr(self._result_out, "final_text", None), _MAX_OUTPUT_CHARS
                )
                if output:
                    self._handle.output = output
            self._handle.__exit__(exc_type, exc, tb)
        except Exception:  # noqa: BLE001 —— 收 trace 失败不影响业务
            logger.debug("AgentLens 收 trace 失败", exc_info=True)
        return False  # 异常原样上抛


def trace_scope(
    *,
    user_query: str | None,
    session_id: str | None,
    result_out: Any = None,
    scenario_id: str | None = None,
    scenario_version: str | None = None,
) -> TraceScope:
    """构造 TraceScope（AgentLens 关闭时同样返回对象，内部自动 no-op）。"""
    return TraceScope(
        user_query=user_query,
        session_id=session_id,
        result_out=result_out,
        scenario_id=scenario_id,
        scenario_version=scenario_version,
    )


def set_trace_hook_summary(summary: dict[str, Any] | None) -> None:
    """在当前活动 trace 上写入 hook_summary（无活动 trace 时静默跳过）。"""
    if not summary:
        return
    with suppress(Exception):
        handle = _cv_active_trace_handle.get()
        if handle is None:
            return
        clean = {k: v for k, v in summary.items() if v}
        if not clean:
            return
        if hasattr(handle, "set_hook_summary"):
            handle.set_hook_summary(clean)
        else:
            handle.hook_summary = clean


def record_hook_span(
    name: str,
    *,
    stage: str,
    action: str,
    detail: dict[str, Any] | None = None,
    status: str = "SUCCESS",
) -> None:
    """记录一条 span_type='hook' 的治理介入 span（非阻塞、异常静默）。"""
    with suppress(Exception):
        tracer = _get_tracer()
        if tracer is None or _cv_trace_depth.get() == 0:
            return
        span = tracer.span(name, "hook")
        with span:
            span.input = _clip_structure({"stage": stage, "action": action})
            span.output = _clip_structure(detail or {"action": action})
            span.status = status


def build_runtime_hook_observer(
    summary_sink: dict[str, int] | None = None,
):
    """构造 Runtime v2 AgentLensHook 的真实非阻塞 observer 回调。

    仅在 Hook 发生实质治理动作（compact / offload / retry / reject / pause）时
    记录 span_type='hook' 并累加 summary_sink，空放行零刷屏。
    """

    def _observe(event_name: str, _state: Any, extra: dict[str, Any]) -> None:
        if event_name != "hook_action":
            return
        action = str(extra.get("action") or "")
        hook_name = str(extra.get("hook") or "hook")
        stage = str(extra.get("stage") or "")
        if not action:
            return
        if summary_sink is not None:
            summary_sink[action] = int(summary_sink.get(action, 0)) + 1
            if action == "compact":
                saved = int(extra.get("saved_tokens") or 0)
                if saved > 0:
                    summary_sink["saved_tokens"] = int(summary_sink.get("saved_tokens", 0)) + saved
        status = "ERROR" if action == "reject" else "SUCCESS"
        record_hook_span(
            f"{hook_name}:{action}",
            stage=stage,
            action=action,
            detail=extra,
            status=status,
        )

    return _observe


class _LlmSpanRec:
    """llm span 记录器：token 用量由调用方传入的 sink 回填，输出写摘要。"""

    __slots__ = ("_span",)

    def __init__(self, span: Any) -> None:
        self._span = span

    def record_usage(self, sink: dict[str, int] | None) -> None:
        """把本次调用的 usage sink 回填到 span（缺字段静默跳过）。"""
        with suppress(Exception):
            data = sink or {}
            self._span.set_usage(
                prompt_tokens=int(data.get("prompt_tokens") or 0),
                completion_tokens=int(data.get("completion_tokens") or 0),
            )

    def finish_message(self, message: dict[str, Any]) -> None:
        """返回的 assistant 消息 → span.output（保留 tool_calls 结构）。"""
        with suppress(Exception):
            output: dict[str, Any] = {
                "role": "assistant",
                "content": _clip_text(message.get("content"), _MAX_OUTPUT_CHARS),
            }
            calls = message.get("tool_calls")
            if calls:
                output["tool_calls"] = _clip_structure(calls, _MAX_OUTPUT_CHARS)
            self._span.output = output


@asynccontextmanager
async def llm_span(
    *,
    model: str | None,
    messages: Any,
    tools: Any = None,
) -> AsyncIterator[_LlmSpanRec | None]:
    """LLM 调用打点：有活动 trace 时记一条 llm span，否则 no-op（yield None）。

    chat_stream 降级路径会内部转调 chat_complete：用 _cv_llm_depth 保证一次
    逻辑调用只记一条 span（外层 chat_stream 已记时内层 chat_complete 跳过）。
    业务异常经 SDK 自动标 ERROR 后原样上抛。
    """
    depth = _cv_llm_depth.get()
    if depth > 0:
        yield None
        return
    tracer = _get_tracer()
    if tracer is None or _cv_trace_depth.get() == 0:
        yield None
        return
    try:
        span = tracer.span(model or "llm", "llm", model=model)
    except Exception as exc:  # noqa: BLE001
        logger.debug("AgentLens 建 llm span 失败：%s", exc)
        yield None
        return
    with span:
        token = _cv_llm_depth.set(depth + 1)
        try:
            rec = _LlmSpanRec(span)
            with suppress(Exception):
                span.input = _clip_structure({"messages": messages, "tools": tools})
            yield rec
        finally:
            _cv_llm_depth.reset(token)


class _ToolSpanRec:
    """tool/retrieval span 记录器：结束时写结果摘要与状态。"""

    __slots__ = ("_span",)

    def __init__(self, span: Any) -> None:
        self._span = span

    def finish(self, outcome: dict[str, Any]) -> None:
        """工具结果 → span.output；约定 outcome["ok"] 为假时 span 标 ERROR。"""
        with suppress(Exception):
            self._span.output = _clip_structure(outcome, _MAX_OUTPUT_CHARS)
            if isinstance(outcome, dict) and not outcome.get("ok", True):
                self._span.status = "ERROR"


@asynccontextmanager
async def tool_span(
    name: str,
    arguments: Any,
) -> AsyncIterator[_ToolSpanRec | None]:
    """工具/检索调用打点：有活动 trace 时记 span（检索类工具 → retrieval），否则 no-op。

    业务异常经 SDK 自动标 ERROR 后原样上抛。
    """
    tracer = _get_tracer()
    if tracer is None or _cv_trace_depth.get() == 0:
        yield None
        return
    span_type = "retrieval" if name in _RETRIEVAL_TOOLS else "tool"
    try:
        span = tracer.span(name, span_type)
    except Exception as exc:  # noqa: BLE001
        logger.debug("AgentLens 建 tool span 失败：%s", exc)
        yield None
        return
    with span:
        rec = _ToolSpanRec(span)
        with suppress(Exception):
            span.input = _clip_structure(arguments)
        yield rec


def flush() -> None:
    """尽力把队列里剩余的 trace/span 刷给服务端（测试收尾用；失败静默）。"""
    with suppress(Exception):
        tracer = _get_tracer()
        if tracer is not None:
            tracer.flush()
