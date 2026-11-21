from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch

import pytest

from app.services.browser_academic_search_service import BrowserSourceOutcome
from app.services.search_service import (
    _merge_academic_papers,
    academic_from_year,
    build_external_academic_links,
    chinese_search_text,
    cjk_relevance_score,
    search_academic,
)


def test_external_academic_links_include_requested_sources():
    links = build_external_academic_links("metal surface defect detection")
    assert [link["id"] for link in links[:3]] == ["ruanmao", "yanweb", "openalex"]
    assert links[-1]["id"] == "crossref"
    link_ids = {link["id"] for link in links}
    assert {"crossref", "ruanmao", "yanweb", "x_mol", "cnki", "wanfang"} <= link_ids
    assert "arxiv" not in link_ids
    links_by_id = {link["id"]: link for link in links}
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
        "app.services.search_service.translate_query_to_english",
        new=AsyncMock(return_value=["metal surface defect detection"]),
    ), patch(
        "app.services.search_service.search_papers",
        new=AsyncMock(return_value={"papers": [api_paper]}),
    ), patch(
        "app.services.search_service.browser_source_ready",
        return_value=False,
    ), patch(
        "app.services.search_service._search_public_academic_source",
        new=AsyncMock(side_effect=TimeoutError("source timeout")),
    ):
        result = await search_academic(
            "金属表面缺陷检测",
            direction="object_detection",
            sources=["x_mol"],
            time_range="all",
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
            "object detection",
            direction="object_detection",
            only_top_venues=True,
            sources=[],
            time_range="all",
        )

    assert [paper["paper_id"] for paper in result["papers"]] == ["W1"]


@pytest.mark.asyncio
async def test_default_search_excludes_extended_or_q2_venues():
    papers = [
        {
            "source": "openalex",
            "paper_id": "W-top",
            "title": "Object Detection with Transformers",
            "abstract": "Object detection with transformers.",
            "venue": "CVPR",
            "published_date": "2025",
        },
        {
            "source": "openalex",
            "paper_id": "W-extended",
            "title": "Object Detection in Practice",
            "abstract": "Object detection in practice.",
            "venue": "Image and Vision Computing",
            "published_date": "2025",
        },
    ]
    with patch(
        "app.services.search_service.search_papers",
        new=AsyncMock(return_value={"papers": papers}),
    ):
        result = await search_academic(
            "object detection", direction="object_detection", sources=[], time_range="all"
        )

    assert [paper["paper_id"] for paper in result["papers"]] == ["W-top"]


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
        # 中文题名走真实 LLM 翻译会让用例随模型可用性抖动：这里固定译法
        "app.services.search_service.translate_query_to_english",
        new=AsyncMock(return_value=["metal surface defect detection"]),
    ), patch(
        "app.services.search_service.search_papers",
        new=AsyncMock(return_value={"papers": papers}),
    ):
        result = await search_academic(
            "金属表面缺陷检测",
            direction="object_detection",
            sources=[],
            time_range="all",
            only_top_venues=False,
            browser_source=None,
        )

    assert result["total"] == 1
    assert result["papers"][0]["paper_id"] == "W1"


def test_time_range_boundaries_are_inclusive():
    assert academic_from_year("2y", current_year=2026) == 2025
    assert academic_from_year("5y", current_year=2026) == 2022
    assert academic_from_year("all", current_year=2026) is None


@pytest.mark.asyncio
async def test_default_time_range_excludes_old_and_undated_results():
    current_year = datetime.now(UTC).year
    papers = [
        {
            "source": "openalex",
            "paper_id": "W-recent",
            "title": "Metal Surface Defect Detection",
            "abstract": "Metal surface defect detection is studied.",
            "published_date": str(current_year),
            "venue": "CVPR",
        },
        {
            "source": "openalex",
            "paper_id": "W-old",
            "title": "Metal Surface Defect Detection",
            "abstract": "Metal surface defect detection is studied.",
            "published_date": str(current_year - 6),
            "venue": "CVPR",
        },
        {
            "source": "openalex",
            "paper_id": "W-undated",
            "title": "Metal Surface Defect Detection",
            "abstract": "Metal surface defect detection is studied.",
            "published_date": "",
            "venue": "CVPR",
        },
    ]
    with patch(
        "app.services.search_service.search_papers",
        new=AsyncMock(return_value={"papers": papers}),
    ):
        result = await search_academic("metal surface defect detection", sources=[])

    assert [paper["paper_id"] for paper in result["papers"]] == ["W-recent"]


@pytest.mark.asyncio
async def test_default_browser_source_merges_even_when_structured_results_sufficient():
    """新语义：X-MOL 默认活跃，与结构化来源并行，不再等结果不足才补位。"""
    api_paper = {
        "source": "openalex",
        "paper_id": "W1",
        "title": "Metal Surface Defect Detection with Transformers",
        "abstract": "Metal surface defect detection is studied.",
        "published_date": "2025",
        "venue": "CVPR",
    }
    x_mol_paper = {
        "source": "x_mol",
        "paper_id": "x-mol-1",
        "title": "Metal Surface Defect Detection with Transformers",
        "abstract": "Metal surface defect detection is studied.",
        "published_date": "2025",
        "venue": "",
        "url": "https://www.x-mol.com/paper/detail/1",
    }
    browser_search = AsyncMock(
        return_value=BrowserSourceOutcome("x_mol", "searched", [x_mol_paper])
    )
    with patch(
        "app.services.search_service.search_papers",
        new=AsyncMock(return_value={"papers": [api_paper]}),
    ), patch(
        "app.services.search_service.browser_source_ready",
        return_value=True,
    ), patch(
        "app.services.search_service.search_browser_source",
        new=browser_search,
    ):
        result = await search_academic(
            "metal surface defect detection",
            sources=["x_mol"],
            only_top_venues=False,
            limit=5,
            time_range="all",
        )

    browser_search.assert_awaited_once()
    assert result["browser_source"] == "x_mol"
    # 同题论文按合并去重语义并成一条：X-MOL 记录挂在 sources 列表里
    assert [paper["paper_id"] for paper in result["papers"]] == ["W1"]
    assert "x_mol" in (result["papers"][0].get("sources") or [])
    statuses = {item["id"]: item["status"] for item in result["source_statuses"]}
    assert statuses["x_mol"] == "searched"


@pytest.mark.asyncio
async def test_browser_source_switch_passes_selected_source():
    """换源重搜：browser_source=baidu_xueshu 时调用对应的浏览器适配器。"""
    baidu_paper = {
        "source": "baidu_xueshu",
        "paper_id": "baidu-1",
        "title": "Small Object Detection Survey",
        "abstract": "Small object detection survey content.",
        "published_date": "2025",
        "url": "https://xueshu.baidu.com/user_center/paper/show?paperid=1",
    }
    browser_search = AsyncMock(
        return_value=BrowserSourceOutcome("baidu_xueshu", "searched", [baidu_paper])
    )
    with patch(
        "app.services.search_service.search_papers",
        new=AsyncMock(return_value={"papers": []}),
    ), patch(
        "app.services.search_service.browser_source_ready",
        return_value=True,
    ), patch(
        "app.services.search_service.search_browser_source",
        new=browser_search,
    ):
        result = await search_academic(
            "small object detection",
            sources=[],
            only_top_venues=False,
            browser_source="baidu_xueshu",
            time_range="all",
        )

    browser_search.assert_awaited_once()
    called_source = browser_search.await_args.args[0]
    assert called_source == "baidu_xueshu"
    assert result["browser_source"] == "baidu_xueshu"
    assert [paper["paper_id"] for paper in result["papers"]] == ["baidu-1"]


@pytest.mark.asyncio
async def test_search_academic_excludes_structured_results_without_topic_match():
    papers = [
        {
            "source": "openalex",
            "paper_id": "W1",
            "title": "Object Detection with Transformers",
            "abstract": "A general vision benchmark.",
            "venue": "CVPR",
            "published_date": "2025",
        }
    ]
    with patch(
        "app.services.search_service.search_papers",
        new=AsyncMock(return_value={"papers": papers}),
    ):
        result = await search_academic("metal surface defect detection", sources=[])

    assert result["papers"] == []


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


@pytest.mark.asyncio
async def test_chinese_query_goes_to_browser_source_in_original_wording():
    """中文请求：中文库用原话直查，中文结果不被英文术语组过滤掉。"""
    english_paper = {
        "source": "openalex",
        "paper_id": "W-psc",
        "title": "Stability of Perovskite Solar Cells",
        "abstract": "Perovskite solar cell stability is studied.",
        "published_date": "2025",
        "venue": "Nature Energy",
    }
    chinese_paper = {
        "source": "x_mol",
        "paper_id": "cn-psc",
        "title": "钙钛矿太阳能电池的稳定性研究",
        "abstract": "本文研究钙钛矿太阳能电池的长期稳定性。",
        "published_date": "2025",
        "url": "https://doi.org/10.1000/cn-psc",
    }
    browser_search = AsyncMock(
        return_value=BrowserSourceOutcome("x_mol", "searched", [chinese_paper])
    )
    with patch(
        "app.services.search_service.translate_query_to_english",
        new=AsyncMock(return_value=["perovskite solar cell stability"]),
    ), patch(
        "app.services.search_service.search_papers",
        new=AsyncMock(return_value={"papers": [english_paper]}),
    ), patch(
        "app.services.search_service.browser_source_ready",
        return_value=True,
    ), patch(
        "app.services.search_service.search_browser_source",
        new=browser_search,
    ):
        result = await search_academic(
            "钙钛矿太阳能电池的稳定性",
            sources=[],
            only_top_venues=False,
            limit=5,
            time_range="all",
        )

    # 浏览器来源拿到的是中文原话（不是翻译后的英文检索式）
    assert browser_search.await_args.args[1] == "钙钛矿太阳能电池的稳定性"
    assert result["browser_query"] == "钙钛矿太阳能电池的稳定性"
    paper_ids = [paper["paper_id"] for paper in result["papers"]]
    assert "cn-psc" in paper_ids
    assert "W-psc" in paper_ids


@pytest.mark.asyncio
async def test_english_query_still_uses_translated_browser_query():
    browser_search = AsyncMock(
        return_value=BrowserSourceOutcome("x_mol", "searched", [])
    )
    with patch(
        "app.services.search_service.search_papers",
        new=AsyncMock(return_value={"papers": []}),
    ), patch(
        "app.services.search_service.browser_source_ready",
        return_value=True,
    ), patch(
        "app.services.search_service.search_browser_source",
        new=browser_search,
    ):
        await search_academic(
            "metal surface defect detection",
            sources=[],
            only_top_venues=False,
            time_range="all",
        )

    assert browser_search.await_args.args[1] == "metal surface defect detection"


def test_cjk_relevance_score_matches_chinese_title():
    paper = {"title": "钙钛矿太阳能电池的稳定性研究", "abstract": ""}
    assert cjk_relevance_score(paper, "钙钛矿太阳能电池的稳定性") >= 20
    assert cjk_relevance_score({"title": "Object detection survey"}, "钙钛矿太阳能电池") == 0


def test_chinese_search_text_only_for_chinese_queries():
    assert chinese_search_text("钙钛矿太阳能电池的稳定性") == "钙钛矿太阳能电池的稳定性"
    assert chinese_search_text("钙钛矿") == "钙钛矿"
    assert chinese_search_text("metal surface defect detection") == ""
    # 中英混排但英文占多：仍走翻译后的检索式
    assert chinese_search_text("YOLOv8 的改进") == ""
