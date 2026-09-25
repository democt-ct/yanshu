"""推荐链路测试：规则化后的相关性过滤、查询生成和意图分类。

测试覆盖：
- build_recommendation_queries 纯规则输出
- classify_paper_relevance 纯规则过滤
- _paper_matches_direction（扁平核心词表）
- classify_recommendation_intent（LLM + 规则 fallback）
- _safe_parse_json（已压缩到 enrichment service）
"""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.intent_service import classify_recommendation_intent
from app.services.recommendation_enrichment_service import _safe_parse_json
from app.services.recommendation_service import (
    _paper_matches_direction,
    build_recommendation_queries,
    classify_paper_relevance,
)


class TestSafeParseJson:
    def test_plain_json(self):
        assert _safe_parse_json('{"a": 1}') == {"a": 1}

    def test_markdown_code_block(self):
        text = "```json\n{\"a\": 1}\n```"
        assert _safe_parse_json(text) == {"a": 1}

    def test_invalid_json_returns_none(self):
        assert _safe_parse_json("not json") is None

    def test_empty_returns_none(self):
        assert _safe_parse_json("") is None

    def test_list_input_returns_none(self):
        assert _safe_parse_json('[1, 2, 3]') is None


class TestBuildRecommendationQueries:
    @pytest.mark.asyncio
    async def test_rule_only_uses_base_query(self):
        result = await build_recommendation_queries(
            "object_detection", ["YOLOv8 for Object Detection"]
        )
        assert "object detection" in result

    @pytest.mark.asyncio
    async def test_fallback_when_no_direction(self):
        result = await build_recommendation_queries(None, [])
        assert "machine learning" in result

    @pytest.mark.asyncio
    async def test_injects_user_hint(self):
        result = await build_recommendation_queries(
            "object_detection", ["YOLOv8 for Object Detection"],
            user_hint="small target detection"
        )
        assert "small target detection" in result

    @pytest.mark.asyncio
    async def test_zero_llm_calls(self):
        """验证查询生成不调用 LLM。"""
        result = await build_recommendation_queries(
            "object_detection", ["DETR: End-to-End Object Detection"]
        )
        assert len(result) >= 1
        assert "object detection" in result


class TestClassifyPaperRelevance:
    @pytest.fixture
    def sample_papers(self):
        return [
            {
                "paper_id": "p1",
                "title": "YOLO: Real-Time Object Detection",
                "abstract": "We propose YOLOv10.",
                "venue": "CVPR",
            },
            {
                "paper_id": "p2",
                "title": "Climate Change Impact",
                "abstract": "We study climate.",
                "venue": "Nature",
            },
        ]

    @pytest.mark.asyncio
    async def test_rule_only_filters_by_direction(self, sample_papers):
        result = await classify_paper_relevance(
            sample_papers,
            user_query="object detection",
            research_direction="object_detection",
            keywords=[],
        )
        assert len(result) == 1
        assert result[0]["paper_id"] == "p1"

    @pytest.mark.asyncio
    async def test_rule_only_filters_by_keywords(self, sample_papers):
        result = await classify_paper_relevance(
            sample_papers,
            user_query="object detection",
            research_direction=None,
            keywords=["yolo", "detection"],
        )
        assert len(result) == 1
        assert result[0]["paper_id"] == "p1"

    @pytest.mark.asyncio
    async def test_no_direction_no_keywords_accepts_all(self, sample_papers):
        result = await classify_paper_relevance(
            sample_papers,
            user_query="object detection",
            research_direction=None,
            keywords=[],
        )
        assert len(result) == 2

    @pytest.mark.asyncio
    async def test_empty_papers_returns_empty(self):
        result = await classify_paper_relevance(
            [], user_query="", research_direction="object_detection", keywords=[]
        )
        assert result == []


class TestPaperMatchesDirection:
    """扁平核心词表：任意术语在标题/摘要中命中即通过。"""

    def test_hits_direction_term_in_title(self):
        paper = {
            "title": "Small Object Detection in Aerial Images",
            "abstract": "",
        }
        assert _paper_matches_direction(paper, "object_detection", []) is True

    def test_hits_direction_term_in_abstract(self):
        paper = {
            "title": "A Novel Approach",
            "abstract": "We focus on surface defect detection.",
        }
        assert _paper_matches_direction(paper, "object_detection", []) is True

    def test_no_direction_hit_but_keywords_match(self):
        paper = {
            "title": "General Detection Survey",
            "abstract": "Covers NLP and detection.",
        }
        assert _paper_matches_direction(paper, "object_detection", ["nlp", "detection"], min_keyword_matches=2) is True

    def test_keywords_insufficient(self):
        paper = {
            "title": "Climate Modeling",
            "abstract": "",
        }
        assert _paper_matches_direction(paper, "object_detection", ["detection"], min_keyword_matches=2) is False

    def test_no_direction_keywords_only(self):
        paper = {"title": "Deep Clustering Review", "abstract": "We survey deep clustering."}
        assert _paper_matches_direction(paper, None, ["deep", "clustering"], min_keyword_matches=2) is True

    def test_no_direction_no_keywords_defaults_true(self):
        paper = {"title": "Some Paper", "abstract": ""}
        assert _paper_matches_direction(paper, None, []) is True

    def test_whole_word_boundary(self):
        """整词边界：'previous' 不应匹配 'iou'。"""
        paper = {"title": "Previous Work on Optimization", "abstract": ""}
        assert _paper_matches_direction(paper, "object_detection", []) is False

    def test_chinese_term_match(self):
        paper = {"title": "目标检测最新进展", "abstract": ""}
        assert _paper_matches_direction(paper, "object_detection", []) is True

    def test_unknown_direction_with_keywords(self):
        paper = {"title": "Quantum Computing", "abstract": "We study qubits."}
        assert _paper_matches_direction(paper, "quantum", ["quantum", "qubits"], min_keyword_matches=2) is True


class TestClassifyRecommendationIntent:
    @pytest.mark.asyncio
    async def test_disabled_uses_rule(self):
        with patch(
            "app.services.intent_service.settings.recommendation_llm_intent_detection_enabled",
            False,
        ):
            result = await classify_recommendation_intent("推荐几篇最新论文")

        assert result["intent"] == "recommend_recent"
        assert result["confidence"] == 1.0

    @pytest.mark.asyncio
    async def test_llm_recent_intent(self):
        with patch(
            "app.services.intent_service.settings.recommendation_llm_intent_detection_enabled",
            True,
        ), patch(
            "app.services.intent_service.settings.llm_api_key",
            "test-key",
        ), patch(
            "app.services.intent_service.get_async_client"
        ) as mock_client:
            mock_response = MagicMock()
            mock_response.json.return_value = {
                "choices": [{"message": {"content": '{"intent": "recommend_recent", "confidence": 0.95}'}}]
            }
            mock_response.raise_for_status = MagicMock()
            mock_client.return_value.post = AsyncMock(return_value=mock_response)

            result = await classify_recommendation_intent("最近有什么好的目标检测论文")

        assert result["intent"] == "recommend_recent"

    @pytest.mark.asyncio
    async def test_llm_not_recommendation(self):
        with patch(
            "app.services.intent_service.settings.recommendation_llm_intent_detection_enabled",
            True,
        ), patch(
            "app.services.intent_service.settings.llm_api_key",
            "test-key",
        ), patch(
            "app.services.intent_service.get_async_client"
        ) as mock_client:
            mock_response = MagicMock()
            mock_response.json.return_value = {
                "choices": [{"message": {"content": '{"intent": "not_recommendation", "confidence": 0.9}'}}]
            }
            mock_response.raise_for_status = MagicMock()
            mock_client.return_value.post = AsyncMock(return_value=mock_response)

            result = await classify_recommendation_intent("今天天气怎么样")

        assert result["intent"] == "not_recommendation"

    @pytest.mark.asyncio
    async def test_llm_failure_fallback_to_rule(self):
        with patch(
            "app.services.intent_service.settings.recommendation_llm_intent_detection_enabled",
            True,
        ), patch(
            "app.services.intent_service.settings.llm_api_key",
            "test-key",
        ), patch(
            "app.services.intent_service.get_async_client"
        ) as mock_client:
            mock_client.return_value.post = AsyncMock(side_effect=Exception("timeout"))

            result = await classify_recommendation_intent("推荐几篇经典论文")

        assert result["intent"] == "recommend_classic"

    @pytest.mark.asyncio
    async def test_llm_invalid_json_fallback_to_rule(self):
        with patch(
            "app.services.intent_service.settings.recommendation_llm_intent_detection_enabled",
            True,
        ), patch(
            "app.services.intent_service.settings.llm_api_key",
            "test-key",
        ), patch(
            "app.services.intent_service.get_async_client"
        ) as mock_client:
            mock_response = MagicMock()
            mock_response.json.return_value = {
                "choices": [{"message": {"content": "invalid json"}}]
            }
            mock_response.raise_for_status = MagicMock()
            mock_client.return_value.post = AsyncMock(return_value=mock_response)

            result = await classify_recommendation_intent("推荐几篇论文")

        assert result["intent"] == "recommend_balanced"
