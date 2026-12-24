"""子智能体派活（spawn_subagent）：结果结构、预算边界、失败语义。"""

from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from app.services.agent_tools import SUBAGENT_TOOLS, ToolContext, execute_tool


def _ctx() -> ToolContext:
    return ToolContext(db=MagicMock(), user_id=uuid4())


def _child_result(final_text="结论：A 方向近年集中在 X。", usage=None):
    from app.services.runtime.tool_utils import AgentLoopResult

    return AgentLoopResult(
        final_text=final_text,
        steps=[
            {"tool": "search_web_papers", "status": "ok", "elapsed_ms": 12},
            {"tool": "read_document", "status": "ok", "elapsed_ms": 30},
        ],
        rounds_used=2,
        usage=usage or {"prompt_tokens": 100, "completion_tokens": 50},
    )


@pytest.mark.asyncio
async def test_spawn_subagent_returns_summary_and_child_progress():
    from app.services import agent_tools
    from app.services.runtime import adapter

    result = _child_result()
    child_ctxs = []
    children_updates = []

    async def fake_run(loop_ctx, **kwargs):
        child_ctxs.append(loop_ctx)
        # 子智能体只读：不写库、不跑代码、不能再派活
        assert "save_note" not in kwargs["tool_names"]
        assert "save_to_library" not in kwargs["tool_names"]
        assert "run_shell" not in kwargs["tool_names"]
        assert "spawn_subagent" not in kwargs["tool_names"]
        assert set(kwargs["tool_names"]) == set(SUBAGENT_TOOLS)
        await kwargs["on_step"](result.steps)
        return result

    async def nested(children):
        children_updates.append(children)

    ctx = _ctx()
    ctx.nested = nested
    with (
        patch.object(agent_tools, "AsyncSessionLocal", return_value=MagicMock(
            close=AsyncMock()
        )),
        patch.object(adapter, "run_chat_agent_v2", new=fake_run),
    ):
        out = await execute_tool(
            "spawn_subagent",
            {"task": "调研 A 方向的近年进展，列出 3 篇代表论文", "title": "A 方向"},
            ctx,
        )

    assert out["ok"] is True
    payload = out["result"]
    assert payload["title"] == "A 方向"
    assert "结论" in payload["summary"]
    assert payload["rounds"] == 2
    assert payload["used_tokens"] == 150
    assert payload["steps"][0]["tool"] == "search_web_papers"
    # 子任务进度推给了父卡，最终状态 ok、步数来自子循环
    assert children_updates[-1][0]["status"] == "ok"
    assert children_updates[-1][0]["steps"] == 2
    # 独立数据库会话：不能复用主智能体的 session
    assert child_ctxs[0].db is not ctx.db
    # 运行结束后并行槽位归还
    assert ctx.subagent_state["active"] == 0


@pytest.mark.asyncio
async def test_spawn_subagent_rejects_short_task():
    out = await execute_tool("spawn_subagent", {"task": "查一下"}, _ctx())

    assert out["ok"] is True
    assert out["result"]["ok"] is False
    assert "太短" in out["result"]["error"]


@pytest.mark.asyncio
async def test_spawn_subagent_rejects_when_parallel_limit_reached(monkeypatch):
    from app.services import agent_tools

    monkeypatch.setattr(agent_tools, "SUBAGENT_MAX_PARALLEL", 1)
    ctx = _ctx()
    ctx.subagent_state = {"active": 1, "spawned": 1, "tokens_used": 0}

    out = await execute_tool(
        "spawn_subagent", {"task": "调研 B 方向，列出代表论文与年份"}, ctx
    )

    assert out["ok"] is True
    assert out["result"]["ok"] is False
    assert "上限" in out["result"]["error"]


@pytest.mark.asyncio
async def test_spawn_subagent_rejects_when_token_budget_exhausted(monkeypatch):
    from app.services import agent_tools

    monkeypatch.setattr(agent_tools, "SUBAGENT_TOKEN_BUDGET_TOTAL", 100)
    ctx = _ctx()
    ctx.subagent_state = {"active": 0, "spawned": 1, "tokens_used": 100}

    out = await execute_tool(
        "spawn_subagent", {"task": "调研 C 方向，列出代表论文与年份"}, ctx
    )

    assert out["ok"] is True
    assert out["result"]["ok"] is False
    assert "预算" in out["result"]["error"]


@pytest.mark.asyncio
async def test_parallel_spawns_run_concurrently():
    """同一轮的两个子智能体并行跑：总耗时接近单个，而不是相加。"""
    import asyncio
    import time as _time

    from app.services import agent_tools
    from app.services.runtime import adapter

    async def slow_run(loop_ctx, **kwargs):
        await asyncio.sleep(0.4)
        return _child_result("ok")

    ctx = _ctx()
    with (
        patch.object(agent_tools, "AsyncSessionLocal", return_value=MagicMock(
            close=AsyncMock()
        )),
        patch.object(adapter, "run_chat_agent_v2", new=slow_run),
    ):
        started = _time.perf_counter()
        results = await asyncio.gather(
            execute_tool(
                "spawn_subagent", {"task": "子任务甲：调研方向 A 的进展"}, ctx
            ),
            execute_tool(
                "spawn_subagent", {"task": "子任务乙：调研方向 B 的进展"}, ctx
            ),
        )
        elapsed = _time.perf_counter() - started

    assert all(item["ok"] for item in results)
    assert elapsed < 0.75, f"两个子智能体疑似串行执行（{elapsed:.2f}s）"
    assert ctx.subagent_state["spawned"] == 2
    assert ctx.subagent_state["active"] == 0


@pytest.mark.asyncio
async def test_spawn_subagent_failure_is_reported_not_raised():
    from app.services import agent_tools
    from app.services.runtime import adapter

    async def boom(loop_ctx, **kwargs):
        raise RuntimeError("模型调用失败")

    ctx = _ctx()
    with (
        patch.object(agent_tools, "AsyncSessionLocal", return_value=MagicMock(
            close=AsyncMock()
        )),
        patch.object(adapter, "run_chat_agent_v2", new=boom),
    ):
        out = await execute_tool(
            "spawn_subagent", {"task": "调研 D 方向，列出代表论文与年份"}, ctx
        )

    assert out["ok"] is False
    assert "子智能体执行失败" in out["error"]
    # 失败也要归还并行槽位（否则后续派活会被永久拦住）
    assert ctx.subagent_state["active"] == 0
