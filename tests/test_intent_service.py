"""意图识别服务单元测试。"""

import pytest

from app.services.intent_service import (
    force_web_search,
    is_recent_request,
    is_recommendation_request,
    needs_knowledge_base,
)


class TestIsRecommendationRequest:
    def test_recommendation_keywords(self):
        assert is_recommendation_request("推荐几篇目标检测论文") is True
        assert is_recommendation_request("给我推荐顶刊顶会") is True
        assert is_recommendation_request("top conferences for object detection") is True

    def test_non_recommendation(self):
        assert is_recommendation_request("什么是 YOLO") is False
        assert is_recommendation_request("") is False


class TestIsRecentRequest:
    def test_recent_keywords_chinese(self):
        assert is_recent_request("推荐最新论文") is True
        assert is_recent_request("最近有什么进展") is True
        assert is_recent_request("近年目标检测热点") is True
        assert is_recent_request("前沿研究推荐") is True

    def test_recent_keywords_english(self):
        assert is_recent_request("recent papers on object detection") is True
        assert is_recent_request("latest advances in segmentation") is True
        assert is_recent_request("state-of-the-art methods") is True

    def test_not_recent(self):
        assert is_recent_request("推荐几篇论文") is False
        assert is_recent_request("介绍 Transformer") is False
        assert is_recent_request("") is False


class TestForceWebSearch:
    def test_force_web_for_paper_keywords(self):
        assert force_web_search("object detection paper") is True
        assert force_web_search("深度学习模型") is True

    def test_no_force_for_casual(self):
        assert force_web_search("你好") is False
        assert force_web_search("谢谢") is False


class TestNeedsKnowledgeBase:
    @pytest.mark.asyncio
    async def test_academic_question_needs_kb(self):
        assert await needs_knowledge_base("什么是 YOLO") is True

    @pytest.mark.asyncio
    async def test_greeting_does_not_need_kb(self):
        assert await needs_knowledge_base("你好") is False
