"""校验文献分块的页码元数据分布。

用法（在 lab-app 容器内执行）：
    python /app/app/management/verify_chunk_pages.py
"""

import asyncio

from sqlalchemy import select


async def _verify():
    from app.database import AsyncSessionLocal
    from app.models.document import Document
    from app.models.document_chunk import DocumentChunk

    async with AsyncSessionLocal() as db:
        docs = (await db.execute(select(Document).order_by(Document.created_at))).scalars().all()
        print(f"共 {len(docs)} 篇文献\n" + "=" * 70)
        for doc in docs:
            chunks = (
                await db.execute(
                    select(DocumentChunk)
                    .where(DocumentChunk.document_id == doc.id)
                    .order_by(DocumentChunk.chunk_index)
                )
            ).scalars().all()

            pages = []
            no_page = 0
            for c in chunks:
                meta = c.chunk_metadata or {}
                p = meta.get("page")
                if p is None:
                    no_page += 1
                else:
                    pages.append(p)

            distinct_pages = sorted(set(pages))
            page_span = f"{min(pages)}–{max(pages)}" if pages else "无"
            print(f"\n📄 {doc.file_name[:60]}")
            print(f"   状态={doc.status} 分块数={len(chunks)}")
            print(f"   页码范围: {page_span} | 覆盖 {len(distinct_pages)} 个不同页 | 无页码块: {no_page}")
            if distinct_pages:
                print(f"   页码分布: {distinct_pages}")


if __name__ == "__main__":
    asyncio.run(_verify())
