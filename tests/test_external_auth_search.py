"""6a-3 检索接入登录态：注入、用户隔离缓存、失效标记与上层透传。"""

from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from app.services import browser_academic_search_service as bss
from app.services import deep_research_service
from app.services.agent_tools import ToolContext, execute_tool
from app.services.browser_academic_search_service import BrowserSourceOutcome
from app.services.rag_service import retrieve_web_papers
from app.services.search_service import search_academic

STATE = {"cookies": [{"name": "JSESSIONID", "value": "x", "domain": ".x-mol.com"}], "origins": []}


@pytest.mark.asyncio
async def test_browser_source_injects_state_and_scopes_cache():
    cache = MagicMock()
    cache.get_json = AsyncMock(return_value=None)
    cache.set_json = AsyncMock()
    fetch = AsyncMock(return_value=BrowserSourceOutcome("x_mol", "searched", []))
    with patch.object(bss, "get_search_cache", return_value=cache), patch.object(
        bss, "_run_browser_fetch", new=fetch
    ):
        await bss.search_browser_source(
            "x_mol", "query", limit=5, storage_state=STATE, cache_scope="u:user-a"
        )
        await bss.search_browser_source(
            "x_mol", "query", limit=5, storage_state=STATE, cache_scope="u:user-b"
        )

    assert fetch.await_args_list[0].kwargs["storage_state"] == STATE
    result_keys = [
        call.args[0]
        for call in cache.get_json.await_args_list
        if "cooldown" not in call.args[0]
    ]
    # 不同用户不共享浏览器结果缓存
    assert len(result_keys) == 2 and result_keys[0] != result_keys[1]


@pytest.mark.asyncio
async def test_search_academic_marks_expired_when_bound_state_rejected():
    user_id = uuid4()
    browser = AsyncMock(
        return_value=BrowserSourceOutcome("x_mol", "login_required", [])
    )
    mark = AsyncMock()
    with patch(
        "app.services.search_service.search_papers",
        new=AsyncMock(return_value={"papers": []}),
    ), patch(
        "app.services.search_service.browser_source_ready", return_value=True
    ), patch(
        "app.services.search_service.search_browser_source", new=browser
    ), patch(
        "app.services.search_service.mark_expired_standalone", new=mark
    ):
        result = await search_academic(
            "metal surface defect detection",
            sources=["x_mol"],
            only_top_venues=False,
            time_range="all",
            storage_state=STATE,
            user_id=user_id,
        )

    assert browser.call_args.kwargs["storage_state"] == STATE
    statuses = {item["id"]: item for item in result["source_statuses"]}
    assert statuses["x_mol"]["auth_expired"] is True
    mark.assert_awaited_once_with(user_id)


@pytest.mark.asyncio
async def test_search_academic_unbound_does_not_mark_expired():
    mark = AsyncMock()
    with patch(
        "app.services.search_service.search_papers",
        new=AsyncMock(return_value={"papers": []}),
    ), patch(
        "app.services.search_service.browser_source_ready", return_value=True
    ), patch(
        "app.services.search_service.search_browser_source",
        new=AsyncMock(return_value=BrowserSourceOutcome("x_mol", "login_required", [])),
    ), patch(
        "app.services.search_service.mark_expired_standalone", new=mark
    ):
        result = await search_academic(
            "metal surface defect detection",
            sources=["x_mol"],
            only_top_venues=False,
            time_range="all",
        )

    statuses = {item["id"]: item for item in result["source_statuses"]}
    assert "auth_expired" not in statuses["x_mol"]
    mark.assert_not_awaited()


@pytest.mark.asyncio
async def test_agent_tool_passes_state_and_reports_expired():
    ctx = ToolContext(db=MagicMock(), user_id=uuid4())
    search = AsyncMock(
        return_value={
            "papers": [],
            "source_statuses": [
                {"id": "x_mol", "status": "login_required", "auth_expired": True}
            ],
        }
    )
    with patch(
        "app.services.agent_tools.load_storage_state",
        new=AsyncMock(return_value=STATE),
    ), patch("app.services.agent_tools.search_academic", new=search):
        out = await execute_tool(
            "search_web_papers", {"query": "defect detection"}, ctx
        )

    assert out["ok"] is True
    assert search.call_args.kwargs["storage_state"] == STATE
    assert search.call_args.kwargs["user_id"] == ctx.user_id
    assert out["result"]["auth_expired"] == ["x_mol"]
    assert "重新绑定" in out["result"]["quality_note"]


@pytest.mark.asyncio
async def test_deep_research_loads_state_once_and_shares_it():
    user_id = uuid4()
    calls: list[dict] = []

    async def fake_search(query, limit=8, **kwargs):
        calls.append(kwargs)
        return {"papers": []}

    async def fake_retrieve(*args, **kwargs):
        return [], []

    with patch.object(
        deep_research_service, "load_storage_state", new=AsyncMock(return_value=STATE)
    ), patch.object(deep_research_service, "retrieve_context", fake_retrieve), patch.object(
        deep_research_service, "search_academic", fake_search
    ), patch.object(
        deep_research_service, "search_web_general", AsyncMock(return_value=[])
    ):
        await deep_research_service.retrieve_evidence(
            MagicMock(),
            topic="主题",
            user_id=user_id,
            queries=["q1", "q2"],
            research_direction=None,
        )

    assert len(calls) == 2
    assert all(call.get("storage_state") == STATE for call in calls)
    assert all(call.get("user_id") == user_id for call in calls)


@pytest.mark.asyncio
async def test_rag_retrieve_web_papers_forwards_auth_context():
    user_id = uuid4()
    with patch(
        "app.services.rag_service._retrieve_academic", new=AsyncMock(return_value=[])
    ) as academic:
        await retrieve_web_papers(
            "query", limit=1, storage_state=STATE, user_id=user_id
        )

    assert academic.call_args.kwargs["storage_state"] == STATE
    assert academic.call_args.kwargs["user_id"] == user_id


# ---------------------------------------------------------------------------
# 统一呈现：带本人登录态的浏览器结果打 authed 标（页面显示"你的账号"）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_browser_source_marks_authed_papers_when_state_injected():
    papers = [{"source": "x_mol", "paper_id": "a1", "title": "Authed result paper title"}]
    cache = MagicMock()
    cache.get_json = AsyncMock(return_value=None)
    cache.set_json = AsyncMock()
    fetch = AsyncMock(return_value=BrowserSourceOutcome("x_mol", "searched", papers))
    with patch.object(bss, "get_search_cache", return_value=cache), patch.object(
        bss, "_run_browser_fetch", new=fetch
    ):
        outcome = await bss.search_browser_source(
            "x_mol", "query", limit=5, storage_state=STATE, cache_scope="u:user-a"
        )

    assert outcome.papers[0]["authed"] is True
    # 标记随结果一起写入用户 scope 缓存
    cached_arg = cache.set_json.await_args.args[1]
    assert cached_arg[0]["authed"] is True


@pytest.mark.asyncio
async def test_browser_source_anon_results_not_marked_authed():
    papers = [{"source": "x_mol", "paper_id": "a2", "title": "Anonymous result paper title"}]
    cache = MagicMock()
    cache.get_json = AsyncMock(return_value=None)
    cache.set_json = AsyncMock()
    fetch = AsyncMock(return_value=BrowserSourceOutcome("x_mol", "searched", papers))
    with patch.object(bss, "get_search_cache", return_value=cache), patch.object(
        bss, "_run_browser_fetch", new=fetch
    ):
        outcome = await bss.search_browser_source("x_mol", "query", limit=5)

    assert "authed" not in outcome.papers[0]


@pytest.mark.asyncio
async def test_browser_source_cache_hit_marks_authed_for_user_scope():
    """升级前的旧用户缓存条目没有 authed 标：命中时幂等补标。"""
    cached = [{"source": "x_mol", "paper_id": "a3", "title": "Cached result paper title"}]
    cache = MagicMock()
    # 依次响应：冷却键检查（未冷却）→ 结果缓存命中
    cache.get_json = AsyncMock(side_effect=[None, cached])
    with patch.object(bss, "get_search_cache", return_value=cache), patch.object(
        bss, "_run_browser_fetch", new=AsyncMock()
    ) as fetch:
        outcome = await bss.search_browser_source(
            "x_mol", "query", limit=5, storage_state=STATE, cache_scope="u:user-a"
        )

    assert outcome.papers[0]["authed"] is True
    fetch.assert_not_awaited()
