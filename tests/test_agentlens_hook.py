"""AgentLensHook 实质治理动作上报与 TraceScope 透传单元测试。"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from app.services import agentlens_observability as al_obs
from app.services.runtime.builtin_hooks import (
    AgentLensHook,
    ContextCompactionHook,
    ContextOffloadHook,
)
from app.services.runtime.loop import run_agent
from app.services.runtime.store import InMemoryCheckpointStore
from app.services.runtime.types import (
    LLMResponse,
    RunState,
    RunStatus,
    ToolCallItem,
    ToolResultItem,
)


class _FakeSpan:
    def __init__(self, name: str, span_type: str, sink: list[dict[str, Any]]) -> None:
        self.name = name
        self.span_type = span_type
        self.input: Any = None
        self.output: Any = None
        self.status = "SUCCESS"
        self._sink = sink

    def __enter__(self):
        return self

    def __exit__(self, _exc_type, _exc, _tb):
        self._sink.append(
            {
                "name": self.name,
                "span_type": self.span_type,
                "input": self.input,
                "output": self.output,
                "status": self.status,
            }
        )
        return False


class _FakeTrace:
    def __init__(self, payload_sink: list[dict[str, Any]], **kwargs: Any) -> None:
        self.id = kwargs.get("trace_id") or uuid.uuid4().hex
        self.kwargs = kwargs
        self.output: Any = None
        self.status = "SUCCESS"
        self.hook_summary: dict[str, Any] | None = None
        self._payload_sink = payload_sink

    def set_hook_summary(self, summary: dict[str, Any] | None) -> None:
        self.hook_summary = summary

    def __enter__(self):
        return self

    def __exit__(self, _exc_type, _exc, _tb):
        self._payload_sink.append(
            {
                "id": self.id,
                "scenario_id": self.kwargs.get("scenario_id"),
                "scenario_version": self.kwargs.get("scenario_version"),
                "hook_summary": self.hook_summary,
                "output": self.output,
                "status": self.status,
            }
        )
        return False


class _FakeTracer:
    def __init__(self) -> None:
        self.traces: list[dict[str, Any]] = []
        self.spans: list[dict[str, Any]] = []

    def trace(self, _name: str = "", **kwargs: Any) -> _FakeTrace:
        return _FakeTrace(self.traces, **kwargs)

    def span(self, name: str, span_type: str, **_kwargs: Any) -> _FakeSpan:
        return _FakeSpan(name, span_type, self.spans)


@pytest.mark.asyncio
async def test_agentlens_hook_records_only_substantive_actions_and_trace_metadata(
    monkeypatch: pytest.MonkeyPatch,
):
    """实质治理动作（压缩 / 落盘）记录 hook span 与 hook_summary，空放行不刷屏。"""
    fake_tracer = _FakeTracer()
    monkeypatch.setattr(al_obs, "_get_tracer", lambda: fake_tracer)

    big_old_tool = "OLD_" + ("A" * 3200)
    big_new_tool = "NEW_" + ("B" * 15000)

    summary: dict[str, int] = {}
    observer = al_obs.build_runtime_hook_observer(summary)

    round_num = 0

    async def mock_llm(_msgs: list[dict[str, Any]], _tools_enabled: bool) -> LLMResponse:
        nonlocal round_num
        round_num += 1
        if round_num == 1:
            return LLMResponse(
                content="",
                tool_calls=[ToolCallItem(call_id="c_big", name="read_document", arguments={})],
            )
        return LLMResponse(content="分析完成", tool_calls=[])

    async def mock_tool(call: ToolCallItem) -> ToolResultItem:
        return ToolResultItem(call_id=call.call_id, name=call.name, content=big_new_tool)

    state = RunState(
        run_id=str(uuid.uuid4()),
        user_id=str(uuid.uuid4()),
        scenario_id="enterprise",
        manifest_hash="b0c2c2ed0513f28c",
        messages=[
            {"role": "system", "content": "SYS"},
            {"role": "user", "content": "核查历史"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "c_old",
                        "type": "function",
                        "function": {"name": "read_document", "arguments": "{}"},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "c_old", "name": "read_document", "content": big_old_tool},
            {"role": "user", "content": "继续核查"},
        ],
    )

    with al_obs.trace_scope(
        user_query="继续核查",
        session_id="conv-1",
        scenario_id="enterprise",
        scenario_version="b0c2c2ed0513f28c",
    ) as scope:
        final_state = await run_agent(
            state,
            llm=mock_llm,
            tool_executor=mock_tool,
            store=InMemoryCheckpointStore(),
            hooks=[
                ContextCompactionHook(trigger_tokens=500, keep_recent_messages=1),
                ContextOffloadHook(max_chars=4000),
                AgentLensHook(observer=observer),
            ],
            max_rounds=4,
        )
        scope.set_hook_summary(summary)

    assert final_state.status == RunStatus.COMPLETED
    assert len(fake_tracer.traces) == 1
    tr = fake_tracer.traces[0]
    assert tr["scenario_id"] == "enterprise"
    assert tr["scenario_version"] == "b0c2c2ed0513f28c"
    assert tr["hook_summary"]["compact"] >= 1
    assert tr["hook_summary"]["saved_tokens"] > 0
    assert tr["hook_summary"]["offload"] == 1

    hook_spans = [s for s in fake_tracer.spans if s["span_type"] == "hook"]
    names = {s["name"] for s in hook_spans}
    assert "context_compaction:compact" in names
    assert "context_offload:offload" in names
    # 空放行不应产生 hook span
    assert all(s["span_type"] == "hook" for s in hook_spans)


@pytest.mark.asyncio
async def test_runtime_v2_tool_executor_reports_tool_and_retrieval_spans(
    monkeypatch: pytest.MonkeyPatch,
):
    """Runtime v2 ToolExecutor 必须上报 span_type='tool' / 'retrieval'，避免瀑布图只有 llm 条。"""
    from app.services.runtime import adapter

    fake_tracer = _FakeTracer()
    monkeypatch.setattr(al_obs, "_get_tracer", lambda: fake_tracer)

    async def fake_execute_tool(name: str, arguments: dict[str, Any], _ctx: Any) -> dict[str, Any]:
        return {"ok": True, "result": {"tool": name, "echo": arguments}}

    monkeypatch.setattr(adapter, "execute_tool", fake_execute_tool)

    dummy_ctx = type("Ctx", (), {"user_id": uuid.uuid4(), "conversation_id": None})()
    executor = adapter.build_yanshu_tool_executor(dummy_ctx)

    with al_obs.trace_scope(
        user_query="验算报价",
        session_id="s1",
        scenario_id="enterprise",
        scenario_version="testver",
    ):
        r1 = await executor(ToolCallItem(call_id="c1", name="run_code", arguments={"code": "1+1"}))
        r2 = await executor(
            ToolCallItem(call_id="c2", name="search_knowledge", arguments={"query": "合同"})
        )

    assert r1.ok is True
    assert r2.ok is True
    by_name = {s["name"]: s for s in fake_tracer.spans}
    assert by_name["run_code"]["span_type"] == "tool"
    assert by_name["run_code"]["status"] == "SUCCESS"
    assert by_name["search_knowledge"]["span_type"] == "retrieval"
    assert by_name["search_knowledge"]["status"] == "SUCCESS"
