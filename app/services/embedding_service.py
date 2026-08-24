"""Embedding 服务：支持 OpenAI 兼容 API、阿里百炼 DashScope 与本地伪嵌入。"""

import asyncio
import hashlib
import logging
from typing import Any

import httpx

from app.config import get_settings
from app.services.http_client import get_async_client

logger = logging.getLogger(__name__)
settings = get_settings()


def _pseudo_embedding(text: str, dimension: int) -> list[float]:
    """生成确定性伪嵌入向量。

    当未配置 API_KEY 时使用，保证本地/Docker 可完整跑通链路。
    """
    digest = hashlib.sha256(text.encode("utf-8")).digest()
    floats = []
    for i in range(dimension):
        # 将字节映射到 [-1, 1] 区间
        value = digest[i % len(digest)] / 255.0 * 2 - 1
        floats.append(round(value, 6))
    return floats


async def _embed_dashscope_batch_with_retry(
    client: httpx.AsyncClient,
    texts: list[str],
    api_key: str,
) -> list[list[float]]:
    """DashScope 原生 TextEmbedding 批量请求，429 时指数退避重试。

    DashScope 原生接口格式：
      POST https://dashscope.aliyuncs.com/api/v1/services/embeddings/text-embedding/text-embedding
      Body: {"model": "...", "input": {"texts": [...]}, "parameters": {"text_type": "document"}}
      Response: {"output": {"embeddings": [{"text_index": 0, "embedding": [...]}, ...]}}
    """
    url = (
        settings.embedding_base_url
        or "https://dashscope.aliyuncs.com/api/v1/services/embeddings/text-embedding/text-embedding"
    )
    max_retries = 3
    base_delay = 1.0
    for attempt in range(max_retries + 1):
        response = await client.post(
            url,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json={
                "model": settings.embedding_model,
                "input": {"texts": texts},
                "parameters": {"text_type": "document"},
            },
        )
        if response.status_code >= 400:
            logger.error(
                "DashScope embedding API returned %s: %s",
                response.status_code,
                response.text[:500],
            )
        if response.status_code == 429 and attempt < max_retries:
            delay = base_delay * (2**attempt)
            logger.warning(
                "DashScope API rate limited (429), retrying in %.1fs (attempt %d/%d)",
                delay,
                attempt + 1,
                max_retries,
            )
            await asyncio.sleep(delay)
            continue
        response.raise_for_status()
        data: dict[str, Any] = response.json()
        embeddings = sorted(
            data["output"]["embeddings"], key=lambda x: x["text_index"]
        )
        return [item["embedding"] for item in embeddings]
    raise httpx.HTTPStatusError(
        "DashScope embedding API rate limited after max retries",
        request=None,
        response=None,
    )


async def _embed_openai_batch_with_retry(
    client: httpx.AsyncClient,
    texts: list[str],
    base_url: str,
    api_key: str,
) -> list[list[float]]:
    """OpenAI 兼容接口批量 embedding 请求，429 时指数退避重试。"""
    max_retries = 3
    base_delay = 1.0
    for attempt in range(max_retries + 1):
        response = await client.post(
            f"{base_url}/embeddings",
            headers={"Authorization": f"Bearer {api_key}"},
            json={
                "input": texts,
                "model": settings.embedding_model,
            },
        )
        if response.status_code >= 400:
            logger.error(
                "Embedding API returned %s: %s",
                response.status_code,
                response.text[:500],
            )
        if response.status_code == 429 and attempt < max_retries:
            delay = base_delay * (2**attempt)
            logger.warning(
                "Embedding API rate limited (429), retrying in %.1fs (attempt %d/%d)",
                delay,
                attempt + 1,
                max_retries,
            )
            await asyncio.sleep(delay)
            continue
        response.raise_for_status()
        data: dict[str, Any] = response.json()
        embeddings = sorted(data["data"], key=lambda x: x["index"])
        return [item["embedding"] for item in embeddings]
    raise httpx.HTTPStatusError(
        "Embedding API rate limited after max retries",
        request=None,
        response=None,
    )


# 简单内存缓存：key 为「模型 + 维度 + 文本 SHA256」，value 为 embedding 向量。
# 携带模型与维度，避免同一个长驻进程切换 embedding 模型后复用旧向量。
_embedding_cache: dict[str, list[float]] = {}


def _cache_key(text: str, model: str, dimension: int) -> str:
    return hashlib.sha256(
        f"{model}\x00{dimension}\x00{text}".encode()
    ).hexdigest()


async def embed_texts(texts: list[str]) -> list[list[float]]:
    """对文本列表生成嵌入向量（带内存缓存）。

    Args:
        texts: 待嵌入文本列表

    Returns:
        嵌入向量列表，顺序与输入一致
    """
    if not texts:
        return []

    model = settings.embedding_model
    dimension = settings.embedding_dimension

    # 先用缓存命中部分文本
    missing_texts: list[str] = []
    missing_keys: list[str] = []
    cache_hits: dict[str, list[float]] = {}
    for text in texts:
        key = _cache_key(text, model, dimension)
        if key in _embedding_cache:
            cache_hits[text] = _embedding_cache[key]
        else:
            missing_texts.append(text)
            missing_keys.append(key)

    if missing_texts:
        new_embeddings = await _embed_texts_uncached(missing_texts)
        for key, emb in zip(missing_keys, new_embeddings, strict=False):
            _embedding_cache[key] = emb
        for text, emb in zip(missing_texts, new_embeddings, strict=False):
            cache_hits[text] = emb

    return [cache_hits[text] for text in texts]


async def _embed_texts_uncached(texts: list[str]) -> list[list[float]]:
    """实际调用 Embedding API（无缓存）。

    根据 EMBEDDING_PROVIDER 分发到对应适配函数。
    """
    provider = settings.embedding_provider
    embedding_api_key = settings.embedding_api_key or settings.llm_api_key

    # 显式将 EMBEDDING_API_KEY 设为空字符串时，强制使用伪嵌入
    empty_key = (
        settings.embedding_api_key is not None
        and settings.embedding_api_key.strip() == ""
    )
    if empty_key:
        logger.warning(
            "EMBEDDING_API_KEY 显式为空，使用伪嵌入"
        )
        return [_pseudo_embedding(text, settings.embedding_dimension) for text in texts]

    if not embedding_api_key or not embedding_api_key.strip():
        logger.debug("API key 为空，使用伪嵌入")
        return [_pseudo_embedding(text, settings.embedding_dimension) for text in texts]

    client = get_async_client()

    # DashScope 原生接口
    if provider == "dashscope":
        batch_max = settings.embedding_dashscope_batch_max
        batches = [texts[i : i + batch_max] for i in range(0, len(texts), batch_max)]
        results = await asyncio.gather(
            *(
                _embed_dashscope_batch_with_retry(client, batch, embedding_api_key)
                for batch in batches
            )
        )
        embeddings: list[list[float]] = []
        for batch_embeddings in results:
            for embedding in batch_embeddings:
                if len(embedding) != settings.embedding_dimension:
                    raise ValueError(
                        f"DashScope embedding dimension mismatch: "
                        f"expected {settings.embedding_dimension}, got {len(embedding)}"
                    )
                embeddings.append(embedding)
        return embeddings

    # OpenAI 兼容接口（默认）
    embedding_base_url = settings.embedding_base_url or settings.llm_base_url
    batch_size = settings.embedding_batch_size
    # DashScope 的 OpenAI 兼容端点单次最多 10 条，超出会返回 400。
    # 检测到该端点时收紧批量上限，避免重新分块后未缓存批次超限报错。
    if "dashscope" in (embedding_base_url or "").lower():
        batch_size = min(batch_size, 10)
    batches = [texts[i : i + batch_size] for i in range(0, len(texts), batch_size)]
    results = await asyncio.gather(
        *(
            _embed_openai_batch_with_retry(
                client, batch, embedding_base_url, embedding_api_key
            )
            for batch in batches
        )
    )
    embeddings = []
    for batch_index, batch_embeddings in enumerate(results):
        global_offset = batch_index * batch_size
        for local_index, embedding in enumerate(batch_embeddings):
            if len(embedding) != settings.embedding_dimension:
                raise ValueError(
                    f"Embedding dimension mismatch at global index {global_offset + local_index}: "
                    f"expected {settings.embedding_dimension}, got {len(embedding)}"
                )
            embeddings.append(embedding)
    return embeddings


async def embed_text(text: str) -> list[float]:
    """对单条文本生成嵌入向量。"""
    embeddings = await embed_texts([text])
    return embeddings[0]
