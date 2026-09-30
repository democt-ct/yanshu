"""批量导入 PDF 文献到知识库（服务器端管理脚本）。

遍历指定目录的 PDF，跳过系统已有同名文献，创建 shared 文档并投递
Celery 处理任务（解析→分块→嵌入→方向审核→Wiki 分析）。

用法（容器内）：
    docker compose exec -T app python -m app.management.import_pdfs --dir /opt/imports [--limit 5]
"""

import argparse
import asyncio
import logging
from pathlib import Path
from uuid import UUID

from sqlalchemy import select

logger = logging.getLogger(__name__)


def _extract_title(pdf_path: Path) -> str | None:
    """从 PDF 首页提取标题（最大字号文本行），失败返回 None。"""
    try:
        import fitz

        doc = fitz.open(pdf_path)
        candidates = []
        for block in doc[0].get_text("dict").get("blocks", []):
            for line in block.get("lines", []):
                spans = line.get("spans", [])
                if not spans:
                    continue
                txt = "".join(sp["text"] for sp in spans).strip()
                y = spans[0]["bbox"][1]
                size = max(sp["size"] for sp in spans)
                if txt and len(txt) >= 6 and y > 55:
                    candidates.append((y, size, txt))
        doc.close()
        if not candidates:
            return None
        body = [c for c in candidates if c[0] > 55] or candidates
        max_size = max(c[1] for c in body)
        lines = [c[2] for c in body if abs(c[1] - max_size) < 0.6][:3]
        title = " ".join(lines).strip()
        return title[:200] or None
    except Exception:
        return None


async def _run(directory: Path, owner_email: str, limit: int | None) -> dict[str, int]:
    from app.config import get_settings
    from app.database import AsyncSessionLocal
    from app.models.document import Document
    from app.models.user import User
    from app.services.document_service import create_document_record
    from app.tasks.document_tasks import process_document

    stats = {"imported": 0, "skipped_existing": 0, "skipped_scanned": 0, "failed": 0}

    pdfs = sorted(directory.glob("*.pdf"))
    if limit:
        pdfs = pdfs[:limit]

    async with AsyncSessionLocal() as db:
        user = (
            await db.execute(select(User).where(User.email == owner_email))
        ).scalar_one_or_none()
        if user is None:
            raise SystemExit(f"属主用户不存在: {owner_email}")
        user_id: UUID = user.id

        existing = {
            (row[0] or "").strip().lower()
            for row in (await db.execute(select(Document.title))).all()
        }

    for pdf in pdfs:
        try:
            title = _extract_title(pdf) or pdf.stem
            key = title.strip().lower()
            if key in existing:
                logger.info("跳过（系统已有同名文献）: %s", title[:60])
                stats["skipped_existing"] += 1
                continue

            # 扫描件（无文本层）跳过：解析后无内容，浪费队列
            import fitz

            with fitz.open(pdf) as doc:
                text_len = sum(len(page.get_text()) for page in doc[:3])
            if text_len < 200:
                logger.info("跳过（疑似扫描件，前3页文本 %d 字符）: %s", text_len, pdf.name[:60])
                stats["skipped_scanned"] += 1
                continue

            async with AsyncSessionLocal() as db:
                dest_dir = Path(get_settings().upload_dir)
                document = await create_document_record(
                    db,
                    user_id=user_id,
                    title=title[:255],
                    journal=None,
                    description=None,
                    file_path=dest_dir / pdf.name,
                    file_name=pdf.name,
                    file_size=pdf.stat().st_size,
                    file_type="pdf",
                    research_direction=user.research_direction or "object_detection",
                    visibility="shared",
                )

            # 文件从 imports 目录移动到 uploads 存储目录
            import shutil

            shutil.move(str(pdf), str(get_settings().upload_dir / pdf.name))

            process_document.delay(str(document.id))
            stats["imported"] += 1
            existing.add(key)
            logger.info("已导入并投递: %s", title[:70])
        except Exception as exc:
            logger.exception("导入失败 %s: %s", pdf.name[:60], exc)
            stats["failed"] += 1

    return stats


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description="批量导入 PDF 文献")
    parser.add_argument("--dir", required=True, help="PDF 目录（容器内路径）")
    parser.add_argument("--owner", default="zz3130701400@gmail.com", help="文献属主邮箱")
    parser.add_argument("--limit", type=int, default=None, help="最多导入篇数")
    args = parser.parse_args()

    result = asyncio.run(_run(Path(args.dir), args.owner, args.limit))
    print(f"导入完成: {result}")


if __name__ == "__main__":
    main()
