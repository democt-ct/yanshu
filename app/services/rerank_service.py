"""检索精排服务：用交叉编码器对候选分块二次排序（SiliconFlow rerank API）。

设计：向量检索取较大候选池（如 top-15），经 rerank 精排后截断到上下文名额
（如 top-6），把"检索到了但排名靠后"的黄金条目顶进最终上下文。API 失败时
降级为原顺序，不影响主链路。
"""

from __future__ import annotations

import logging
from typing import Any

from app.config import get_settings
from app.services.http_client import get_async_client

logger = logging.getLogger(__name__)
settings = get_settings()

# 截断输入文档，避免超模型上下文限制
MAX_DOC_CHARS = 2000


async def rerank_chunks(
    query: str,
    chunks: list[Any],
    *,
    top_n: int,
    model: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
) -> list[Any]:
    """用交叉编码器精排候选分块，返回前 top_n 条（失败降级为原顺序前 top_n）。"""
    if not chunks:
        return []
    top_n = max(1, min(top_n, len(chunks)))
    try:
        client = get_async_client()
        # 优先用独立的 rerank 配置（embedding 切本地模型后 rerank 仍走外部服务）；
        # 未配置时回退 embedding 接入配置，保持旧部署兼容
        base_url = (
            base_url
            or settings.rag_rerank_base_url
            or settings.embedding_base_url
            or ""
        )
        url = f"{base_url.rstrip('/')}/rerank"
        key = (
            api_key
            or settings.rag_rerank_api_key
            or settings.embedding_api_key
            or settings.llm_api_key
        )
        response = await client.post(
            url,
            headers={"Authorization": f"Bearer {key}"},
            json={
                "model": model or settings.rag_rerank_model,
                "query": query,
                "documents": [(chunk.content or "")[:MAX_DOC_CHARS] for chunk in chunks],
                "top_n": len(chunks),
            },
            timeout=30.0,
        )
        response.raise_for_status()
        results = sorted(
            response.json().get("results", []),
            key=lambda item: float(item.get("relevance_score", 0.0)),
            reverse=True,
        )
        ranked = [
            chunks[int(item["index"])]
            for item in results
            if 0 <= int(item["index"]) < len(chunks)
        ]
        return ranked[:top_n] or chunks[:top_n]
    except Exception:
        logger.warning("rerank 失败，降级为原顺序: query=%s", query[:60])
        return chunks[:top_n]
