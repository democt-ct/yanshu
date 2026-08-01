"""搜索缓存服务测试。"""

from unittest.mock import AsyncMock, patch

import pytest
from redis.asyncio import Redis

from app.services.cache_service import SearchCache, build_qa_cache_key


class TestBuildQaCacheKey:
    """普通知识问答缓存 key 的隔离规则。"""

    def test_key_isolated_by_research_direction(self):
        a = build_qa_cache_key("object_detection", "什么是YOLO")
        b = build_qa_cache_key("medical_segmentation", "什么是YOLO")
        assert a != b

    def test_key_differs_by_web_flag(self):
        """是否联网检索会影响答案内容，key 必须隔离。"""
        plain = build_qa_cache_key("object_detection", "YOLO 最新版本")
        web = build_qa_cache_key("object_detection", "YOLO 最新版本", web=True)
        assert plain != web
        assert "plain" in plain
        assert "web" in web

    def test_key_normalizes_query_whitespace_and_case(self):
        a = build_qa_cache_key("object_detection", "  什么是 YOLO  ")
        b = build_qa_cache_key("object_detection", "什么是 yolo")
        assert a == b


class TestSearchCache:
    """测试 Redis 搜索缓存。"""

    @pytest.fixture
    def cache(self):
        """返回全新的 SearchCache 实例。"""
        return SearchCache()

    @pytest.mark.asyncio
    async def test_cache_miss_returns_none(self, cache):
        """缓存未命中时返回 None。"""
        mock_client = AsyncMock()
        mock_client.ping.return_value = True
        mock_client.get.return_value = None
        cache._client = mock_client

        result = await cache.get_json("key")
        assert result is None

    @pytest.mark.asyncio
    async def test_cache_hit_returns_parsed_json(self, cache):
        """缓存命中时返回解析后的 JSON。"""
        mock_client = AsyncMock()
        mock_client.ping.return_value = True
        mock_client.get.return_value = '{"papers": []}'
        cache._client = mock_client

        result = await cache.get_json("key")
        assert result == {"papers": []}

    @pytest.mark.asyncio
    async def test_set_json_writes_with_default_ttl(self, cache):
        """set_json 使用默认 TTL 写入缓存。"""
        mock_client = AsyncMock()
        mock_client.ping.return_value = True
        cache._client = mock_client

        with patch("app.services.cache_service.settings.search_cache_ttl_seconds", 3600):
            await cache.set_json("key", {"papers": []})

        mock_client.setex.assert_called_once_with("key", 3600, '{"papers": []}')

    @pytest.mark.asyncio
    async def test_set_json_writes_with_custom_ttl(self, cache):
        """set_json 支持自定义 TTL。"""
        mock_client = AsyncMock()
        mock_client.ping.return_value = True
        cache._client = mock_client

        await cache.set_json("key", {"papers": []}, ttl=60)

        mock_client.setex.assert_called_once_with("key", 60, '{"papers": []}')

    @pytest.mark.asyncio
    async def test_redis_connection_failure_gracefully_disabled(self, cache):
        """Redis 连接失败时自动禁用缓存，不抛异常。"""
        with patch("app.services.cache_service.Redis.from_url") as mock_from_url:
            mock_from_url.side_effect = Exception("connection failed")

            result = await cache.get_json("key")
            assert result is None
            assert cache._client is False

    @pytest.mark.asyncio
    async def test_get_json_error_returns_none(self, cache):
        """缓存读取异常时返回 None。"""
        mock_client = AsyncMock()
        mock_client.ping.return_value = True
        mock_client.get.side_effect = Exception("read failed")
        cache._client = mock_client

        result = await cache.get_json("key")
        assert result is None

    @pytest.mark.asyncio
    async def test_set_json_error_silently_ignored(self, cache):
        """缓存写入异常时不抛异常。"""
        mock_client = AsyncMock()
        mock_client.ping.return_value = True
        mock_client.setex.side_effect = Exception("write failed")
        cache._client = mock_client

        await cache.set_json("key", {"papers": []})
        mock_client.setex.assert_called_once()

    @pytest.mark.asyncio
    async def test_close_disconnects_client(self, cache):
        """close 会关闭 Redis 连接。"""
        from unittest.mock import Mock

        mock_client = Mock(spec=Redis)
        mock_client.close = AsyncMock()
        cache._client = mock_client

        await cache.close()

        mock_client.close.assert_called_once()
        assert cache._client is False
