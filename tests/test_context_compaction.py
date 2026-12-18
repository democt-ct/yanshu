"""ContextCompactionHook 单元测试：KV-Cache 前缀保护、两级压缩、真值不变性与断点记账保留。"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from app.services.runtime.builtin_hooks import ContextCompactionHook
from app.services.runtime.loop import run_agent
from app.services.runtime.resume import resume_run
from app.services.runtime.store import InMemoryCheckpointStore
from app.services.runtime.types import (
    HookDecision,
    LLMResponse,
    RunState,
    RunStatus,
    ToolCallItem,
    ToolResultItem,
)


def _tool_turn(call_id: str, tool_name: str, output_text: str) -> list[dict[str, Any]]:
    return [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": call_id,
                    "type": "function",
                    "function": {"name": tool_name, "arguments": "{}"},
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": call_id,
            "name": tool_name,
            "content": output_text,
        },
    ]


@pytest.mark.asyncio
async def test_under_watermark_passes_through_without_touching_prefix():
    """场景 1：未超水位线时原样透传，不触发压缩，保护 KV-Cache 前缀稳定。"""
    hook = ContextCompactionHook(trigger_tokens=10_000, keep_recent_messages=4)
    state = RunState(
        run_id=str(uuid.uuid4()),
        user_id=str(uuid.uuid4()),
        messages=[
            {"role": "system", "content": "你是研枢助手。"},
            {"role": "user", "content": "你好，帮我查一下今天的日程。"},
        ],
    )
    dec = await hook.before_llm(state)
    assert dec.action == "continue"
    assert not dec.payload
    assert "context_compaction" not in state.hook_state


@pytest.mark.asyncio
async def test_stage1_micro_compaction_folds_old_tool_and_preserves_tool_pairs():
    """场景 2：超水位线触发一级微压缩，折叠早期大 tool 输出且不拆散 assistant/tool 配对。"""
    big_head = "HEAD_MARKER_" + ("A" * 240)
    big_mid = "M" * 4000
    big_tail = ("Z" * 120) + "_TAIL_MARKER"
    big_output = big_head + big_mid + big_tail

    # 构造：system + user + 旧大工具轮 + 新工具轮（正好落在 keep_recent 边界上测试不拆散配对）
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": "系统提示词（必须原样保留）"},
        {"role": "user", "content": "请核查三份合同的付款条款。"},
        *_tool_turn("call_old", "read_document", big_output),
        {"role": "user", "content": "继续核查下一份。"},
        *_tool_turn("call_recent", "search_knowledge", "近期工具结果，必须完整保留"),
    ]
    # keep_recent_messages=1 会指向最后一条 role=="tool"，算法必须向前对齐包含其 assistant(tool_calls)
    hook = ContextCompactionHook(
        trigger_tokens=800,
        keep_recent_messages=1,
        old_tool_max_chars=600,
    )
    state = RunState(
        run_id=str(uuid.uuid4()),
        user_id=str(uuid.uuid4()),
        messages=messages,
    )

    dec = await hook.before_llm(state)
    assert dec.action == "continue"
    assert dec.payload and "messages" in dec.payload
    view: list[dict[str, Any]] = dec.payload["messages"]

    # 开头 system 完整保留
    assert view[0] == messages[0]

    # 早期大 tool 输出被微压缩，且保留工具名、原字符数与首尾节选
    old_tool_msg = next(m for m in view if m.get("tool_call_id") == "call_old")
    assert "read_document" in old_tool_msg["content"]
    assert str(len(big_output)) in old_tool_msg["content"]
    assert "HEAD_MARKER_" in old_tool_msg["content"]
    assert "_TAIL_MARKER" in old_tool_msg["content"]
    assert len(old_tool_msg["content"]) < len(big_output)

    # 尾部配对完整：call_recent 的 assistant(tool_calls) 与 tool 紧邻存在
    recent_tool_idx = next(i for i, m in enumerate(view) if m.get("tool_call_id") == "call_recent")
    assert view[recent_tool_idx - 1]["role"] == "assistant"
    assert view[recent_tool_idx - 1]["tool_calls"][0]["id"] == "call_recent"
    assert view[recent_tool_idx]["content"] == "近期工具结果，必须完整保留"

    # 记账校验
    bucket = state.hook_state["context_compaction"]
    assert bucket["compactions_count"] == 1
    assert bucket["last_stage"] == "micro"
    assert bucket["last_est_tokens_before"] > bucket["last_est_tokens_after"]
    assert bucket["saved_tokens_total"] > 0


@pytest.mark.asyncio
async def test_stage2_summary_compaction_custom_summarizer_and_fallback():
    """场景 3：一级微压缩后仍超线时触发二级摘要（同时覆盖自定义 summarizer 与异常降级）。"""
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": "SYS"},
        {"role": "user", "content": "问题一：" + ("详细背景说明" * 120)},
        {"role": "assistant", "content": "分析一：" + ("长篇推理内容" * 120)},
        {"role": "user", "content": "问题二：" + ("补充约束条件" * 120)},
        {"role": "assistant", "content": "分析二：" + ("更多中间结论" * 120)},
        {"role": "user", "content": "最后一步请给最终结论。"},
    ]

    # 3a. 自定义 summarizer 生效
    summarizer_called = False

    async def custom_summarizer(older: list[dict[str, Any]]) -> str:
        nonlocal summarizer_called
        summarizer_called = True
        assert len(older) >= 4
        return "关键结论：已完成问题一与问题二核对。"

    hook_custom = ContextCompactionHook(
        trigger_tokens=180,
        keep_recent_messages=1,
        summarizer=custom_summarizer,
    )
    st1 = RunState(run_id=str(uuid.uuid4()), user_id=str(uuid.uuid4()), messages=messages)
    dec1 = await hook_custom.before_llm(st1)
    assert summarizer_called is True
    view1 = dec1.payload["messages"]
    assert len(view1) == 3  # system + summary + last user
    assert "[早期对话上下文摘要]" in view1[1]["content"]
    assert "关键结论：已完成问题一与问题二核对。" in view1[1]["content"]
    assert st1.hook_state["context_compaction"]["last_stage"] == "summary"

    # 3b. summarizer 抛异常时自动降级到确定性关键信息抽取
    async def broken_summarizer(_older: list[dict[str, Any]]) -> str:
        raise RuntimeError("summarizer down")

    hook_fallback = ContextCompactionHook(
        trigger_tokens=180,
        keep_recent_messages=1,
        summarizer=broken_summarizer,
    )
    st2 = RunState(run_id=str(uuid.uuid4()), user_id=str(uuid.uuid4()), messages=messages)
    dec2 = await hook_fallback.before_llm(st2)
    view2 = dec2.payload["messages"]
    assert len(view2) == 3
    assert "[早期对话上下文摘要]" in view2[1]["content"]
    assert "用户诉求" in view2[1]["content"]
    assert st2.hook_state["context_compaction"]["last_stage"] == "summary"


@pytest.mark.asyncio
async def test_truth_immutability_in_run_agent_and_checkpoint_store():
    """场景 4：真值不变性——LLM 拿到压缩视图，但 state.messages 与 store 原始消息一字未改。"""
    big_tool_text = "RAW_TRUTH_" + ("X" * 3000) + "_END"
    initial_messages: list[dict[str, Any]] = [
        {"role": "system", "content": "系统指令"},
        {"role": "user", "content": "初始问题"},
        *_tool_turn("c_old", "read_document", big_tool_text),
        {"role": "user", "content": "请总结上述内容"},
    ]
    snapshot_before = [dict(m) for m in initial_messages]

    seen_llm_messages: list[list[dict[str, Any]]] = []

    async def mock_llm(msgs: list[dict[str, Any]], _tools_enabled: bool) -> LLMResponse:
        seen_llm_messages.append(msgs)
        return LLMResponse(content="最终答复完成", tool_calls=[])

    async def mock_tool(call: ToolCallItem) -> ToolResultItem:
        return ToolResultItem(call_id=call.call_id, name=call.name, content="ok")

    store = InMemoryCheckpointStore()
    state = RunState(
        run_id=str(uuid.uuid4()),
        user_id=str(uuid.uuid4()),
        messages=[dict(m) for m in initial_messages],
    )
    hook = ContextCompactionHook(trigger_tokens=500, keep_recent_messages=1, old_tool_max_chars=600)

    final_state = await run_agent(
        state,
        llm=mock_llm,
        tool_executor=mock_tool,
        store=store,
        hooks=[hook],
        max_rounds=3,
    )
    assert final_state.status == RunStatus.COMPLETED
    assert len(seen_llm_messages) == 1

    # LLM 收到的视图中早期工具输出确实已被压缩
    llm_tool_msg = next(m for m in seen_llm_messages[0] if m.get("tool_call_id") == "c_old")
    assert "早期输出已微压缩" in llm_tool_msg["content"]
    assert len(llm_tool_msg["content"]) < len(big_tool_text)

    # state.messages 与 CheckpointStore 中的原始历史一字未改
    assert final_state.messages[: len(snapshot_before)] == snapshot_before
    persisted = await store.list_messages(final_state.run_id)
    assert [r.payload for r in persisted[: len(snapshot_before)]] == snapshot_before
    assert persisted[3].payload["content"] == big_tool_text


@pytest.mark.asyncio
async def test_compaction_hook_state_persists_across_checkpoint_resume():
    """场景 5：Checkpoint 挂起恢复后，state.hook_state['context_compaction'] 记账完整保留并续计。"""
    big_text = "DATA_" + ("K" * 2800) + "_TAIL"
    initial_messages: list[dict[str, Any]] = [
        {"role": "system", "content": "SYS"},
        {"role": "user", "content": "开始分析"},
        *_tool_turn("c_prev", "read_document", big_text),
        {"role": "user", "content": "继续执行"},
    ]

    class _PauseOnceHook:
        name = "pause_once"
        priority = 30

        async def before_llm(self, _s: RunState) -> HookDecision:
            return HookDecision.allow()

        async def after_llm(self, _s: RunState, _r: LLMResponse) -> HookDecision:
            return HookDecision.allow()

        async def before_tool(self, s: RunState, call: ToolCallItem) -> HookDecision:
            bucket = s.ensure_hook_bucket("pause_once")
            if not bucket.get("paused"):
                bucket["paused"] = True
                return HookDecision.pause({"call_id": call.call_id}, reason="need_confirm")
            return HookDecision.allow()

        async def after_tool(self, _s: RunState, _c: ToolCallItem, _r: ToolResultItem) -> HookDecision:
            return HookDecision.allow()

        async def before_finish(self, _s: RunState, _ans: str) -> HookDecision:
            return HookDecision.allow()

    call_round = 0

    async def mock_llm(_msgs: list[dict[str, Any]], _tools_enabled: bool) -> LLMResponse:
        nonlocal call_round
        call_round += 1
        if call_round == 1:
            return LLMResponse(
                content="",
                tool_calls=[ToolCallItem(call_id="c_pause", name="run_code", arguments={})],
            )
        return LLMResponse(content="恢复后最终答案", tool_calls=[])

    async def mock_tool(call: ToolCallItem) -> ToolResultItem:
        return ToolResultItem(call_id=call.call_id, name=call.name, content="tool_ok")

    store = InMemoryCheckpointStore()
    uid = str(uuid.uuid4())
    rid = str(uuid.uuid4())
    state = RunState(run_id=rid, user_id=uid, messages=initial_messages)

    paused_state = await run_agent(
        state,
        llm=mock_llm,
        tool_executor=mock_tool,
        store=store,
        hooks=[
            ContextCompactionHook(trigger_tokens=500, keep_recent_messages=1),
            _PauseOnceHook(),
        ],
        max_rounds=5,
    )
    assert paused_state.status == RunStatus.PAUSED
    first_bucket = dict(paused_state.hook_state["context_compaction"])
    assert first_bucket["compactions_count"] == 1
    assert first_bucket["saved_tokens_total"] > 0

    # 用全新无状态 Hook 实例从 Checkpoint 恢复续跑
    resumed_state = await resume_run(
        rid,
        user_id=uid,
        store=store,
        llm=mock_llm,
        tool_executor=mock_tool,
        hooks=[
            ContextCompactionHook(trigger_tokens=500, keep_recent_messages=1),
            _PauseOnceHook(),
        ],
        max_rounds=5,
    )
    assert resumed_state.status == RunStatus.COMPLETED
    final_bucket = resumed_state.hook_state["context_compaction"]
    assert final_bucket["compactions_count"] == 2
    assert final_bucket["saved_tokens_total"] > first_bucket["saved_tokens_total"]
