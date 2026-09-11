"""搜索服务单元测试。"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.search_service import (
    _merge_academic_papers,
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
    """聚合结果在排序前按论文身份合并，且缓存不截断候选池。"""
    cache = MagicMock()
    cache.get_json = AsyncMock(return_value=None)
    cache.set_json = AsyncMock()
    openalex_paper = {
        "source": "openalex",
        "paper_id": "10.1000/example",
        "title": "Machine Learning for Surface Inspection",
        "authors": "Ada Lovelace",
        "abstract": "Machine learning improves surface inspection.",
        "published_date": "2025",
        "venue": "CVPR",
        "cited_by_count": 5,
        "url": "https://doi.org/10.1000/example",
    }
    semantic_duplicate = {
        **openalex_paper,
        "source": "semantic_scholar",
        "cited_by_count": 12,
    }

    with patch("app.services.search_service.get_search_cache", return_value=cache), patch(
        "app.services.search_service.search_openalex_multi_strategy",
        new=AsyncMock(return_value=[openalex_paper]),
    ), patch(
        "app.services.search_service.search_semantic_scholar",
        new=AsyncMock(return_value=[semantic_duplicate]),
    ), patch("app.services.search_service.search_crossref", new=AsyncMock(return_value=[])), patch(
        "app.services.search_service.search_dblp", new=AsyncMock(return_value=[])
    ):
        results = await search_papers("machine learning", limit=2)

    assert results["total"] == 1
    assert results["papers"][0]["sources"] == ["openalex", "semantic_scholar"]
    assert results["papers"][0]["cited_by_count"] == 12
    cache_key = cache.set_json.await_args.args[0]
    assert "academic:v4:limit2" in cache_key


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
    with patch("app.services.academic_sources.get_async_client", return_value=client):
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
            "ee": "https://doi.org/10.1000/dblp-example",
        }}]}}
    }
    client = MagicMock()
    client.get = AsyncMock(return_value=response)
    with patch("app.services.academic_sources.get_async_client", return_value=client):
        papers = await search_dblp("dblp", limit=3)

    assert papers[0]["source"] == "dblp"
    assert papers[0]["title"] == "DBLP paper"
    assert papers[0]["doi"] == "10.1000/dblp-example"
    assert papers[0]["url"] == "https://doi.org/10.1000/dblp-example"


@pytest.mark.asyncio
async def test_search_dblp_multi_author_list_normalized():
    """DBLP 多作者返回 list[dict]，应标准化为逗号分隔字符串。"""
    response = MagicMock()
    response.status_code = 200
    response.raise_for_status.return_value = None
    response.json.return_value = {
        "result": {"hits": {"hit": [{"info": {
            "key": "conf/test/Multi",
            "title": "Multi author paper",
            "year": "2024",
            "authors": {"author": [
                {"@pid": "1", "text": "Alice Zhang"},
                {"@pid": "2", "text": "Bob Li"},
            ]},
        }}]}}
    }
    client = MagicMock()
    client.get = AsyncMock(return_value=response)
    with patch("app.services.academic_sources.get_async_client", return_value=client):
        papers = await search_dblp("dblp", limit=3)

    assert papers[0]["authors"] == "Alice Zhang, Bob Li"


def test_merge_academic_papers_tolerates_list_authors():
    """authors 为列表时跨来源去重不得崩溃（回归：AttributeError 导致检索全源失败）。"""
    papers = [
        {"source": "dblp", "paper_id": "k1", "title": "Some Paper",
         "authors": ["Alice Zhang", "Bob Li"], "published_date": "2024"},
        {"source": "openalex", "paper_id": "", "title": "Some Paper",
         "authors": "Alice Zhang, Bob Li", "published_date": "2024"},
    ]
    merged = _merge_academic_papers(papers)
    assert len(merged) == 1
    assert set(merged[0]["sources"]) == {"dblp", "openalex"}


def test_merge_academic_papers_prefers_doi_over_aggregator_url():
    papers = [
        {
            "source": "openalex",
            "paper_id": "W123",
            "title": "Some Paper",
            "authors": "Alice Zhang",
            "published_date": "2024",
            "url": "https://openalex.org/works/W123",
        },
        {
            "source": "crossref",
            "paper_id": "10.1000/example",
            "doi": "10.1000/example",
            "title": "Some Paper",
            "authors": "Alice Zhang",
            "published_date": "2024",
            "url": "https://doi.org/10.1000/example",
        },
    ]

    merged = _merge_academic_papers(papers)

    assert len(merged) == 1
    assert merged[0]["url"] == "https://doi.org/10.1000/example"
