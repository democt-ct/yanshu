"""Runtime v2 只读工具真并行执行与顺序保证单测。"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest

from app.services.runtime.loop import run_agent
from app.services.runtime.store import InMemoryCheckpointStore
from app.services.runtime.types import (
    LLMResponse,
    RunState,
    RunStatus,
    ToolCallItem,
    ToolResultItem,
)


@pytest.mark.asyncio
async def test_three_readonly_tools_run_in_parallel_and_preserve_order():
    """3 个耗时 0.15s 的只读工具应并发执行（总耗时 < 0.3s），且消息顺序严格保序。"""
    calls = [
        ToolCallItem(call_id="c1", name="search_knowledge", arguments={"query": "A"}),
        ToolCallItem(call_id="c2", name="read_document", arguments={"doc_id": "d1", "page": 1}),
        ToolCallItem(call_id="c3", name="list_documents", arguments={}),
    ]
    round_n = 0

    async def fake_llm(messages: list[dict[str, Any]], tools_allowed: bool) -> LLMResponse:
        nonlocal round_n
        round_n += 1
        if round_n == 1:
            return LLMResponse(content="", tool_calls=calls)
        return LLMResponse(content="done")

    delays = {"c1": 0.15, "c2": 0.15, "c3": 0.15}

    async def fake_tool(call: ToolCallItem) -> ToolResultItem:
        await asyncio.sleep(delays[call.call_id])
        return ToolResultItem(
            call_id=call.call_id,
            name=call.name,
            ok=True,
            content=f"result-{call.call_id}",
        )

    state = RunState(run_id="run-par-1", user_id="u1", messages=[{"role": "user", "content": "hi"}])
    store = InMemoryCheckpointStore()

    t0 = time.perf_counter()
    final = await run_agent(
        state,
        llm=fake_llm,
        tool_executor=fake_tool,
        store=store,
        max_parallel_tools=4,
    )
    elapsed = time.perf_counter() - t0

    assert final.status == RunStatus.COMPLETED
    assert elapsed < 0.3, f"expected parallel execution < 0.3s, got {elapsed:.3f}s"

    tool_msgs = [m for m in final.messages if m.get("role") == "tool"]
    assert [m["tool_call_id"] for m in tool_msgs] == ["c1", "c2", "c3"]
    assert [m["content"] for m in tool_msgs] == ["result-c1", "result-c2", "result-c3"]


@pytest.mark.asyncio
async def test_non_readonly_tool_runs_serially_without_reordering():
    """混合只读工具与非只读工具（run_code）时，run_code 不应与只读工具乱序并发。"""
    calls = [
        ToolCallItem(call_id="r1", name="search_knowledge", arguments={"query": "X"}),
        ToolCallItem(call_id="w1", name="run_code", arguments={"code": "print(1)"}),
        ToolCallItem(call_id="r2", name="read_document", arguments={"doc_id": "d2"}),
    ]
    events: list[str] = []
    round_n = 0

    async def fake_llm(messages: list[dict[str, Any]], tools_allowed: bool) -> LLMResponse:
        nonlocal round_n
        round_n += 1
        if round_n == 1:
            return LLMResponse(content="", tool_calls=calls)
        return LLMResponse(content="done")

    async def fake_tool(call: ToolCallItem) -> ToolResultItem:
        events.append(f"start:{call.call_id}")
        await asyncio.sleep(0.05)
        events.append(f"end:{call.call_id}")
        return ToolResultItem(
            call_id=call.call_id,
            name=call.name,
            ok=True,
            content=f"ok-{call.call_id}",
        )

    state = RunState(run_id="run-ser-1", user_id="u1", messages=[{"role": "user", "content": "hi"}])
    store = InMemoryCheckpointStore()
    final = await run_agent(
        state,
        llm=fake_llm,
        tool_executor=fake_tool,
        store=store,
        max_parallel_tools=4,
    )

    assert final.status == RunStatus.COMPLETED
    assert events == [
        "start:r1",
        "end:r1",
        "start:w1",
        "end:w1",
        "start:r2",
        "end:r2",
    ]
    tool_msgs = [m for m in final.messages if m.get("role") == "tool"]
    assert [m["tool_call_id"] for m in tool_msgs] == ["r1", "w1", "r2"]
