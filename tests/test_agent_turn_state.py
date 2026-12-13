"""回合状态（P0-1）单测：预算、准入、记账、停止判定。

对应 2026-11-20 架构重构：把散在 run_agent_loop 里的 7 个计数器收进
TurnState，并补上"被收走的工具在執行层也要拒绝"的缺口——此前 disabled_tools
只从 schema 移除，模型硬发时仍会真的执行。
"""

import json
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest

from app.services.agent_loop import run_agent_loop
from app.services.agent_tools import ToolContext
from app.services.agent_turn_state import TurnBudget, TurnState


def _ctx() -> ToolContext:
    return ToolContext(db=MagicMock(), user_id=uuid4())


def _state(**budget_kwargs) -> TurnState:
    return TurnState(
        TurnBudget(**budget_kwargs),
        started=0.0,
    )


def _llm_message(content: str = "", calls: list[dict] | None = None) -> dict:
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


# ---------------------------------------------------------------------------
# 准入：被拒的调用不计数
# ---------------------------------------------------------------------------


def test_admit_denies_after_tool_limit_and_counts_only_executed():
    """单工具上限 2：前两次放行，第三次拒绝并收回；被拒的调用不计入次数。"""
    state = _state(per_tool_limits={"search_knowledge": 2})

    assert state.admit("search_knowledge", {"query": "a"}).allow
    state.record("search_knowledge", {"query": "a"}, ok=True, payload={}, result_count=1)
    assert state.admit("search_knowledge", {"query": "b"}).allow
    state.record("search_knowledge", {"query": "b"}, ok=True, payload={}, result_count=1)

    denied = state.admit("search_knowledge", {"query": "c"})
    assert not denied.allow
    assert "上限 2" in denied.reason
    assert state.tool_counts["search_knowledge"] == 2  # 被拒的不涨
    assert "search_knowledge" in state.disabled
    assert state.denied == 1


def test_admit_repeat_blocks_identical_arguments():
    """同工具同参数第 3 次：拒绝、收回、只提示一次。"""
    state = _state(loop_threshold=3)
    args = {"query": "x"}

    first = state.admit("search_web_papers", args)
    second = state.admit("search_web_papers", args)
    third = state.admit("search_web_papers", args)

    assert first.allow and second.allow
    assert not third.allow
    assert "重复调用" in third.reason
    assert third.user_notice  # 第一次提示
    assert state.admit("search_web_papers", args).user_notice is None  # 不重复刷屏


def test_admit_domain_limit_counts_only_executed_fetches():
    """同域名上限 2：第 3 次拒绝；只有真正执行过的抓取才计入域名次数。"""
    state = _state(fetch_domain_limit=2)
    url = {"url": "https://example.com/a"}

    assert state.admit("fetch_web_page", url).allow
    state.record("fetch_web_page", url, ok=True, payload={}, result_count=None)
    assert state.admit("fetch_web_page", {"url": "https://example.com/b"}).allow
    state.record(
        "fetch_web_page", {"url": "https://example.com/b"}, ok=True, payload={}, result_count=None
    )

    denied = state.admit("fetch_web_page", {"url": "https://example.com/c"})
    assert not denied.allow
    assert "同一域名" in denied.reason
    assert state.domain_counts["example.com"] == 2


def test_admit_denies_tool_already_disabled():
    """已被收走的工具：即便模型硬发，也在执行层拒绝（不再真跑）。"""
    state = _state()
    state.disabled.add("search_knowledge")

    denied = state.admit("search_knowledge", {"query": "anything"})
    assert not denied.allow
    assert "已被收回" in denied.reason


# ---------------------------------------------------------------------------
# 停止判定：时间 / token
# ---------------------------------------------------------------------------


def test_begin_round_stops_when_deadline_passed():
    import time

    state = TurnState(
        TurnBudget(deadline_s=10.0), started=time.perf_counter() - 11.0
    )
    decision = state.begin_round()
    assert decision.stop
    assert decision.reason == "budget_exceeded"


def test_begin_round_forces_answer_near_deadline():
    import time

    # 刚开工（已用 1s / 预算 100s）：不触发
    fresh = TurnState(
        TurnBudget(deadline_s=100.0, force_answer_remaining_s=75.0),
        started=time.perf_counter() - 1.0,
    )
    assert not fresh.begin_round().force_answer

    # 已用 50s、只剩 50s（< 75s 预留）：收工具只许作答
    state = TurnState(
        TurnBudget(deadline_s=100.0, force_answer_remaining_s=75.0),
        started=time.perf_counter() - 50.0,
    )
    decision = state.begin_round()
    assert decision.force_answer
    assert decision.reason == "budget_forced"
    assert state.forced == "time"
    assert state.final_reason() == "budget_forced"


def test_after_llm_forces_answer_at_token_cap():
    state = _state(token_cap=100)
    assert state.after_llm(50) is None
    decision = state.after_llm(100)
    assert decision is not None and decision.force_answer
    assert state.forced == "token"
    assert state.final_reason() == "token_budget_forced"


# ---------------------------------------------------------------------------
# 台账：已搜过的关键词不重复执行 / 检索池 / 状态行
# ---------------------------------------------------------------------------


def test_admit_denies_query_already_searched_with_results():
    """同一关键词（仅大小写/空格不同）且上次有结果 → 第二次直接拒绝。"""
    state = _state(search_pool=5)
    args = {"query": "YOLOv8 改进"}
    assert state.admit("search_web_papers", args).allow
    state.record(
        "search_web_papers", args, ok=True, payload={}, result_count=3
    )

    denied = state.admit("search_web_papers", {"query": "yolov8改进"})
    assert not denied.allow
    assert "已经搜过" in denied.reason


def test_admit_allows_retry_when_previous_query_had_no_results():
    """上次零结果的词允许重试：来源可能恢复，不能一次抖动就锁死。"""
    state = _state(search_pool=5)
    args = {"query": "冷门主题"}
    assert state.admit("search_knowledge", args).allow
    state.record("search_knowledge", args, ok=True, payload={}, result_count=0)
    assert state.admit("search_knowledge", args).allow


def test_admit_denies_after_search_pool_exhausted():
    """任务级检索池用完：检索工具一起收回，后续调用被拒。"""
    state = _state(search_pool=1)
    first = {"query": "alpha"}
    assert state.admit("search_web_papers", first).allow
    state.record("search_web_papers", first, ok=True, payload={}, result_count=2)

    denied = state.admit("search_web", {"query": "beta"})
    assert not denied.allow
    assert "检索次数已用完" in denied.reason
    assert {"search_knowledge", "search_web_papers"} <= state.disabled


def test_state_line_reports_budget_and_searched_terms():
    state = _state(search_pool=5)
    assert state.state_line() == ""  # 还没有检索活动：不占 token
    args = {"query": "目标检测"}
    state.admit("search_web_papers", args)
    state.record("search_web_papers", args, ok=True, payload={}, result_count=4)

    line = state.state_line()
    assert "检索 1/5 次" in line
    assert "可用证据 4 条" in line
    assert "目标检测" in line
    assert len(line) <= 200





@pytest.mark.asyncio
async def test_loop_does_not_execute_disabled_tool():
    """零结果熔断收走检索工具后，模型继续硬发也不执行（此前的缺口）。

    历史行为：disabled_tools 只从工具 schema 移除，执行层不认，
    模型"看不见却还在调"的调用会真的打出去，白烧时间与来源配额。
    """
    ctx = _ctx()
    executed: list[str] = []

    async def fake_chat(messages, tools=None, max_tokens=4096, **kwargs):
        done = sum(1 for m in messages if m.get("role") == "tool")
        if done >= 4:  # 2 次执行 + 2 次被拒之后收尾
            return _llm_message("证据不足，如实说明")
        return _llm_message(
            calls=[
                _tool_call(
                    f"c{done}", "search_web_papers", {"query": f"query {done}"}
                )
            ]
        )

    async def fake_execute(name, arguments, ctx):
        executed.append(name)
        return {"ok": True, "result": {"papers": []}}  # 空结果 → 2 轮熔断

    with (
        patch("app.services.agent_loop.chat_complete", new=fake_chat),
        patch("app.services.agent_loop.execute_tool", new=fake_execute),
    ):
        result = await run_agent_loop(
            ctx,
            system_prompt="s",
            user_message="q",
            tool_names=["search_web_papers", "search_knowledge"],
            max_rounds=10,
        )

    assert len(executed) == 2  # 只有熔断前的两次真正执行
    assert "search_web_papers" in result.disabled_tools
    assert result.turn_state["denied"] >= 1
    assert result.stopped_reason == "final_answer"

def test_record_merges_subagent_ledger():
    """子智能体回传的关键词并进父台账：父循环不再重复搜同一批词（P2）。"""
    state = _state(search_pool=5)
    state.record(
        "spawn_subagent",
        {"task": "检索无人机小目标检测"},
        ok=True,
        payload={"searched_queries": ["无人机小目标检测", "UAV detection"]},
        result_count=None,
    )
    assert state.searched["无人机小目标检测"] == "subagent"
    assert state.searched["uavdetection"] == "subagent"
    # 子循环的检索不计入父级检索池
    assert state.searches_used == 0


# ---------------------------------------------------------------------------
# 工具上限提示领域中性化（2026-12-13）：search_knowledge 超限不再引导
# 去调企业核查模式下不存在的 search_web_papers
# ---------------------------------------------------------------------------


def test_search_knowledge_limit_hint_is_domain_neutral():
    from app.services.agent_turn_state import _TOOL_LIMIT_HINTS

    hint = _TOOL_LIMIT_HINTS["search_knowledge"]
    assert "search_web_papers" not in hint
    assert "read_document" in hint

    # 行为面：单工具超限的拒绝理由带新文案，不再漏出科研专有工具名
    state = _state(per_tool_limits={"search_knowledge": 1})
    first = state.admit("search_knowledge", {"query": "规范 A"})
    assert first.allow
    state.record(
        "search_knowledge", {"query": "规范 A"}, ok=True, payload={}, result_count=1
    )
    denied = state.admit("search_knowledge", {"query": "规范 B"})
    assert not denied.allow
    assert "read_document" in denied.reason
    assert "search_web_papers" not in denied.reason
