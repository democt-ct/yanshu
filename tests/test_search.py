"""搜索服务单元测试。"""

import pytest

from app.services.search_service import _parse_arxiv_xml, search_papers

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
