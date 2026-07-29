"""OpenAlex 期刊实时检索测试（外部 API 全部 mock）。"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.journal_service import _normalize_openalex_source, search_journals_live


def _make_source(**overrides):
    base = {
        "display_name": "IEEE Transactions on Image Processing",
        "type": "journal",
        "issn": ["1057-7149"],
        "works_count": 12345,
        "summary_stats": {"2yr_mean_citedness": 6.789},
        "homepage_url": "https://example.org/tip",
        "is_in_doaj": False,
    }
    base.update(overrides)
    return base


class TestNormalizeOpenalexSource:
    def test_journal_type_label(self):
        item = _normalize_openalex_source(_make_source())
        assert item["type_label"] == "期刊"
        assert item["mean_citedness"] == 6.79
        assert item["issn"] == ["1057-7149"]

    def test_conference_type_label(self):
        item = _normalize_openalex_source(_make_source(type="conference"))
        assert item["type_label"] == "会议"

    def test_missing_stats(self):
        item = _normalize_openalex_source(_make_source(summary_stats=None, issn=None))
        assert item["mean_citedness"] is None
        assert item["issn"] == []

    def test_unknown_type_fallback(self):
        item = _normalize_openalex_source(_make_source(type="weird"))
        assert item["type_label"] == "weird"


class _FakeCache:
    def __init__(self, payload=None):
        self.payload = payload
        self.saved = None

    async def get_json(self, key):
        return self.payload

    async def set_json(self, key, value, ttl=None):
        self.saved = (key, value, ttl)


def _mock_client(responses):
    """responses: 列表，每次 client.get 按顺序弹出一个 results 列表。"""
    queue = list(responses)
    client = MagicMock()

    async def _get(url, params=None):
        response = MagicMock()
        response.raise_for_status.return_value = None
        response.json.return_value = {"results": queue.pop(0) if queue else []}
        return response

    client.get = AsyncMock(side_effect=_get)
    return client


@pytest.mark.asyncio
async def test_live_search_normalizes_results():
    client = _mock_client([[_make_source()]])
    with (
        patch("app.services.journal_service.get_async_client", return_value=client),
        patch("app.services.journal_service.get_search_cache", return_value=_FakeCache()),
    ):
        outcome = await search_journals_live("image processing", limit=5)
    assert len(outcome["results"]) == 1
    assert outcome["results"][0]["type_label"] == "期刊"
    assert outcome["expanded_query"] is None
    client.get.assert_awaited_once()


@pytest.mark.asyncio
async def test_live_search_uses_cache():
    cached = _FakeCache({"results": [{"name": "Cached Journal", "type_label": "期刊"}],
                         "expanded_query": None})
    with patch("app.services.journal_service.get_search_cache", return_value=cached):
        outcome = await search_journals_live("anything")
    assert outcome["results"][0]["name"] == "Cached Journal"


@pytest.mark.asyncio
async def test_live_search_writes_cache():
    cache = _FakeCache()
    client = _mock_client([[_make_source()]])
    with (
        patch("app.services.journal_service.get_async_client", return_value=client),
        patch("app.services.journal_service.get_search_cache", return_value=cache),
    ):
        await search_journals_live("image processing", limit=5)
    assert cache.saved is not None
    assert cache.saved[2] > 0


@pytest.mark.asyncio
async def test_live_search_empty_query():
    outcome = await search_journals_live("   ")
    assert outcome == {"results": [], "expanded_query": None}


@pytest.mark.asyncio
async def test_abbreviation_fallback_eswa():
    """eswa 直查无结果时，按简写表扩展为全称重查并标记 expanded_query。"""
    client = _mock_client([
        [],  # 直查 eswa 无结果
        [_make_source(display_name="Expert Systems with Applications", issn=["0957-4174"])],
    ])
    with (
        patch("app.services.journal_service.get_async_client", return_value=client),
        patch("app.services.journal_service.get_search_cache", return_value=_FakeCache()),
    ):
        outcome = await search_journals_live("eswa", limit=5)
    assert outcome["expanded_query"] == "Expert Systems with Applications"
    assert outcome["results"][0]["name"] == "Expert Systems with Applications"
    assert client.get.await_count == 2


@pytest.mark.asyncio
async def test_abbreviation_not_used_when_direct_hit():
    """直查有结果时不触发简写扩展（避免劫持普通单词查询）。"""
    client = _mock_client([[_make_source()]])
    with (
        patch("app.services.journal_service.get_async_client", return_value=client),
        patch("app.services.journal_service.get_search_cache", return_value=_FakeCache()),
    ):
        outcome = await search_journals_live("tip", limit=5)
    assert outcome["expanded_query"] is None
    assert client.get.await_count == 1


@pytest.mark.asyncio
async def test_unknown_abbreviation_no_expansion():
    client = _mock_client([[]])
    with (
        patch("app.services.journal_service.get_async_client", return_value=client),
        patch("app.services.journal_service.get_search_cache", return_value=_FakeCache()),
    ):
        outcome = await search_journals_live("zzzz", limit=5)
    assert outcome == {"results": [], "expanded_query": None}


@pytest.mark.asyncio
async def test_issn_query_uses_filter():
    client = _mock_client([[_make_source()]])
    with (
        patch("app.services.journal_service.get_async_client", return_value=client),
        patch("app.services.journal_service.get_search_cache", return_value=_FakeCache()),
    ):
        outcome = await search_journals_live("1057-7149", limit=5)
    assert len(outcome["results"]) == 1
    params = client.get.await_args.kwargs["params"]
    assert params["filter"] == "issn:1057-7149"
    assert "search" not in params
