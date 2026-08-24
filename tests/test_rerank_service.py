"""Rerank 服务单元测试（无需数据库）。"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import app.services.rerank_service
from app.services.rerank_service import rerank_chunks


def _make_chunk(content: str, chunk_id: str) -> MagicMock:
    chunk = MagicMock()
    chunk.content = content
    chunk.id = chunk_id
    return chunk


@pytest.mark.asyncio
async def test_reorders_chunks_by_relevance_score():
    c1 = _make_chunk("第一个分块", "c1")
    c2 = _make_chunk("第二个分块", "c2")
    response = MagicMock()
    response.json.return_value = {
        "results": [
            {"index": 1, "relevance_score": 0.9},
            {"index": 0, "relevance_score": 0.1},
        ]
    }
    with patch("app.services.rerank_service.get_async_client") as mock_client:
        mock_client.return_value.post = AsyncMock(return_value=response)
        out = await rerank_chunks("查询", [c1, c2], top_n=2)

    assert out == [c2, c1]


@pytest.mark.asyncio
async def test_limits_to_top_n():
    chunks = [_make_chunk(f"分块{i}", f"c{i}") for i in range(4)]
    response = MagicMock()
    response.json.return_value = {
        "results": [
            {"index": 3, "relevance_score": 1.0},
            {"index": 0, "relevance_score": 0.5},
            {"index": 1, "relevance_score": 0.4},
            {"index": 2, "relevance_score": 0.3},
        ]
    }
    with patch("app.services.rerank_service.get_async_client") as mock_client:
        mock_client.return_value.post = AsyncMock(return_value=response)
        out = await rerank_chunks("查询", chunks, top_n=2)

    assert out == [chunks[3], chunks[0]]


@pytest.mark.asyncio
async def test_falls_back_to_original_order_on_error():
    c1 = _make_chunk("分块一", "c1")
    c2 = _make_chunk("分块二", "c2")
    with patch("app.services.rerank_service.get_async_client") as mock_client:
        mock_client.return_value.post = AsyncMock(side_effect=Exception("API down"))
        out = await rerank_chunks("查询", [c1, c2], top_n=1)

    assert out == [c1]


def _capture_post(mock_client):
    response = MagicMock()
    response.json.return_value = {
        "results": [{"index": 0, "relevance_score": 0.5}]
    }
    mock_client.return_value.post = AsyncMock(return_value=response)
    return mock_client.return_value.post


def _posted_url(post) -> str:
    return post.call_args[0][0]


def _posted_auth(post) -> str:
    return post.call_args[1]["headers"]["Authorization"]


@pytest.mark.asyncio
async def test_explicit_params_take_priority():
    """显式传入的 base_url/api_key 优先于所有配置。"""
    c1 = _make_chunk("分块一", "c1")
    with patch("app.services.rerank_service.get_async_client") as mock_client:
        post = _capture_post(mock_client)
        out = await rerank_chunks(
            "查询", [c1], top_n=1, base_url="http://custom:9999/v1", api_key="rk-custom"
        )

    assert out == [c1]
    assert _posted_url(post) == "http://custom:9999/v1/rerank"
    assert _posted_auth(post) == "Bearer rk-custom"


@pytest.mark.asyncio
async def test_rerank_config_precedes_embedding_config():
    """RAG_RERANK_* 配置优先于 EMBEDDING_* 配置（embedding 切本地后精排仍走外部）。"""
    c1 = _make_chunk("分块一", "c1")
    with (
        patch("app.services.rerank_service.get_async_client") as mock_client,
        patch.object(
            app.services.rerank_service.settings,
            "rag_rerank_base_url",
            "https://api.siliconflow.cn/v1",
        ),
        patch.object(
            app.services.rerank_service.settings,
            "rag_rerank_api_key",
            "sk-rerank",
        ),
        patch.object(
            app.services.rerank_service.settings,
            "embedding_base_url",
            "http://ollama:11434/v1",
        ),
        patch.object(
            app.services.rerank_service.settings,
            "embedding_api_key",
            "ollama",
        ),
    ):
        post = _capture_post(mock_client)
        out = await rerank_chunks("查询", [c1], top_n=1)

    assert out == [c1]
    assert _posted_url(post) == "https://api.siliconflow.cn/v1/rerank"
    assert _posted_auth(post) == "Bearer sk-rerank"


@pytest.mark.asyncio
async def test_falls_back_to_embedding_config():
    """未配置 RAG_RERANK_* 时回退 EMBEDDING_* 配置（旧部署兼容）。"""
    c1 = _make_chunk("分块一", "c1")
    with (
        patch("app.services.rerank_service.get_async_client") as mock_client,
        patch.object(
            app.services.rerank_service.settings, "rag_rerank_base_url", None
        ),
        patch.object(
            app.services.rerank_service.settings, "rag_rerank_api_key", None
        ),
        patch.object(
            app.services.rerank_service.settings,
            "embedding_base_url",
            "http://embed:11434/v1",
        ),
        patch.object(
            app.services.rerank_service.settings,
            "embedding_api_key",
            "sk-embed",
        ),
    ):
        post = _capture_post(mock_client)
        out = await rerank_chunks("查询", [c1], top_n=1)

    assert out == [c1]
    assert _posted_url(post) == "http://embed:11434/v1/rerank"
    assert _posted_auth(post) == "Bearer sk-embed"
