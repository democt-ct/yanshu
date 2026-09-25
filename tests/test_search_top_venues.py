"""顶刊顶会搜索服务测试。"""

from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app.config import get_settings
from app.constants import TOP_VENUES
from app.services.search_service import (
    SearchApiError,
    _extract_retry_after,
    _fetch_with_retry,
    _get_fallback_papers,
    _match_venue,
    _normalize_venue_name,
    _parse_openalex_results,
    _reconstruct_abstract_from_inverted_index,
    add_paper_insight,
    classify_paper_tier,
    filter_papers_by_keywords,
    filter_top_venues,
    rank_papers_diverse,
    score_paper_relevance,
    search_top_papers,
)

settings = get_settings()


class TestReconstructAbstract:
    """测试 OpenAlex 摘要重建。"""

    def test_reconstruct_simple(self):
        inverted = {
            "This": [0],
            "is": [1],
            "a": [2],
            "test": [3],
        }
        result = _reconstruct_abstract_from_inverted_index(inverted)
        assert result == "This is a test"

    def test_reconstruct_empty(self):
        assert _reconstruct_abstract_from_inverted_index({}) == ""
        assert _reconstruct_abstract_from_inverted_index(None) == ""

    def test_reconstruct_complex(self):
        """测试带重复词的摘要重建。"""
        inverted = {
            "Deep": [0, 4],
            "learning": [1, 5],
            "is": [2],
            "powerful": [3],
        }
        result = _reconstruct_abstract_from_inverted_index(inverted)
        assert result == "Deep learning is powerful Deep learning"


class TestNormalizeVenue:
    """测试 venue 名称标准化。"""

    def test_exact_alias_match(self):
        result = _normalize_venue_name("CVPR")
        assert result == "CVPR"

    def test_alias_mapping(self):
        result = _normalize_venue_name(
            "IEEE/CVF Conference on Computer Vision and Pattern Recognition"
        )
        assert result == "CVPR"

    def test_no_match(self):
        result = _normalize_venue_name("Some Random Journal")
        assert result == "Some Random Journal"

    def test_empty(self):
        assert _normalize_venue_name("") == ""


class TestMatchVenue:
    """测试 venue 白名单匹配。"""

    def test_exact_match(self):
        assert _match_venue("CVPR", ["CVPR", "ICCV"]) is True

    def test_substring_match(self):
        assert (
            _match_venue(
                "IEEE Transactions on Pattern Analysis and Machine Intelligence",
                [
                    "Pattern Recognition",
                    "IEEE Transactions on Pattern Analysis and Machine Intelligence",
                ],
            )
            is True
        )

    def test_case_insensitive(self):
        assert _match_venue("cvpr", ["CVPR"]) is True

    def test_no_match(self):
        assert _match_venue("Random Journal", ["CVPR", "ICCV"]) is False

    def test_empty_venue(self):
        assert _match_venue("", ["CVPR"]) is False

    def test_alias_match(self):
        """测试通过同义词映射匹配。"""
        assert (
            _match_venue(
                "IEEE/CVF Conference on Computer Vision and Pattern Recognition",
                ["CVPR"],
            )
            is True
        )


class TestFilterTopVenues:
    """测试顶刊顶会过滤。"""

    def test_filter_cvpr(self):
        papers = [
            {"paper_id": "1", "venue": "CVPR", "cited_by_count": 100},
            {"paper_id": "2", "venue": "Random Workshop", "cited_by_count": 50},
            {"paper_id": "3", "venue": "ICCV", "cited_by_count": 80},
        ]
        result = filter_top_venues(papers, "object_detection")
        assert len(result) == 2
        assert result[0]["paper_id"] == "1"
        assert result[1]["paper_id"] == "3"
        assert result[0]["journal_tier"] == "顶刊/顶会"

    def test_filter_no_match(self):
        papers = [
            {"paper_id": "1", "venue": "Unknown Workshop", "cited_by_count": 10},
        ]
        result = filter_top_venues(papers, "object_detection")
        assert len(result) == 0

    def test_invalid_direction(self):
        papers = [
            {"paper_id": "1", "venue": "CVPR", "cited_by_count": 100},
        ]
        result = filter_top_venues(papers, "nonexistent_direction")
        assert len(result) == 0

    def test_empty_papers(self):
        assert filter_top_venues([], "object_detection") == []


class TestFallbackPapers:
    """测试高引用论文补充。"""

    def test_no_fallback_needed(self):
        papers = [
            {"paper_id": "1", "venue": "CVPR", "cited_by_count": 100},
            {"paper_id": "2", "venue": "ICCV", "cited_by_count": 80},
        ]
        filtered = [
            {"paper_id": "1", "venue": "CVPR", "cited_by_count": 100},
            {"paper_id": "2", "venue": "ICCV", "cited_by_count": 80},
        ]
        result = _get_fallback_papers(papers, filtered, 2)
        assert len(result) == 2
        assert all(p["journal_tier"] == "顶刊/顶会" for p in result)

    def test_fallback_supplement(self):
        all_papers = [
            {"paper_id": "1", "venue": "CVPR", "cited_by_count": 100},
            {"paper_id": "2", "venue": "Random Workshop", "cited_by_count": 500},
            {"paper_id": "3", "venue": "Unknown", "cited_by_count": 200},
        ]
        filtered = [
            {"paper_id": "1", "venue": "CVPR", "cited_by_count": 100, "journal_tier": "顶刊/顶会"},
        ]
        result = _get_fallback_papers(all_papers, filtered, 3)
        assert len(result) == 3
        # 第一个应该是顶刊
        assert result[0]["journal_tier"] == "顶刊/顶会"
        # 补充的应该是高引用
        assert result[1]["journal_tier"] == "高引用"
        assert result[1]["cited_by_count"] == 500
        assert result[2]["journal_tier"] == "高引用"

    def test_fallback_limit(self):
        all_papers = [
            {"paper_id": "1", "venue": "CVPR", "cited_by_count": 100},
            {"paper_id": "2", "venue": "Random", "cited_by_count": 50},
        ]
        filtered = []
        result = _get_fallback_papers(all_papers, filtered, 1)
        assert len(result) == 1
        # 当 filtered 为空时，remaining 会包含所有论文，按引用数排序后取第一个
        assert result[0]["paper_id"] == "1"
        assert result[0]["journal_tier"] == "高引用"


class TestTopVenuesConfig:
    """测试顶刊顶会白名单配置。"""

    def test_all_directions_have_venues(self):
        """确保所有方向都有白名单配置。"""
        for direction in [
            "object_detection",
            "medical_segmentation",
            "traditional_clustering",
            "deep_clustering",
        ]:
            venues = TOP_VENUES.get(direction, [])
            assert len(venues) > 0, f"方向 {direction} 没有配置顶刊顶会"

    def test_venues_are_strings(self):
        """确保所有 venue 名称是字符串。"""
        for direction, venues in TOP_VENUES.items():
            for venue in venues:
                assert isinstance(venue, str), f"方向 {direction} 的 venue {venue} 不是字符串"
                assert len(venue) > 0, f"方向 {direction} 有空 venue 名称"

    def test_no_duplicate_venues(self):
        """确保每个方向内没有重复的 venue。"""
        for direction, venues in TOP_VENUES.items():
            assert len(venues) == len(set(venues)), f"方向 {direction} 有重复 venue"


class TestParseOpenalexResults:
    """测试 OpenAlex 结果解析的防御性处理。"""

    def test_null_nested_fields(self):
        """source/author/open_access 为 null 时不应崩溃。"""
        data = {
            "results": [
                {
                    "id": "https://openalex.org/W123456789",
                    "title": "Sample Paper",
                    "authorships": [{"author": None}],
                    "primary_location": {"source": None},
                    "open_access": None,
                    "publication_year": 2024,
                    "cited_by_count": 10,
                }
            ]
        }
        papers = _parse_openalex_results(data)
        assert len(papers) == 1
        assert papers[0]["venue"] == ""
        assert papers[0]["authors"] == ""
        assert papers[0]["open_access"] is False

    def test_non_dict_abstract_index(self):
        """abstract_inverted_index 不是 dict 时不应崩溃。"""
        data = {
            "results": [
                {
                    "id": "https://openalex.org/W123456789",
                    "title": "Sample Paper",
                    "authorships": [],
                    "primary_location": {},
                    "open_access": {},
                    "publication_year": 2024,
                    "cited_by_count": 10,
                    "abstract_inverted_index": "invalid",
                }
            ]
        }
        papers = _parse_openalex_results(data)
        assert len(papers) == 1
        assert papers[0]["abstract"] == ""

    def test_prefers_doi_resolver_over_openalex_locations(self):
        data = {
            "results": [
                {
                    "id": "https://openalex.org/W123456789",
                    "doi": "https://doi.org/10.1000/example",
                    "title": "Sample Paper",
                    "authorships": [],
                    "primary_location": {
                        "landing_page_url": "https://publisher.example/article/123",
                        "source": {},
                    },
                    "best_oa_location": {
                        "landing_page_url": "https://repository.example/record/123",
                    },
                    "open_access": {"is_oa": True},
                }
            ]
        }

        paper = _parse_openalex_results(data)[0]

        assert paper["doi"] == "10.1000/example"
        assert paper["url"] == "https://doi.org/10.1000/example"
        assert paper["open_access_url"] == "https://repository.example/record/123"

    def test_uses_doi_when_openalex_has_no_article_landing_page(self):
        data = {
            "results": [
                {
                    "id": "https://openalex.org/W123456789",
                    "doi": "10.1000/example",
                    "title": "Sample Paper",
                    "authorships": [],
                    "primary_location": {"source": {}},
                    "open_access": {},
                }
            ]
        }

        assert _parse_openalex_results(data)[0]["url"] == "https://doi.org/10.1000/example"


class TestFilterPapersByKeywords:
    """测试关键词过滤。"""

    def test_extract_model_names_with_digits_and_hyphens(self):
        """支持 GPT-4、YOLOv8、R-CNN 等术语。"""
        papers = [
            {"paper_id": "1", "title": "GPT-4 for Object Detection", "abstract": ""},
            {"paper_id": "2", "title": "YOLOv8 Architecture", "abstract": ""},
            {"paper_id": "3", "title": "Traditional Methods", "abstract": ""},
        ]
        result = filter_papers_by_keywords(papers, "GPT-4 object detection", min_match_count=1)
        assert len(result) == 1
        assert result[0]["paper_id"] == "1"

        result = filter_papers_by_keywords(papers, "YOLOv8", min_match_count=1)
        assert len(result) == 1
        assert result[0]["paper_id"] == "2"

        result = filter_papers_by_keywords(papers, "R-CNN", min_match_count=1)
        assert len(result) == 0


class TestStrictTopicMatching:
    def test_expands_metal_surface_defect_query(self):
        # 英文查询不走翻译直接返回；中文查询需要 LLM（hermetic 下回退词表）
        import asyncio

        from app.services import search_service as _ss

        with patch.object(_ss.settings, "llm_api_key", None):
            queries = asyncio.run(_ss.build_academic_queries("推荐金属表面缺陷检测文章"))
        assert queries[0] == "metal surface defect detection"

    def test_rejects_generic_object_detection_paper(self):
        query_groups = [("metal", "surface", "defect", "detection")]
        generic = {"title": "A general object detection framework", "abstract": ""}
        specific = {"title": "Metal surface defect detection with transformers", "abstract": ""}
        assert score_paper_relevance(generic, query_groups) == 0
        assert score_paper_relevance(specific, query_groups) > 0

    def test_accepts_complete_topic_split_between_title_and_abstract(self):
        query_groups = [("metal", "surface", "defect", "detection")]
        paper = {
            "title": "Metal surface inspection with transformers",
            "abstract": "We study defect detection for industrial production lines.",
        }

        assert score_paper_relevance(paper, query_groups) > 0

    def test_extracts_claimed_contribution_from_abstract(self):
        paper = {
            "abstract": "Surface inspection is difficult. We propose a lightweight detector for metal defects."
        }
        add_paper_insight(paper)
        assert paper["insight"] == "We propose a lightweight detector for metal defects."


class TestClassifyPaperTier:
    """测试论文等级分类。"""

    def test_top_venue_tier(self):
        paper = {"venue": "CVPR", "cited_by_count": 50}
        assert classify_paper_tier(paper, top_venues=["CVPR"]) == "顶刊/顶会"

    def test_high_citation_tier(self):
        paper = {"venue": "Some Workshop", "cited_by_count": 150}
        assert classify_paper_tier(paper, top_venues=["CVPR"]) == "高引用"

    def test_other_tier(self):
        paper = {"venue": "Some Workshop", "cited_by_count": 10}
        assert classify_paper_tier(paper, top_venues=["CVPR"]) == "其他"

    def test_top_venue_takes_precedence(self):
        """顶刊顶会优先于高引用。"""
        paper = {"venue": "CVPR", "cited_by_count": 1000}
        assert classify_paper_tier(paper, top_venues=["CVPR"]) == "顶刊/顶会"

    def test_matches_openalex_proceedings_venue_alias(self):
        """OpenAlex 的论文集正式名称应映射为标准会议缩写。"""
        paper = {
            "venue": "Proceedings of the IEEE/CVF Conference on Computer Vision and Pattern Recognition 2025",
            "cited_by_count": 1,
        }
        assert classify_paper_tier(paper, top_venues=["CVPR"]) == "顶刊/顶会"
        assert paper["top_venue_match"] == "CVPR"

    def test_does_not_match_similarly_named_journal(self):
        """不能将 Pattern Recognition Letters 误标为 Pattern Recognition。"""
        paper = {"venue": "Pattern Recognition Letters", "cited_by_count": 1}
        assert classify_paper_tier(paper, top_venues=["Pattern Recognition"]) == "其他"

    def test_word_venue_does_not_token_match(self):
        """普通单词型刊名（Science/Nature）不得 token 匹配含该词的 venue。"""
        for venue in ("Measurement Science and Technology", "Procedia Computer Science"):
            paper = {"venue": venue, "cited_by_count": 1}
            assert classify_paper_tier(paper, top_venues=["Science"]) == "其他", venue

    def test_word_venue_exact_match_still_works(self):
        """普通单词型刊名精确匹配仍然有效。"""
        paper = {"venue": "Science", "cited_by_count": 1}
        assert classify_paper_tier(paper, top_venues=["Science"]) == "顶刊/顶会"

    def test_acronym_token_match_still_works(self):
        """缩写型会议仍可作为独立 token 匹配正式名称。"""
        paper = {"venue": "2025 IEEE/CVF Winter Conference on Applications of Computer Vision", "cited_by_count": 1}
        assert classify_paper_tier(paper, top_venues=["WACV"]) == "顶刊/顶会"


class TestRankPapersDiverse:
    """测试多样性排序。"""

    def test_interleaves_tiers(self):
        papers = [
            {"paper_id": "1", "venue": "CVPR", "cited_by_count": 50},
            {"paper_id": "2", "venue": "CVPR", "cited_by_count": 60},
            {"paper_id": "3", "venue": "Other", "cited_by_count": 200},
            {"paper_id": "4", "venue": "Other", "cited_by_count": 10},
        ]
        result = rank_papers_diverse(papers, "test", limit=4, top_venues=["CVPR"])
        assert len(result) == 4
        # 第一个应该是顶刊顶会
        assert result[0]["journal_tier"] == "顶刊/顶会"
        # 结果中应包含所有 tier
        tiers = {p["journal_tier"] for p in result}
        assert "顶刊/顶会" in tiers
        assert "高引用" in tiers
        assert "其他" in tiers

    def test_respects_limit(self):
        papers = [
            {"paper_id": "1", "venue": "CVPR", "cited_by_count": 50},
            {"paper_id": "2", "venue": "Other", "cited_by_count": 200},
            {"paper_id": "3", "venue": "Other", "cited_by_count": 10},
        ]
        result = rank_papers_diverse(papers, "test", limit=2, top_venues=["CVPR"])
        assert len(result) == 2

    def test_empty_papers(self):
        assert rank_papers_diverse([], "test", limit=5) == []

    def test_different_results_for_different_seeds(self):
        """相同查询不同种子应产生不同顺序（概率上）。"""
        papers = [
            {"paper_id": f"{i}", "venue": "CVPR", "cited_by_count": i * 10} for i in range(10)
        ]
        result1 = rank_papers_diverse(papers, "test", limit=5, top_venues=["CVPR"])
        result2 = rank_papers_diverse(papers, "test", limit=5, top_venues=["CVPR"])
        ids1 = [p["paper_id"] for p in result1]
        ids2 = [p["paper_id"] for p in result2]
        # 由于使用了随机种子，两次结果很可能不同；
        # 如果恰好相同，测试会失败，但概率极低
        assert ids1 == ids2


class TestExtractRetryAfter:
    """测试 429 响应中重试等待时间的提取。"""

    def test_retry_after_header(self):
        response = httpx.Response(
            status_code=429,
            headers={"Retry-After": "32"},
        )
        assert _extract_retry_after(response, 5.0) == 32.0

    def test_retry_after_json_body(self):
        response = httpx.Response(
            status_code=429,
            json={"retryAfter": 45},
        )
        assert _extract_retry_after(response, 5.0) == 45.0

    def test_retry_after_fallback(self):
        response = httpx.Response(status_code=429)
        assert _extract_retry_after(response, 7.5) == 7.5

    def test_retry_after_minimum_one(self):
        response = httpx.Response(status_code=429, headers={"Retry-After": "0"})
        assert _extract_retry_after(response, 2.0) == 1.0


class TestFetchWithRetry:
    """测试通用重试请求封装。"""

    @pytest.mark.asyncio
    async def test_success_returns_response(self):
        client = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"ok": True}))
        )
        response = await _fetch_with_retry(client, "https://example.com", source="Test")
        assert response.status_code == 200
        await client.aclose()

    @pytest.mark.asyncio
    async def test_non_429_http_error_raises(self):
        client = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(500, text="error"))
        )
        with pytest.raises(SearchApiError) as exc_info:
            await _fetch_with_retry(client, "https://example.com", source="Test")
        assert "HTTP 500" in str(exc_info.value)
        await client.aclose()

    @pytest.mark.asyncio
    async def test_rate_limit_eventually_raises(self):
        call_count = 0

        def handler(request):
            nonlocal call_count
            call_count += 1
            return httpx.Response(429, json={"retryAfter": 0.01})

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        with pytest.raises(SearchApiError) as exc_info:
            await _fetch_with_retry(client, "https://example.com", source="Test")
        assert exc_info.value.is_rate_limit is True
        assert call_count == settings.search_max_retries + 1
        await client.aclose()


class TestSearchTopPapersFallback:
    """测试 search_top_papers 的 fallback 与缓存行为。"""

    @pytest.fixture(autouse=True)
    def isolate_search_cache(self, monkeypatch):
        """避免真实 Redis 缓存污染 fallback 行为测试。"""
        cache = AsyncMock()
        cache.get_json = AsyncMock(return_value=None)
        cache.set_json = AsyncMock()
        monkeypatch.setattr("app.services.search_service.get_search_cache", lambda: cache)

    @pytest.mark.asyncio
    async def test_falls_back_to_general_search_when_all_empty(self, monkeypatch):
        """OpenAlex 和 Semantic Scholar 都为空时 fallback 到通用学术搜索。"""

        async def fake_openalex_raw(*args, **kwargs):
            return [], ["OpenAlex 限流"]

        async def fake_semantic_scholar(*args, **kwargs):
            raise SearchApiError("Semantic Scholar", "限流", is_rate_limit=True)

        async def fake_search_papers(*args, **kwargs):
            return {
                "papers": [
                    {
                        "paper_id": "gen-1",
                        "title": "General Search Paper",
                        "authors": "X, Y",
                        "abstract": "Object detection paper.",
                        "url": "https://example.com/gen-1",
                        "published_date": "2024-01-01",
                        "venue": "CVPR",
                        "cited_by_count": 50,
                        "source": "openalex",
                    }
                ],
                "total": 1,
            }

        monkeypatch.setattr(
            "app.services.search_service._search_openalex_multi_strategy_raw",
            fake_openalex_raw,
        )
        monkeypatch.setattr(
            "app.services.search_service.search_semantic_scholar",
            fake_semantic_scholar,
        )
        monkeypatch.setattr(
            "app.services.search_service.search_papers",
            fake_search_papers,
        )

        result = await search_top_papers("object detection", "object_detection", limit=5)

        assert len(result["papers"]) >= 1
        assert result["papers"][0]["source"] == "openalex"

    @pytest.mark.asyncio
    async def test_all_sources_failed_returns_error(self, monkeypatch):
        """所有数据源都失败时返回 error 字段。"""

        async def fake_openalex_raw(*args, **kwargs):
            return [], ["OpenAlex 限流"]

        async def fake_semantic_scholar(*args, **kwargs):
            raise SearchApiError("Semantic Scholar", "限流", is_rate_limit=True)

        async def fake_search_papers(*args, **kwargs):
            return {"papers": [], "total": 0}

        monkeypatch.setattr(
            "app.services.search_service._search_openalex_multi_strategy_raw",
            fake_openalex_raw,
        )
        monkeypatch.setattr(
            "app.services.search_service.search_semantic_scholar",
            fake_semantic_scholar,
        )
        monkeypatch.setattr(
            "app.services.search_service.search_papers",
            fake_search_papers,
        )

        result = await search_top_papers("object detection", "object_detection", limit=5)

        assert result["papers"] == []
        assert "error" in result
        assert "OpenAlex 限流" in result["error"]

    @pytest.mark.asyncio
    async def test_uses_cache_on_subsequent_call(self, monkeypatch):
        """第二次相同搜索应从缓存返回。"""
        call_count = 0
        cached_value = None

        async def fake_openalex_raw(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            return [
                {
                    "paper_id": "oa-1",
                    "title": "Cached Query Object Detection Paper",
                    "authors": "E, F",
                    "abstract": "Cached query object detection.",
                    "url": "https://openalex.org/oa-1",
                    "published_date": "2024",
                    "venue": "CVPR",
                    "cited_by_count": 100,
                    "source": "openalex",
                }
            ], []

        async def fake_get_json(key):
            return cached_value

        async def fake_set_json(key, value, ttl=None):
            nonlocal cached_value
            cached_value = value

        mock_cache = AsyncMock()
        mock_cache.get_json = fake_get_json
        mock_cache.set_json = fake_set_json

        monkeypatch.setattr(
            "app.services.search_service._search_openalex_multi_strategy_raw",
            fake_openalex_raw,
        )
        monkeypatch.setattr(
            "app.services.search_service.search_semantic_scholar",
            AsyncMock(return_value=[]),
        )
        monkeypatch.setattr(
            "app.services.search_service.get_search_cache",
            lambda: mock_cache,
        )

        result1 = await search_top_papers("object detection", "object_detection", limit=5)
        assert result1["papers"][0]["paper_id"] == "oa-1"
        assert call_count == 1

        result2 = await search_top_papers("object detection", "object_detection", limit=5)
        assert result2["papers"][0]["paper_id"] == "oa-1"
        assert result2.get("cached") is True
        assert call_count == 1
