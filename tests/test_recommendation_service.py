"""推荐服务单元测试."""

from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from app.config import get_settings
from app.services.recommendation_service import (
    _build_scoring_keywords,
    _build_search_queries,
    _calculate_overall_score,
    _calculate_overall_score_prefer_recent,
    _extract_keywords,
    _extract_topic_keywords,
    _extract_user_topic,
    _filter_recent_papers,
    _paper_matches_direction,
    _parse_year,
    _score_impact,
    _score_novelty,
    _score_relevance,
    _sort_papers_for_recent,
    get_paper_quality_report,
    get_recommended_papers,
    score_paper_quality,
)

settings = get_settings()


class TestExtractKeywords:
    def test_extract_basic_keywords(self):
        text = "Deep learning for object detection and segmentation"
        result = _extract_keywords(text)
        assert "deep" in result
        assert "learning" in result
        assert "object" in result
        assert "detection" in result
        assert "segmentation" in result

    def test_filters_stop_words(self):
        text = "The and for are but not you"
        result = _extract_keywords(text)
        assert result == []

    def test_empty_text(self):
        assert _extract_keywords("") == []
        assert _extract_keywords(None) == []


class TestBuildSearchQueries:
    def test_with_direction_and_titles(self):
        titles = ["YOLOv8 for Real-Time Object Detection", "DETR for End-to-End Detection"]
        queries = _build_search_queries("object_detection", titles, max_keywords=3)
        assert "object detection" in queries
        # 简化后的查询生成：一个方向基础查询 + 与标题关键词的组合查询
        assert len(queries) >= 2
        # 从标题中提取的关键词应至少包含一个
        title_keywords = {"yolo", "detr", "object", "detection", "real", "time"}
        assert any(kw in " ".join(queries).lower() for kw in title_keywords)

    def test_fallback_when_no_data(self):
        queries = _build_search_queries(None, [], max_keywords=2)
        assert queries == ["machine learning"]

    def test_user_topic_is_the_primary_query(self):
        queries = _build_search_queries(
            "object_detection",
            [],
            user_hint="推荐几篇小目标检测的最新论文",
        )
        assert queries[0] == "小目标检测"

    def test_metal_surface_defect_topic_expands_to_academic_queries(self):
        queries = _build_search_queries(
            "object_detection",
            [],
            user_hint="帮我推荐一下当前的金属表面缺陷检测的文章",
            max_keywords=5,
        )

        assert queries[:3] == [
            "metal surface defect detection",
            "industrial surface defect detection",
            "steel surface defect detection",
        ]


class TestUserTopicExtraction:
    def test_removes_recommendation_filler(self):
        assert _extract_user_topic("推荐几篇小目标检测的最新论文") == "小目标检测"

    def test_topic_keywords_exclude_request_words(self):
        keywords = _extract_topic_keywords("recommend papers about medical image segmentation")
        assert "recommend" not in keywords
        assert "papers" not in keywords
        assert "medical" in keywords

    def test_metal_surface_defect_keywords_prefer_searchable_terms(self):
        keywords = _extract_topic_keywords("帮我推荐一下当前的金属表面缺陷检测的文章")

        assert keywords[:4] == ["metal", "surface", "defect", "detection"]
        assert "当前" not in keywords


class TestScoreImpact:
    def test_high_citations(self):
        assert _score_impact(1500) == 1.0

    def test_medium_citations(self):
        assert _score_impact(100) == 0.7

    def test_low_citations(self):
        assert _score_impact(0) == 0.3

    def test_none_citations(self):
        assert _score_impact(None) == 0.3


class TestScoreNovelty:
    def test_current_year(self):
        from datetime import datetime

        year = datetime.utcnow().year
        assert _score_novelty(str(year)) == 1.0

    def test_old_year(self):
        current_year = datetime.utcnow().year
        old_year = current_year - settings.recommendation_recent_years - 5
        score = _score_novelty(str(old_year))
        expected = max(
            0.2,
            0.5 - 0.05 * (current_year - settings.recommendation_recent_years - old_year),
        )
        assert score == expected

    def test_mid_year(self):
        current_year = datetime.utcnow().year
        year = current_year - 2
        score = _score_novelty(str(year))
        assert 0.5 < score < 1.0

    def test_none_date(self):
        assert _score_novelty(None) == 0.5


class TestScoreRelevance:
    def test_with_matching_keywords(self):
        paper = {
            "title": "Deep Learning for Object Detection",
            "abstract": "We propose a new method",
        }
        keywords = ["deep", "object", "detection"]
        score = _score_relevance(paper, keywords)
        assert score > 0.5

    def test_without_keywords(self):
        paper = {"title": "Some Paper", "abstract": "Abstract"}
        assert _score_relevance(paper, []) == 0.5

    def test_chinese_topic_matches_english_paper_via_query_terms(self):
        """中文主题词 + 英文检索词都要参与打分，避免英文论文被误杀。"""
        scoring_keywords = _build_scoring_keywords(
            ["小目标检测", "object detection 小目标检测", "object detection"],
            ["目标检测", "小目标检测"],
            "object_detection",
        )
        paper = {
            "title": "Small Object Detection via Feature Pyramid Networks",
            "abstract": "We study small object detection in aerial images.",
        }
        assert _score_relevance(paper, scoring_keywords) >= 0.45


class TestCalculateOverallScore:
    def test_overall_score(self):
        score = _calculate_overall_score(1.0, 0.8, 0.6, 0.7)
        expected = round(
            1.0 * settings.recommendation_venue_weight
            + 0.8 * settings.recommendation_impact_weight
            + 0.6 * settings.recommendation_novelty_weight
            + 0.7 * settings.recommendation_relevance_weight,
            3,
        )
        assert score == expected


class TestCalculateOverallScorePreferRecent:
    def test_boosts_novelty(self):
        """最新优先模式下，新颖度更高的论文应获得更高综合分。"""
        high_novelty = _calculate_overall_score_prefer_recent(1.0, 0.8, 1.0, 0.7)
        low_novelty = _calculate_overall_score_prefer_recent(1.0, 0.8, 0.2, 0.7)
        assert high_novelty > low_novelty

    def test_score_within_range(self):
        score = _calculate_overall_score_prefer_recent(1.0, 1.0, 1.0, 1.0)
        assert 0 <= score <= 1


class TestSortPapersForRecent:
    def test_sort_by_year_desc(self):
        papers = [
            {"published_date": "2021-01-01", "overall_score": 0.9},
            {"published_date": "2024-01-01", "overall_score": 0.7},
            {"published_date": "2023-01-01", "overall_score": 0.8},
        ]
        sorted_papers = _sort_papers_for_recent(papers)
        assert _parse_year(sorted_papers[0]["published_date"]) == 2024
        assert _parse_year(sorted_papers[1]["published_date"]) == 2023
        assert _parse_year(sorted_papers[2]["published_date"]) == 2021

    def test_same_year_by_score(self):
        papers = [
            {"published_date": "2023-01-01", "overall_score": 0.6},
            {"published_date": "2023-01-01", "overall_score": 0.9},
        ]
        sorted_papers = _sort_papers_for_recent(papers)
        assert sorted_papers[0]["overall_score"] == 0.9


class TestFilterRecentPapers:
    def test_keeps_recent_majority(self):
        current_year = datetime.utcnow().year
        papers = [
            {"published_date": f"{current_year}-01-01", "overall_score": 0.5},
            {"published_date": f"{current_year - 1}-01-01", "overall_score": 0.5},
            {"published_date": f"{current_year - 2}-01-01", "overall_score": 0.5},
            {"published_date": f"{current_year - 10}-01-01", "overall_score": 0.9},
        ]
        result = _filter_recent_papers(papers, recent_years=3, min_ratio=0.6, limit=5)
        years = [_parse_year(p["published_date"]) for p in result]
        assert all(y >= current_year - 3 for y in years)

    def test_fallback_when_not_enough(self):
        current_year = datetime.utcnow().year
        papers = [
            {"published_date": f"{current_year}-01-01", "overall_score": 0.5},
            {"published_date": f"{current_year - 10}-01-01", "overall_score": 0.9},
        ]
        result = _filter_recent_papers(papers, recent_years=3, min_ratio=0.6, limit=10)
        assert len(result) >= 1


class TestScorePaperQuality:
    @pytest.mark.asyncio
    async def test_score_paper_with_known_venue(self):
        mock_db = AsyncMock()
        paper = {
            "venue": "CVPR",
            "cited_by_count": 100,
            "published_date": "2023-01-01",
            "title": "Deep Learning",
            "abstract": "Abstract",
        }

        with patch(
            "app.services.recommendation_service.get_journal_tier",
            new_callable=AsyncMock,
        ) as mock_tier:
            mock_tier.return_value = "CCF-A"
            result = await score_paper_quality(mock_db, paper, keywords=["deep", "learning"])

        assert result["venue_score"] == 1.0
        assert result["impact_score"] == 0.7
        assert result["tier"] == "CCF-A"
        assert 0 <= result["overall_score"] <= 1

    @pytest.mark.asyncio
    async def test_score_paper_prefer_recent(self):
        """最新优先模式下，相同论文的新颖度应更显著影响综合分。"""
        mock_db = AsyncMock()
        paper = {
            "venue": "CVPR",
            "cited_by_count": 100,
            "published_date": "2023-01-01",
            "title": "Deep Learning",
            "abstract": "Abstract",
        }

        with patch(
            "app.services.recommendation_service.get_journal_tier",
            new_callable=AsyncMock,
        ) as mock_tier:
            mock_tier.return_value = "CCF-A"
            normal = await score_paper_quality(mock_db, paper)
            prefer_recent = await score_paper_quality(mock_db, paper, prefer_recent=True)

        assert prefer_recent["overall_score"] != normal["overall_score"]
        assert 0 <= prefer_recent["overall_score"] <= 1

    @pytest.mark.asyncio
    async def test_score_paper_with_unknown_venue(self):
        mock_db = AsyncMock()
        paper = {
            "venue": "Some Workshop",
            "cited_by_count": 0,
            "published_date": "2020-01-01",
            "title": "A Paper",
            "abstract": "Abstract",
        }

        with patch(
            "app.services.recommendation_service.get_journal_tier",
            new_callable=AsyncMock,
        ) as mock_tier:
            mock_tier.return_value = None
            result = await score_paper_quality(mock_db, paper)

        assert result["venue_score"] == 0.3
        assert result["impact_score"] == 0.3
        assert result["tier"] is None


class TestGetPaperQualityReport:
    @pytest.mark.asyncio
    async def test_quality_report(self):
        mock_db = AsyncMock()
        paper = {
            "venue": "CVPR",
            "cited_by_count": 100,
            "published_date": "2023-01-01",
            "title": "Deep Learning",
            "abstract": "Abstract",
        }

        with patch(
            "app.services.recommendation_service.get_journal_tier",
            new_callable=AsyncMock,
        ) as mock_tier:
            mock_tier.return_value = "CCF-A"
            report = await get_paper_quality_report(mock_db, paper)

        assert report["paper"] == paper
        assert report["level"] in {"优秀", "良好", "一般"}
        assert len(report["explanations"]) >= 3
        assert "CCF-A" in report["explanations"][0]


class TestPaperMatchesDirection:
    def test_strong_term_matches(self):
        paper = {
            "title": "YOLOv8: Real-Time Object Detection",
            "abstract": "We propose improvements to object detection.",
        }
        assert _paper_matches_direction(paper, "object_detection", ["yolo"]) is True

    def test_keyword_fallback_when_no_strong_term(self):
        paper = {
            "title": "Small Target Tracking",
            "abstract": "We study small target tracking using yolo and fpn.",
        }
        assert _paper_matches_direction(paper, "object_detection", ["yolo", "fpn"], min_keyword_matches=2) is True

    def test_no_fallback_when_keywords_insufficient(self):
        paper = {
            "title": "Small Target Tracking",
            "abstract": "We study small target tracking.",
        }
        assert _paper_matches_direction(paper, "object_detection", ["yolo"], min_keyword_matches=2) is False

    def test_title_only_term_not_counted_in_abstract(self):
        paper = {
            "title": "Some General Survey",
            "abstract": "Related work includes yolo and detr.",
        }
        assert _paper_matches_direction(paper, "object_detection", []) is False

    def test_no_direction_with_keywords(self):
        paper = {
            "title": "Neural Clustering Survey",
            "abstract": "Deep clustering methods are reviewed.",
        }
        assert _paper_matches_direction(paper, None, ["neural", "clustering"], min_keyword_matches=2) is True

    def test_no_direction_without_enough_keywords(self):
        paper = {
            "title": "Neural Networks Survey",
            "abstract": "We review methods.",
        }
        assert _paper_matches_direction(paper, None, ["neural", "clustering"], min_keyword_matches=2) is False

    def test_no_direction_no_keywords_defaults_true(self):
        paper = {
            "title": "Some Paper",
            "abstract": "Some abstract",
        }
        assert _paper_matches_direction(paper, None, []) is True

    def test_term_matches_avoids_substring_false_match(self):
        paper = {
            "title": "Dextran and previous work",
            "abstract": "",
        }
        assert _paper_matches_direction(paper, "object_detection", ["detr"]) is False

    def test_title_only_term_in_title_counts(self):
        """模型缩写出现在标题中时应视为命中方向强词。"""
        paper = {
            "title": "YOLOv8: Real-Time Object Detection",
            "abstract": "We propose improvements to object detection.",
        }
        assert _paper_matches_direction(paper, "object_detection", []) is True

    def test_strong_non_title_only_term_in_abstract_counts(self):
        """非标题专属强词出现在摘要中时同样视为命中方向。"""
        paper = {
            "title": "Some General Survey",
            "abstract": "We study small object detection in aerial images.",
        }
        assert _paper_matches_direction(paper, "object_detection", []) is True


class TestClassifyPaperRelevance:
    @pytest.mark.asyncio
    async def test_user_topic_filters_broad_direction_results(self):
        from app.services.recommendation_service import classify_paper_relevance

        papers = [
            {
                "title": "Small Object Detection with Feature Pyramids",
                "abstract": "We improve small object detection in aerial images.",
            },
            {
                "title": "Large-Scale Object Detection Benchmark",
                "abstract": "A benchmark for generic object detection.",
            },
        ]

        result = await classify_paper_relevance(
            papers,
            user_query="small object detection",
            research_direction="object_detection",
            keywords=["small", "object", "detection"],
            topic_keywords=["small", "object", "detection"],
        )

        assert [paper["title"] for paper in result] == [
            "Small Object Detection with Feature Pyramids"
        ]

    @pytest.mark.asyncio
    async def test_mixed_chinese_topic_keeps_matching_english_paper(self):
        from app.services.recommendation_service import classify_paper_relevance

        papers = [
            {
                "title": "Metal Surface Defect Detection via Deep Learning",
                "abstract": "A method for metal surface defect detection in industrial inspection.",
            },
            {
                "title": "Generic Object Detection Benchmark",
                "abstract": "A broad benchmark for object detection.",
            },
        ]

        result = await classify_paper_relevance(
            papers,
            user_query="metal surface defect detection",
            research_direction="object_detection",
            keywords=["metal", "surface", "defect", "detection"],
            topic_keywords=_extract_topic_keywords("金属表面缺陷检测"),
        )

        assert [paper["title"] for paper in result] == [
            "Metal Surface Defect Detection via Deep Learning"
        ]


class TestGetRecommendedPapers:
    """使用 mock 测试 get_recommended_papers 的过滤与阈值行为。"""

    @pytest.fixture
    def mock_db(self):
        mock_db = AsyncMock()
        mock_db.add = MagicMock()
        title_result = MagicMock()
        title_result.all.return_value = []
        bookmark_result = MagicMock()
        bookmark_result.all.return_value = []
        delete_result = MagicMock()
        mock_db.execute.side_effect = [title_result, bookmark_result, delete_result]
        return mock_db

    def _paper(self, paper_id, title, abstract="", venue="CVPR"):
        return {
            "paper_id": paper_id,
            "title": title,
            "abstract": abstract,
            "published_date": "2024-01-01",
            "venue": venue,
            "cited_by_count": 100,
            "source": "openalex",
            "url": "",
        }

    @pytest.mark.asyncio
    async def test_no_fallback_when_direction_filter_empty(self, mock_db):
        """方向过滤后无相关论文时应返回空，不回退到未过滤结果。"""
        user_id = uuid4()

        with patch(
            "app.services.recommendation_service._load_cached_recommendations",
            new_callable=AsyncMock,
            return_value=[],
        ), patch(
            "app.services.recommendation_service.search_service.search_academic",
            new_callable=AsyncMock,
            return_value={
                "papers": [
                    self._paper("p1", "Climate Change Impact", venue="Nature"),
                    self._paper("p2", "NLP Survey", venue="ACL"),
                ]
            },
        ), patch(
            "app.services.recommendation_service._filter_recent_papers",
            side_effect=lambda papers, **kwargs: papers,
        ), patch(
            "app.services.recommendation_service._random_sample_from_pool",
            side_effect=lambda pool, limit, **kwargs: pool[:limit],
        ):
            result = await get_recommended_papers(
                mock_db, user_id, research_direction="object_detection", limit=10
            )

        assert result == []

    @pytest.mark.asyncio
    async def test_empty_sources_records_sources_unavailable(self, mock_db):
        """所有外部来源失败时，统计要能说明"是来源不可用"，而不是"没有论文"。"""
        user_id = uuid4()
        stats: dict = {}

        with patch(
            "app.services.recommendation_service._load_cached_recommendations",
            new_callable=AsyncMock,
            return_value=[],
        ), patch(
            "app.services.recommendation_service.search_service.search_academic",
            new_callable=AsyncMock,
            return_value={
                "papers": [],
                "source_statuses": [
                    {"id": "openalex", "status": "failed"},
                    {"id": "crossref", "status": "failed"},
                ],
            },
        ), patch(
            "app.services.journal_feed_service.get_direction_feed",
            new_callable=AsyncMock,
            return_value=[],
        ):
            result = await get_recommended_papers(
                mock_db,
                user_id,
                research_direction="object_detection",
                limit=10,
                stats=stats,
            )

        assert result == []
        assert stats["search_results"] == 0
        assert stats["empty_reason"] == "sources_unavailable"

    @pytest.mark.asyncio
    async def test_relevance_empty_records_relevance_filter(self, mock_db):
        """有候选但全被相关性过滤时，统计要指向 relevance_filter。"""
        user_id = uuid4()
        stats: dict = {}

        with patch(
            "app.services.recommendation_service._load_cached_recommendations",
            new_callable=AsyncMock,
            return_value=[],
        ), patch(
            "app.services.recommendation_service.search_service.search_academic",
            new_callable=AsyncMock,
            return_value={
                "papers": [
                    self._paper("p1", "Climate Change Impact", venue="Nature"),
                    self._paper("p2", "NLP Survey", venue="ACL"),
                ],
                "source_statuses": [{"id": "openalex", "status": "searched"}],
            },
        ), patch(
            "app.services.journal_feed_service.get_direction_feed",
            new_callable=AsyncMock,
            return_value=[],
        ), patch(
            "app.services.recommendation_service._filter_recent_papers",
            side_effect=lambda papers, **kwargs: papers,
        ):
            result = await get_recommended_papers(
                mock_db,
                user_id,
                research_direction="object_detection",
                limit=10,
                stats=stats,
            )

        assert result == []
        assert stats["search_results"] == 2
        # Nature 保留、ACL 不在 object_detection 的顶刊顶会名单中
        assert stats["after_venue_filter"] == 1
        assert stats["after_relevance"] == 0
        assert stats["empty_reason"] == "relevance_filter"

    @pytest.mark.asyncio
    async def test_direction_filter_keeps_only_relevant(self, mock_db):
        """方向过滤应仅保留通过过滤的相关论文。"""
        user_id = uuid4()

        with patch(
            "app.services.recommendation_service._load_cached_recommendations",
            new_callable=AsyncMock,
            return_value=[],
        ), patch(
            "app.services.recommendation_service.search_service.search_academic",
            new_callable=AsyncMock,
            return_value={
                "papers": [
                    self._paper("p1", "YOLOv10: Real-Time Object Detection"),
                    self._paper("p2", "Climate Change Impact", venue="Nature"),
                ]
            },
        ), patch(
            "app.services.recommendation_service.score_paper_quality",
            new_callable=AsyncMock,
            return_value={
                "venue_score": 1.0,
                "impact_score": 0.7,
                "novelty_score": 1.0,
                "relevance_score": 0.8,
                "overall_score": 0.85,
                "tier": "CCF-A",
            },
        ), patch(
            "app.services.recommendation_service._filter_recent_papers",
            side_effect=lambda papers, **kwargs: papers,
        ), patch(
            "app.services.recommendation_service._random_sample_from_pool",
            side_effect=lambda pool, limit, **kwargs: pool[:limit],
        ):
            result = await get_recommended_papers(
                mock_db, user_id, research_direction="object_detection", limit=10
            )

        assert len(result) == 1
        assert result[0].paper_id == "p1"

    @pytest.mark.asyncio
    async def test_relevance_threshold_filters_low_scores(self):
        """用户有上传文献/关键词时，相关性低于 0.6 的论文应被剔除。"""
        user_id = uuid4()
        db = AsyncMock()
        db.add = MagicMock()

        title_result = MagicMock()
        title_result.all.return_value = [("object detection survey",)]
        bookmark_result = MagicMock()
        bookmark_result.all.return_value = []
        delete_result = MagicMock()
        db.execute.side_effect = [title_result, bookmark_result, delete_result]

        def make_scores(db_arg, paper, **kwargs):
            if paper["paper_id"] == "p1":
                return {
                    "venue_score": 1.0,
                    "impact_score": 0.7,
                    "novelty_score": 1.0,
                    "relevance_score": 0.8,
                    "overall_score": 0.85,
                    "tier": "CCF-A",
                }
            return {
                "venue_score": 1.0,
                "impact_score": 0.7,
                "novelty_score": 1.0,
                "relevance_score": 0.5,
                "overall_score": 0.6,
                "tier": "CCF-A",
            }

        with patch(
            "app.services.recommendation_service._load_cached_recommendations",
            new_callable=AsyncMock,
            return_value=[],
        ), patch(
            "app.services.recommendation_service.search_service.search_academic",
            new_callable=AsyncMock,
            return_value={
                "papers": [
                    self._paper("p1", "YOLOv10: Real-Time Object Detection"),
                    self._paper("p2", "Object Detection Survey"),
                ]
            },
        ), patch(
            "app.services.recommendation_service.score_paper_quality",
            new_callable=AsyncMock,
            side_effect=make_scores,
        ), patch(
            "app.services.recommendation_service._filter_recent_papers",
            side_effect=lambda papers, **kwargs: papers,
        ), patch(
            "app.services.recommendation_service._random_sample_from_pool",
            side_effect=lambda pool, limit, **kwargs: pool[:limit],
        ):
            result = await get_recommended_papers(
                db, user_id, research_direction="object_detection", limit=10
            )

        assert len(result) == 1
        assert result[0].paper_id == "p1"

    @pytest.mark.asyncio
    async def test_metal_surface_defect_recommendation_returns_matching_paper(self, mock_db):
        """中文工业缺陷主题应扩展检索并保留英文精确匹配论文。"""
        user_id = uuid4()

        with patch(
            "app.services.recommendation_service._load_cached_recommendations",
            new_callable=AsyncMock,
            return_value=[],
        ), patch(
            "app.services.recommendation_service.search_service.search_academic",
            new_callable=AsyncMock,
            return_value={
                "papers": [
                    self._paper(
                        "p1",
                        "Metal Surface Defect Detection via Deep Learning",
                        abstract="We study metal surface defect detection for industrial inspection.",
                    ),
                    self._paper("p2", "Generic Object Detection Benchmark"),
                ]
            },
        ), patch(
            "app.services.recommendation_service.score_paper_quality",
            new_callable=AsyncMock,
            return_value={
                "venue_score": 0.8,
                "impact_score": 0.7,
                "novelty_score": 0.9,
                "relevance_score": 0.9,
                "overall_score": 0.86,
                "tier": "CCF-B",
            },
        ), patch(
            "app.services.recommendation_service._filter_recent_papers",
            side_effect=lambda papers, **kwargs: papers,
        ):
            result = await get_recommended_papers(
                mock_db,
                user_id,
                research_direction="object_detection",
                user_hint="帮我推荐一下当前的金属表面缺陷检测的文章",
                limit=3,
                refresh=True,
            )

        assert len(result) == 1
        assert result[0].paper_id == "p1"
