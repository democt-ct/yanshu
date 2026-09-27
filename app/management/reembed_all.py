"""全量重嵌入：对现有 document_chunks 与 wiki_pages 就地重算向量。

用于切换 embedding 模型（如 DashScope → SiliconFlow bge-m3）后同步存量数据。
不重新解析、不重新分块，只更新 embedding 列。分批调用 embed_texts（应用层
缓存与批量逻辑复用），SiliconFlow 免费档按批节流。

用法（容器内）：
    docker compose exec -T app python -m app.management.reembed_all [--batch 32]
"""

import argparse
import asyncio
import logging

from sqlalchemy import select, update

from app.database import AsyncSessionLocal
from app.services.embedding_service import embed_texts
from app.services.wiki_service import build_wiki_embedding_text

logger = logging.getLogger(__name__)


async def _reembed_chunks(batch_size: int) -> int:
    from app.models.document_chunk import DocumentChunk

    updated = 0
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(DocumentChunk.id, DocumentChunk.content).order_by(DocumentChunk.id)
        )
        rows = list(result.all())

    for i in range(0, len(rows), batch_size):
        batch = rows[i : i + batch_size]
        ids = [r[0] for r in batch]
        texts = [r[1] or "" for r in batch]
        embeddings = await embed_texts(texts)
        async with AsyncSessionLocal() as db:
            for cid, emb in zip(ids, embeddings, strict=True):
                await db.execute(
                    update(DocumentChunk).where(DocumentChunk.id == cid).values(embedding=emb)
                )
            await db.commit()
        updated += len(batch)
        logger.info("document_chunks 重嵌入进度: %d/%d", updated, len(rows))
        await asyncio.sleep(0.5)
    return updated


async def _reembed_wiki(batch_size: int) -> int:
    from sqlalchemy import update

    from app.models.wiki_page import WikiPage

    updated = 0
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(WikiPage.id, WikiPage.title, WikiPage.content).order_by(WikiPage.id)
        )
        rows = list(result.all())

    for i in range(0, len(rows), batch_size):
        batch = rows[i : i + batch_size]
        ids = [r[0] for r in batch]
        texts = [build_wiki_embedding_text(r[1] or "", r[2] or "") for r in batch]
        embeddings = await embed_texts(texts)
        async with AsyncSessionLocal() as db:
            for wid, emb in zip(ids, embeddings, strict=True):
                await db.execute(
                    update(WikiPage).where(WikiPage.id == wid).values(embedding=emb)
                )
            await db.commit()
        updated += len(batch)
        logger.info("wiki_pages 重嵌入进度: %d/%d", updated, len(rows))
        await asyncio.sleep(0.5)
    return updated


async def _run(batch_size: int) -> dict[str, int]:
    chunks = await _reembed_chunks(batch_size)
    wiki = await _reembed_wiki(batch_size)
    return {"chunks": chunks, "wiki_pages": wiki}


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description="全量重嵌入（切换 embedding 模型后使用）")
    parser.add_argument("--batch", type=int, default=32, help="每批文本数")
    args = parser.parse_args()
    result = asyncio.run(_run(args.batch))
    print(f"完成: {result}")


if __name__ == "__main__":
    main()
