"""AgentLens 可观测钩子单元测试：覆盖默认关闭、SDK 缺失降级、header 校验与 no-op 行为。"""

from __future__ import annotations

import pytest

from app.services import agentlens_observability as al


@pytest.fixture(autouse=True)
def _reset_agentlens_state(monkeypatch: pytest.MonkeyPatch):
    """每条用例重置单例与环境变量，互不污染。"""
    monkeypatch.delenv("AGENTLENS_ENABLED", raising=False)
    monkeypatch.delenv("AGENTLENS_ENDPOINT", raising=False)
    monkeypatch.setattr(al, "_tracer", None)
    monkeypatch.setattr(al, "_tracer_state", "unchecked")
    al._cv_preferred_trace_id.set(None)
    al._cv_trace_depth.set(0)
    al._cv_llm_depth.set(0)
    yield


def test_disabled_by_default():
    assert al._enabled() is False
    assert al._get_tracer() is None
    assert al._tracer_state == "disabled"
    assert al.ensure_trace_id() is None


def test_enabled_without_sdk_degrades_to_noop(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("AGENTLENS_ENABLED", "1")
    monkeypatch.setitem(__import__("sys").modules, "agentlens", None)
    assert al._enabled() is True
    assert al._get_tracer() is None
    assert al._tracer_state == "no-sdk"


def test_start_trace_from_headers_valid_and_invalid():
    valid = "a1b2c3d4-e5f6-7890-abcd-ef1234567890"
    assert al.start_trace_from_headers({"x-agentlens-trace-id": valid}) == valid

    # 非法字符或超长一律重新生成合法 uuid hex
    bad = al.start_trace_from_headers({"x-agentlens-trace-id": "../evil<script>"})
    assert bad is not None
    assert len(bad) == 32
    assert all(c in "0123456789abcdef" for c in bad)


def test_display_query_strips_knowledge_snapshot():
    raw = "## 用户知识库快照\n- 文献A\n- 文献B\n\n帮我总结这两篇论文的差异"
    assert al._display_query(raw) == "帮我总结这两篇论文的差异"
    assert al._display_query("普通问题") == "普通问题"


@pytest.mark.asyncio
async def test_scopes_are_noop_when_disabled():
    class _DummyResult:
        final_text = "ok"
        llm_error = None
        trace_id = None

    res = _DummyResult()
    with al.trace_scope(user_query="hello", session_id="s1", result_out=res) as scope:
        async with al.llm_span(model="test-model", messages=[{"role": "user", "content": "hi"}]) as llm_rec:
            assert llm_rec is None
        async with al.tool_span("search_knowledge", {"query": "q"}) as tool_rec:
            assert tool_rec is None
        scope.finish(res)
    assert res.trace_id is None
