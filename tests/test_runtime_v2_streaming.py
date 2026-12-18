"""Runtime v2 Phase C-2 流式 SSE 回调、聊天入口灰度切流与挂起/恢复测试。"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from app.config import get_settings
from app.services import chat_agent_stream, chat_builders
from app.services.agent_tools import ToolContext
from app.services.mode_presets import get_mode_preset
from app.services.runtime import (
    InMemoryCheckpointStore,
    RunStatus,
    RuntimeEvent,
    approve_and_resume_agent_v2,
    build_yanshu_llm_caller,
    run_agent_v2,
    run_chat_agent_v2,
)


class _DummySessionCtx:
    async def __aenter__(self):
        return MagicMock()

    async def __aexit__(self, exc_type, exc, tb):
        return False


def _tool_call(call_id: str, name: str, arguments: dict) -> dict:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)},
    }


@pytest.mark.asyncio
async def test_build_yanshu_llm_caller_streaming_vs_non_streaming():
    tokens: list[str] = []
    reasoning: list[tuple[str, int]] = []
    events: list[RuntimeEvent] = []

    async def on_token(delta: str) -> None:
        tokens.append(delta)

    async def on_reasoning(delta: str, chars: int) -> None:
        reasoning.append((delta, chars))

    async def fake_chat_stream(messages, tools=None, **kwargs):
        await kwargs["on_reasoning"]("先想一想", 4)
        await kwargs["on_token"]("你")
        await kwargs["on_token"]("好")
        kwargs["usage_sink"]["prompt_tokens"] = 10
        kwargs["usage_sink"]["completion_tokens"] = 5
        return {"role": "assistant", "content": "你好"}

    caller_stream = build_yanshu_llm_caller(
        tool_schemas=[],
        on_token=on_token,
        on_reasoning=on_reasoning,
        on_event=events.append,
        stream=True,
    )
    with patch("app.services.runtime.adapter.chat_stream", new=fake_chat_stream):
        resp = await caller_stream([{"role": "user", "content": "hi"}], False)

    assert resp.content == "你好"
    assert resp.usage == {"prompt_tokens": 10, "completion_tokens": 5}
    assert tokens == ["你", "好"]
    assert reasoning == [("先想一想", 4)]
    assert [(e.type, e.data) for e in events] == [
        ("llm_reasoning", {"delta": "先想一想", "chars": 4}),
        ("llm_token", {"delta": "你"}),
        ("llm_token", {"delta": "好"}),
    ]

    # 未开启 stream 且无回调时保持走 chat_complete
    caller_sync = build_yanshu_llm_caller(tool_schemas=[], stream=False)
    with patch(
        "app.services.runtime.adapter.chat_complete",
        new=AsyncMock(return_value={"role": "assistant", "content": "sync"}),
    ) as mock_complete:
        resp_sync = await caller_sync([{"role": "user", "content": "hi"}], False)
    assert resp_sync.content == "sync"
    mock_complete.assert_awaited_once()


@pytest.mark.asyncio
async def test_run_agent_v2_streaming_pause_and_resume():
    ctx = ToolContext(db=MagicMock(), user_id=uuid4())
    store = InMemoryCheckpointStore()
    executed: list[str] = []
    tokens: list[str] = []
    reasoning: list[tuple[str, int]] = []
    stream_events: list[RuntimeEvent] = []
    round_no = 0

    async def fake_chat_stream(messages, tools=None, **kwargs):
        nonlocal round_no
        round_no += 1
        if round_no == 1:
            await kwargs["on_reasoning"]("规划工具调用", 6)
            return {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    _tool_call("c1", "search_knowledge", {"query": "保证金"}),
                    _tool_call("c2", "save_note", {"title": "摘要", "content": "ok"}),
                ],
            }
        await kwargs["on_token"]("审批")
        await kwargs["on_token"]("完成")
        return {"role": "assistant", "content": "审批完成"}

    async def fake_exec(name, arguments, ctx2):
        executed.append(name)
        return {"tool": name, "ok": True, "result": {"matches": [{"title": "d1"}]}}

    async def on_tok(d: str) -> None:
        tokens.append(d)

    async def on_reas(d: str, c: int) -> None:
        reasoning.append((d, c))

    with (
        patch("app.services.runtime.adapter.chat_stream", new=fake_chat_stream),
        patch("app.services.runtime.adapter.execute_tool", new=fake_exec),
    ):
        paused, _ = await run_agent_v2(
            ctx,
            system_prompt="sys",
            user_message="核查并记笔记",
            tool_names=["search_knowledge", "save_note"],
            approval_tools=["save_note"],
            store=store,
            on_token=on_tok,
            on_reasoning=on_reas,
            on_event=stream_events.append,
            stream=True,
        )
        assert paused.status == RunStatus.PAUSED
        assert executed == ["search_knowledge"]
        assert reasoning == [("规划工具调用", 6)]

        resumed, _ = await approve_and_resume_agent_v2(
            ctx,
            run_id=paused.run_id,
            call_id="c2",
            decision="approve",
            tool_names=["search_knowledge", "save_note"],
            store=store,
            on_token=on_tok,
            on_reasoning=on_reas,
            on_event=stream_events.append,
            stream=True,
        )

    assert resumed.status == RunStatus.COMPLETED
    assert resumed.final_answer == "审批完成"
    assert executed == ["search_knowledge", "save_note"]  # c1 不重跑
    assert tokens == ["审批", "完成"]
    assert [e.type for e in stream_events if e.type in {"llm_reasoning", "llm_token"}] == [
        "llm_reasoning",
        "llm_token",
        "llm_token",
    ]


@pytest.mark.asyncio
async def test_run_chat_agent_v2_callbacks_confirm_ask_user_and_abort():
    ctx = ToolContext(db=MagicMock(), user_id=uuid4(), conversation_id=uuid4())
    store = InMemoryCheckpointStore()
    rounds: list[int] = []
    proses: list[str] = []
    notices: list[str] = []
    tokens: list[str] = []
    reasonings: list[tuple[str, int]] = []
    step_snapshots: list[list[dict]] = []
    confirm_calls: list[str] = []
    executed: list[str] = []

    async def on_round(r: int) -> None:
        rounds.append(r)

    async def on_prose(text: str) -> None:
        proses.append(text)

    async def on_notice(text: str) -> None:
        notices.append(text)

    async def on_token(delta: str) -> None:
        tokens.append(delta)

    async def on_reasoning(delta: str, chars: int) -> None:
        reasonings.append((delta, chars))

    async def on_step(steps: list[dict]) -> None:
        step_snapshots.append([dict(s) for s in steps])

    async def before_tool(name: str, args: dict, step: dict) -> bool:
        confirm_calls.append(f"{name}:{step.get('idx')}")
        return name != "run_shell"  # run_code 允许，run_shell 拒绝

    async def ask_user(args: dict, step: dict) -> dict:
        return {"tool": "ask_user", "ok": True, "result": {"answer": "选 A"}}

    turn = 0

    async def fake_chat_stream(messages, tools=None, **kwargs):
        nonlocal turn
        turn += 1
        if turn == 1:
            assert any(m.get("content") == "历史上下文" for m in messages)
            return {
                "role": "assistant",
                "content": "我先确认并执行工具。",
                "tool_calls": [
                    _tool_call("c_ask", "ask_user", {"question": "选哪个？"}),
                    _tool_call("c_code", "run_code", {"code": "1+1"}),
                    _tool_call("c_sh", "run_shell", {"cmd": "rm -rf"}),
                ],
            }
        await kwargs["on_reasoning"]("综合分析", 4)
        await kwargs["on_token"]("最终")
        await kwargs["on_token"]("结论")
        return {"role": "assistant", "content": "最终结论"}

    async def fake_exec(name, arguments, ctx2):
        executed.append(name)
        return {"tool": name, "ok": True, "result": {"exit_code": 0, "stdout": "2"}}

    with (
        patch("app.services.runtime.adapter.chat_stream", new=fake_chat_stream),
        patch("app.services.runtime.adapter.execute_tool", new=fake_exec),
    ):
        res = await run_chat_agent_v2(
            ctx,
            system_prompt="sys",
            user_message="请帮我分析",
            context_messages=[{"role": "assistant", "content": "历史上下文"}],
            tool_names=["ask_user", "run_code", "run_shell"],
            confirm_tools={"run_code", "run_shell"},
            interactive_tools={"ask_user": ask_user},
            before_tool=before_tool,
            on_round=on_round,
            on_prose=on_prose,
            on_notice=on_notice,
            on_step=on_step,
            on_token=on_token,
            on_reasoning=on_reasoning,
            store=store,
        )

    assert res.final_text == "最终结论"
    assert res.stopped_reason == "final_answer"
    assert res.rounds_used == 2
    assert res.turn_state["runtime"] == "v2"
    assert res.turn_state["run_id"]
    assert rounds == [1, 2]
    assert proses == ["我先确认并执行工具。"]
    assert tokens == ["最终", "结论"]
    assert reasonings == [("综合分析", 4)]
    assert confirm_calls == ["run_code:2", "run_shell:3"]
    assert executed == ["run_code"]  # run_shell 被拒绝未执行，ask_user 走交互钩子
    assert len(res.steps) == 3
    assert res.steps[0]["tool"] == "ask_user" and res.steps[0]["status"] == "ok"
    assert res.steps[1]["tool"] == "run_code" and res.steps[1]["status"] == "ok"
    assert res.steps[2]["tool"] == "run_shell" and res.steps[2]["status"] == "failed"

    # 客户端断连检查 -> stopped_reason == "disconnected"
    aborted = await run_chat_agent_v2(
        ctx,
        system_prompt="sys",
        user_message="abort",
        tool_names=["ask_user"],
        check_aborted=AsyncMock(return_value=True),
        store=InMemoryCheckpointStore(),
    )
    assert aborted.stopped_reason == "disconnected"


@pytest.mark.asyncio
async def test_chat_agent_stream_canary_switch_off_and_on(monkeypatch):
    from app.routers import chat as chat_router

    uid = uuid4()
    cid = uuid4()
    user = SimpleNamespace(id=uid, research_direction="ai", role="user")
    conv = SimpleNamespace(id=cid, document_ids=[])

    monkeypatch.setattr(chat_agent_stream, "AsyncSessionLocal", lambda: _DummySessionCtx())
    monkeypatch.setattr(chat_agent_stream, "get_conversation", AsyncMock(return_value=conv))
    monkeypatch.setattr(chat_agent_stream, "add_message", AsyncMock())
    monkeypatch.setattr(chat_agent_stream, "_build_agent_context", AsyncMock(return_value=([], "")))
    monkeypatch.setattr(chat_agent_stream, "set_conversation_mode", AsyncMock())
    monkeypatch.setattr(chat_agent_stream, "_upsert_draft_message", AsyncMock())
    monkeypatch.setattr(
        chat_agent_stream,
        "_new_qa_run_info",
        AsyncMock(return_value={"request_id": "req-1", "t0": 0.0}),
    )
    monkeypatch.setattr(
        chat_agent_stream,
        "_finalize_qa_run",
        AsyncMock(return_value={"run_id": "qa-1"}),
    )
    persist_mock = AsyncMock(return_value=SimpleNamespace(id=uuid4()))
    monkeypatch.setattr(chat_agent_stream, "_persist_agent_message", persist_mock)
    monkeypatch.setattr(chat_builders, "_persist_agent_message", persist_mock)
    monkeypatch.setattr(chat_router, "_persist_agent_message", persist_mock)
    monkeypatch.setattr(
        "app.services.custom_tool_service.ensure_registered",
        AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(
        "app.services.mcp_client_service.ensure_registered",
        AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(
        chat_agent_stream.tool_cache_service,
        "get_loaded",
        AsyncMock(return_value=set()),
    )

    # 1. 开关关闭：走旧 run_agent_loop
    monkeypatch.setattr(get_settings(), "agent_runtime_v2_enabled", False)
    v1_mock = AsyncMock(
        return_value=SimpleNamespace(
            final_text="v1 流式回答",
            steps=[],
            messages=[],
            rounds_used=1,
            stopped_reason="final_answer",
            tool_results=[],
            llm_error=None,
            disabled_tools=[],
            usage={"prompt_tokens": 5, "completion_tokens": 3},
            llm_ms=10,
            turn_state={},
            trace_id=None,
        )
    )
    v2_spy = AsyncMock()
    monkeypatch.setattr(chat_agent_stream, "run_agent_loop", v1_mock)
    monkeypatch.setattr(chat_agent_stream, "run_chat_agent_v2", v2_spy)

    chunks_v1 = [
        chunk
        async for chunk in chat_agent_stream._agent_event_stream(
            conversation_id=cid,
            query="看看库里有哪些论文",
            current_user=user,
            effective_request_id="req-v1",
            skip_user_message=False,
            stop_signal=SimpleNamespace(is_set=lambda: False),
            trace_enabled=True,
        )
    ]
    assert v1_mock.await_count == 1
    assert v2_spy.await_count == 0
    assert any("v1 流式回答" in c for c in chunks_v1)

    # 2. 开关开启（工作模式 + 企业模式）：走 Runtime v2 并流式吐出 [THINK] / [PROSE] / token
    monkeypatch.setattr(get_settings(), "agent_runtime_v2_enabled", True)
    store = InMemoryCheckpointStore()
    turn = 0

    async def fake_chat_stream(messages, tools=None, **kwargs):
        nonlocal turn
        turn += 1
        if turn == 1:
            return {
                "role": "assistant",
                "content": "正在检索相关条文",
                "tool_calls": [_tool_call("c1", "search_knowledge", {"query": "保函"})],
            }
        await kwargs["on_reasoning"]("核对引用锚点", 6)
        await kwargs["on_token"]("保证金为 2% ")
        await kwargs["on_token"]("[doc1#p1#c0]。")
        return {"role": "assistant", "content": "保证金为 2% [doc1#p1#c0]。"}

    async def fake_exec(name, arguments, ctx2):
        return {
            "tool": name,
            "ok": True,
            "result": {
                "matches": [
                    {
                        "citation_anchor": "[doc1#p1#c0]",
                        "score": 0.92,
                        "document_id": "doc1",
                        "doc_title": "招标文件",
                        "page_num": 1,
                        "content": "保证金 2%",
                    }
                ]
            },
        }

    v1_off_mock = AsyncMock()
    monkeypatch.setattr(chat_agent_stream, "run_agent_loop", v1_off_mock)
    monkeypatch.setattr(
        chat_agent_stream,
        "run_chat_agent_v2",
        lambda ctx, **kw: run_chat_agent_v2(ctx, store=store, **kw),
    )

    with (
        patch("app.services.runtime.adapter.chat_stream", new=fake_chat_stream),
        patch("app.services.runtime.adapter.execute_tool", new=fake_exec),
    ):
        chunks_v2 = [
            chunk
            async for chunk in chat_agent_stream._agent_event_stream(
                conversation_id=cid,
                query="核查招标文件里的保证金比例",
                current_user=user,
                effective_request_id="req-v2",
                skip_user_message=False,
                stop_signal=SimpleNamespace(is_set=lambda: False),
                trace_enabled=True,
                preset=get_mode_preset("enterprise"),
            )
        ]

    v1_off_mock.assert_not_awaited()
    joined = "".join(chunks_v2)
    assert "data: [THINK]" in joined
    assert "data: [PROSE]" in joined
    assert "保证金为 2%" in joined
    assert "data: [DONE]" in joined
    assert persist_mock.await_args.kwargs["meta"]["turn_state"]["runtime"] == "v2"
