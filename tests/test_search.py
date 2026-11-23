"""搜索服务单元测试。"""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.academic_sources import SearchApiError, _fetch_with_retry
from app.services.search_service import (
    _merge_academic_papers,
    _normalize_cache_query,
    _parse_arxiv_xml,
    _source_state,
    _timed,
    extract_search_keywords,
    search_crossref,
    search_papers,
    search_searxng,
    translate_query_to_english,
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
        # 2026-11-20：S2 只在配了真实 key 时参与聚合（占位符 key 走匿名限流池）
        "app.services.academic_sources.effective_semantic_scholar_key",
        return_value="real-test-key",
    ):
        results = await search_papers("machine learning", limit=2)

    assert results["total"] == 1
    assert results["papers"][0]["sources"] == ["openalex", "semantic_scholar"]
    assert results["papers"][0]["cited_by_count"] == 12
    cache_key = cache.set_json.await_args.args[0]
    assert "academic:v5:limit2" in cache_key


@pytest.mark.asyncio
async def test_search_papers_semantic_key_hit_and_dual_write():
    """语义缓存（PLAN 2.2）：换措辞的提问命中语义 key；抓取后两级 key 双写。"""
    cache = MagicMock()
    cache.get_json = AsyncMock(return_value=None)
    cache.set_json = AsyncMock()
    paper = {
        "source": "openalex",
        "paper_id": "10.1000/yolo",
        "title": "YOLOv8 vs YOLOv5",
        "authors": "A",
        "abstract": "Improvements.",
        "published_date": "2025",
        "url": "https://doi.org/10.1000/yolo",
    }

    # 第一次：词形 + 语义都未命中 → 抓取 → 两级 key 各写一次
    with patch("app.services.search_service.get_search_cache", return_value=cache), patch(
        "app.services.search_service.search_openalex_multi_strategy",
        new=AsyncMock(return_value=[paper]),
    ), patch(
        "app.services.search_service.search_semantic_scholar", new=AsyncMock(return_value=[])
    ), patch(
        "app.services.search_service.search_crossref", new=AsyncMock(return_value=[])
    ):
        await search_papers("yolov8 improvements", limit=2, cache_terms=["yolov8", "yolov5"])

    assert cache.set_json.await_count == 2
    written_keys = {call.args[0] for call in cache.set_json.await_args_list}
    assert len(written_keys) == 2

    # 第二次：语义 key 返回缓存 → 不触发任何来源请求
    first_write = cache.set_json.await_args_list[0]
    cache.get_json = AsyncMock(
        side_effect=lambda key: first_write.args[1] if key in written_keys else None
    )
    with patch("app.services.search_service.get_search_cache", return_value=cache), patch(
        "app.services.search_service.search_openalex_multi_strategy",
        new=AsyncMock(side_effect=AssertionError("cache miss should not fetch")),
    ):
        result = await search_papers(
            "tell me the difference between yolov8 and yolov5",
            limit=2,
            cache_terms=["yolov5", "yolov8"],  # 顺序不同，集合相同
        )

    assert result["source_statuses"][0]["id"] == "cache"


@pytest.mark.asyncio
async def test_extract_search_keywords_parses_and_caches():
    """LLM 抽词：解析行、去编号、限 3 个、进程内缓存。"""
    from app.services.search_service import _KEYWORD_EXTRACT_CACHE, extract_search_keywords

    _KEYWORD_EXTRACT_CACHE.clear()
    response = MagicMock()
    response.json.return_value = {
        "choices": [{"message": {"content": "1. YOLOv8\n2. YOLOv5\n3. object detection\n4. extra"}}]
    }
    client = MagicMock()
    client.post = AsyncMock(return_value=response)

    with patch("app.services.search_service.get_async_client", return_value=client), patch(
        "app.services.search_service.settings.llm_api_key", "test-key"
    ):
        terms = await extract_search_keywords("YOLOv8 相比 YOLOv5 有哪些改进？")

    assert terms == ["yolov8", "yolov5", "object detection"]
    assert client.post.await_count == 1
    # 第二次走进程缓存，不再调 LLM
    with patch("app.services.search_service.get_async_client", return_value=client), patch(
        "app.services.search_service.settings.llm_api_key", "test-key"
    ):
        again = await extract_search_keywords("YOLOv8 相比 YOLOv5 有哪些改进？")
    assert again == terms
    assert client.post.await_count == 1
    _KEYWORD_EXTRACT_CACHE.clear()


@pytest.mark.asyncio
async def test_extract_search_keywords_no_key_returns_none():
    from app.services.search_service import _KEYWORD_EXTRACT_CACHE, extract_search_keywords

    _KEYWORD_EXTRACT_CACHE.clear()
    with patch("app.services.search_service.settings.llm_api_key", ""):
        assert await extract_search_keywords("随便什么问题") is None
    _KEYWORD_EXTRACT_CACHE.clear()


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
                "title": ["<scp>RAG</scp>  &amp;  Verification"],
                "author": [{"given": "Ada", "family": "Lovelace"}],
                "published": {"date-parts": [[2025, 1, 1]]},
                "container-title": ["Journal &amp; Letters"],
                "abstract": "<jats:p>Verified &amp; cleaned.</jats:p>",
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
    # JATS/HTML 标签与实体必须清掉，标题不能带断行标签串
    assert papers[0]["title"] == "RAG & Verification"
    assert papers[0]["venue"] == "Journal & Letters"
    assert papers[0]["abstract"] == "Verified & cleaned."


@pytest.mark.asyncio
async def test_search_papers_backfills_missing_abstract_from_crossref():
    """缺摘要的 OpenAlex 记录按 DOI 批量查 Crossref 回填（批次6）。"""
    cache = MagicMock()
    cache.get_json = AsyncMock(return_value=None)
    cache.set_json = AsyncMock()
    paper = {
        "source": "openalex",
        "paper_id": "10.1000/gap",
        "title": "Metal Surface Defect Detection with Transformers",
        "authors": "A",
        "abstract": "",
        "published_date": "2025",
        "url": "https://doi.org/10.1000/gap",
    }
    crossref_response = MagicMock()
    crossref_response.raise_for_status.return_value = None
    crossref_response.json.return_value = {
        "message": {
            "items": [
                {
                    "DOI": "10.1000/gap",
                    "abstract": "<jats:p>Backfilled &amp; clean.</jats:p>",
                }
            ]
        }
    }
    client = MagicMock()
    client.get = AsyncMock(return_value=crossref_response)

    with patch("app.services.search_service.get_search_cache", return_value=cache), patch(
        "app.services.search_service.get_async_client", return_value=client
    ), patch(
        "app.services.search_service.build_academic_queries",
        new=AsyncMock(return_value=["metal surface defect detection"]),
    ), patch(
        "app.services.search_service.search_openalex_multi_strategy",
        new=AsyncMock(return_value=[paper]),
    ), patch(
        "app.services.search_service.search_semantic_scholar", new=AsyncMock(return_value=[])
    ), patch(
        "app.services.search_service.search_crossref", new=AsyncMock(return_value=[])
    ):
        results = await search_papers("metal surface defect detection", limit=3)

    assert results["papers"][0]["abstract"] == "Backfilled & clean."
    params = client.get.await_args.kwargs["params"]
    assert params["filter"] == "doi:10.1000/gap"
    assert "abstract" in params["select"]


@pytest.mark.asyncio
async def test_search_papers_backfills_missing_abstract_from_openalex():
    """Crossref 无摘要时再按 DOI 查 OpenAlex 的 inverted index（批次6）。"""
    cache = MagicMock()
    cache.get_json = AsyncMock(return_value=None)
    cache.set_json = AsyncMock()
    paper = {
        "source": "crossref",
        "paper_id": "10.1000/oa-gap",
        "title": "Metal Surface Defect Detection Benchmark",
        "authors": "A",
        "abstract": "",
        "published_date": "2025",
        "url": "https://doi.org/10.1000/oa-gap",
    }
    crossref_response = MagicMock()
    crossref_response.raise_for_status.return_value = None
    crossref_response.json.return_value = {
        "message": {"items": [{"DOI": "10.1000/oa-gap", "abstract": ""}]}
    }
    openalex_response = MagicMock()
    openalex_response.raise_for_status.return_value = None
    openalex_response.json.return_value = {
        "results": [
            {
                "doi": "https://doi.org/10.1000/oa-gap",
                "abstract_inverted_index": {
                    "Metal": [0],
                    "surface": [1],
                    "defect": [2],
                    "detection": [3],
                },
            }
        ]
    }
    client = MagicMock()
    client.get = AsyncMock(side_effect=[crossref_response, openalex_response])

    with patch("app.services.search_service.get_search_cache", return_value=cache), patch(
        "app.services.search_service.get_async_client", return_value=client
    ), patch(
        "app.services.search_service.build_academic_queries",
        new=AsyncMock(return_value=["metal surface defect detection"]),
    ), patch(
        "app.services.search_service.search_openalex_multi_strategy",
        new=AsyncMock(return_value=[paper]),
    ), patch(
        "app.services.search_service.search_semantic_scholar", new=AsyncMock(return_value=[])
    ), patch(
        "app.services.search_service.search_crossref", new=AsyncMock(return_value=[])
    ):
        results = await search_papers("metal surface defect detection", limit=3)

    assert results["papers"][0]["abstract"] == "Metal surface defect detection"
    second_params = client.get.await_args_list[1].kwargs["params"]
    assert second_params["filter"] == "doi:10.1000/oa-gap"


@pytest.mark.asyncio
async def test_huge_retry_after_fails_fast(monkeypatch):
    """上游返回几小时的 Retry-After 时必须立即放弃，不能睡到请求超时。"""
    response = MagicMock()
    response.status_code = 429
    response.headers = {"retry-after": "34681"}
    response.request = MagicMock()
    client = MagicMock()
    client.get = AsyncMock(return_value=response)

    sleeps: list[float] = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr("app.services.academic_sources.asyncio.sleep", fake_sleep)
    with pytest.raises(SearchApiError):
        await _fetch_with_retry(
            client, "https://api.openalex.org/works", source="OpenAlex"
        )
    # 只允许来源节流的小间隔，不能出现 34681s 的长睡眠
    assert all(seconds < 0.1 for seconds in sleeps)


@pytest.mark.asyncio
async def test_llm_helpers_tolerate_missing_content():
    """推理模型可能只返回 reasoning（content 缺失），检索辅助函数应回退而非抛 KeyError。"""
    response = MagicMock()
    response.raise_for_status.return_value = None
    response.json.return_value = {
        "choices": [{"message": {"reasoning_content": "thinking only"}}]
    }
    client = MagicMock()
    client.post = AsyncMock(return_value=response)

    with patch(
        "app.services.search_service.get_async_client", return_value=client
    ), patch(
        "app.services.search_service.settings.llm_api_key", "test-key"
    ):
        assert await extract_search_keywords("金属表面缺陷检测缓存测试") is None
        assert await translate_query_to_english("金属表面缺陷检测翻译测试") is None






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


class TestNormalizeCacheQuery:
    """缓存 key 归一化：只做词形层收敛，语义归一交给 build_academic_queries。"""

    def test_same_topic_shares_model_tokens_but_keeps_chinese_blocks(self):
        """英文型号词碰撞；中文块整块保留，两种措辞仍不碰撞。"""
        a = _normalize_cache_query("YOLOv8 相比 YOLOv5 有哪些改进？")
        b = _normalize_cache_query("讲讲 YOLOv8 和 YOLOv5 的区别")
        # 词形层该做的：型号词小写保留、提问套话（相比/讲讲/和）丢弃
        for key in (a, b):
            assert "yolov8" in key
            assert "yolov5" in key
        assert "相比" not in a
        assert "讲讲" not in b
        # 语义层不该做的：宁可漏命中，也不能把"改进"和"区别"错配成同一份缓存
        assert a != b

    def test_chinese_block_kept_whole(self):
        """中文块不做内部切分，避免碎片 key。"""
        assert _normalize_cache_query("小目标检测有哪些方法") == "小目标检测有哪些方法"

    def test_different_topics_differ(self):
        a = _normalize_cache_query("YOLOv8 相比 YOLOv5 有哪些改进？")
        b = _normalize_cache_query("metal surface defect detection")
        assert a != b

    def test_chinese_query_is_not_empty(self):
        out = _normalize_cache_query("小目标检测有哪些方法")
        assert out
        assert "小目标" in out

    def test_empty_query_returns_empty(self):
        assert _normalize_cache_query("") == ""

    def test_all_stopwords_falls_back_to_normalized_text(self):
        """全是停用词时回退原文（宁可缓存不命中也不能错配结果）。"""
        out = _normalize_cache_query("the and of")
        assert out == "the and of"


class TestSourceTiming:
    """源级耗时：时间线上要能看出慢的是哪个源（PLAN 阶段 1.3）。"""

    def test_source_state_carries_elapsed_ms(self):
        assert _source_state("openalex", status="failed", elapsed_ms=4321)["elapsed_ms"] == 4321
        # 未参与本次检索的来源用 None，前端显示"—"而不是 0ms
        assert _source_state("cnki", status="continue_in_source")["elapsed_ms"] is None

    async def test_timed_records_elapsed_and_returns_result(self):
        sink: dict[str, int] = {}
        value = await _timed(asyncio.sleep(0.01, result=7), sink, "dblp")

        assert value == 7
        assert sink["dblp"] >= 9

    async def test_timed_records_elapsed_even_on_error(self):
        sink: dict[str, int] = {}
        with pytest.raises(RuntimeError):
            await _timed(_boom(), sink, "semantic_scholar")

        assert sink["semantic_scholar"] >= 0


async def _boom():
    raise RuntimeError("429")


# ---------------------------------------------------------------------------
# 引用格式导出（F1）：搜索结果卡片带 BibTeX / GB/T 7714 下拉
# ---------------------------------------------------------------------------


class TestSearchCitationButtons:
    def test_htmx_results_have_citation_dropdown(self):
        """结果卡片渲染"引用"下拉，内含两种格式的预览与复制数据。"""
        from uuid import UUID

        from fastapi.testclient import TestClient

        from app.dependencies import get_current_user
        from app.main import app
        from app.models.user import User
        from app.services.citation_export_service import annotate_citations

        user = MagicMock(spec=User)
        user.id = UUID("550e8400-e29b-41d4-a716-446655440010")
        user.email = "cite@example.com"
        user.role = "student"
        user.research_direction = "object_detection"

        paper = {
            "paper_id": "p1",
            "title": "LGP-DETR: An end-to-end object detection model",
            "authors": "Zhang San, Li Si",
            "year": 2025,
            "venue": "Measurement",
            "doi": "10.1/x",
            "url": "https://example.com/p",
            "abstract": "摘要",
            "source": "openalex",
            "published_date": "2025-01-01",
            "cited_by_count": 3,
            # 分区补全后的字段（路由层 annotate_paper_rankings 写入）
            "cas_zone": 1,
            "journal_top": True,
            "jcr_quartile": "Q1",
            "impact_factor": 9.1,
        }
        annotate_citations([paper])  # 与真实路由行为一致：卡片数据带引用字段
        result = {"papers": [paper], "total": 1, "time_range": "all"}

        async def _mock_user():
            return user

        app.dependency_overrides[get_current_user] = _mock_user
        try:
            with patch(
                "app.routers.search._academic_results", new=AsyncMock(return_value=result)
            ), patch(
                "app.routers.search._bookmarked_ids", new=AsyncMock(return_value=set())
            ), TestClient(app) as client:
                resp = client.get("/search/htmx?q=test&limit=5")
        finally:
            app.dependency_overrides.clear()

        assert resp.status_code == 200
        assert "引用" in resp.text
        assert "@article" in resp.text and "Measurement" in resp.text
        assert "[J]." in resp.text
        assert "data-cite-bibtex=" in resp.text
        # 期刊分区/IF 徽章（按刊名查本地分区表后展示）
        assert "中科院1区" in resp.text
        assert "Q1" in resp.text
        assert "IF 9.1" in resp.text
        # 复制脚本只绑一次（htmx 多次换入不叠加监听器）
        assert resp.text.count("window.__citeCopyBound = true") == 1


@pytest.mark.asyncio
async def test_semantic_scholar_without_key_fails_fast_without_retry():
    """无有效 key 的 S2 匿名池：只请求一次、不为 429 白等退避（2026-11-15）。"""
    from app.services import academic_sources as ac

    response = MagicMock()
    response.status_code = 429
    response.headers = {}
    response.json.return_value = {}
    response.request = MagicMock()
    client = MagicMock()
    client.get = AsyncMock(return_value=response)

    class _Throttle:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *args):
            return False

    sleep_calls = []

    async def fake_sleep(seconds):
        sleep_calls.append(seconds)

    with (
        patch.object(ac, "get_async_client", return_value=client),
        patch.object(ac, "effective_semantic_scholar_key", return_value=None),
        patch.object(ac, "get_source_throttle", return_value=_Throttle()),
        patch("asyncio.sleep", new=fake_sleep),
        pytest.raises(ac.SearchApiError) as excinfo,
    ):
        await ac.search_semantic_scholar("pcb", limit=1)

    assert client.get.await_count == 1
    assert sleep_calls == []
    assert excinfo.value.is_rate_limit is True


# ---------------------------------------------------------------------------
# 结构化 + 绑定登录态外部来源统一呈现（authed 标记与页面呈现）
# ---------------------------------------------------------------------------


class TestMergeAuthedFlag:
    def test_merge_keeps_authed_from_later_source(self):
        """OpenAlex 先出现、X-MOL（本人登录态）后合并：authed 不丢。"""
        openalex = {
            "source": "openalex",
            "paper_id": "w1",
            "title": "Same Paper Title Here",
            "doi": "10.1/same",
            "venue": "Nature",
            "cited_by_count": 5,
        }
        xmol = {
            "source": "x_mol",
            "paper_id": "xm1",
            "title": "Same Paper Title Here",
            "doi": "10.1/same",
            "authed": True,
        }
        merged = _merge_academic_papers([openalex, xmol])
        assert len(merged) == 1
        assert merged[0]["authed"] is True
        assert "x_mol" in merged[0]["sources"]

    def test_merge_without_authed_stays_unmarked(self):
        a = {"source": "openalex", "paper_id": "w2", "title": "Another Title", "doi": "10.1/x"}
        merged = _merge_academic_papers([a])
        assert "authed" not in merged[0]


class TestUnifiedSearchPage:
    """搜索页统一呈现：模式卡片下线、绑定状态三态、精简跳转排。"""

    def _user(self):
        from uuid import UUID

        from app.models.user import User

        user = MagicMock(spec=User)
        user.id = UUID("550e8400-e29b-41d4-a716-446655440011")
        user.email = "search@example.com"
        user.role = "student"
        user.research_direction = None
        return user

    def _client(self):
        from fastapi.testclient import TestClient

        from app.dependencies import get_current_user
        from app.main import app

        user = self._user()

        async def _mock_user():
            return user

        app.dependency_overrides[get_current_user] = _mock_user
        self.app = app
        return TestClient(app)

    def test_search_page_renders_bound_state(self):
        client = self._client()
        try:
            with patch(
                "app.routers.search.get_binding_status",
                new=AsyncMock(
                    return_value={"source": "xmol", "bound": True, "status": "active", "bound_at": None}
                ),
            ):
                resp = client.get("/search")
        finally:
            self.app.dependency_overrides.clear()

        assert resp.status_code == 200
        # 统一检索：模式单选卡片下线
        assert 'name="search_mode"' not in resp.text
        assert "检索方式" not in resp.text
        # 绑定状态可见
        assert "X-MOL 已绑定" in resp.text
        assert "检索时自动使用你的账号" in resp.text
        # 跳转排精简：知网保留、导航站与已直接检索的来源不再出现
        assert "中国知网" in resp.text
        assert "学术导航" not in resp.text
        assert ">OpenAlex</" not in resp.text

    def test_search_page_renders_unbound_state(self):
        client = self._client()
        try:
            with patch(
                "app.routers.search.get_binding_status",
                new=AsyncMock(
                    return_value={"source": "xmol", "bound": False, "status": None, "bound_at": None}
                ),
            ):
                resp = client.get("/search")
        finally:
            self.app.dependency_overrides.clear()

        assert resp.status_code == 200
        assert "X-MOL 未绑定" in resp.text
        assert "去绑定" in resp.text

    def test_search_page_survives_binding_status_failure(self):
        client = self._client()
        try:
            with patch(
                "app.routers.search.get_binding_status",
                new=AsyncMock(side_effect=RuntimeError("db down")),
            ):
                resp = client.get("/search")
        finally:
            self.app.dependency_overrides.clear()

        assert resp.status_code == 200
        assert "X-MOL 未绑定" in resp.text

    def _htmx_results(self, paper_extra: dict, source_statuses: list[dict] | None = None):
        from app.services.citation_export_service import annotate_citations

        paper = {
            "paper_id": "p9",
            "title": "Unified search rendering check paper",
            "authors": "Zhang San",
            "venue": "Measurement",
            "url": "https://example.com/p9",
            "abstract": "摘要",
            "source": "x_mol",
            "published_date": "2025-01-01",
            "cited_by_count": 1,
        }
        paper.update(paper_extra)
        annotate_citations([paper])
        other = {
            "paper_id": "p10",
            "title": "Semantic scholar only record",
            "authors": "Li Si",
            "url": "https://example.com/p10",
            "abstract": "abstract text",
            "source": "semantic_scholar",
            "published_date": "2025-02-01",
            "cited_by_count": 2,
        }
        annotate_citations([other])
        result = {
            "papers": [paper, other],
            "total": 2,
            "time_range": "2y",
            "source_statuses": source_statuses or [],
        }

        client = self._client()
        try:
            with patch(
                "app.routers.search._academic_results", new=AsyncMock(return_value=result)
            ), patch(
                "app.routers.search._bookmarked_ids", new=AsyncMock(return_value=set())
            ):
                resp = client.get("/search/htmx?q=unified")
        finally:
            self.app.dependency_overrides.clear()
        return resp

    def test_htmx_results_show_source_labels_and_authed_badge(self):
        resp = self._htmx_results({"authed": True})
        assert resp.status_code == 200
        # 来源徽章显示中文名，不再裸露原始 id
        assert ">X-MOL</span>" in resp.text
        assert ">Semantic Scholar</span>" in resp.text
        # 本人登录态检索的来源带"你的账号"标记
        assert "你的账号" in resp.text

    def test_htmx_results_show_rebind_hint_when_auth_expired(self):
        resp = self._htmx_results(
            {},
            source_statuses=[
                {"id": "x_mol", "label": "X-MOL", "status": "login_required", "auth_expired": True}
            ],
        )
        assert resp.status_code == 200
        assert "登录态已失效" in resp.text
        assert "/auth/profile" in resp.text
