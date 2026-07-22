"""一次性批处理：按新逻辑（剥离 frontmatter）重建存量 Wiki 页 embedding。

用法：python scripts/rebuild_wiki_embeddings.py

幂等：重复运行结果一致（同一文本构造 + 同一 embedding 服务覆盖写回）。
仅处理 status == "completed" 的页面，不分 page_type。
"""

import asyncio
import logging
import sys
from pathlib import Path

# 允许直接以脚本方式从仓库根目录运行（python scripts/rebuild_wiki_embeddings.py）
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import func, select

from app.database import AsyncSessionLocal
from app.models.wiki_page import WikiPage
from app.services.embedding_service import embed_texts
from app.services.wiki_service import build_wiki_embedding_text

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("rebuild_wiki_embeddings")

BATCH_SIZE = 32


async def rebuild() -> tuple[int, int, int]:
    """重建所有 completed Wiki 页的 embedding。

    Returns:
        (总页数, 成功数, 失败数)
    """
    async with AsyncSessionLocal() as session:
        total = await session.scalar(
            select(func.count()).select_from(WikiPage).where(WikiPage.status == "completed")
        )
    total = total or 0
    logger.info("共 %d 个 completed Wiki 页待重建", total)

    success = 0
    failed = 0
    offset = 0
    while offset < total:
        async with AsyncSessionLocal() as session:
            result = await session.execute(
                select(WikiPage)
                .where(WikiPage.status == "completed")
                .order_by(WikiPage.created_at)
                .offset(offset)
                .limit(BATCH_SIZE)
            )
            batch = list(result.scalars().all())
            if not batch:
                break

            texts = [build_wiki_embedding_text(p.title, p.content or "") for p in batch]
            try:
                embeddings = await embed_texts(texts)
                for page, embedding in zip(batch, embeddings, strict=True):
                    page.embedding = embedding
                await session.commit()
                success += len(batch)
            except Exception:
                # 批量失败时逐页重试，单页失败跳过并记录，不阻塞整体进度
                await session.rollback()
                logger.exception("批量重建失败（offset=%d），逐页重试", offset)
                for page in batch:
                    try:
                        embedding = await embed_texts(
                            [build_wiki_embedding_text(page.title, page.content or "")]
                        )
                        page.embedding = embedding[0]
                        await session.commit()
                        success += 1
                    except Exception:
                        await session.rollback()
                        failed += 1
                        logger.exception(
                            "跳过 Wiki 页 id=%s title=%s", page.id, page.title
                        )

            offset += len(batch)
            logger.info("进度 %d/%d（成功 %d，失败 %d）", offset, total, success, failed)

    return total, success, failed


async def main() -> None:
    total, success, failed = await rebuild()
    logger.info("重建完成：共 %d 页，成功 %d，失败 %d", total, success, failed)
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())
