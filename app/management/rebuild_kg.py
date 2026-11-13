"""批量重建某个用户的知识图谱与研究画像（F3）。

用法（容器内）：
    docker compose exec -T app python -m app.management.rebuild_kg --user someone@example.com
    # 只处理指定文献
    docker compose exec -T app python -m app.management.rebuild_kg --user x@y.com --doc <uuid>
"""

from __future__ import annotations

import argparse
import asyncio
import logging
from uuid import UUID

from sqlalchemy import select

from app.database import AsyncSessionLocal
from app.models.document import Document
from app.models.user import User
from app.services import kg_service

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


async def main(email: str, doc_id: str | None) -> None:
    async with AsyncSessionLocal() as db:
        user = (await db.execute(select(User).where(User.email == email))).scalar_one_or_none()
        if user is None:
            raise SystemExit(f"用户不存在: {email}")

        stmt = select(Document).where(
            Document.user_id == user.id,
            Document.status == "completed",
            Document.is_temporary.is_(False),
        )
        if doc_id:
            stmt = stmt.where(Document.id == UUID(doc_id))
        documents = list((await db.execute(stmt)).scalars().all())
        print(f"待抽取文献 {len(documents)} 篇")

        for index, document in enumerate(documents, start=1):
            result = await kg_service.extract_document(db, document)
            print(f"[{index}/{len(documents)}] {document.title or document.id}: {result}")

        profile = await kg_service.get_profile(db, user.id)
        if profile is not None:
            print(
                f"画像：doc_count={profile.doc_count} methods={len(profile.methods or [])} "
                f"datasets={len(profile.datasets or [])} summary={profile.summary[:120]}"
            )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--user", required=True, help="用户邮箱")
    parser.add_argument("--doc", default=None, help="只处理指定文献 id")
    args = parser.parse_args()
    asyncio.run(main(args.user, args.doc))
