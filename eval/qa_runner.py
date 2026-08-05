"""问答生成评测：复用生产 stream_answer 生成回答，LLM-as-judge 打分。

仅当评测界面勾选「问答评测」时运行（每道题两次生成 + 两次打分，成本较高）。
回答与评分按 (问题, 模式) 落盘缓存，重复评测不重复调用 LLM。
"""

from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models.wiki_page import WikiPage
from app.services.http_client import get_async_client
from app.services.rag_service import (
    _format_local_context,
    _limit_context_text,
    retrieve_context,
    stream_answer,
)
from eval.metrics import mean, pass_rate, safe_div

logger = logging.getLogger(__name__)
settings = get_settings()

CACHE_DIR = Path(__file__).resolve().parent / "cache"

JUDGE_PROMPT = """你是严谨的 RAG 问答质量评审。请根据【问题】【参考资料】【模型回答】判断回答质量。

评分标准（1-5 分）：
- faithfulness（忠实度）：回答中的关键事实是否都能在参考资料中找到依据；是否存在无中生有、
  与资料冲突的内容。5=完全有依据，1=大量编造。
- relevance（相关性）：回答是否直接回应问题核心、覆盖必要细节。5=完整切题，1=答非所问。

只输出 JSON，禁止解释：
{{"faithfulness": 1, "relevance": 1, "unsupported_claims": []}}

【问题】
{query}

【参考资料】
{context}

【模型回答】
{answer}
"""


def _cache_path(
    query: str,
    variant: str,
    top_k: int = 5,
    max_chunks_per_doc: int = 3,
) -> Path:
    digest = hashlib.sha256(
        f"{variant}:{top_k}:{max_chunks_per_doc}:{query}".encode()
    ).hexdigest()[:20]
    return CACHE_DIR / f"{digest}.json"


def _load_cache(
    query: str,
    variant: str,
    top_k: int = 5,
    max_chunks_per_doc: int = 3,
) -> dict[str, Any] | None:
    path = _cache_path(query, variant, top_k, max_chunks_per_doc)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        logger.warning("评测缓存损坏，忽略: %s", path)
        return None


def _save_cache(
    query: str,
    variant: str,
    data: dict[str, Any],
    top_k: int = 5,
    max_chunks_per_doc: int = 3,
) -> None:
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        _cache_path(query, variant, top_k, max_chunks_per_doc).write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except OSError as exc:
        logger.warning("评测缓存写入失败: %s", exc)


def _build_context_digest(local_items: list[Any], max_chars: int = 4000) -> str:
    """把检索条目格式化为评审可读的上下文摘要（与生产 prompt 同源）。"""
    context, _ = _format_local_context(local_items)
    return _limit_context_text(context, max_chars)


def _extract_json_object(text: str) -> dict[str, Any] | None:
    """用花括号配对从文本中提取第一个完整 JSON 对象（兼容前后杂文本）。"""
    start = text.find("{")
    while start != -1:
        depth = 0
        in_str = False
        escape = False
        for i in range(start, len(text)):
            ch = text[i]
            if in_str:
                if escape:
                    escape = False
                elif ch == "\\":
                    escape = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    candidate = text[start : i + 1]
                    try:
                        data = json.loads(candidate)
                    except json.JSONDecodeError:
                        break
                    if isinstance(data, dict):
                        return data
                    break
        start = text.find("{", start + 1)
    return None


def _parse_judge(content: str) -> dict[str, Any]:
    """解析评审 JSON；兼容 ```json 围栏与前后杂文本，失败时标记 parsed=False。"""
    data = _extract_json_object(content)
    if data is None:
        logger.warning("评审输出无法解析: %s", content[:200])
        return {
            "faithfulness": 1,
            "relevance": 1,
            "unsupported_claims": [],
            "parsed": False,
        }
    try:
        faithfulness = int(data.get("faithfulness", 1))
        relevance = int(data.get("relevance", 1))
    except (TypeError, ValueError):
        faithfulness, relevance = 1, 1
    unsupported = list(data.get("unsupported_claims", []) or [])
    return {
        "faithfulness": max(1, min(5, faithfulness)),
        "relevance": max(1, min(5, relevance)),
        "unsupported_claims": unsupported,
        "parsed": True,
    }


async def _judge_answer(
    query: str,
    answer: str,
    local_items: list[Any],
) -> dict[str, Any]:
    """调用 LLM 对回答做忠实度/相关性评审。

    当前 LLM（deepseek-v4-flash 等）是推理型模型：评审长输入时会无限思考，
    max_tokens 预算全被 reasoning_content 消耗，content 返回空。因此请求显式
    携带 reasoning_effort=low 压低思考开销；不支持的网关（HTTP 400/422）自动
    去掉该参数重试。
    """
    if not settings.llm_api_key:
        return {
            "faithfulness": None,
            "relevance": None,
            "unsupported_claims": [],
            "error": "未配置 LLM_API_KEY，跳过评审",
        }
    prompt = JUDGE_PROMPT.format(
        query=query,
        context=_build_context_digest(local_items),
        answer=answer[:4000],
    )
    client = get_async_client()
    content = ""
    for _ in range(2):
        body = {
            "model": settings.llm_model,
            "messages": [{"role": "user", "content": prompt}],
            "stream": False,
            "temperature": 0.0,
            "max_tokens": 2000,
            "reasoning_effort": "low",
        }
        try:
            response = await client.post(
                f"{settings.llm_base_url}/chat/completions",
                headers={"Authorization": f"Bearer {settings.llm_api_key}"},
                json=body,
            )
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code not in (400, 422, 404):
                raise
            # 兼容不支持 reasoning_effort 的模型/网关
            body.pop("reasoning_effort", None)
            response = await client.post(
                f"{settings.llm_base_url}/chat/completions",
                headers={"Authorization": f"Bearer {settings.llm_api_key}"},
                json=body,
            )
            response.raise_for_status()
        content = response.json()["choices"][0]["message"]["content"] or ""
        if content.strip():
            break
    return _parse_judge(content)


async def _generate_answer(
    query: str,
    local_items: list[Any],
    research_direction: str | None,
) -> tuple[str, str | None]:
    """复用生产 stream_answer 生成回答（非流式收集 token）。"""
    tokens: list[str] = []
    try:
        async for token in stream_answer(
            query,
            local_items,
            [],
            intent_category="literature",
            mode="default",
            research_direction=research_direction,
        ):
            tokens.append(token)
    except Exception as exc:
        logger.warning("评测回答生成失败: %s", exc)
        return "".join(tokens), str(exc)
    return "".join(tokens), None


async def _run_variant(
    db: AsyncSession,
    entry: dict[str, Any],
    user_id: UUID,
    *,
    variant: str,
    include_wiki: bool,
    top_k: int,
    max_chunks_per_doc: int,
) -> dict[str, Any]:
    """对单题跑单个模式：检索 → 生成 → 评审（带缓存）。"""
    query = entry["query"]
    direction = entry.get("research_direction")
    local_items, _ = await retrieve_context(
        db,
        query,
        user_id,
        top_k=top_k,
        max_chunks_per_doc=max_chunks_per_doc,
        research_direction=direction,
        include_web=False,
        include_wiki=include_wiki,
    )

    cached = _load_cache(query, variant, top_k, max_chunks_per_doc)
    error: str | None = None
    if cached is not None and cached.get("answer") is not None:
        answer = cached["answer"]
        judge = cached.get("judge") or {}
        need_judge = cached.get("judge_parsed") is not True
        cached_hit = True
    else:
        answer, error = await _generate_answer(query, local_items, direction)
        judge = {}
        need_judge = True
        cached_hit = False

    if need_judge:
        try:
            judge = await _judge_answer(query, answer, local_items)
        except Exception as exc:
            logger.warning("评审调用失败: %s", exc)
            judge = {
                "faithfulness": None,
                "relevance": None,
                "unsupported_claims": [],
                "parsed": False,
                "error": str(exc),
            }
        if error is not None:
            judge["error"] = error
        _save_cache(
            query,
            variant,
            {
                "answer": answer,
                "judge": judge,
                "judge_parsed": judge.get("parsed", False),
            },
            top_k,
            max_chunks_per_doc,
        )

    return {
        "id": entry["id"],
        "query": query,
        "variant": variant,
        "cached": cached_hit,
        "answer": answer,
        "context_items": len(local_items),
        "wiki_items": sum(1 for i in local_items if isinstance(i, WikiPage)),
        "judge": judge,
    }


def _aggregate(records: list[dict[str, Any]]) -> dict[str, Any]:
    evaluated = [r for r in records if r["judge"].get("parsed") is True]
    faithfulness = [r["judge"]["faithfulness"] for r in evaluated]
    relevance = [r["judge"]["relevance"] for r in evaluated]
    unsupported = [r for r in evaluated if r["judge"].get("unsupported_claims")]
    return {
        "evaluated": len(evaluated),
        "faithfulness_mean": round(mean(faithfulness), 2),
        "faithfulness_pass_rate": round(pass_rate(faithfulness, 4.0), 4),
        "relevance_mean": round(mean(relevance), 2),
        "relevance_pass_rate": round(pass_rate(relevance, 4.0), 4),
        "unsupported_rate": round(safe_div(len(unsupported), len(evaluated)), 4),
        "error_rate": round(
            safe_div(
                sum(1 for r in records if r["judge"].get("error")),
                len(records),
            ),
            4,
        ),
        "cached_rate": round(
            safe_div(sum(1 for r in records if r["cached"]), len(records)), 4
        ),
        "avg_context_items": round(mean(r["context_items"] for r in records), 2),
        "avg_wiki_items": round(mean(r["wiki_items"] for r in records), 2),
    }


async def run_qa_eval(
    db: AsyncSession,
    dataset: list[dict[str, Any]],
    user_id: UUID | str,
    *,
    top_k: int = 5,
    max_chunks_per_doc: int = 3,
) -> dict[str, Any]:
    """对数据集逐题跑双模式问答评测并聚合。"""
    if isinstance(user_id, str):
        user_id = UUID(user_id)

    without_records: list[dict[str, Any]] = []
    with_records: list[dict[str, Any]] = []
    for entry in dataset:
        without_records.append(
            await _run_variant(
                db,
                entry,
                user_id,
                variant="without_wiki",
                include_wiki=False,
                top_k=top_k,
                max_chunks_per_doc=max_chunks_per_doc,
            )
        )
        with_records.append(
            await _run_variant(
                db,
                entry,
                user_id,
                variant="with_wiki",
                include_wiki=True,
                top_k=top_k,
                max_chunks_per_doc=max_chunks_per_doc,
            )
        )

    without = _aggregate(without_records)
    with_wiki = _aggregate(with_records)
    delta: dict[str, float] = {}
    for key in (
        "faithfulness_mean",
        "faithfulness_pass_rate",
        "relevance_mean",
        "relevance_pass_rate",
        "avg_context_items",
        "avg_wiki_items",
    ):
        delta[key] = round(with_wiki[key] - without[key], 4)
    delta["unsupported_rate"] = round(
        with_wiki["unsupported_rate"] - without["unsupported_rate"], 4
    )

    return {
        "without_wiki": without,
        "with_wiki": with_wiki,
        "delta": delta,
        "per_query": with_records,
    }
