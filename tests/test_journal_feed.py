"""核心期刊 Feed 服务测试：缓存读写、推荐合并、beat 任务。"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest


class TestJournalFeedService:
    @pytest.mark.asyncio
    async def test_get_direction_feed_reads_cache(self):
        from app.services import journal_feed_service as jfs

        cache = MagicMock()
        cache.get_json = AsyncMock(
            return_value={
                "refreshed_at": "2026-09-12T00:00:00",
                "papers": [{"paper_id": "S1", "title": "A"}, {"paper_id": "S2", "title": "B"}],
            }
        )
        with patch("app.services.cache_service.get_search_cache", return_value=cache):
            papers = await jfs.get_direction_feed("object_detection", limit=1)

        assert len(papers) == 1
        assert papers[0]["paper_id"] == "S1"

    @pytest.mark.asyncio
    async def test_get_direction_feed_empty_cache(self):
        from app.services import journal_feed_service as jfs

        cache = MagicMock()
        cache.get_json = AsyncMock(return_value=None)
        with patch("app.services.cache_service.get_search_cache", return_value=cache):
            assert await jfs.get_direction_feed("object_detection") == []


class TestRecommendationFeedMerge:
    @pytest.mark.asyncio
    async def test_feed_papers_merged_into_candidates(self):
        """期刊 Feed 置顶合并进推荐候选池。"""
        from app.services import recommendation_service as rs

        feed_paper = {
            "paper_id": "feed-1",
            "title": "Fresh Object Detection Paper",
            "abstract": "We study object detection with transformers on new benchmarks.",
            "venue": "IEEE Transactions on Pattern Analysis and Machine Intelligence",
            "published_date": "2026-09",
            "cited_by_count": 0,
        }
        mock_db = MagicMock()
        doc_result = MagicMock()
        doc_result.all.return_value = []
        bm_result = MagicMock()
        bm_result.all.return_value = []
        mock_db.execute = AsyncMock(side_effect=[doc_result, bm_result])

        async def _fake_search(query, **kwargs):
            return {"papers": []}

        with patch(
            "app.services.recommendation_service.build_recommendation_queries",
            new=AsyncMock(return_value=["object detection"]),
        ), patch(
            "app.services.recommendation_service.search_service.search_academic",
            new=AsyncMock(side_effect=_fake_search),
        ), patch(
            "app.services.journal_feed_service.get_direction_feed",
            new=AsyncMock(return_value=[feed_paper]),
        ), patch(
            "app.services.recommendation_service.classify_paper_relevance",
            new=AsyncMock(return_value=[]),
        ), patch(
            "app.services.recommendation_service.score_paper_quality",
            new=AsyncMock(
                return_value={
                    "relevance_score": 0.9,
                    "venue_score": 0.9,
                    "novelty_score": 0.5,
                    "impact_score": 0.5,
                    "recency_score": 0.9,
                    "overall_score": 0.8,
                    "tier": "CCF-A",
                }
            ),
):
            recs = await rs.get_recommended_papers(
                mock_db,
                "550e8400-e29b-41d4-a716-446655440000",
                research_direction="object_detection",
                user_hint="可以给我推荐文章吗？",
                limit=5,
                strict=True,
                prefer_recent=False,
                refresh=True,
            )

        titles = [r.title for r in recs]
        assert any("Fresh Object Detection Paper" in t for t in titles), titles
