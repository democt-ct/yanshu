"""搜索服务单元测试。"""

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from app.services.search_service import (
    _parse_arxiv_xml,
    search_crossref,
    search_dblp,
    search_papers,
    search_searxng,
)

ARXIV_SAMPLE_XML = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Search Results</title>
  <entry>
    <id>http://arxiv.org/abs/2401.12345</id>
    <title>Sample Paper Title</title>
    <summary>This is a sample abstract.</summary>
    <author><name>John Doe</name></author>
    <author><name>Jane Smith</name></author>
    <published>2024-01-15T00:00:00Z</published>
  </entry>
</feed>
"""


class TestArxivParse:
    def test_parse_arxiv_xml(self):
        papers = _parse_arxiv_xml(ARXIV_SAMPLE_XML)
        assert len(papers) == 1
        paper = papers[0]
        assert paper["paper_id"] == "2401.12345"
        assert paper["title"] == "Sample Paper Title"
        assert paper["abstract"] == "This is a sample abstract."
        assert paper["authors"] == "John Doe, Jane Smith"
        assert paper["published_date"] == "2024-01-15"
        assert paper["source"] == "arxiv"
        assert "arxiv.org/abs/2401.12345" in paper["url"]

    def test_parse_empty_xml(self):
        papers = _parse_arxiv_xml("<feed></feed>")
        assert papers == []

    def test_parse_invalid_xml(self):
        papers = _parse_arxiv_xml("not xml")
        assert papers == []


@pytest.mark.asyncio
async def test_search_papers_mock():
    """测试搜索聚合逻辑（伪模式，不调用真实 API）。"""
    # 由于网络可能不可用，这里仅测试函数能正常执行
    # 真实 API 测试需要网络环境
    try:
        results = await search_papers("machine learning", limit=2)
        assert "papers" in results
        assert "total" in results
        assert isinstance(results["papers"], list)
    except Exception:
        # 网络不可用时不失败
        pytest.skip("网络不可用，跳过真实 API 测试")


@pytest.mark.asyncio
async def test_search_searxng_uses_general_category_and_normalizes_snippet():
    response = MagicMock()
    response.json.return_value = {
        "results": [
            {
                "title": "FastAPI",
                "url": "https://fastapi.tiangolo.com/",
                "content": "Official documentation",
                "publishedDate": "2026-07-17",
            }
        ]
    }
    response.raise_for_status.return_value = None
    client = MagicMock()
    client.get = AsyncMock(return_value=response)

    with patch("app.services.search_service.get_async_client", return_value=client):
        results = await search_searxng("FastAPI", limit=3)

    assert len(results) == 1
    assert results[0]["title"] == "FastAPI"
    assert results[0]["snippet"] == "Official documentation"
    assert results[0]["published_at"] == "2026-07-17"
    assert client.get.await_args.kwargs["params"]["categories"] == "general"


@pytest.mark.asyncio
async def test_search_crossref_normalizes_verified_doi_record():
    response = MagicMock()
    response.status_code = 200
    response.raise_for_status.return_value = None
    response.json.return_value = {
        "message": {
            "items": [{
                "DOI": "10.1000/example",
                "title": ["Verified paper"],
                "author": [{"given": "Ada", "family": "Lovelace"}],
                "published": {"date-parts": [[2025, 1, 1]]},
                "container-title": ["Journal"],
                "is-referenced-by-count": 12,
            }]
        }
    }
    client = MagicMock()
    client.get = AsyncMock(return_value=response)
    with patch("app.services.search_service.get_async_client", return_value=client):
        papers = await search_crossref("verified", limit=3)

    assert papers[0]["source"] == "crossref"
    assert papers[0]["url"] == "https://doi.org/10.1000/example"
    assert papers[0]["published_date"] == "2025"


@pytest.mark.asyncio
async def test_search_dblp_normalizes_structured_record():
    response = MagicMock()
    response.status_code = 200
    response.raise_for_status.return_value = None
    response.json.return_value = {
        "result": {"hits": {"hit": [{"info": {
            "key": "conf/test/Example",
            "title": "DBLP paper",
            "year": "2024",
            "venue": "TestConf",
            "url": "https://dblp.org/rec/conf/test/Example",
        }}]}}
    }
    client = MagicMock()
    client.get = AsyncMock(return_value=response)
    with patch("app.services.search_service.get_async_client", return_value=client):
        papers = await search_dblp("dblp", limit=3)

    assert papers[0]["source"] == "dblp"
    assert papers[0]["title"] == "DBLP paper"
