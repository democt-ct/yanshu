"""重新处理所有文献：重新分块 + 重新 embedding。

用法（在 lab-app 容器内执行）：
    python /app/app/management/reprocess_documents.py
    python /app/app/management/reprocess_documents.py --dry-run      # 仅列出，不投递
    python /app/app/management/reprocess_documents.py --status failed # 只处理失败的
    python /app/app/management/reprocess_documents.py --delay 2.0    # 任务间隔秒数
"""

import argparse
import asyncio
import sys
import time

from sqlalchemy import select


async def _fetch_documents(status_filter: str | None):
    """查询需要重处理的文献列表。"""
    from app.database import AsyncSessionLocal
    from app.models.document import Document

    async with AsyncSessionLocal() as db:
        stmt = select(Document.id, Document.file_name, Document.status, Document.chunk_count)
        if status_filter:
            stmt = stmt.where(Document.status == status_filter)
        else:
            # 默认只处理已完成或失败的（跳过仍在 processing 的）
            stmt = stmt.where(Document.status.in_(["completed", "failed"]))
        stmt = stmt.order_by(Document.created_at)
        result = await db.execute(stmt)
        return result.all()


def main():
    parser = argparse.ArgumentParser(description="重新处理文献分块")
    parser.add_argument("--dry-run", action="store_true", help="仅列出文献，不投递任务")
    parser.add_argument("--status", default=None, help="只处理指定状态的文献（如 completed/failed）")
    parser.add_argument("--delay", type=float, default=1.0, help="相邻任务投递间隔（秒），默认 1.0")
    args = parser.parse_args()

    # 加载文献列表
    docs = asyncio.run(_fetch_documents(args.status))

    if not docs:
        print("没有找到需要重处理的文献。")
        sys.exit(0)

    print(f"找到 {len(docs)} 篇文献需要重处理：")
    for row in docs:
        print(f"  [{row.status:10}] chunks={row.chunk_count:4} | {row.file_name}")

    if args.dry_run:
        print("\n[dry-run] 未投递任何任务。")
        sys.exit(0)

    # 导入 Celery 任务（在确认后再导入，避免干扰 dry-run）
    from app.tasks.document_tasks import process_document

    print(f"\n开始投递任务（间隔 {args.delay}s）…")
    ok = 0
    fail = 0
    for i, row in enumerate(docs, 1):
        try:
            process_document.delay(str(row.id))
            print(f"  [{i:3}/{len(docs)}] 已投递: {row.file_name}")
            ok += 1
        except Exception as exc:
            print(f"  [{i:3}/{len(docs)}] 投递失败: {row.file_name} — {exc}", file=sys.stderr)
            fail += 1
        if args.delay > 0 and i < len(docs):
            time.sleep(args.delay)

    print(f"\n完成：{ok} 成功，{fail} 失败。")
    print("可通过以下命令查看 Celery 进度：")
    print("  docker logs -f lab-celery")


if __name__ == "__main__":
    main()
