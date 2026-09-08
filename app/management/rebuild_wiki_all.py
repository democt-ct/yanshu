"""批量重建 Wiki：对已过审的共享文献逐个投递 regenerate_wiki 任务。

用途：治愈旧版模板生成的实体/主题空壳页（空壳识别与重建逻辑见
wiki_service.is_placeholder_wiki_content 与 PROJECT_LOG 2026-09-09 条目）。
任务在 Celery worker 中执行（含解析与 LLM 分析，属长任务），本脚本只负责投递。

用法（在 lab-app 容器内执行）：
    python -m app.management.rebuild_wiki_all --dry-run    # 仅列出，不投递
    python -m app.management.rebuild_wiki_all              # 投递全部
    python -m app.management.rebuild_wiki_all --limit 3    # 只投递前 3 篇
"""

import argparse
import asyncio
import sys

from sqlalchemy import select


async def _fetch_rebuild_targets():
    """查询需要重建 Wiki 的文献（与 document_tasks 的生成条件保持一致）。"""
    from pathlib import Path

    from app.database import AsyncSessionLocal
    from app.models.document import Document

    async with AsyncSessionLocal() as db:
        stmt = (
            select(Document.id, Document.title, Document.visibility, Document.review_status, Document.file_path)
            .where(Document.is_temporary.is_(False))
            .where(Document.visibility == "shared")
            .where(Document.review_status.in_(["auto_approved", "confirmed"]))
            .order_by(Document.created_at)
        )
        rows = list((await db.execute(stmt)).all())

    enqueuable, missing_files = [], []
    for row in rows:
        (missing_files if not Path(row.file_path).exists() else enqueuable).append(row)
    return enqueuable, missing_files


async def _run(*, dry_run: bool, limit: int | None) -> int:
    targets, missing = await _fetch_rebuild_targets()
    if limit is not None:
        targets = targets[:limit]

    print(f"共 {len(targets)} 篇符合条件的共享文献待重建 Wiki")
    for doc_id, title, _, _, _ in targets:
        print(f"  {'[dry-run] ' if dry_run else ''}待重建 {doc_id} {title}")

    if missing:
        print(f"\n警告：{len(missing)} 篇文献的源文件在磁盘上不存在，无法重建（历史脏数据，请核实后清理）：")
        for doc_id, title, _, _, file_path in missing:
            print(f"  [缺文件] {doc_id} {title} (path={file_path})")

    if dry_run:
        return 0

    from app.tasks.document_tasks import regenerate_wiki

    for doc_id, title, _, _, _ in targets:
        regenerate_wiki.delay(str(doc_id))
        print(f"  已投递 {doc_id} {title}")
    print("全部投递完成，任务由 Celery worker 异步执行")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="批量重建共享文献的 Wiki 页面")
    parser.add_argument("--dry-run", action="store_true", help="仅列出目标，不投递任务")
    parser.add_argument("--limit", type=int, default=None, help="最多投递的文献数")
    args = parser.parse_args()

    return asyncio.run(_run(dry_run=args.dry_run, limit=args.limit))


if __name__ == "__main__":
    sys.exit(main())
