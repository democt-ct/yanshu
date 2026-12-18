"""Runtime v2 Phase C 第一阶段灰度切流与护栏对齐测试。"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
from app.dependencies import get_current_user
from app.main import app
from app.services.agent_loop import AgentLLMError, AgentLoopResult
from app.services.agent_tools import ToolContext
from app.services.runtime import InMemoryCheckpointStore, RunStatus
from app.services.runtime.adapter import run_agent_v2


class _DummySessionCtx:
    async def __aenter__(self):
        return MagicMock()

    async def __aexit__(self, exc_type, exc, tb):
        return False


def _make_user(uid: UUID | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        id=uid or UUID("550e8400-e29b-41d4-a716-446655440000"),
        email="canary@example.com",
        role="user",
        research_direction="ai",
    )


def _tool_call(call_id: str, name: str, arguments: dict) -> dict:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)},
    }


def test_agent_run_switch_off_uses_v1_and_switch_on_uses_v2(monkeypatch):
    user = _make_user()
    app.dependency_overrides[get_current_user] = lambda: user
    client = TestClient(app)

    try:
        # 1. 开关关闭（默认 False）：走旧 run_agent_loop
        monkeypatch.setattr(get_settings(), "agent_runtime_v2_enabled", False)
        v1_result = AgentLoopResult(
            final_text="v1 answer",
            stopped_reason="final_answer",
            rounds_used=1,
            steps=[{"tool": "search_knowledge", "ok": True}],
        )
        with (
            patch("app.routers.agent.AsyncSessionLocal", return_value=_DummySessionCtx()),
            patch(
                "app.routers.agent.run_agent_loop",
                new=AsyncMock(return_value=v1_result),
            ) as mock_v1,
        ):
            resp_v1 = client.post("/agent/run", json={"message": "测试 v1"})
        assert resp_v1.status_code == 200
        body_v1 = resp_v1.json()
        assert body_v1["runtime"] == "v1"
        assert body_v1["answer"] == "v1 answer"
        mock_v1.assert_awaited_once()

        # 2. 开关开启：走 Runtime v2 适配层
        monkeypatch.setattr(get_settings(), "agent_runtime_v2_enabled", True)
        store = InMemoryCheckpointStore()

        async def fake_chat_complete(messages, tools=None, **kwargs):
            usage_sink = kwargs.get("usage_sink")
            if isinstance(usage_sink, dict):
                usage_sink["prompt_tokens"] = 15
                usage_sink["completion_tokens"] = 9
            if not any(m.get("role") == "tool" for m in messages):
                assert tools and len(tools) == 5
                return {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [_tool_call("c1", "search_knowledge", {"query": "RAG"})],
                }
            return {"role": "assistant", "content": "v2 answer"}

        async def fake_execute_tool(name, arguments, ctx):
            assert name == "search_knowledge"
            return {"tool": name, "ok": True, "result": {"matches": [{"title": "doc1"}]}}

        with (
            patch("app.routers.agent.AsyncSessionLocal", return_value=_DummySessionCtx()),
            patch("app.routers.agent.run_agent_loop", new=AsyncMock()) as mock_v1_off,
            patch("app.services.runtime.adapter.PostgresCheckpointStore", return_value=store),
            patch("app.services.runtime.adapter.chat_complete", new=fake_chat_complete),
            patch("app.services.runtime.adapter.execute_tool", new=fake_execute_tool),
        ):
            resp_v2 = client.post("/agent/run", json={"message": "测试 v2"})
        assert resp_v2.status_code == 200
        body_v2 = resp_v2.json()
        assert body_v2["runtime"] == "v2"
        assert body_v2["status"] == "COMPLETED"
        assert body_v2["answer"] == "v2 answer"
        assert body_v2["run_id"]
        assert len(body_v2["steps"]) == 1
        assert body_v2["steps"][0]["tool"] == "search_knowledge"
        mock_v1_off.assert_not_awaited()
    finally:
        app.dependency_overrides.clear()


def test_agent_run_v2_http_pause_and_approve_resume_flow(monkeypatch):
    owner = _make_user(UUID("550e8400-e29b-41d4-a716-446655440001"))
    other = _make_user(UUID("550e8400-e29b-41d4-a716-446655440099"))
    current_actor = {"user": owner}
    app.dependency_overrides[get_current_user] = lambda: current_actor["user"]
    client = TestClient(app)

    store = InMemoryCheckpointStore()
    llm_calls = 0
    executed_calls: list[str] = []

    async def fake_chat_complete(messages, tools=None, **kwargs):
        nonlocal llm_calls
        llm_calls += 1
        if llm_calls == 1:
            return {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    _tool_call("call_01", "search_knowledge", {"query": "条款"}),
                    _tool_call("call_02", "save_note", {"title": "结论", "content": "ok"}),
                ],
            }
        tool_msgs = [m for m in messages if m.get("role") == "tool"]
        assert [m["tool_call_id"] for m in tool_msgs] == ["call_01", "call_02"]
        return {"role": "assistant", "content": "审批通过并已保存笔记。"}

    async def fake_execute_tool(name, arguments, ctx):
        executed_calls.append(name)
        if name == "search_knowledge":
            return {"tool": name, "ok": True, "result": {"matches": [{"title": "docA"}]}}
        return {"tool": name, "ok": True, "result": {"saved": True}}

    try:
        monkeypatch.setattr(get_settings(), "agent_runtime_v2_enabled", True)

        with (
            patch("app.routers.agent.AsyncSessionLocal", return_value=_DummySessionCtx()),
            patch("app.services.runtime.adapter.PostgresCheckpointStore", return_value=store),
            patch("app.services.runtime.adapter.chat_complete", new=fake_chat_complete),
            patch("app.services.runtime.adapter.execute_tool", new=fake_execute_tool),
        ):
            pause_resp = client.post(
                "/agent/run",
                json={"message": "检索并存笔记", "approval_tools": ["save_note"]},
            )
            assert pause_resp.status_code == 200
            paused = pause_resp.json()
            assert paused["status"] == "PAUSED"
            assert paused["stopped_reason"] == "awaiting_approval"
            assert paused["pause_payload"]["call_id"] == "call_02"
            assert executed_calls == ["search_knowledge"]
            assert llm_calls == 1
            run_id = paused["run_id"]

            # 越权用户尝试审批 -> 403
            current_actor["user"] = other
            forbidden = client.post(
                f"/agent/runs/{run_id}/approve",
                json={"call_id": "call_02", "decision": "approve"},
            )
            assert forbidden.status_code == 403

            # 归属用户：错误 call_id -> 400
            current_actor["user"] = owner
            mismatch = client.post(
                f"/agent/runs/{run_id}/approve",
                json={"call_id": "wrong_call", "decision": "approve"},
            )
            assert mismatch.status_code == 400

            # 无效 UUID / 不存在 run_id -> 400 / 404
            bad_uuid = client.post(
                "/agent/runs/not-a-uuid/approve",
                json={"call_id": "call_02", "decision": "approve"},
            )
            assert bad_uuid.status_code == 400
            missing = client.post(
                f"/agent/runs/{uuid4()}/approve",
                json={"call_id": "call_02", "decision": "approve"},
            )
            assert missing.status_code == 404

            # 本人批准 -> 仅执行 call_02，不重跑 call_01 与 Round 1 LLM
            resume_resp = client.post(
                f"/agent/runs/{run_id}/approve",
                json={"call_id": "call_02", "decision": "approve"},
            )
            assert resume_resp.status_code == 200
            resumed = resume_resp.json()
            assert resumed["status"] == "COMPLETED"
            assert resumed["runtime"] == "v2"
            assert resumed["answer"] == "审批通过并已保存笔记。"
            assert executed_calls == ["search_knowledge", "save_note"]
            assert llm_calls == 2
    finally:
        app.dependency_overrides.clear()


def test_agent_run_v2_llm_error_returns_502(monkeypatch):
    user = _make_user()
    app.dependency_overrides[get_current_user] = lambda: user
    client = TestClient(app)
    store = InMemoryCheckpointStore()

    async def broken_llm(messages, tools=None, **kwargs):
        raise AgentLLMError("upstream down")

    try:
        monkeypatch.setattr(get_settings(), "agent_runtime_v2_enabled", True)
        with (
            patch("app.routers.agent.AsyncSessionLocal", return_value=_DummySessionCtx()),
            patch("app.services.runtime.adapter.PostgresCheckpointStore", return_value=store),
            patch("app.services.runtime.adapter.chat_complete", new=broken_llm),
        ):
            resp = client.post("/agent/run", json={"message": "测试 502"})
        assert resp.status_code == 502
        assert "AgentLLMError" in resp.json()["detail"]
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_adapter_preserves_zero_result_breaker_and_repeat_guards():
    ctx = ToolContext(db=MagicMock(), user_id=uuid4())
    store = InMemoryCheckpointStore()
    executed: list[str] = []
    round_idx = 0

    # 连续两轮检索 0 条结果 -> 触发零结果熔断，第 3 轮硬发 search_knowledge 在执行层被拒
    async def fake_chat_complete(messages, tools=None, **kwargs):
        nonlocal round_idx
        round_idx += 1
        if round_idx == 1:
            return {
                "role": "assistant",
                "content": "",
                "tool_calls": [_tool_call("c1", "search_knowledge", {"query": "词一"})],
            }
        if round_idx == 2:
            return {
                "role": "assistant",
                "content": "",
                "tool_calls": [_tool_call("c2", "search_knowledge", {"query": "词二"})],
            }
        if round_idx == 3:
            # 试图无视熔断继续发同参重复检索 -> 必须在执行层被拦截
            return {
                "role": "assistant",
                "content": "",
                "tool_calls": [_tool_call("c3", "search_knowledge", {"query": "词二"})],
            }
        return {"role": "assistant", "content": "证据不足，无法给出结论。"}

    async def fake_execute_tool(name, arguments, ctx2):
        executed.append(f"{name}:{arguments.get('query')}")
        return {"tool": name, "ok": True, "result": {"matches": []}}

    with (
        patch("app.services.runtime.adapter.chat_complete", new=fake_chat_complete),
        patch("app.services.runtime.adapter.execute_tool", new=fake_execute_tool),
    ):
        state, steps = await run_agent_v2(
            ctx,
            system_prompt="sys",
            user_message="查资料",
            tool_names=["search_knowledge", "read_document"],
            store=store,
        )

    assert state.status == RunStatus.COMPLETED
    assert state.final_answer == "证据不足，无法给出结论。"
    assert executed == ["search_knowledge:词一", "search_knowledge:词二"]
    assert state.hook_state["turn_budget"]["no_progress_tripped"] is True
    assert state.hook_state["turn_budget"]["tool_counts"]["search_knowledge"] == 2
    assert state.hook_state["turn_budget"]["denied"] == 1
    assert steps[-1]["rejected"] is True
