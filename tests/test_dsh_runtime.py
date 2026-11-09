"""P1：内部工具桥（DSH 回调）与 DSH 事件适配测试。"""

import json
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.dependencies import get_current_user, get_tool_claims
from app.main import app
from app.models.user import User
from app.services.agent_tools import ToolContext
from app.services.dsh_agent_service import DSHRuntimeError, run_dsh_agent

USER_ID = uuid4()


@pytest.fixture
def mock_user():
    user = MagicMock(spec=User)
    user.id = USER_ID
    user.email = "dsh@example.com"
    user.role = "student"
    user.research_direction = "computer_vision"
    return user


@pytest.fixture
def client(mock_user):
    async def _mock_user():
        return mock_user

    async def _mock_claims():
        return {"sub": str(USER_ID), "rid": "test-request"}

    app.dependency_overrides[get_current_user] = _mock_user
    app.dependency_overrides[get_tool_claims] = _mock_claims
    yield TestClient(app)
    app.dependency_overrides.clear()


class TestInternalTools:
    def test_manifest_lists_readonly_tools(self, client):
        resp = client.get("/internal/tools/manifest")
        assert resp.status_code == 200
        names = [t["name"] for t in resp.json()["tools"]]
        assert "search_knowledge" in names
        assert "run_code" in names
        assert "save_note" in names

    def test_unknown_tool_rejected(self, client):
        resp = client.post("/internal/tools/delete_everything", json={})
        assert resp.status_code == 404

    def test_identity_parameter_rejected(self, client):
        resp = client.post(
            "/internal/tools/search_knowledge",
            json={"query": "x", "user_id": str(USER_ID)},
        )
        assert resp.status_code == 400

    def test_tool_call_delegates_with_token_user(self, client):
        with patch(
            "app.routers.internal_tools.execute_tool",
            new=AsyncMock(return_value={"tool": "search_knowledge", "ok": True, "result": {}}),
        ) as execute:
            resp = client.post(
                "/internal/tools/search_knowledge", json={"query": "金属表面缺陷检测"}
            )
        assert resp.status_code == 200
        assert resp.json()["ok"] is True
        ctx = execute.await_args.args[2]
        assert isinstance(ctx, ToolContext)
        assert ctx.user_id == USER_ID


class TestRunCodeApproval:
    def test_run_code_without_channel_is_rejected(self, client):
        with patch(
            "app.routers.internal_tools.execute_tool", new=AsyncMock()
        ) as execute:
            resp = client.post(
                "/internal/tools/run_code", json={"code": "print(1)"}
            )
        assert resp.status_code == 200
        assert resp.json()["ok"] is False
        execute.assert_not_awaited()

    def test_run_code_publishes_confirm_and_waits(self, client):
        from app.services.tool_gate_service import get_tool_gate

        gate = get_tool_gate()
        queue = gate.register("test-request")
        confirm = MagicMock()
        confirm.wait = AsyncMock(return_value=True)
        try:
            with patch(
                "app.routers.internal_tools.get_confirm_signal_service",
                return_value=confirm,
            ), patch(
                "app.routers.internal_tools.execute_tool",
                new=AsyncMock(return_value={"tool": "run_code", "ok": True, "result": {}}),
            ) as execute:
                resp = client.post(
                    "/internal/tools/run_code", json={"code": "print(1)"}
                )
        finally:
            gate.unregister("test-request")

        assert resp.status_code == 200
        assert resp.json()["ok"] is True
        execute.assert_awaited_once()
        frames = []
        while not queue.empty():
            frames.append(queue.get_nowait())
        assert frames[0]["status"] == "running"
        assert frames[0]["step"].startswith("confirm:")
        assert frames[-1]["status"] == "ok"

    def test_run_code_second_call_after_allow_auto_passes(self, client):
        """首次允许后，同一请求内后续 run_code 不再询问、直接放行。"""
        from app.services.tool_gate_service import get_tool_gate

        gate = get_tool_gate()
        queue = gate.register("test-request")
        confirm = MagicMock()
        confirm.wait = AsyncMock(return_value=True)
        try:
            with patch(
                "app.routers.internal_tools.get_confirm_signal_service",
                return_value=confirm,
            ), patch(
                "app.routers.internal_tools.execute_tool",
                new=AsyncMock(return_value={"tool": "run_code", "ok": True, "result": {}}),
            ) as execute:
                resp1 = client.post("/internal/tools/run_code", json={"code": "print(1)"})
                frames_first = []
                while not queue.empty():
                    frames_first.append(queue.get_nowait())
                resp2 = client.post("/internal/tools/run_code", json={"code": "print(2)"})
                frames_second = []
                while not queue.empty():
                    frames_second.append(queue.get_nowait())
        finally:
            gate.unregister("test-request")

        assert resp1.json()["ok"] is True
        assert resp2.json()["ok"] is True
        confirm.wait.assert_awaited_once()  # 第二次不再询问
        assert execute.await_count == 2  # 两次都执行了
        assert frames_first[0]["status"] == "running"
        assert any("已允许" in str(f.get("detail")) for f in frames_first)
        assert len(frames_second) == 1
        assert frames_second[0]["status"] == "ok"
        assert "自动放行" in str(frames_second[0]["detail"])

    def test_run_code_second_call_after_deny_auto_skips(self, client):
        """首次被拒/超时后，同一请求内后续 run_code 直接跳过，不再等待。"""
        from app.services.tool_gate_service import get_tool_gate

        gate = get_tool_gate()
        gate.register("test-request")
        confirm = MagicMock()
        confirm.wait = AsyncMock(return_value=False)
        try:
            with patch(
                "app.routers.internal_tools.get_confirm_signal_service",
                return_value=confirm,
            ), patch(
                "app.routers.internal_tools.execute_tool", new=AsyncMock()
            ) as execute:
                resp1 = client.post("/internal/tools/run_code", json={"code": "print(1)"})
                resp2 = client.post("/internal/tools/run_code", json={"code": "print(2)"})
        finally:
            gate.unregister("test-request")

        assert resp1.json()["ok"] is False
        assert resp2.json()["ok"] is False
        confirm.wait.assert_awaited_once()  # 第二次不再等待
        execute.assert_not_awaited()

    def test_decision_memory_cleared_on_unregister(self, client):
        """流结束后决定记忆一并清理，新请求从零开始询问。"""
        from app.services.tool_gate_service import get_tool_gate

        gate = get_tool_gate()
        gate.register("test-request-mem")
        gate.set_run_code_decision("test-request-mem", "allowed")
        assert gate.get_run_code_decision("test-request-mem") == "allowed"
        gate.unregister("test-request-mem")
        assert gate.get_run_code_decision("test-request-mem") is None


class FakeResponse:
    status_code = 200

    async def aread(self):
        return b""

    async def aiter_lines(self):
        events = [
            {"type": "session", "sessionId": "sess-1"},
            {"type": "status", "phase": "step_start", "turn": 1, "step": 1},
            {
                "type": "tool_call",
                "callId": "c1",
                "tool": "mcp__lab__search_knowledge",
                "input": {"query": "x"},
            },
            {
                "type": "tool_result",
                "callId": "c1",
                "status": "completed",
                "result": json.dumps(
                    {"tool": "search_knowledge", "ok": True, "result": {"matches": [1, 2, 3]}}
                ),
            },
            {
                "type": "status",
                "phase": "step_end",
                "turn": 1,
                "step": 1,
                "usage": {"inputTokens": 100, "outputTokens": 20},
            },
            {"type": "text", "text": "检索到 3 条结果。"},
            {"type": "final", "reason": {"kind": "completed"}, "text": "检索到 3 条结果。"},
            {"type": "runtime_exit", "code": 0},
        ]
        for event in events:
            yield json.dumps(event, ensure_ascii=False)


class FakeStream:
    async def __aenter__(self):
        return FakeResponse()

    async def __aexit__(self, *args):
        return False


class FakeClient:
    last_json = None

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def stream(self, *args, **kwargs):
        FakeClient.last_json = kwargs.get("json")
        return FakeStream()


@pytest.mark.asyncio
async def test_dsh_events_map_to_agent_result():
    ctx = ToolContext(
        db=MagicMock(),
        user_id=USER_ID,
        agent_token="token-1",
        agent_session_id="sess-prev",
    )
    steps_snapshots = []

    async def on_step(steps):
        steps_snapshots.append(list(steps))

    with patch(
        "app.services.dsh_agent_service._health_ok", new=AsyncMock(return_value=True)
    ), patch(
        "app.services.dsh_agent_service.httpx.AsyncClient", new=FakeClient
    ):
        result = await run_dsh_agent(
            ctx,
            system_prompt="s",
            user_message="q",
            tool_names=["search_knowledge"],
            on_step=on_step,
        )

    assert result.final_text == "检索到 3 条结果。"
    assert result.stopped_reason == "final_answer"
    assert result.rounds_used == 1
    assert result.steps[0]["tool"] == "search_knowledge"
    assert result.steps[0]["status"] == "ok"
    assert result.steps[0]["result_count"] == 3
    assert result.usage == {"prompt_tokens": 100, "completion_tokens": 20}
    assert result.tool_results[0]["tool"] == "search_knowledge"
    assert result.session_id == "sess-1"
    assert FakeClient.last_json["sessionId"] == "sess-prev"
    assert steps_snapshots


@pytest.mark.asyncio
async def test_dsh_unavailable_raises_for_fallback():
    ctx = ToolContext(db=MagicMock(), user_id=USER_ID, agent_token="token-1")
    with patch(
        "app.services.dsh_agent_service._health_ok", new=AsyncMock(return_value=False)
    ), pytest.raises(DSHRuntimeError):
        await run_dsh_agent(
            ctx, system_prompt="s", user_message="q", tool_names=["search_knowledge"]
        )


class TestAskUserBridge:
    """ask_user 在工作模式（DSH 路径）的交互桥。"""

    def test_manifest_lists_new_tools(self, client):
        resp = client.get("/internal/tools/manifest")
        names = [t["name"] for t in resp.json()["tools"]]
        for expected in ("ask_user", "load_skill", "read_skill_file", "run_code"):
            assert expected in names

    def test_ask_without_channel_returns_error(self, client):
        with patch(
            "app.routers.internal_tools.execute_tool", new=AsyncMock()
        ) as execute:
            resp = client.post(
                "/internal/tools/ask_user",
                json={"question": "选哪个方案？", "options": ["方案A", "方案B"]},
            )
        assert resp.status_code == 200
        assert resp.json()["ok"] is False
        assert "聊天通道" in resp.json()["error"]
        execute.assert_not_awaited()

    def test_ask_publishes_frames_and_returns_choice(self, client):
        from app.services.tool_gate_service import get_tool_gate

        gate = get_tool_gate()
        queue = gate.register("test-request")
        reply = MagicMock()
        reply.wait = AsyncMock(return_value="方案A")
        try:
            with patch(
                "app.routers.internal_tools.get_user_reply_service",
                return_value=reply,
            ):
                resp = client.post(
                    "/internal/tools/ask_user",
                    json={"question": "选哪个方案？", "options": ["方案A", "方案B"]},
                )
            frames = []
            while not queue.empty():
                frames.append(queue.get_nowait())
        finally:
            gate.unregister("test-request")

        assert resp.json()["ok"] is True
        assert resp.json()["result"]["user_reply"] == "方案A"
        assert frames[0]["step"].startswith("ask:")
        assert frames[0]["status"] == "running"
        assert frames[0]["detail"] == "选哪个方案？"
        assert frames[0]["meta"]["options"] == ["方案A", "方案B"]
        assert frames[-1]["status"] == "ok"
        assert "方案A" in frames[-1]["detail"]

    def test_ask_timeout_degrades_and_keeps_going(self, client):
        from app.services.tool_gate_service import get_tool_gate

        gate = get_tool_gate()
        queue = gate.register("test-request")
        reply = MagicMock()
        reply.wait = AsyncMock(return_value=None)
        try:
            with patch(
                "app.routers.internal_tools.get_user_reply_service",
                return_value=reply,
            ):
                resp = client.post(
                    "/internal/tools/ask_user",
                    json={"question": "选哪个？", "options": ["A", "B"]},
                )
            frames = []
            while not queue.empty():
                frames.append(queue.get_nowait())
        finally:
            gate.unregister("test-request")

        assert resp.json()["ok"] is True
        assert resp.json()["result"]["user_reply"] is None
        assert "未响应" in resp.json()["result"]["note"]
        assert frames[-1]["status"] == "degraded"

    def test_ask_limited_to_two_per_request(self, client):
        from app.services.tool_gate_service import get_tool_gate

        gate = get_tool_gate()
        gate.register("test-request")
        reply = MagicMock()
        reply.wait = AsyncMock(return_value="A")
        try:
            with patch(
                "app.routers.internal_tools.get_user_reply_service",
                return_value=reply,
            ):
                r1 = client.post(
                    "/internal/tools/ask_user",
                    json={"question": "第一次？", "options": ["A", "B"]},
                )
                r2 = client.post(
                    "/internal/tools/ask_user",
                    json={"question": "第二次？", "options": ["A", "B"]},
                )
                r3 = client.post(
                    "/internal/tools/ask_user",
                    json={"question": "第三次？", "options": ["A", "B"]},
                )
        finally:
            gate.unregister("test-request")

        assert r1.json()["ok"] is True
        assert r2.json()["ok"] is True
        assert r3.json()["ok"] is False
        assert "上限" in r3.json()["error"]

    def test_ask_rejects_insufficient_options(self, client):
        from app.services.tool_gate_service import get_tool_gate

        gate = get_tool_gate()
        gate.register("test-request")
        try:
            resp = client.post(
                "/internal/tools/ask_user",
                json={"question": "只有一个选项？", "options": ["A"]},
            )
        finally:
            gate.unregister("test-request")
        assert resp.json()["ok"] is False

    def test_load_skill_delegates_to_execute_tool(self, client):
        with patch(
            "app.routers.internal_tools.execute_tool",
            new=AsyncMock(return_value={"tool": "load_skill", "ok": True, "result": {}}),
        ) as execute:
            resp = client.post(
                "/internal/tools/load_skill", json={"name": "nature-writing"}
            )
        assert resp.status_code == 200
        execute.assert_awaited_once()
