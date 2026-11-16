"""Agent 循环新护栏测试：零结果熔断 / 预算预留缩放 / LLM 超时与耗时统计。

对应 2026-11-16 真实运行问题：3 字问题跑 12 轮 / 286s / 11 万 prompt tokens、
5 次检索全 0 条仍换词重试、固定 75s 阈值把 120s 交互预算的工具提前收走。
"""

import asyncio
import json
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest

from app.services.agent_loop import _summary_reserve_s, run_agent_loop
from app.services.agent_tools import ToolContext


def _ctx() -> ToolContext:
    return ToolContext(db=MagicMock(), user_id=uuid4())


def _llm_message(content: str = "", calls: list[dict] | None = None) -> dict:
    """构造 OpenAI 兼容的 assistant 消息（chat_stream 的返回形态）。"""
    message: dict = {"role": "assistant", "content": content}
    if calls:
        message["tool_calls"] = calls
    return message


def _tool_call(call_id: str, name: str, arguments: dict) -> dict:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments)},
    }


def _guard_settings(**overrides):
    """完整的 agent 配置替身：避免真实 .env 影响阈值断言。"""
    base = {
        "agent_max_rounds": 50,
        "agent_total_budget_s": 300.0,
        "agent_total_token_budget": 400000,
        "agent_summary_reserve_s": 75.0,
        "agent_no_progress_limit": 2,
    }
    base.update(overrides)
    return MagicMock(**base)


def _scripted_stream(turns: list[dict]):
    """按顺序返回 scripted 消息的假 chat_stream，并记录每次调用参数。"""
    state: dict = {"calls": []}

    async def fake_chat_stream(messages, tools=None, **kwargs):
        state["calls"].append(
            {"messages": [dict(m) for m in messages], "tools": tools, **kwargs}
        )
        return turns[len(state["calls"]) - 1]

    return fake_chat_stream, state


def _breaker_notices(result) -> list[str]:
    return [
        str(m.get("content") or "")
        for m in result.messages
        if m.get("role") == "system" and "检索无新结果" in str(m.get("content") or "")
    ]


# ---------------------------------------------------------------------------
# 零结果熔断
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_zero_result_retrieval_trips_breaker_once():
    """连续两轮检索全 0 条 → 收走检索工具、只提示一次、最终仍正常作答。"""
    ctx = _ctx()
    turns = [
        _llm_message(
            calls=[_tool_call("c1", "search_web_papers", {"query": "无人机小目标检测"})]
        ),
        _llm_message(
            calls=[
                _tool_call(
                    "c2", "search_web_papers", {"query": "UAV small object detection"}
                )
            ]
        ),
        _llm_message("基于已有信息作答：证据不足，现有材料无法支撑该结论。"),
    ]
    fake_stream, state = _scripted_stream(turns)

    async def fake_execute(name, arguments, ctx2):
        assert name == "search_web_papers"
        return {"ok": True, "result": {"papers": []}}

    with (
        patch("app.services.agent_loop.chat_stream", new=fake_stream),
        patch("app.services.agent_loop.execute_tool", new=fake_execute),
        patch("app.services.agent_loop.get_settings", return_value=_guard_settings()),
    ):
        result = await run_agent_loop(
            ctx,
            system_prompt="sys",
            user_message="帮我写个综述",
            tool_names=["search_web_papers", "search_knowledge"],
            total_budget_s=300.0,
        )

    # 熔断不得影响最终作答
    assert result.final_text == "基于已有信息作答：证据不足，现有材料无法支撑该结论。"
    assert result.stopped_reason == "final_answer"
    # 两个检索工具都进 disabled_tools
    assert {"search_web_papers", "search_knowledge"} <= set(result.disabled_tools)
    assert len(result.steps) == 2  # 前两轮检索照常执行
    notices = _breaker_notices(result)
    assert len(notices) == 1  # 提示只出现一次
    assert "不要继续换词搜索" in notices[0]
    # 第三轮模型已看不到检索工具（停用生效）
    assert state["calls"][-1]["tools"] == []


@pytest.mark.asyncio
async def test_retrieval_with_results_does_not_trip_breaker():
    """检索有结果 → 不熔断，检索工具保持可用。"""
    ctx = _ctx()
    turns = [
        _llm_message(
            calls=[_tool_call("c1", "search_web_papers", {"query": "query one"})]
        ),
        _llm_message(
            calls=[_tool_call("c2", "search_web_papers", {"query": "query two"})]
        ),
        _llm_message("已找到文献，给出结论。"),
    ]
    fake_stream, _state = _scripted_stream(turns)

    async def fake_execute(name, arguments, ctx2):
        return {"ok": True, "result": {"papers": [{"title": "A paper"}]}}

    with (
        patch("app.services.agent_loop.chat_stream", new=fake_stream),
        patch("app.services.agent_loop.execute_tool", new=fake_execute),
        patch("app.services.agent_loop.get_settings", return_value=_guard_settings()),
    ):
        result = await run_agent_loop(
            ctx,
            system_prompt="sys",
            user_message="找文献",
            tool_names=["search_web_papers"],
            total_budget_s=300.0,
        )

    assert result.final_text == "已找到文献，给出结论。"
    assert "search_web_papers" not in result.disabled_tools
    assert _breaker_notices(result) == []


# ---------------------------------------------------------------------------
# 预算预留缩放
# ---------------------------------------------------------------------------


def test_summary_reserve_scales_with_budget():
    """预留 = min(配置上限, max(10s, 预算*35%))：300→75 / 120→42 / 30→10.5。"""
    with patch("app.services.agent_loop.get_settings", return_value=_guard_settings()):
        assert _summary_reserve_s(300.0) == pytest.approx(75.0)
        assert _summary_reserve_s(120.0) == pytest.approx(42.0)
        assert _summary_reserve_s(30.0) == pytest.approx(10.5)
        # 极小预算仍保底 10s 作答时间
        assert _summary_reserve_s(5.0) == pytest.approx(10.0)


# ---------------------------------------------------------------------------
# 单轮 LLM 超时 + llm_ms 耗时统计
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_llm_ms_accumulates_and_timeout_capped_by_budget():
    """每次 LLM 调用累计墙钟耗时；单轮超时不超过剩余预算。"""
    ctx = _ctx()
    captured: dict = {}

    async def fake_chat_stream(messages, tools=None, **kwargs):
        captured.update(kwargs)
        await asyncio.sleep(0.02)  # 几毫秒真实耗时，保证 llm_ms > 0
        return _llm_message("直接作答")

    with (
        patch("app.services.agent_loop.chat_stream", new=fake_chat_stream),
        patch("app.services.agent_loop.get_settings", return_value=_guard_settings()),
    ):
        result = await run_agent_loop(
            ctx,
            system_prompt="sys",
            user_message="三个字的问题",
            tool_names=[],
            total_budget_s=30.0,
        )

    assert result.final_text == "直接作答"
    assert isinstance(result.llm_ms, int)
    assert result.llm_ms > 0
    # 30s 预算下单轮超时被剩余预算压到 ~30s（而不是默认 180s），且至少 5s
    assert 5.0 <= captured["timeout_s"] <= 30.0
