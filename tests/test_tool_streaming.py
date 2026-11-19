"""命令输出流式可见测试：流式解析、降级补推、结果摘要与循环内输出累积。"""

import json
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from app.services.agent_loop import run_agent_loop
from app.services.agent_tools import (
    ToolContext,
    ToolSpec,
    _exec_result,
    _sandbox_call,
    _sandbox_stream,
)


def _ctx(output=None) -> ToolContext:
    return ToolContext(db=MagicMock(), user_id=uuid4(), output=output)


def _fake_settings() -> MagicMock:
    settings = MagicMock()
    settings.sandbox_url = "http://sandbox.test:8001"
    settings.sandbox_token = "tok-" + "test"
    return settings


class _FakeStreamResponse:
    """流式接口的假响应：按行产出 NDJSON，末尾可空行/坏行。"""

    def __init__(self, status_code: int, lines: list[str]) -> None:
        self.status_code = status_code
        self._lines = lines

    async def aiter_lines(self):
        for line in self._lines:
            yield line

    async def aread(self) -> bytes:
        return b""


def _fake_client_with_stream(lines: list[str], status_code: int = 200) -> MagicMock:
    response = _FakeStreamResponse(status_code, lines)
    stream_cm = MagicMock()
    stream_cm.__aenter__ = AsyncMock(return_value=response)
    stream_cm.__aexit__ = AsyncMock(return_value=False)
    client = MagicMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    client.stream = MagicMock(return_value=stream_cm)
    return client


def _llm_message(content: str = "", calls: list | None = None) -> dict:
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
# 沙箱流式接口：frames → 回调 + 结果
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sandbox_stream_parses_frames_and_emits_output(monkeypatch):
    from app.services import agent_tools

    monkeypatch.setattr(agent_tools, "get_settings", _fake_settings)
    output = AsyncMock()
    ctx = _ctx(output=output)

    lines = [
        json.dumps({"type": "stdout", "data": "hello\n"}),
        # 空行与坏行都必须被跳过，不能中断流
        "",
        "not-json",
        json.dumps({"type": "stderr", "data": "warn\n"}),
        json.dumps(
            {
                "type": "end",
                "exit_code": 0,
                "timed_out": False,
                "duration_ms": 42,
                "artifacts": [],
            }
        ),
    ]
    client = _fake_client_with_stream(lines)
    with patch("app.services.agent_tools.httpx.AsyncClient", return_value=client):
        data = await _sandbox_stream(ctx, "/shell/stream", {"command": "ls"}, 10)

    # 回调按收取顺序收到片段（空片段不推）
    assert [call.args for call in output.await_args_list] == [
        ("stdout", "hello\n"),
        ("stderr", "warn\n"),
    ]
    # 返回 dict 由 end 帧提供元信息，输出由流片段拼接补齐
    assert data["stdout"] == "hello\n"
    assert data["stderr"] == "warn\n"
    assert data["exit_code"] == 0
    assert data["duration_ms"] == 42
    assert data["type"] == "end"
    # 流式路径必须打到 stream 端点且带鉴权头
    assert client.stream.call_args.args[1].endswith("/shell/stream")
    assert client.stream.call_args.kwargs["headers"]["X-Sandbox-Token"] == "tok-test"


# ---------------------------------------------------------------------------
# 老沙箱降级：流式 404 → 一次性接口 + 完整输出补推
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sandbox_stream_falls_back_when_unsupported(monkeypatch):
    from app.services import agent_tools

    monkeypatch.setattr(agent_tools, "get_settings", _fake_settings)
    output = AsyncMock()
    ctx = _ctx(output=output)

    once_data = {
        "stdout": "full",
        "stderr": "",
        "exit_code": 0,
        "timed_out": False,
        "duration_ms": 5,
        "artifacts": [],
    }
    client = _fake_client_with_stream([], status_code=404)
    once_mock = AsyncMock(return_value=once_data)
    with (
        patch("app.services.agent_tools.httpx.AsyncClient", return_value=client),
        patch("app.services.agent_tools._sandbox_once", new=once_mock),
    ):
        data = await _sandbox_call(
            ctx,
            once_path="/shell",
            stream_path="/shell/stream",
            payload={"command": "ls"},
            timeout_s=10,
        )

    assert data == once_data
    once_mock.assert_awaited_once()
    assert once_mock.await_args.args[0] == "/shell"
    # 老沙箱没有增量：结束时把完整 stdout 补推一次（空 stderr 不推）
    assert [call.args for call in output.await_args_list] == [("stdout", "full")]


# ---------------------------------------------------------------------------
# 结果摘要：超时 / 非零退出码 / 成功
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_exec_result_marks_timeout_and_nonzero(tmp_path, monkeypatch):
    from app.services import agent_tools

    settings = _fake_settings()
    settings.upload_dir = str(tmp_path)
    monkeypatch.setattr(agent_tools, "get_settings", lambda: settings)
    monkeypatch.setattr(
        agent_tools, "_save_artifacts", AsyncMock(return_value=[])
    )
    ctx = _ctx()

    timed_out = await _exec_result(
        ctx,
        {
            "stdout": "",
            "stderr": "",
            "exit_code": None,
            "timed_out": True,
            "duration_ms": 20000,
            "artifacts": [],
        },
        20,
        "命令",
    )
    assert timed_out["timed_out"] is True
    assert "20s" in timed_out["error"]
    assert "超过" in timed_out["error"]

    failed = await _exec_result(
        ctx,
        {
            "stdout": "partial",
            "stderr": "boom",
            "exit_code": 2,
            "timed_out": False,
            "duration_ms": 12,
            "artifacts": [],
        },
        20,
        "命令",
    )
    assert "非零退出码" in failed["error"]
    assert failed["stderr"] == "boom"

    ok = await _exec_result(
        ctx,
        {
            "stdout": "done",
            "stderr": "",
            "exit_code": 0,
            "timed_out": False,
            "duration_ms": 8,
            "artifacts": [],
        },
        20,
        "命令",
    )
    assert "error" not in ok
    assert ok["stdout"] == "done"


# ---------------------------------------------------------------------------
# Agent 循环：工具输出累积到 step 并随快照推送
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_agent_loop_collects_stream_output():
    ctx = _ctx()
    emitted: list[list[dict]] = []
    streamed: list[tuple[str, str]] = []

    fake_spec = ToolSpec(
        name="fake_stream_tool",
        description="测试用流式工具",
        parameters={"type": "object", "properties": {}},
        timeout=10.0,
        handler=AsyncMock(),
    )

    async def fake_execute(name, arguments, tool_ctx):
        # 连续两次推流：节流下可能只 emit 一次，但最终完成帧必须带全
        await tool_ctx.output("stdout", "a")
        await tool_ctx.output("stdout", "b")
        streamed.append(("stdout", "a"))
        streamed.append(("stdout", "b"))
        return {"ok": True, "result": {"stdout": "ab"}}

    async def on_step(snapshot):
        emitted.append(snapshot)

    turns = [
        _llm_message(calls=[_tool_call("c1", "fake_stream_tool", {})]),
        _llm_message("完成。"),
    ]
    with (
        patch("app.services.agent_loop.chat_complete", new=AsyncMock(side_effect=turns)),
        patch("app.services.agent_loop.execute_tool", new=fake_execute),
        patch.dict(
            "app.services.agent_loop.TOOL_REGISTRY",
            {"fake_stream_tool": fake_spec},
        ),
    ):
        result = await run_agent_loop(
            ctx,
            system_prompt="sys",
            user_message="q",
            tool_names=["fake_stream_tool"],
            total_budget_s=30,
            on_step=on_step,
        )

    step = result.steps[0]
    assert step["tool"] == "fake_stream_tool"
    assert step["output_tail"] == "ab"
    assert step["output_seq"] >= 1
    assert isinstance(step["started_at"], int) and step["started_at"] > 0
    assert streamed == [("stdout", "a"), ("stdout", "b")]
    # 完成帧（以及可能的首帧）快照里带输出；不断言中间帧数量
    snapshots_with_tail = [
        s
        for snapshot in emitted
        for s in snapshot
        if s.get("tool") == "fake_stream_tool" and s.get("output_tail") == "ab"
    ]
    assert snapshots_with_tail
    assert result.stopped_reason == "final_answer"
    assert result.final_text == "完成。"


# ---------------------------------------------------------------------------
# 2B：后台命令与任务状态
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_shell_background_returns_job(monkeypatch):
    from app.services import agent_tools

    settings = MagicMock()
    settings.sandbox_token = "tok"
    settings.sandbox_url = "http://sandbox.test"
    monkeypatch.setattr(agent_tools, "get_settings", lambda: settings)

    called: dict = {}

    async def fake_once(path, payload, timeout_s):
        called.update(path=path, payload=payload)
        return {"job_id": "abc123", "status": "running"}

    monkeypatch.setattr(agent_tools, "_sandbox_once", fake_once)
    ctx = ToolContext(db=MagicMock(), user_id=uuid4(), conversation_id=uuid4())

    out = await agent_tools._run_shell(ctx, "sleep 60", background=True)

    assert out["background"] is True
    assert out["job_id"] == "abc123"
    assert called["path"] == "/shell/background"
    assert called["payload"]["workspace"] == f"{ctx.user_id}/{ctx.conversation_id}"


@pytest.mark.asyncio
async def test_job_status_waits_and_saves_artifacts(monkeypatch):
    from app.services import agent_tools

    running = {"job_id": "j1", "status": "running", "stdout": "half"}
    done = {
        "job_id": "j1",
        "status": "done",
        "exit_code": 0,
        "stdout": "all done",
        "stderr": "",
        "artifacts": [{"filename": "a.txt", "content_b64": "eA=="}],
    }
    calls = {"n": 0}

    async def fake_get(path, timeout_s=15.0):
        calls["n"] += 1
        return running if calls["n"] == 1 else done

    saved = AsyncMock(
        return_value=[{"filename": "a.txt", "size_bytes": 1, "url": "/u"}]
    )
    monkeypatch.setattr(agent_tools, "_sandbox_get", fake_get)
    monkeypatch.setattr(agent_tools, "_save_artifacts", saved)

    out = await agent_tools._job_status(
        ToolContext(db=MagicMock(), user_id=uuid4()), "j1", wait_s=5
    )

    assert out["status"] == "done"
    assert out["exit_code"] == 0
    assert out["stdout"] == "all done"
    assert out["artifacts"][0]["filename"] == "a.txt"
    saved.assert_awaited_once()
