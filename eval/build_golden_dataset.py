"""基于真实语料自动构建黄金评测集（写入 eval/datasets/local/）。

方法：对文献分块与 Wiki 源页，用 LLM 生成「只能依据该片段回答」的问题，
问题来源片段即黄金标注（chunk id / wiki page id）——黄金由语料构造而非检索结果，
避免循环评测。

用法（容器内）：
    docker compose exec app python -m eval.build_golden_dataset \
        --chunk-questions 15 --wiki-questions 10 --out golden_seed
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import random
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import get_settings
from app.models.document import Document
from app.models.document_chunk import DocumentChunk
from app.models.wiki_page import WikiPage
from app.services.http_client import get_async_client

logger = logging.getLogger(__name__)
settings = get_settings()

OUTPUT_DIR = Path(__file__).resolve().parent / "datasets" / "local"

GEN_PROMPT = """你是科研助手，正在为 RAG 检索评测构建黄金问答集。
请阅读下面的文献片段，提出 1 个**只能依据该片段内容回答**的具体问题
（可以是方法细节、实验设置、具体数值、术语定义、创新点等，避免泛泛的综述性问题）。

要求：
- 只输出问题本身，不要解释、不要编号、不要引号。
- 用中文提问，尽量具体，方便用片段中的关键词检索到该片段。

片段：
{text}
"""


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="构建本地黄金评测集")
    parser.add_argument("--chunk-questions", type=int, default=15, help="从文献分块生成的题目数")
    parser.add_argument("--wiki-questions", type=int, default=10, help="从 Wiki 源页生成的题目数")
    parser.add_argument("--out", type=str, default="golden_seed", help="输出数据集 key")
    parser.add_argument("--seed", type=int, default=42, help="采样随机种子")
    return parser.parse_args()


async def _generate_question(text: str) -> str:
    """调用 LLM 从片段生成一个可检索问题。"""
    client = get_async_client()
    response = await client.post(
        f"{settings.llm_base_url}/chat/completions",
        headers={"Authorization": f"Bearer {settings.llm_api_key}"},
        json={
            "model": settings.llm_model,
            "messages": [{"role": "user", "content": GEN_PROMPT.format(text=text[:2500])}],
            "stream": False,
            "temperature": 0.7,
            "max_tokens": 120,
        },
    )
    response.raise_for_status()
    content = response.json()["choices"][0]["message"]["content"].strip()
    # 去掉可能的引号/编号前缀
    for prefix in ('"', "「", "1.", "- "):
        if content.startswith(prefix):
            content = content[len(prefix) :].strip()
    return content


def _clean_question(content: str) -> str:
    """清洗模型输出：去引号/编号前缀与多余空白。"""
    content = content.strip()
    for prefix in ('"', "「", "1.", "- "):
        if content.startswith(prefix):
            content = content[len(prefix) :].strip()
    return content.strip()


def _normalize_key(query: str) -> str:
    """归一化去重键：小写、去空白与句尾标点。"""
    text = "".join(query.lower().split())
    return text.rstrip("？?。.！!；;")


async def _make_question(
    text: str,
    *,
    seen: set[str],
    attempts: int = 3,
) -> str:
    """生成唯一问题；为空、过短或重复时重试，最终仍失败返回空串。"""
    for _ in range(attempts):
        try:
            raw = await _generate_question(text)
        except Exception as exc:
            logger.warning("问题生成调用失败，重试: %s", exc)
            continue
        question = _clean_question(raw)
        key = _normalize_key(question)
        if len(question) >= 8 and key not in seen:
            return question
    return ""


def _neighbor_chunk_ids(
    chunk: DocumentChunk,
    chunks_by_doc: dict[str, list[DocumentChunk]],
    window: int = 1,
) -> list[str]:
    """返回同文档内与目标分块相邻（±window）的分块 id，作为宽松黄金。"""
    siblings = chunks_by_doc.get(str(chunk.document_id), [])
    siblings = sorted(siblings, key=lambda c: c.chunk_index)
    ids = [c.id for c in siblings]
    try:
        pos = ids.index(chunk.id)
    except ValueError:
        return [str(chunk.id)]
    lo = max(0, pos - window)
    hi = min(len(ids), pos + window + 1)
    return [str(i) for i in ids[lo:hi]]


async def _build(
    db: AsyncSession,
    *,
    chunk_questions: int,
    wiki_questions: int,
    out: str,
    seed: int,
) -> list[dict[str, Any]]:
    """构建黄金集条目。"""
    rng = random.Random(seed)

    result = await db.execute(
        select(DocumentChunk, Document.research_direction)
        .join(Document, Document.id == DocumentChunk.document_id)
        .where(Document.is_temporary.is_(False))
    )
    rows = result.all()
    chunks_by_doc: dict[str, list[DocumentChunk]] = {}
    candidates: list[tuple[DocumentChunk, str]] = []
    for chunk, direction in rows:
        candidates.append((chunk, direction or ""))
        chunks_by_doc.setdefault(str(chunk.document_id), []).append(chunk)

    substantive = [(c, d) for c, d in candidates if len(c.content or "") >= 400]
    if len(substantive) < chunk_questions:
        logger.warning(
            "实质分块不足（%s/%s），按可用数量生成", len(substantive), chunk_questions
        )
        chunk_questions = len(substantive)
    result = await db.execute(
        select(WikiPage).where(
            WikiPage.status == "completed",
            WikiPage.page_type == "source",
            WikiPage.content.is_not(None),
        )
    )
    wiki_pages = list(result.scalars().all())
    if len(wiki_pages) < 1:
        raise RuntimeError("库中没有可用的 Wiki source 页，无法生成 Wiki 黄金题")

    entries: list[dict[str, Any]] = []
    seen_norm: set[str] = set()

    rng.shuffle(substantive)
    chunk_made = 0
    for chunk, direction in substantive:
        if chunk_made >= chunk_questions:
            break
        question = await _make_question(chunk.content or "", seen=seen_norm)
        if not question:
            continue
        chunk_made += 1
        entries.append(
            {
                "id": f"golden-c{chunk_made:02d}",
                "query": question,
                "research_direction": direction,
                "intent": {"category": "literature", "answer_mode": "default"},
                "answerable": True,
                "expected_doc_ids": [str(chunk.document_id)],
                "expected_chunk_ids": _neighbor_chunk_ids(chunk, chunks_by_doc),
                "expected_wiki_page_ids": [],
                "note": "由文献分块生成",
            }
        )
        seen_norm.add(_normalize_key(question))
        print(f"[{chunk_made}/{chunk_questions}] 分块题: {question[:60]}")

    wiki_questions = min(wiki_questions, len(wiki_pages) * 2)
    wiki_pool: list[WikiPage] = []
    for page in wiki_pages:
        wiki_pool.extend([page, page])  # 每页最多出 2 题
    rng.shuffle(wiki_pool)

    wiki_made = 0
    for page in wiki_pool:
        if wiki_made >= wiki_questions:
            break
        question = await _make_question(page.content or "", seen=seen_norm)
        if not question:
            continue
        wiki_made += 1
        entries.append(
            {
                "id": f"golden-w{wiki_made:02d}",
                "query": question,
                "research_direction": page.research_direction or "",
                "intent": {"category": "literature", "answer_mode": "default"},
                "answerable": True,
                "expected_doc_ids": (
                    [str(page.document_id)] if page.document_id else []
                ),
                "expected_chunk_ids": [],
                "expected_wiki_page_ids": [str(page.id)],
                "note": "由 Wiki 源页生成",
            }
        )
        seen_norm.add(_normalize_key(question))
        print(f"[{wiki_made}/{wiki_questions}] Wiki 题: {question[:60]}")

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    output_path = OUTPUT_DIR / f"{out}.jsonl"
    with output_path.open("w", encoding="utf-8") as fh:
        for entry in entries:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    logger.info("已写入 %s（%s 条）", output_path, len(entries))
    return entries


async def _main(args: argparse.Namespace) -> None:
    engine = create_async_engine(
        settings.database_url,
        poolclass=NullPool,
        echo=settings.debug,
    )
    session_factory = async_sessionmaker(
        bind=engine,
        expire_on_commit=False,
        class_=AsyncSession,
    )
    try:
        async with session_factory() as db:
            await _build(
                db,
                chunk_questions=args.chunk_questions,
                wiki_questions=args.wiki_questions,
                out=args.out,
                seed=args.seed,
            )
    finally:
        await engine.dispose()


def main() -> None:
    args = _parse_args()
    asyncio.run(_main(args))


if __name__ == "__main__":
    main()
