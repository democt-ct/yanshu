"""Embedding 服务单元测试。"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.embedding_service import embed_text, embed_texts


@pytest.mark.asyncio
async def test_embed_texts_dimensions():
    texts = ["hello", "world"]
    embeddings = await embed_texts(texts)
    assert len(embeddings) == len(texts)
    for emb in embeddings:
        assert isinstance(emb, list)
        assert len(emb) == 1024
        assert all(isinstance(v, float) for v in emb)


@pytest.mark.asyncio
async def test_embed_text_consistency():
    """伪嵌入对相同文本应返回相同向量（仅当使用伪嵌入时）。

    当配置了真实 EMBEDDING_API_KEY 时，此测试跳过，因为真实 API
    返回的向量可能因浮点精度而有微小差异。
    """
    from app.config import get_settings

    settings = get_settings()
    if settings.embedding_api_key:
        pytest.skip("配置了真实 embedding API，跳过伪嵌入一致性测试")

    emb1 = await embed_text("test")
    emb2 = await embed_text("test")
    assert emb1 == emb2


@pytest.mark.asyncio
async def test_embed_empty_list():
    assert await embed_texts([]) == []


class TestDashScopeEmbedding:
    """DashScope 原生接口测试。"""

    @pytest.mark.asyncio
    async def test_dashscope_batch_returns_correct_dimension(self):
        """mock DashScope 响应，验证返回 1024 维向量。"""
        from app.services.embedding_service import (
            _embed_dashscope_batch_with_retry,
        )

        mock_client = AsyncMock()
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "output": {
                "embeddings": [
                    {"text_index": 0, "embedding": [0.1] * 1024},
                    {"text_index": 1, "embedding": [0.2] * 1024},
                ]
            }
        }
        mock_client.post = AsyncMock(return_value=mock_response)

        results = await _embed_dashscope_batch_with_retry(
            mock_client, ["text a", "text b"], "sk-fake"
        )
        assert len(results) == 2
        assert len(results[0]) == 1024
        assert results[0][0] == 0.1
        assert len(results[1]) == 1024
        assert results[1][0] == 0.2

    @pytest.mark.asyncio
    async def test_dashscope_batch_sorted_by_text_index(self):
        """DashScope 返回的嵌入应按 text_index 排序。"""
        from app.services.embedding_service import (
            _embed_dashscope_batch_with_retry,
        )

        mock_client = AsyncMock()
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "output": {
                "embeddings": [
                    {"text_index": 2, "embedding": [0.3] * 1024},
                    {"text_index": 0, "embedding": [0.1] * 1024},
                    {"text_index": 1, "embedding": [0.2] * 1024},
                ]
            }
        }
        mock_client.post = AsyncMock(return_value=mock_response)

        results = await _embed_dashscope_batch_with_retry(
            mock_client, ["a", "b", "c"], "sk-fake"
        )
        assert len(results) == 3
        assert results[0][0] == 0.1
        assert results[1][0] == 0.2
        assert results[2][0] == 0.3

    @pytest.mark.asyncio
    async def test_dashscope_retry_on_429(self):
        """DashScope 429 时重试，最终成功。"""
        from app.services.embedding_service import (
            _embed_dashscope_batch_with_retry,
        )

        mock_client = AsyncMock()
        mock_error = MagicMock()
        mock_error.status_code = 429
        mock_success = MagicMock()
        mock_success.status_code = 200
        mock_success.json.return_value = {
            "output": {
                "embeddings": [{"text_index": 0, "embedding": [0.5] * 1024}]
            }
        }
        mock_client.post = AsyncMock(side_effect=[mock_error, mock_success])

        with patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
            results = await _embed_dashscope_batch_with_retry(
                mock_client, ["text"], "sk-fake"
            )
        assert len(results) == 1
        assert results[0][0] == 0.5
        assert mock_sleep.call_count == 1

    @pytest.mark.asyncio
    async def test_dashscope_provider_dispatch(self):
        """EMBEDDING_PROVIDER=dashscope 时走 DashScope 路径。"""
        from app.services.embedding_service import _embed_texts_uncached

        with patch("app.services.embedding_service.settings") as mock_settings:
            mock_settings.embedding_provider = "dashscope"
            mock_settings.embedding_model = "text-embedding-v4"
            mock_settings.embedding_dimension = 1024
            mock_settings.embedding_base_url = None
            mock_settings.embedding_api_key = "sk-fake"
            mock_settings.llm_api_key = ""
            mock_settings.embedding_dashscope_batch_max = 25

            mock_client = AsyncMock()
            mock_response = MagicMock()
            mock_response.status_code = 200
            mock_response.json.return_value = {
                "output": {
                    "embeddings": [
                        {"text_index": 0, "embedding": [0.7] * 1024},
                        {"text_index": 1, "embedding": [0.8] * 1024},
                    ]
                }
            }
            mock_client.post = AsyncMock(return_value=mock_response)

            with patch(
                "app.services.embedding_service.get_async_client",
                return_value=mock_client,
            ):
                results = await _embed_texts_uncached(["hello", "world"])
        assert len(results) == 2
        assert len(results[0]) == 1024
        # 确认请求体中使用了 model 和 input.texts
        call_args = mock_client.post.call_args
        body = call_args[1]["json"]
        assert body["model"] == "text-embedding-v4"
        assert body["input"]["texts"] == ["hello", "world"]
