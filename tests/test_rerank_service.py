"""Rerank 服务单元测试（无需数据库）。"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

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
