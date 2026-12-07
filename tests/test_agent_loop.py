"""Agent 循环引擎测试：循环骨架、失败矩阵、工具白名单。"""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from app.services.agent_loop import (
    AgentLLMError,
    _result_preview,
    _tool_payload,
    chat_complete,
    run_agent_loop,
)
from app.services.agent_tools import TOOL_REGISTRY, ToolContext


def _ctx(db=None) -> ToolContext:
    return ToolContext(db=db or MagicMock(), user_id=uuid4())


def _llm_message(content="", calls=None):
    """构造 OpenAI 兼容的 assistant 消息（chat_complete 的返回形态）。"""
    message = {"role": "assistant", "content": content}
    if calls:
        message["tool_calls"] = calls
    return message


def _tool_call(call_id, name, arguments):
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments)},
    }


def _http_response(status_code=200, message=None):
    response = MagicMock()
    response.status_code = status_code
    if message is not None:
        response.json.return_value = {"choices": [{"message": message}]}
    return response


def _fake_settings():
    # 占位密钥用拼接写法，避免被凭据扫描误报
    return MagicMock(
        llm_api_key="test-" + "key",
        llm_base_url="http://llm.test/v1",
        llm_model="test-model",
    )


def _mock_client(responses):
    """responses: 依次返回的 httpx 响应（异常则 raise）。"""
    client = MagicMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    client.post = AsyncMock(side_effect=responses)
    return client


# ---------------------------------------------------------------------------
# chat_complete：重试与失败语义
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_chat_complete_parses_message():
    client = _mock_client([_http_response(message=_llm_message("你好"))])
    with (
        patch("app.services.agent_loop.httpx.AsyncClient", return_value=client),
        patch("app.services.agent_loop.get_settings", return_value=_fake_settings()),
    ):
        msg = await chat_complete([{"role": "user", "content": "hi"}])
    assert msg["content"] == "你好"
    assert "tool_calls" not in msg


@pytest.mark.asyncio
async def test_chat_complete_retries_once_on_429(monkeypatch):
    monkeypatch.setattr("app.services.agent_loop.LLM_RETRY_BACKOFF_S", 0)
    client = _mock_client(
        [_http_response(status_code=429), _http_response(message=_llm_message("ok"))]
    )
    with (
        patch("app.services.agent_loop.httpx.AsyncClient", return_value=client),
        patch("app.services.agent_loop.get_settings", return_value=_fake_settings()),
    ):
        msg = await chat_complete([{"role": "user", "content": "hi"}])
    assert msg["content"] == "ok"
    assert client.post.await_count == 2


@pytest.mark.asyncio
async def test_chat_complete_gives_up_after_retry(monkeypatch):
    monkeypatch.setattr("app.services.agent_loop.LLM_RETRY_BACKOFF_S", 0)
    client = _mock_client(
        [_http_response(status_code=500), _http_response(status_code=500)]
    )
    with (
        patch("app.services.agent_loop.httpx.AsyncClient", return_value=client),
        patch("app.services.agent_loop.get_settings", return_value=_fake_settings()),
        pytest.raises(AgentLLMError),
    ):
        await chat_complete([{"role": "user", "content": "hi"}])


@pytest.mark.asyncio
async def test_chat_complete_rejects_empty_response():
    client = _mock_client([_http_response(message=_llm_message(""))])
    with (
        patch("app.services.agent_loop.httpx.AsyncClient", return_value=client),
        patch("app.services.agent_loop.get_settings", return_value=_fake_settings()),
        pytest.raises(AgentLLMError),
    ):
        await chat_complete([{"role": "user", "content": "hi"}])


@pytest.mark.asyncio
async def test_chat_complete_no_retry_on_4xx(monkeypatch):
    monkeypatch.setattr("app.services.agent_loop.LLM_RETRY_BACKOFF_S", 0)
    client = _mock_client([_http_response(status_code=401)])
    with (
        patch("app.services.agent_loop.httpx.AsyncClient", return_value=client),
        patch("app.services.agent_loop.get_settings", return_value=_fake_settings()),
        pytest.raises(AgentLLMError),
    ):
        await chat_complete([{"role": "user", "content": "hi"}])
    assert client.post.await_count == 1


# ---------------------------------------------------------------------------
# 工具白名单
# ---------------------------------------------------------------------------


def test_tool_payload_respects_whitelist():
    payload = _tool_payload(["search_knowledge", "not_a_real_tool"])
    names = [item["function"]["name"] for item in payload]
    assert names == ["search_knowledge"]


# ---------------------------------------------------------------------------
# 工具消息回喂：JSON 安全与截断告知
# ---------------------------------------------------------------------------


def test_tool_message_small_payload_passes_through():
    from app.services.agent_loop import _tool_message_content

    text = _tool_message_content({"papers": [{"title": "T"}]})
    assert '"title"' in text
    assert "truncated" not in text


def test_tool_message_oversized_payload_degrades_with_notice():
    """超限结果必须以合法 JSON 降级，且保留头尾两段、显式告知被截断。"""
    from app.services.agent_loop import TOOL_MESSAGE_MAX_CHARS, _tool_message_content

    big = {"full_text": "A" * (TOOL_MESSAGE_MAX_CHARS * 2) + "TAIL_MARK"}
    text = _tool_message_content(big)

    assert len(text) <= TOOL_MESSAGE_MAX_CHARS
    parsed = json.loads(text)  # 必须是合法 JSON（旧实现字符级截断会切坏）
    assert parsed["truncated"] is True
    assert parsed["original_chars"] > TOOL_MESSAGE_MAX_CHARS
    assert "截断" in parsed["notice"]
    assert parsed["head"].startswith('{"full_text"')
    # 尾部必须保留：结论/数字/链接常在末尾（旧实现只留开头，模型以为没拿到）
    assert "TAIL_MARK" in parsed["tail"]


# ---------------------------------------------------------------------------
# run_agent_loop：循环与失败矩阵
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_loop_happy_path_tool_then_answer():
    """第一轮调工具，第二轮给最终答案。"""
    ctx = _ctx()
    turns = [
        _llm_message(calls=[_tool_call("c1", "search_knowledge", {"query": "SA-FPN"})]),
        _llm_message("这是最终综述。"),
    ]
    with (
        patch(
            "app.services.agent_loop.chat_complete",
            new=AsyncMock(side_effect=turns),
        ),
        patch(
            "app.services.agent_tools.retrieve_context",
            new=AsyncMock(return_value=([], [])),
        ),
    ):
        result = await run_agent_loop(
            ctx,
            system_prompt="sys",
            user_message="q",
            tool_names=["search_knowledge"],
        )
    assert result.final_text == "这是最终综述。"
    assert result.stopped_reason == "final_answer"
    assert result.rounds_used == 2
    assert len(result.steps) == 1
    assert result.steps[0]["tool"] == "search_knowledge"
    assert result.steps[0]["ok"] is True
    # tool 结果以 role=tool 消息回喂
    tool_msgs = [m for m in result.messages if m.get("role") == "tool"]
    assert len(tool_msgs) == 1 and tool_msgs[0]["tool_call_id"] == "c1"


@pytest.mark.asyncio
async def test_loop_parallel_calls_bind_results_by_id():
    """并行工具调用（4.2）：完成顺序打乱，结果仍按 tool_call_id 严格回喂。"""
    ctx = _ctx()

    slow_call = {"id": "c-slow", "tool": "search_knowledge", "delay": 0.05, "payload": {"hits": ["slow"]}}
    fast_call = {"id": "c-fast", "tool": "read_document", "delay": 0.0, "payload": {"text": "fast"}}

    async def fake_execute(name, arguments, ctx):
        spec = slow_call if name == "search_knowledge" else fast_call
        await asyncio.sleep(spec["delay"])
        return {"ok": True, "result": spec["payload"]}

    turns = [
        _llm_message(
            calls=[
                _tool_call("c-slow", "search_knowledge", {"query": "x"}),
                _tool_call("c-fast", "read_document", {"document_id": "1"}),
            ]
        ),
        _llm_message("综合完成。"),
    ]
    with (
        patch("app.services.agent_loop.chat_complete", new=AsyncMock(side_effect=turns)),
        patch("app.services.agent_loop.execute_tool", new=fake_execute),
    ):
        result = await run_agent_loop(
            ctx,
            system_prompt="sys",
            user_message="q",
            tool_names=["search_knowledge", "read_document"],
        )

    tool_msgs = [m for m in result.messages if m.get("role") == "tool"]
    assert [m["tool_call_id"] for m in tool_msgs] == ["c-slow", "c-fast"]
    # 内容与各自的 id 对应：慢的拿到 slow 结果，快的拿到 fast 结果
    assert "slow" in tool_msgs[0]["content"]
    assert "fast" in tool_msgs[1]["content"]
    assert result.steps[0]["ok"] is True and result.steps[1]["ok"] is True
    assert result.stopped_reason == "final_answer"


@pytest.mark.asyncio
async def test_loop_tool_timeout_caps_at_one_third_budget():
    """未声明超时的工具仍按 1/3 总预算兜底（批次5 分层超时的回退路径）。"""
    from dataclasses import replace

    from app.services.agent_tools import TOOL_REGISTRY

    ctx = _ctx()

    async def fake_execute(name, arguments, ctx):
        await asyncio.sleep(5)  # 远超 1/3 预算
        return {"ok": True, "result": {}}

    turns = [
        _llm_message(calls=[_tool_call("c1", "search_knowledge", {"query": "x"})]),
        _llm_message("用已有信息作答。"),
    ]
    no_timeout_spec = replace(TOOL_REGISTRY["search_knowledge"], timeout=None)
    with (
        patch("app.services.agent_loop.chat_complete", new=AsyncMock(side_effect=turns)),
        patch("app.services.agent_loop.execute_tool", new=fake_execute),
        # 阈值打桩到 0.5s：否则 3s 预算在 75s 阈值下第一轮就被收走工具
        patch("app.services.agent_loop.BUDGET_FORCED_REMAINING_S", new=0.5),
        # 批次5：search_knowledge 已声明 20s 超时；这里替换为 None 走 1/3 兜底
        patch.dict(
            "app.services.agent_loop.TOOL_REGISTRY",
            {"search_knowledge": no_timeout_spec},
        ),
    ):
        result = await run_agent_loop(
            ctx,
            system_prompt="sys",
            user_message="q",
            tool_names=["search_knowledge"],
            total_budget_s=3,
        )

    assert result.steps[0]["ok"] is False
    assert result.steps[0]["status"] == "failed"
    assert result.stopped_reason in {"final_answer", "budget_forced"}


@pytest.mark.asyncio
async def test_loop_forces_summary_when_rounds_exhausted():
    """模型每轮都要求调工具直到轮数耗尽 → 强制总结轮（不带工具）。"""
    ctx = _ctx()
    calls_used = []

    async def fake_chat(messages, tools=None, max_tokens=4096, **kwargs):
        calls_used.append(tools)
        if tools is None:
            return _llm_message("总结报告")
        return _llm_message(
            calls=[_tool_call(f"c{len(calls_used)}", "search_knowledge", {"query": "x"})]
        )

    with (
        patch("app.services.agent_loop.chat_complete", new=fake_chat),
        patch(
            "app.services.agent_tools.retrieve_context",
            new=AsyncMock(return_value=([], [])),
        ),
    ):
        result = await run_agent_loop(
            ctx, system_prompt="s", user_message="q",
            tool_names=["search_knowledge"], max_rounds=3,
        )
    assert result.stopped_reason == "rounds_exhausted"
    assert result.final_text == "总结报告"
    # 最后一轮不带工具清单
    assert calls_used[-1] is None
    assert result.rounds_used == 3


@pytest.mark.asyncio
async def test_loop_summary_failure_degrades_without_retry():
    """总结轮失败即降级（llm_error），不再做 300s×2 式的长时间重试。"""
    ctx = _ctx()
    attempts = []

    async def fake_chat(messages, tools=None, max_tokens=8192, **kwargs):
        attempts.append(max_tokens)
        if tools is not None:
            return _llm_message(
                calls=[_tool_call(f"c{len(attempts)}", "search_knowledge", {"query": "x"})]
            )
        raise AgentLLMError("ReadTimeout")

    with (
        patch("app.services.agent_loop.chat_complete", new=fake_chat),
        patch(
            "app.services.agent_tools.retrieve_context",
            new=AsyncMock(return_value=([], [])),
        ),
    ):
        result = await run_agent_loop(
            ctx, system_prompt="s", user_message="q",
            tool_names=["search_knowledge"], max_rounds=1, max_tokens=4096,
        )
    assert result.llm_error == "ReadTimeout"
    # 总结只尝试一次（第 1 轮工具 + 1 次总结）
    assert len(attempts) == 2


@pytest.mark.asyncio
async def test_loop_hard_budget_stops_before_next_round():
    """总时长硬上限：到点直接停手，不再调 LLM；由调用方降级出结果。"""
    ctx = _ctx()
    calls = []

    async def fake_chat(messages, tools=None, max_tokens=8192, **kwargs):
        await asyncio.sleep(1.05)  # 第一轮就把预算耗光
        calls.append(tools)
        return _llm_message(
            calls=[_tool_call("c1", "search_knowledge", {"query": "x"})]
        )

    with (
        patch("app.services.agent_loop.chat_complete", new=fake_chat),
        patch(
            "app.services.agent_tools.retrieve_context",
            new=AsyncMock(return_value=([], [])),
        ),
        patch("app.services.agent_loop.BUDGET_FORCED_REMAINING_S", new=0.5),
    ):
        result = await run_agent_loop(
            ctx, system_prompt="s", user_message="q",
            tool_names=["search_knowledge"], max_rounds=4, total_budget_s=1.0,
        )
    assert result.stopped_reason == "budget_exceeded"
    assert result.final_text == ""
    assert len(calls) == 1  # 第二轮没有调用 LLM
    assert len(result.steps) == 1  # 第一轮的工具轨迹保留，供降级使用


@pytest.mark.asyncio
async def test_loop_captures_llm_error_without_raising():
    """LLM 首轮就失败（无工具结果）：不抛异常，llm_error 记录。"""
    ctx = _ctx()
    with patch(
        "app.services.agent_loop.chat_complete",
        new=AsyncMock(side_effect=AgentLLMError("HTTP 500")),
    ):
        result = await run_agent_loop(
            ctx, system_prompt="s", user_message="q", tool_names=["search_knowledge"]
        )
    assert result.llm_error == "HTTP 500"
    assert result.stopped_reason == "llm_error"
    assert result.final_text == ""
    assert result.steps == []


@pytest.mark.asyncio
async def test_loop_llm_error_after_tool_results_falls_back_to_summary():
    """已有工具结果时 LLM 失败：试一次无工具总结，成功则保住结论。"""
    ctx = _ctx()
    turns = [
        _llm_message(calls=[_tool_call("c1", "search_knowledge", {"query": "q"})]),
        AgentLLMError("HTTP 500"),
        _llm_message("基于已有结果的收尾结论"),
    ]
    with (
        patch("app.services.agent_loop.chat_complete", new=AsyncMock(side_effect=turns)),
        patch(
            "app.services.agent_tools.retrieve_context",
            new=AsyncMock(return_value=([], [])),
        ),
    ):
        result = await run_agent_loop(
            ctx, system_prompt="s", user_message="q", tool_names=["search_knowledge"]
        )
    assert result.stopped_reason == "llm_error_fallback"
    assert result.final_text == "基于已有结果的收尾结论"
    assert result.llm_error == "HTTP 500"  # 原始失败原因仍留痕
    assert len(result.steps) == 1


@pytest.mark.asyncio
async def test_loop_bad_json_arguments_reported_to_model():
    """模型给了坏 JSON 参数 → 执行层折叠为错误回喂，循环继续。"""
    ctx = _ctx()
    bad_call = {
        "id": "c1",
        "type": "function",
        "function": {"name": "search_knowledge", "arguments": "{not json"},
    }
    turns = [
        _llm_message(calls=[bad_call]),
        _llm_message("最终答案"),
    ]
    with patch(
        "app.services.agent_loop.chat_complete", new=AsyncMock(side_effect=turns)
    ):
        result = await run_agent_loop(
            ctx, system_prompt="s", user_message="q", tool_names=["search_knowledge"]
        )
    assert result.steps[0]["ok"] is False
    tool_msg = next(m for m in result.messages if m.get("role") == "tool")
    # 坏 JSON 折叠为 _error 后，缺参错误以 {"error": ...} 回喂给模型
    assert "error" in tool_msg["content"]
    assert result.final_text == "最终答案"


@pytest.mark.asyncio
async def test_loop_injects_guidance_after_all_tools_fail_twice():
    """连续两轮全部工具失败 → 注入停止重试指引。"""
    ctx = _ctx()

    async def fake_chat(messages, tools=None, max_tokens=4096, **kwargs):
        if tools is None:
            return _llm_message("总结")
        return _llm_message(
            calls=[
                _tool_call(f"c{len(messages)}", "search_knowledge", {"query": "x"})
            ]
        )

    async def failing_retrieve(*args, **kwargs):
        raise RuntimeError("embedding down")

    with (
        patch("app.services.agent_loop.chat_complete", new=fake_chat),
        patch("app.services.agent_tools.retrieve_context", new=failing_retrieve),
    ):
        result = await run_agent_loop(
            ctx, system_prompt="s", user_message="q",
            tool_names=["search_knowledge"], max_rounds=3,
        )
    # 轮数内失败两轮后注入指引，第三轮模型被要求收尾（或自然走完）
    guidance = [m for m in result.messages if "停止重试" in str(m.get("content"))]
    assert len(guidance) >= 1
    assert all(step["ok"] is False for step in result.steps)


@pytest.mark.asyncio
async def test_loop_budget_forces_answer_mode():
    """预算见底 → 收走工具进入只作答模式。"""
    ctx = _ctx()
    seen_tools = []

    async def fake_chat(messages, tools=None, max_tokens=4096, **kwargs):
        if not seen_tools:
            # 第一轮消耗超过 1s，使剩余预算跌破 60s 阈值
            import asyncio

            await asyncio.sleep(1.05)
        seen_tools.append(tools)
        if tools is None:
            return _llm_message("预算内总结")
        return _llm_message(
            calls=[_tool_call(f"c{len(seen_tools)}", "search_knowledge", {"query": "x"})]
        )

    with (
        patch("app.services.agent_loop.chat_complete", new=fake_chat),
        patch(
            "app.services.agent_tools.retrieve_context",
            new=AsyncMock(return_value=([], [])),
        ),
        # 新行为下的测试隔离（2026-11-16）：预算预留已改为随总预算缩放
        # min(75s, max(10s, budget*35%))，61s 预算不再用固定 75s 阈值收工具。
        # 本用例只验证"预算见底→收工具→收尾作答"旧路径，因此把预留函数打桩
        # 回 75s；缩放公式本身由 tests/test_agent_loop_guards.py 覆盖。
        patch("app.services.agent_loop._summary_reserve_s", return_value=75.0),
    ):
        # 预算 61s：第一轮耗时 1.05s 后剩余 59.95s ≤ 75s 阈值 → 第二轮收走工具
        result = await run_agent_loop(
            ctx, system_prompt="s", user_message="q",
            tool_names=["search_knowledge"], max_rounds=5, total_budget_s=61.0,
        )
    assert result.stopped_reason == "budget_forced"
    assert seen_tools[-1] is None


@pytest.mark.asyncio
async def test_loop_rejects_tool_calls_in_budget_forced_round():
    """预算见底轮模型仍幻觉 tool_calls → 拒绝执行，剩余时间留给作答/总结。

    自动升级实测根因：budget_forced 轮推理模型偶发幻觉 tool_calls，旧逻辑
    照单执行烧光剩余预算，总结轮 ~20s 必 ReadTimeout（问答页 3/3 复现）。
    """
    ctx = _ctx()
    state = {"round": 0}

    async def fake_chat(messages, tools=None, max_tokens=4096, **kwargs):
        state["round"] += 1
        if state["round"] == 1:
            import asyncio

            await asyncio.sleep(1.05)  # 烧时间使下一轮进入 budget_forced
            return _llm_message(
                calls=[_tool_call("c1", "search_knowledge", {"query": "real"})]
            )
        if state["round"] == 2 and tools is None:
            # budget_forced 轮：无视"没有工具"仍幻觉 tool_calls
            return _llm_message(
                calls=[_tool_call("c2", "search_knowledge", {"query": "hallucinated"})]
            )
        return _llm_message("最终结论")

    with (
        patch("app.services.agent_loop.chat_complete", new=fake_chat),
        patch(
            "app.services.agent_tools.retrieve_context",
            new=AsyncMock(return_value=([], [])),
        ),
        patch("app.services.agent_loop.BUDGET_FORCED_REMAINING_S", new=0.5),
    ):
        result = await run_agent_loop(
            ctx, system_prompt="s", user_message="q",
            tool_names=["search_knowledge"], max_rounds=4, total_budget_s=61.0,
        )

    assert result.final_text == "最终结论"
    # 只有第一轮的真实调用进了轨迹，幻觉调用未被执行
    assert len(result.steps) == 1
    assert result.steps[0]["tool"] == "search_knowledge"


@pytest.mark.asyncio
async def test_loop_before_tool_denial_skips_execution():
    """确认钩子返回 False → 工具记失败"未确认跳过"，execute_tool 不被调用。"""
    ctx = _ctx()
    execute_calls = []

    async def fake_execute(name, arguments, ctx2):
        execute_calls.append(name)
        return {"ok": True, "result": {}}

    calls = []

    async def before_tool(name, arguments, step):
        calls.append(name)
        return False

    turns = [
        _llm_message(calls=[_tool_call("c1", "run_code", {"code": "print(1)"})]),
        _llm_message("已跳过。"),
    ]
    with (
        patch("app.services.agent_loop.chat_complete", new=AsyncMock(side_effect=turns)),
        patch("app.services.agent_loop.execute_tool", new=fake_execute),
    ):
        result = await run_agent_loop(
            ctx, system_prompt="s", user_message="q",
            tool_names=["run_code"], max_rounds=3,
            before_tool=before_tool, confirm_tools={"run_code"},
        )

    assert execute_calls == []  # 执行层未被触达
    assert calls == ["run_code"]
    assert result.steps[0]["ok"] is False
    assert result.steps[0]["status"] == "failed"
    assert result.final_text == "已跳过。"


@pytest.mark.asyncio
async def test_loop_confirm_tools_only_intercept_listed_tools():
    """不在 confirm_tools 名单里的工具不经过确认钩子。"""
    ctx = _ctx()

    async def before_tool(name, arguments, step):
        raise AssertionError("非名单工具不应触发确认钩子")

    turns = [
        _llm_message(calls=[_tool_call("c1", "search_knowledge", {"query": "x"})]),
        _llm_message("done"),
    ]
    with (
        patch("app.services.agent_loop.chat_complete", new=AsyncMock(side_effect=turns)),
        patch(
            "app.services.agent_tools.retrieve_context",
            new=AsyncMock(return_value=([], [])),
        ),
    ):
        result = await run_agent_loop(
            ctx, system_prompt="s", user_message="q",
            tool_names=["search_knowledge"], max_rounds=3,
            before_tool=before_tool, confirm_tools={"run_code"},
        )
    assert result.steps[0]["ok"] is True


@pytest.mark.asyncio
async def test_loop_pause_tracker_excludes_wait_from_budget():
    """确认等待时长计入 pause_tracker → 从预算时钟扣除，预算不被烧掉。"""
    import asyncio as _asyncio

    ctx = _ctx()
    pause = {"total": 0.0}

    async def before_tool(name, arguments, step):
        t0 = _asyncio.get_event_loop().time()
        await _asyncio.sleep(1.1)
        pause["total"] += _asyncio.get_event_loop().time() - t0
        return True

    turns = [
        _llm_message(calls=[_tool_call("c1", "run_code", {"code": "x"})]),
        _llm_message("完成"),
    ]
    with (
        patch("app.services.agent_loop.chat_complete", new=AsyncMock(side_effect=turns)),
        patch("app.services.agent_loop.execute_tool", new=AsyncMock(
            return_value={"ok": True, "result": {}}
        )),
        patch("app.services.agent_loop.BUDGET_FORCED_REMAINING_S", new=0.5),
    ):
        result = await run_agent_loop(
            ctx, system_prompt="s", user_message="q",
            tool_names=["run_code"], max_rounds=3, total_budget_s=3.0,
            before_tool=before_tool, confirm_tools={"run_code"},
            pause_tracker=pause,
        )
    # 1.1s 等待 + 执行 ≈ 1.2s，但预算 3s 按扣除等待后 ≈ 0.2s 计——远未触发预算拦截
    assert result.stopped_reason in {"final_answer", "budget_forced"}
    assert result.final_text == "完成"
    assert pause["total"] >= 1.0


@pytest.mark.asyncio
async def test_loop_accumulates_usage_via_sink():
    """chat_complete 把 usage 写进 sink → 循环结束聚到 result.usage（批次3）。"""
    ctx = _ctx()

    state = {"calls": 0}

    async def fake_chat(messages, tools=None, max_tokens=4096, usage_sink=None, **kwargs):
        if usage_sink is not None:
            usage_sink["prompt_tokens"] += 100
            usage_sink["completion_tokens"] += 30
        state["calls"] += 1
        if state["calls"] == 1:
            return _llm_message(calls=[_tool_call("c1", "search_knowledge", {"query": "x"})])
        return _llm_message("done")

    with (
        patch("app.services.agent_loop.chat_complete", new=fake_chat),
        patch(
            "app.services.agent_tools.retrieve_context",
            new=AsyncMock(return_value=([], [])),
        ),
    ):
        result = await run_agent_loop(
            ctx, system_prompt="s", user_message="q",
            tool_names=["search_knowledge"], max_rounds=3,
        )
    assert result.usage == {"prompt_tokens": 200, "completion_tokens": 60}


@pytest.mark.asyncio
async def test_loop_interactive_tool_hook_takes_over():
    """interactive_tools 命中的工具由钩子全权接管，execute_tool 不触达。"""
    ctx = _ctx()
    execute_calls = []

    async def fake_execute(name, arguments, ctx2):
        execute_calls.append(name)
        return {"ok": True, "result": {}}

    async def ask_hook(arguments, step):
        return {"ok": True, "result": {"user_reply": arguments["options"][0]}}

    turns = [
        _llm_message(calls=[_tool_call("c1", "ask_user",
                                       {"question": "方向?", "options": ["A", "B"]})]),
        _llm_message("按选择完成"),
    ]
    with (
        patch("app.services.agent_loop.chat_complete", new=AsyncMock(side_effect=turns)),
        patch("app.services.agent_loop.execute_tool", new=fake_execute),
    ):
        result = await run_agent_loop(
            ctx, system_prompt="s", user_message="q",
            tool_names=["ask_user"], max_rounds=3,
            interactive_tools={"ask_user": ask_hook},
        )
    assert execute_calls == []
    assert result.steps[0]["ok"] is True
    # 钩子结果作为 tool 消息回喂模型
    tool_msgs = [m for m in result.messages if m.get("role") == "tool"]
    assert "A" in tool_msgs[0]["content"]


@pytest.mark.asyncio
async def test_loop_artifact_verifier_failure_triggers_retry():
    """产物自检失败 → run_code 记失败（带原因），模型可轮内重试。"""
    ctx = _ctx()
    attempts = {"n": 0}

    async def verifier(artifacts):
        attempts["n"] += 1
        return [] if attempts["n"] >= 2 else ["report.pptx 没有任何页面"]

    async def fake_execute(name, arguments, ctx2):
        return {"ok": True, "result": {"exit_code": 0, "artifacts": [
            {"filename": "report.pptx", "size_bytes": 100, "url": "/agent/artifacts/u/r/report.pptx"}
        ]}}

    turns = [
        _llm_message(calls=[_tool_call("c1", "run_code", {"code": "x"})]),
        _llm_message(calls=[_tool_call("c2", "run_code", {"code": "y"})]),
        _llm_message("修复完成"),
    ]
    with (
        patch("app.services.agent_loop.chat_complete", new=AsyncMock(side_effect=turns)),
        patch("app.services.agent_loop.execute_tool", new=fake_execute),
    ):
        result = await run_agent_loop(
            ctx, system_prompt="s", user_message="q",
            tool_names=["run_code"], max_rounds=4,
            artifact_verifier=verifier,
        )
    assert attempts["n"] == 2
    assert result.steps[0]["ok"] is False  # 第一次自检失败
    assert result.steps[1]["ok"] is True
    # 第二次成功的结果带 self_check 标记并进入 tool_results
    assert result.tool_results[-1]["result"]["self_check"] == "passed"


@pytest.mark.asyncio
async def test_loop_shell_circuit_breaker_also_blocks_run_code():
    """同一错误连续出现后，不能从 shell 换到 run_code 继续烧执行预算。"""
    executed = []

    async def fake_execute(name, arguments, ctx):
        executed.append(name)
        return {
            "ok": True,
            "result": {"exit_code": 1, "stderr": "KeyError: 'qty'"},
        }

    turns = [
        _llm_message(calls=[_tool_call("c1", "run_shell", {"command": "python a.py"})]),
        _llm_message(calls=[_tool_call("c2", "run_shell", {"command": "python b.py"})]),
        _llm_message(calls=[_tool_call("c3", "run_code", {"code": "print(1)"})]),
        _llm_message("已停止并报告错误"),
    ]
    with (
        patch("app.services.agent_loop.chat_complete", new=AsyncMock(side_effect=turns)),
        patch("app.services.agent_loop.execute_tool", new=fake_execute),
    ):
        result = await run_agent_loop(
            _ctx(),
            system_prompt="s",
            user_message="q",
            tool_names=["run_shell", "run_code"],
            max_rounds=5,
        )

    assert executed == ["run_shell", "run_shell"]
    assert result.final_text == "已停止并报告错误"
    failures = [item for item in result.tool_results if item.get("ok") is False]
    assert len(failures) == 2
    assert failures[-1]["result"]["self_correction"]["circuit_broken"] is True


@pytest.mark.asyncio
async def test_loop_background_completion_is_diagnosed_only_once():
    job_id = "b" * 32

    async def fake_execute(name, arguments, ctx):
        if name == "run_shell":
            return {
                "ok": True,
                "result": {"background": True, "status": "running", "job_id": job_id},
            }
        return {
            "ok": True,
            "result": {
                "status": "done",
                "job_id": job_id,
                "exit_code": 1,
                "stderr": "SyntaxError: invalid syntax",
            },
        }

    turns = [
        _llm_message(calls=[_tool_call("c1", "run_shell", {"command": "x", "background": True})]),
        _llm_message(calls=[_tool_call("c2", "job_status", {"job_id": job_id})]),
        _llm_message(calls=[_tool_call("c3", "job_status", {"job_id": job_id})]),
        _llm_message("完成"),
    ]
    with (
        patch("app.services.agent_loop.chat_complete", new=AsyncMock(side_effect=turns)),
        patch("app.services.agent_loop.execute_tool", new=fake_execute),
    ):
        result = await run_agent_loop(
            _ctx(),
            system_prompt="s",
            user_message="q",
            tool_names=["run_shell", "job_status"],
            max_rounds=5,
        )

    submissions = [item for item in result.tool_results if item["tool"] == "run_shell"]
    completions = [item for item in result.tool_results if item["tool"] == "job_status"]
    assert "self_correction" not in submissions[0]["result"]
    assert completions[0]["result"]["self_correction"]["failed_attempts"] == 1
    assert "self_correction" not in completions[1]["result"]


# ---------------------------------------------------------------------------
# 批次5：轮次不设硬上限 → 循环检测 / Token 止损 / 分层工具超时
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_loop_detects_repeated_calls_and_disables_tool():
    """同工具+同参数第 3 次调用：拦截执行、收走工具、提示换策略。"""
    ctx = _ctx()
    tool_payloads = []
    executed = []

    async def fake_chat(messages, tools=None, max_tokens=4096, **kwargs):
        tool_payloads.append(tools)
        if not tools:
            return _llm_message("直接作答")
        return _llm_message(
            calls=[_tool_call(f"c{len(tool_payloads)}", "search_knowledge", {"query": "x"})]
        )

    async def fake_retrieve(*args, **kwargs):
        executed.append(1)
        return [], []

    with (
        patch("app.services.agent_loop.chat_complete", new=fake_chat),
        patch("app.services.agent_tools.retrieve_context", new=AsyncMock(side_effect=fake_retrieve)),
        # 新行为下的测试隔离（2026-11-16）：本轮前两次检索均为 0 结果，零结果
        # 熔断会在第 2 轮末停用检索工具，与本用例要验证的"同参数第 3 次调用被
        # 循环检测拦截"冲突。置空检索工具集合，让本用例只测循环检测；熔断逻辑
        # 由 tests/test_agent_loop_guards.py 覆盖。
        patch("app.services.agent_loop.RETRIEVAL_TOOLS", new=frozenset()),
    ):
        result = await run_agent_loop(
            ctx, system_prompt="s", user_message="q",
            tool_names=["search_knowledge"], max_rounds=8,
        )

    assert len(executed) == 2  # 前两次真执行，第 3 次被拦截
    assert "search_knowledge" in result.disabled_tools
    # 被拦截的调用按结构化失败回喂，模型随后收工具作答
    assert result.stopped_reason == "final_answer"
    assert sum(1 for s in result.steps if s["status"] == "failed") == 1
    assert any(
        m.get("role") == "tool" and "重复调用已被拦截" in str(m.get("content"))
        for m in result.messages
    )
    # 第 4 轮工具清单里已没有该工具
    assert tool_payloads[-1] in (None, [])


@pytest.mark.asyncio
async def test_loop_token_budget_forces_answer():
    """Token 总量到上限：收工具只许作答，stopped_reason 记 token_budget_forced。"""
    ctx = _ctx()

    async def fake_chat(messages, tools=None, max_tokens=8192, **kwargs):
        sink = kwargs.get("usage_sink")
        if sink is not None:
            sink["prompt_tokens"] += 5000
        if not tools:
            return _llm_message("收尾作答")
        return _llm_message(calls=[_tool_call("c1", "search_knowledge", {"query": "x"})])

    token_settings = MagicMock(
        agent_max_rounds=50,
        agent_total_budget_s=300.0,
        agent_total_token_budget=10,
    )
    with (
        patch("app.services.agent_loop.chat_complete", new=fake_chat),
        patch("app.services.agent_loop.get_settings", return_value=token_settings),
        patch("app.services.agent_tools.retrieve_context", new=AsyncMock(return_value=([], []))),
    ):
        result = await run_agent_loop(
            ctx, system_prompt="s", user_message="q", tool_names=["search_knowledge"]
        )

    assert result.stopped_reason == "token_budget_forced"
    assert result.final_text == "收尾作答"
    assert result.rounds_used == 2


def test_tool_timeouts_declared_per_tool():
    """分层超时（批次5）：检索类快工具、run_code、ask_user 各自声明。"""
    from app.services.agent_tools import TOOL_REGISTRY

    assert TOOL_REGISTRY["search_knowledge"].timeout == 20.0
    assert TOOL_REGISTRY["search_web_papers"].timeout == 30.0
    assert TOOL_REGISTRY["run_code"].timeout == 60.0
    assert TOOL_REGISTRY["read_document"].timeout == 60.0
    assert TOOL_REGISTRY["ask_user"].timeout == 190.0


@pytest.mark.asyncio
async def test_context_messages_prepended_as_prior_turns():
    """多轮上下文：前置 user/assistant 轮次插在系统提示与当前问题之间。"""
    captured = {}

    async def fake_chat(messages, tools=None, max_tokens=4096, **kwargs):
        captured["messages"] = [dict(m) for m in messages]
        return _llm_message("好的。")

    with patch("app.services.agent_loop.chat_complete", new=fake_chat):
        result = await run_agent_loop(
            _ctx(),
            system_prompt="sys",
            user_message="再改一下",
            tool_names=[],
            context_messages=[
                {"role": "user", "content": "我的课题是无人机小目标检测"},
                {"role": "assistant", "content": "明白"},
                {"role": "system", "content": "应被过滤"},
                {"role": "user", "content": "   "},
            ],
        )

    roles = [m["role"] for m in captured["messages"]]
    assert roles == ["system", "user", "assistant", "user"]
    assert captured["messages"][1]["content"] == "我的课题是无人机小目标检测"
    assert captured["messages"][-1]["content"] == "再改一下"
    assert result.final_text == "好的。"


@pytest.mark.asyncio
async def test_loop_caps_local_knowledge_searches_at_five():
    """本地知识库检索单任务硬上限 5 次：超出的调用不执行、结构化拒绝。

    检索结果必须有内容：零结果会先触发零结果熔断（2 轮），那是另一条护栏。
    本用例要验的是"执行 5 次后收回工具"，所以每轮给 1 条命中。
    """
    ctx = _ctx()
    executed = []

    async def fake_chat(messages, tools=None, max_tokens=4096, **kwargs):
        done = sum(1 for m in messages if m.get("role") == "tool")
        if done >= 7:
            return _llm_message("基于已有资料作答")
        return _llm_message(
            calls=[_tool_call(f"c{done}", "search_knowledge", {"query": f"q{done}"})]
        )

    async def fake_retrieve(*args, **kwargs):
        executed.append(1)
        return ["chunk"], []

    with (
        patch("app.services.agent_loop.chat_complete", new=fake_chat),
        patch("app.services.agent_tools.retrieve_context", new=AsyncMock(side_effect=fake_retrieve)),
    ):
        result = await run_agent_loop(
            ctx, system_prompt="s", user_message="q",
            tool_names=["search_knowledge"], max_rounds=12,
        )

    assert len(executed) == 5  # 只有前 5 次真正执行
    assert any(
        m.get("role") == "tool" and "上限 5" in str(m.get("content"))
        for m in result.messages
    )
    assert result.stopped_reason == "final_answer"


@pytest.mark.asyncio
async def test_loop_caps_web_fetches_and_reclaims_tool():
    """同域名抓取熔断（2026-11-20）：同一域名最多 3 次，超出拒绝并提示换来源。

    历史背景：原规则是单任务 24 次总量上限，实测模型会连续抓同站 10+ 个
    页面（不同 URL 绕过同参检测、解析全部失败），域名级熔断更早止损。
    """
    ctx = _ctx()
    executed = []

    async def fake_chat(messages, tools=None, max_tokens=4096, **kwargs):
        done = sum(1 for m in messages if m.get("role") == "tool")
        if done >= 6:
            return _llm_message("基于已抓取内容作答")
        return _llm_message(
            calls=[_tool_call(f"c{done}", "fetch_web_page", {"url": f"https://example.com/{done}"})]
        )

    async def fake_fetch(ctx_, url, max_chars=6000):
        executed.append(url)
        return {"ok": True, "url": url, "content": "正文" * 50}

    with (
        patch("app.services.agent_loop.chat_complete", new=fake_chat),
        # 注册表持有的是函数引用，必须替换 spec.handler 本身（改模块属性无效）
        patch.object(
            TOOL_REGISTRY["fetch_web_page"], "handler", new=AsyncMock(side_effect=fake_fetch)
        ),
    ):
        result = await run_agent_loop(
            ctx, system_prompt="s", user_message="q",
            tool_names=["fetch_web_page"], max_rounds=40,
        )

    assert len(executed) == 3  # 同域名只执行前 3 次
    assert any(
        m.get("role") == "tool" and "同一域名" in str(m.get("content"))
        for m in result.messages
    )
    assert "fetch_web_page" in result.disabled_tools
    assert result.stopped_reason == "final_answer"


# ---------------------------------------------------------------------------
# 工具结果摘要（聊天工具卡展开用）
# ---------------------------------------------------------------------------


def test_result_preview_lists_paper_titles():
    from app.services.agent_loop import _result_preview

    preview = _result_preview(
        "search_web_papers",
        {
            "papers": [
                {"title": "COCO 综述", "year": 2020},
                {"title": "VisDrone 论文", "venue": "CVPR"},
            ]
        },
    )
    assert preview.splitlines() == ["1. COCO 综述（2020）", "2. VisDrone 论文（CVPR）"]


def test_result_preview_run_code_keeps_tail_and_exit_code():
    from app.services.agent_loop import _result_preview

    preview = _result_preview(
        "run_code",
        {"exit_code": 0, "stdout": "line1\nline2", "artifacts": [{"filename": "a.pptx"}]},
    )
    assert preview.startswith("退出码 0")
    assert "line2" in preview
    assert "a.pptx" in preview


def test_result_preview_error_and_unknown_shapes():
    from app.services.agent_loop import RESULT_PREVIEW_MAX_CHARS, _result_preview

    assert _result_preview("run_code", {"error": "超时被终止"}).startswith("失败：")
    assert _result_preview("search_knowledge", {"matches": []}) == "结果为空（0 条）"
    read = _result_preview(
        "read_document",
        {"title": "小目标检测综述", "full_text": "正文第一段" * 100},
    )
    assert read.startswith("小目标检测综述\n正文第一段")
    big = _result_preview(
        "some_tool", {"weird": "x" * (RESULT_PREVIEW_MAX_CHARS + 500)}
    )
    assert big.endswith("…")
    assert len(big) <= RESULT_PREVIEW_MAX_CHARS + 1


@pytest.mark.asyncio
async def test_on_round_fires_before_each_llm_call():
    """轮次回调：每轮调用模型前触发一次，聊天界面用它显示"第 N 步思考中"。"""
    seen: list[int] = []

    async def fake_on_round(round_no: int) -> None:
        seen.append(round_no)

    async def fake_chat(messages, tools=None, max_tokens=4096, **kwargs):
        done = sum(1 for m in messages if m.get("role") == "tool")
        if done:
            return _llm_message("完成")
        return _llm_message(
            calls=[_tool_call("c1", "search_knowledge", {"query": "q"})]
        )

    with (
        patch("app.services.agent_loop.chat_complete", new=fake_chat),
        patch(
            "app.services.agent_tools.retrieve_context",
            new=AsyncMock(return_value=([], [])),
        ),
    ):
        result = await run_agent_loop(
            _ctx(),
            system_prompt="s",
            user_message="q",
            tool_names=["search_knowledge"],
            max_rounds=4,
            on_round=fake_on_round,
        )

    assert seen == [1, 2]
    assert result.final_text == "完成"


@pytest.mark.asyncio
async def test_tool_step_carries_result_preview():
    """循环把结果摘要写进 step，聊天 SSE 才能带出可展开的内容。"""
    ctx = _ctx()

    async def fake_chat(messages, tools=None, max_tokens=4096, **kwargs):
        done = sum(1 for m in messages if m.get("role") == "tool")
        if done:
            return _llm_message("完成")
        return _llm_message(
            calls=[_tool_call("c1", "search_web_papers", {"query": "q", "limit": 2})]
        )

    from app.services import agent_tools

    with (
        patch("app.services.agent_loop.chat_complete", new=fake_chat),
        patch.object(
            agent_tools,
            "search_academic",
            new=AsyncMock(
                return_value={"papers": [{"title": "论文甲", "year": 2024}], "source_statuses": []}
            ),
        ),
        patch.object(agent_tools, "load_storage_state", new=AsyncMock(return_value=None)),
    ):
        result = await run_agent_loop(
            ctx, system_prompt="s", user_message="q",
            tool_names=["search_web_papers"], max_rounds=3,
        )

    assert result.steps and result.steps[0]["status"] == "ok"
    assert "论文甲" in result.steps[0]["result_preview"]


@pytest.mark.asyncio
async def test_fast_tool_reports_completion_before_slow_tool_finishes():
    """同轮并行时，快的工具完成就立刻推帧，不能等慢的整批结束（假"执行中"）。"""
    snapshots: list[list[tuple[str, str]]] = []

    async def fake_chat(messages, tools=None, max_tokens=4096, **kwargs):
        done = sum(1 for m in messages if m.get("role") == "tool")
        if done:
            return _llm_message("完成")
        return _llm_message(
            calls=[
                _tool_call("c1", "search_knowledge", {"query": "slow"}),
                _tool_call("c2", "read_skill_file", {"name": "nature-paper2ppt", "path": "core.md"}),
            ]
        )

    async def fake_execute(name, arguments, ctx):
        if name == "search_knowledge":
            await asyncio.sleep(0.3)
            return {"tool": name, "ok": True, "result": {"documents": []}}
        return {"tool": name, "ok": True, "result": {"found": True, "content": "x"}}

    async def on_step(steps):
        snapshots.append([(s.get("tool"), s.get("status")) for s in steps])

    with (
        patch("app.services.agent_loop.chat_complete", new=fake_chat),
        patch("app.services.agent_loop.execute_tool", new=fake_execute),
    ):
        await run_agent_loop(
            _ctx(), system_prompt="s", user_message="q",
            tool_names=["search_knowledge", "read_skill_file"],
            max_rounds=3, on_step=on_step,
        )

    assert any(
        ("read_skill_file", "ok") in snap and ("search_knowledge", "running") in snap
        for snap in snapshots
    ), snapshots


@pytest.mark.asyncio
async def test_tool_progress_is_reported_to_step_snapshots():
    """工具调用 ctx.progress 后，步骤快照带进度与递增序号（前端据此实时显示）。"""
    snapshots: list[dict] = []

    async def fake_chat(messages, tools=None, max_tokens=4096, **kwargs):
        done = sum(1 for m in messages if m.get("role") == "tool")
        if done:
            return _llm_message("完成")
        return _llm_message(
            calls=[_tool_call("c1", "read_skill_file", {"name": "x", "path": "y"})]
        )

    async def fake_execute(name, arguments, ctx):
        await ctx.progress("阶段一：正在读取")
        await asyncio.sleep(0.01)
        await ctx.progress("阶段二：已读完")
        return {"tool": name, "ok": True, "result": {"found": True, "content": "x"}}

    async def on_step(steps):
        snapshots.append(dict(steps[0]))

    with (
        patch("app.services.agent_loop.chat_complete", new=fake_chat),
        patch("app.services.agent_loop.execute_tool", new=fake_execute),
    ):
        await run_agent_loop(
            _ctx(), system_prompt="s", user_message="q",
            tool_names=["read_skill_file"], max_rounds=3, on_step=on_step,
        )

    progresses = [s.get("progress") for s in snapshots if s.get("progress")]
    assert "阶段一：正在读取" in progresses
    assert "阶段二：已读完" in progresses
    seqs = [int(s.get("progress_seq") or 0) for s in snapshots]
    assert max(seqs) >= 2
    # 尾部快照不能把进度丢掉（前端每秒刷新时要用）
    assert snapshots[-1].get("progress") == "阶段二：已读完"


# ---------------------------------------------------------------------------
# 1D3 收工具解释帧：用户能看到"为什么突然不检索了"
# ---------------------------------------------------------------------------


def _append(store: list[str]):
    async def _inner(text: str) -> None:
        store.append(text)

    return _inner


@pytest.mark.asyncio
async def test_zero_progress_emits_user_notice():
    ctx = _ctx()
    notices: list[str] = []
    rounds = {"n": 0}

    async def fake_chat(messages, tools=None, **kwargs):
        rounds["n"] += 1
        if rounds["n"] > 2:
            return _llm_message("基于已有信息作答。")
        return _llm_message(
            calls=[_tool_call(f"c{rounds['n']}", "search_knowledge", {"query": f"q{rounds['n']}"})]
        )

    async def fake_execute(name, arguments, ctx):
        return {"tool": name, "ok": True, "result": {"matches": []}}

    with (
        patch("app.services.agent_loop.chat_complete", new=fake_chat),
        patch("app.services.agent_loop.execute_tool", new=fake_execute),
        patch("app.services.agent_loop.get_settings") as fake_settings,
    ):
        fake_settings.return_value.agent_no_progress_limit = 2
        fake_settings.return_value.agent_max_rounds = 10
        fake_settings.return_value.agent_total_budget_s = 30
        fake_settings.return_value.agent_total_token_budget = 0
        await run_agent_loop(
            ctx,
            system_prompt="s",
            user_message="q",
            tool_names=["search_knowledge"],
            max_rounds=10,
            total_budget_s=30,
            on_notice=_append(notices),
        )

    assert any("没有新进展" in text for text in notices)


@pytest.mark.asyncio
async def test_repeat_call_emits_user_notice():
    ctx = _ctx()
    notices: list[str] = []
    calls = [
        _llm_message(calls=[_tool_call(f"c{i}", "search_knowledge", {"query": "same"})])
        for i in range(3)
    ] + [_llm_message("完成")]

    async def fake_execute(name, arguments, ctx):
        return {"tool": name, "ok": True, "result": {"matches": [{"title": "hit"}]}}

    with (
        patch("app.services.agent_loop.chat_complete", new=AsyncMock(side_effect=calls)),
        patch("app.services.agent_loop.execute_tool", new=fake_execute),
    ):
        await run_agent_loop(
            ctx,
            system_prompt="s",
            user_message="q",
            tool_names=["search_knowledge"],
            max_rounds=6,
            total_budget_s=30,
            on_notice=_append(notices),
        )

    assert any("重复调用" in text for text in notices)


# ---------------------------------------------------------------------------
# 1D4 检索来源失败可见
# ---------------------------------------------------------------------------


def test_result_preview_shows_unavailable_sources():
    preview = _result_preview(
        "search_web_papers",
        {
            "papers": [{"title": "A paper"}],
            "unavailable_sources": [{"id": "openalex", "status": "timeout"}],
        },
    )
    assert "来源不可用" in preview
    assert "OpenAlex" in preview


def test_result_preview_explains_empty_due_to_expired_auth():
    preview = _result_preview(
        "search_web_papers",
        {"papers": [], "auth_expired": ["xmol"]},
    )
    assert preview.startswith("结果为空")
    assert "登录态失效" in preview
    assert "X-MOL" in preview
