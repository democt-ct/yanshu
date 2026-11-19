"""学术来源可靠性改进测试：PubMed E-utilities、Crossref 类型过滤、弱来源标记。"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.search_service import (
    _merge_academic_papers,
    _recommendation_sort_key,
    _search_public_academic_source,
    search_academic,
    search_crossref,
    search_pubmed,
)

PUBMED_EFETCH_XML = """<?xml version="1.0"?>
<PubmedArticleSet>
<PubmedArticle>
  <MedlineCitation>
    <PMID>34567890</PMID>
    <Article>
      <ArticleTitle>Deep learning for medical image segmentation</ArticleTitle>
      <Abstract>
        <AbstractText Label="BACKGROUND">Medical image segmentation matters.</AbstractText>
        <AbstractText>We propose a method for medical image segmentation.</AbstractText>
      </Abstract>
      <Journal>
        <Title>IEEE Transactions on Medical Imaging</Title>
        <JournalIssue><PubDate><Year>2025</Year></PubDate></JournalIssue>
      </Journal>
      <AuthorList>
        <Author><LastName>Doe</LastName><ForeName>John</ForeName></Author>
        <Author><CollectiveName>Seg Group</CollectiveName></Author>
      </AuthorList>
    </Article>
  </MedlineCitation>
  <PubmedData>
    <ArticleIdList>
      <ArticleId IdType="pubmed">34567890</ArticleId>
      <ArticleId IdType="doi">10.1000/tmi.2025.1</ArticleId>
    </ArticleIdList>
  </PubmedData>
</PubmedArticle>
</PubmedArticleSet>
"""


def _mock_response(*, json_data=None, text=""):
    response = MagicMock()
    response.status_code = 200
    response.raise_for_status.return_value = None
    if json_data is not None:
        response.json.return_value = json_data
    response.text = text
    return response


class TestSearchPubmed:
    @pytest.mark.asyncio
    async def test_pubmed_returns_structured_records(self):
        esearch = _mock_response(json_data={"esearchresult": {"idlist": ["34567890"]}})
        efetch = _mock_response(text=PUBMED_EFETCH_XML)
        client = MagicMock()
        client.get = AsyncMock(side_effect=[esearch, efetch])

        with patch("app.services.academic_sources.get_async_client", return_value=client):
            papers = await search_pubmed("medical image segmentation", limit=5)

        assert len(papers) == 1
        paper = papers[0]
        assert paper["source"] == "pubmed"
        assert paper["paper_id"] == "34567890"
        assert paper["title"] == "Deep learning for medical image segmentation"
        assert "BACKGROUND: Medical image segmentation matters." in paper["abstract"]
        assert paper["authors"] == "Doe John, Seg Group"
        assert paper["venue"] == "IEEE Transactions on Medical Imaging"
        assert paper["published_date"] == "2025"
        assert paper["doi"] == "10.1000/tmi.2025.1"
        assert paper["url"] == "https://doi.org/10.1000/tmi.2025.1"

    @pytest.mark.asyncio
    async def test_pubmed_applies_year_filter_and_skips_efetch_when_no_ids(self):
        esearch = _mock_response(json_data={"esearchresult": {"idlist": []}})
        client = MagicMock()
        client.get = AsyncMock(return_value=esearch)

        with patch("app.services.academic_sources.get_async_client", return_value=client):
            papers = await search_pubmed("segmentation", from_year=2024)

        assert papers == []
        # 没有命中时不应再请求 efetch
        assert client.get.await_count == 1
        params = client.get.await_args.kwargs["params"]
        assert params["mindate"] == "2024/01/01"
        assert params["datetype"] == "pdat"

    @pytest.mark.asyncio
    async def test_pubmed_invalid_xml_returns_empty(self):
        esearch = _mock_response(json_data={"esearchresult": {"idlist": ["1"]}})
        efetch = _mock_response(text="not xml")
        client = MagicMock()
        client.get = AsyncMock(side_effect=[esearch, efetch])

        with patch("app.services.academic_sources.get_async_client", return_value=client):
            assert await search_pubmed("segmentation") == []


class TestCrossrefFilter:
    @pytest.mark.asyncio
    async def test_crossref_requests_journal_articles_only(self):
        response = _mock_response(json_data={"message": {"items": []}})
        client = MagicMock()
        client.get = AsyncMock(return_value=response)

        with patch("app.services.academic_sources.get_async_client", return_value=client):
            await search_crossref("defect detection")

        params = client.get.await_args.kwargs["params"]
        assert params["filter"] == "type:journal-article"


class TestWeakSourceMarking:
    @pytest.mark.asyncio
    async def test_snippet_source_results_are_marked_weak(self):
        snippet_result = {
            "title": "Defect detection paper",
            "url": "https://www.x-mol.com/paper/123",
            "snippet": "defect detection",
        }
        with patch(
            "app.services.search_service.search_web_general",
            new=AsyncMock(return_value=[snippet_result]),
        ):
            papers = await _search_public_academic_source("x_mol", "defect detection", 5)

        assert len(papers) == 1
        assert papers[0]["weak_source"] is True
        assert papers[0]["external_source"] is True

    def test_merge_with_structured_record_upgrades_weak_flag(self):
        merged = _merge_academic_papers(
            [
                {
                    "source": "x_mol",
                    "paper_id": "web-1",
                    "title": "Metal Defect Detection",
                    "authors": "A. Author",
                    "published_date": "2025",
                    "weak_source": True,
                },
                {
                    "source": "openalex",
                    "paper_id": "10.1000/example",
                    "title": "Metal Defect Detection",
                    "authors": "A. Author",
                    "published_date": "2025",
                    "abstract": "An abstract.",
                },
            ]
        )
        assert len(merged) == 1
        assert merged[0]["weak_source"] is False

    def test_weak_only_merge_stays_weak(self):
        merged = _merge_academic_papers(
            [
                {
                    "source": "x_mol",
                    "paper_id": "web-1",
                    "title": "Metal Defect Detection",
                    "authors": "A. Author",
                    "published_date": "2025",
                    "weak_source": True,
                }
            ]
        )
        assert merged[0]["weak_source"] is True

    def test_structured_records_sort_before_weak_at_equal_relevance(self):
        structured = {
            "relevance_score": 20,
            "journal_tier": "其他",
            "published_date": "2025",
            "cited_by_count": 0,
        }
        weak = {**structured, "weak_source": True}
        ordered = sorted([weak, structured], key=_recommendation_sort_key, reverse=True)
        assert ordered[0] is structured


class TestPubmedWiring:
    @pytest.mark.asyncio
    async def test_pubmed_disabled_by_default(self):
        pubmed_paper = {
            "source": "pubmed",
            "paper_id": "34567890",
            "title": "Deep learning for medical image segmentation",
            "abstract": "Medical image segmentation with deep learning.",
            "published_date": "2025",
            "venue": "IEEE Transactions on Medical Imaging",
            "url": "https://pubmed.ncbi.nlm.nih.gov/34567890/",
        }
        with patch(
            "app.services.search_service.search_papers",
            new=AsyncMock(return_value={"papers": []}),
        ), patch(
            "app.services.search_service.search_pubmed",
            new=AsyncMock(return_value=[pubmed_paper]),
        ) as mock_pubmed, patch(
            # 浏览器补充来源依赖本机配置，测试里必须关掉，否则会真实跑 X-MOL
            # 并带回结果，让"PubMed 默认关闭"的断言随机失败（本机实测 8 条真实数据）
            "app.services.search_service.browser_source_ready",
            return_value=False,
        ):
            result = await search_academic(
                "medical image segmentation",
                direction="medical_segmentation",
                sources=["pubmed"],
                time_range="all",
                only_top_venues=False,
            )

        # 领域无关后 PubMed 默认关闭：即使 sources 显式包含也不调用
        mock_pubmed.assert_not_awaited()
        assert result["papers"] == []
        statuses = {item["id"]: item["status"] for item in result["source_statuses"]}
        assert "pubmed" not in statuses

    @pytest.mark.asyncio
    async def test_non_medical_direction_skips_pubmed(self):
        with patch(
            "app.services.search_service.search_papers",
            new=AsyncMock(return_value={"papers": []}),
        ), patch(
            "app.services.search_service._search_public_academic_source",
            new=AsyncMock(return_value=[]),
        ), patch(
            "app.services.search_service.search_pubmed",
            new=AsyncMock(return_value=[]),
        ) as mock_pubmed:
            await search_academic(
                "metal surface defect detection",
                direction="object_detection",
                time_range="all",
            )

        mock_pubmed.assert_not_awaited()
