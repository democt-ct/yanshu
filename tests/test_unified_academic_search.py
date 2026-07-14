from unittest.mock import AsyncMock, patch

import pytest

from app.services.search_service import (
    _merge_academic_papers,
    build_external_academic_links,
    search_academic,
)


def test_external_academic_links_include_requested_sources():
    links = build_external_academic_links("metal surface defect detection")
    assert [link["id"] for link in links[:4]] == ["ruanmao", "yanweb", "openalex", "pubmed"]
    assert [link["id"] for link in links[-2:]] == ["dblp", "crossref"]
    link_ids = {link["id"] for link in links}
    assert {"dblp", "crossref", "ruanmao", "yanweb", "x_mol", "cnki", "wanfang"} <= link_ids
    assert "arxiv" not in link_ids
    links_by_id = {link["id"]: link for link in links}
    assert "dblp.org/search?q=metal+surface+defect+detection" in links_by_id["dblp"]["url"]
    assert "search.crossref.org/?q=metal+surface+defect+detection" in links_by_id["crossref"]["url"]
    assert links_by_id["ruanmao"]["query_supported"] is False


@pytest.mark.asyncio
async def test_redirect_mode_returns_links_without_querying_paper_apis():
    with patch(
        "app.services.search_service.search_papers",
        new=AsyncMock(side_effect=AssertionError("structured API should not run")),
    ):
        result = await search_academic(
            "metal surface defect detection",
            search_mode="redirect",
        )

    assert result["search_mode"] == "redirect"
    assert result["papers"] == []
    assert result["total"] == 0
    assert any(link["id"] == "google_scholar" for link in result["external_links"])


def test_merges_doi_record_with_title_only_web_record():
    papers = _merge_academic_papers(
        [
            {
                "source": "openalex",
                "paper_id": "10.1000/example",
                "title": "Metal Surface Defect Detection",
                "authors": "A. Author",
                "published_date": "2025",
                "abstract": "An abstract.",
            },
            {
                "source": "x_mol",
                "paper_id": "web-result",
                "title": "Metal Surface Defect Detection",
                "authors": "A. Author",
                "published_date": "2025",
                "url": "https://www.x-mol.com/paper/example",
            },
        ]
    )
    assert len(papers) == 1
    assert papers[0]["sources"] == ["openalex", "x_mol"]


@pytest.mark.asyncio
async def test_single_public_source_failure_does_not_block_api_results():
    api_paper = {
        "source": "openalex",
        "paper_id": "W123",
        "title": "Metal Surface Defect Detection with Transformers",
        "authors": "A. Author",
        "abstract": "Metal surface defect detection is studied.",
        "published_date": "2025",
        "venue": "CVPR",
        "cited_by_count": 5,
        "url": "https://openalex.org/W123",
    }

    with patch(
        "app.services.search_service.search_papers",
        new=AsyncMock(return_value={"papers": [api_paper]}),
    ), patch(
        "app.services.search_service._search_public_academic_source",
        new=AsyncMock(side_effect=TimeoutError("source timeout")),
    ):
        result = await search_academic(
            "金属表面缺陷检测", direction="object_detection", sources=["x_mol"]
        )

    assert result["total"] == 1
    assert result["papers"][0]["title"] == api_paper["title"]


@pytest.mark.asyncio
async def test_only_top_venues_filters_unified_results():
    papers = [
        {
            "source": "openalex",
            "paper_id": "W1",
            "title": "Object Detection with Transformers",
            "abstract": "Object detection with transformers.",
            "venue": "CVPR",
            "published_date": "2025",
            "cited_by_count": 1,
        },
        {
            "source": "openalex",
            "paper_id": "W2",
            "title": "Object Detection in Practice",
            "abstract": "Object detection in practice.",
            "venue": "Unknown Workshop",
            "published_date": "2025",
            "cited_by_count": 1,
        },
    ]
    with patch(
        "app.services.search_service.search_papers",
        new=AsyncMock(return_value={"papers": papers}),
    ):
        result = await search_academic(
            "object detection", direction="object_detection", only_top_venues=True, sources=[]
        )

    assert [paper["paper_id"] for paper in result["papers"]] == ["W1"]


@pytest.mark.asyncio
async def test_search_academic_sorts_papers_with_missing_publication_date():
    papers = [
        {
            "source": "openalex",
            "paper_id": "W1",
            "title": "Metal Surface Defect Detection",
            "abstract": "Metal surface defect detection for industrial inspection.",
            "venue": "Journal of Manufacturing Systems",
            "published_date": None,
            "cited_by_count": 10,
        }
    ]
    with patch(
        "app.services.search_service.search_papers",
        new=AsyncMock(return_value={"papers": papers}),
    ):
        result = await search_academic("金属表面缺陷检测", direction="object_detection", sources=[])

    assert result["total"] == 1
    assert result["papers"][0]["paper_id"] == "W1"


@pytest.mark.asyncio
async def test_restricted_navigation_sources_return_status_and_continue_link():
    with patch(
        "app.services.search_service.search_papers",
        new=AsyncMock(return_value={"papers": []}),
    ):
        result = await search_academic("metal surface defect detection", sources=["cnki"])

    statuses = {item["id"]: item["status"] for item in result["source_statuses"]}
    assert statuses["cnki"] == "continue_in_source"
    assert any(link["id"] == "cnki" for link in result["external_links"])
