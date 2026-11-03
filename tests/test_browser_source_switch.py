"""浏览器补充来源（免登录换源检索）单元测试：页面与缓存全 mock。"""

from unittest.mock import AsyncMock, patch

import pytest

from app.services import browser_academic_search_service as bss
from app.services.browser_academic_search_service import (
    BrowserSourceOutcome,
    _extract_baidu_xueshu_papers,
    _extract_google_scholar_papers,
    browser_source_ready,
    get_browser_source_options,
)


class _FakeLocator:
    def __init__(self, *, visible: bool = False, cards: list[dict] | None = None):
        self.visible = visible
        self.cards = cards or []

    @property
    def first(self):
        return self

    async def is_visible(self, timeout: int):
        return self.visible

    async def click(self, timeout: int):
        return None

    async def evaluate_all(self, script: str, limit: int):
        return self.cards[:limit]


class _FakePage:
    """按选择器关键字路由到对应假 locator，覆盖三个适配器的提取入口。"""

    def __init__(self, *, cards: list[dict] | None = None, login: bool = False):
        self.url = "https://example.com/search"
        self.cards = cards or []
        self.login = login

    def locator(self, selector: str):
        if "input[type='password']" in selector:
            return _FakeLocator(visible=self.login)
        if ".gs_rt a" in selector or "paper/show" in selector:
            return _FakeLocator(cards=self.cards)
        return _FakeLocator()


async def test_baidu_xueshu_cards_normalized():
    page = _FakePage(
        cards=[
            {
                "title": "Transformer based small object detection survey",
                "url": "https://xueshu.baidu.com/user_center/paper/show?paperid=123",
                "text": "Transformer based small object detection survey 2024",
                "published_date": "2024",
            }
        ]
    )

    papers = await _extract_baidu_xueshu_papers(page, limit=5)

    assert papers[0]["source"] == "baidu_xueshu"
    assert papers[0]["published_date"] == "2024"
    assert papers[0]["paper_id"]


async def test_google_scholar_cards_skip_hash_links():
    page = _FakePage(
        cards=[
            {
                "title": "Faster R-CNN: Towards real-time object detection",
                "url": "https://papers.nips.cc/paper/faster-r-cnn",
                "text": "S Ren 2015 NIPS cited 20000",
                "published_date": "2015",
            },
            {"title": "Citation header without link", "url": "", "text": "", "published_date": ""},
        ]
    )

    papers = await _extract_google_scholar_papers(page, limit=5)

    assert len(papers) == 1
    assert papers[0]["source"] == "google_scholar_mirror"
    assert papers[0]["url"].startswith("https://papers.nips.cc")


def test_options_mark_mirror_disabled_without_url():
    with patch.object(bss.settings, "google_scholar_mirror_url", ""):
        options = {opt["id"]: opt for opt in get_browser_source_options()}
        assert options["x_mol"]["enabled"] == "1"
        assert options["baidu_xueshu"]["enabled"] == "1"
        assert options["google_scholar_mirror"]["enabled"] == "0"
        assert browser_source_ready("google_scholar_mirror") is False
        assert browser_source_ready("baidu_xueshu") is True


def test_options_mark_mirror_enabled_with_url():
    with patch.object(bss.settings, "google_scholar_mirror_url", "https://scholar.example.com"):
        assert browser_source_ready("google_scholar_mirror") is True


@pytest.mark.asyncio
async def test_search_browser_source_uses_cache_without_chromium():
    """缓存命中时不应启动浏览器；结果以 searched 状态返回。"""
    papers = [{"source": "x_mol", "title": "cached paper", "url": "https://x-mol.com/paper/1"}]

    async def get_json(key: str):
        if "cooldown" in key:
            return None
        return papers

    with patch.object(bss, "get_search_cache") as cache_factory, patch.object(
        bss, "_run_browser_fetch", new=AsyncMock()
    ) as fetch:
        cache = cache_factory.return_value
        cache.get_json = AsyncMock(side_effect=get_json)
        cache.set_json = AsyncMock()

        outcome = await bss.search_browser_source("x_mol", "defect detection", limit=5)

    assert outcome.status == "searched"
    assert outcome.papers[0]["title"] == "cached paper"
    fetch.assert_not_awaited()


@pytest.mark.asyncio
async def test_search_browser_source_not_configured_short_circuits():
    with patch.object(bss.settings, "google_scholar_mirror_url", ""):
        outcome = await bss.search_browser_source(
            "google_scholar_mirror", "query", limit=5
        )
    assert outcome.status == "not_configured"
    assert outcome.papers == []


@pytest.mark.asyncio
async def test_search_browser_source_caches_successful_results():
    """真实抓取成功后写入结果缓存；失败结果不写结果缓存。"""
    with patch.object(bss, "get_search_cache") as cache_factory:
        cache = cache_factory.return_value
        cache.get_json = AsyncMock(return_value=None)
        cache.set_json = AsyncMock()
        with patch.object(
            bss,
            "_run_browser_fetch",
            new=AsyncMock(
                return_value=BrowserSourceOutcome("baidu_xueshu", "searched", [{"title": "t"}])
            ),
        ):
            outcome = await bss.search_browser_source("baidu_xueshu", "query", limit=5)
            assert outcome.status == "searched"
            cache.set_json.assert_awaited_once()

        cache.set_json.reset_mock()
        with patch.object(
            bss,
            "_run_browser_fetch",
            new=AsyncMock(return_value=BrowserSourceOutcome("baidu_xueshu", "failed", [])),
        ):
            outcome = await bss.search_browser_source("baidu_xueshu", "query", limit=5)
            assert outcome.status == "failed"
            # 失败不写结果缓存，但会写来源冷却，避免反复起浏览器
            cache.set_json.assert_awaited_once()
            assert "cooldown" in cache.set_json.await_args.args[0]


@pytest.mark.asyncio
async def test_blocked_source_writes_cooldown_and_skips_next_call():
    """被反爬拦截后写冷却；冷却期内的后续调用直接返回 cooldown，不再起浏览器。"""
    fetch = AsyncMock(return_value=BrowserSourceOutcome("x_mol", "blocked", []))
    with patch.object(bss, "get_search_cache") as cache_factory, patch.object(
        bss, "_run_browser_fetch", new=fetch
    ):
        cache = cache_factory.return_value

        async def get_json(key: str):
            return {"reason": "blocked"} if "cooldown" in key else None

        cache.get_json = AsyncMock(side_effect=get_json)
        cache.set_json = AsyncMock()

        first = await bss.search_browser_source("x_mol", "query", limit=5, fresh=True)
        assert first.status == "blocked"
        cache.set_json.assert_awaited_once()

        second = await bss.search_browser_source("x_mol", "query", limit=5)
        assert second.status == "cooldown"
        assert fetch.await_count == 1
