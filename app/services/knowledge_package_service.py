"""知识包导出/导入：把个人文献与 Wiki 分析页打包，交给别人导入。

设计边界：
- 只导出当前用户自己的、非临时文献；只导入到当前用户个人库；
- 包内文件按 UUID 重命名写入，不信任压缩包里的路径（防目录穿越）；
- 导入时校验 manifest 版本、文件 sha256、扩展名与解压后大小；
- 文献导入后重新走 Celery 解析/分块/Wiki 生成；analysis 页直接导入。

包结构::

    manifest.json
    files/<document_id>.<ext>
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import re
import uuid
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models.document import Document
from app.models.wiki_page import WikiPage
from app.services import document_service, wiki_service

logger = logging.getLogger(__name__)
settings = get_settings()

PACKAGE_VERSION = 1
MANIFEST_NAME = "manifest.json"
MAX_ENTRIES = 500
MAX_TOTAL_UNCOMPRESSED = 2 * 1024 * 1024 * 1024  # 2GB
MAX_MANIFEST_BYTES = 2 * 1024 * 1024
ALLOWED_EXTENSIONS = {"pdf", "docx", "txt", "csv", "xlsx", "png", "jpg", "jpeg", "html"}
_FILE_NAME_INVALID_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


class KnowledgePackageError(ValueError):
    """知识包格式/校验失败。"""


def _safe_name(name: str | None, fallback: str) -> str:
    """清洗展示文件名，去掉路径与非法字符。"""
    base = Path(name or "").name
    base = _FILE_NAME_INVALID_CHARS.sub(" ", base).strip()
    return (base[:150] or fallback).strip()


def _safe_archive_name(name: str) -> str:
    """只允许 files/<uuid>.<ext> 形式的包内路径。"""
    parts = Path(name).parts
    if not parts or parts[0] != "files" or len(parts) != 2:
        raise KnowledgePackageError(f"非法的包内路径: {name}")
    if name.startswith(("/", "\\")) or ".." in parts:
        raise KnowledgePackageError(f"非法的包内路径: {name}")
    return name


async def export_package(
    db: AsyncSession,
    user_id: UUID,
    document_ids: list[UUID] | None = None,
) -> bytes:
    """导出当前用户的知识包（文献原文 + analysis 页）。"""
    stmt = select(Document).where(
        Document.user_id == user_id,
        Document.is_temporary.is_(False),
    )
    if document_ids:
        stmt = stmt.where(Document.id.in_(document_ids))
    documents = list((await db.execute(stmt)).scalars().all())
    if not documents:
        raise KnowledgePackageError("没有可导出的文献")

    page_stmt = select(WikiPage).where(
        WikiPage.user_id == user_id,
        WikiPage.page_type == "analysis",
    )
    if document_ids:
        page_stmt = page_stmt.where(WikiPage.document_id.in_(document_ids))
    pages = list((await db.execute(page_stmt)).scalars().all())

    buffer = io.BytesIO()
    manifest: dict[str, Any] = {
        "version": PACKAGE_VERSION,
        "exported_at": datetime.now(UTC).isoformat(),
        "documents": [],
        "wiki_pages": [],
    }
    total_bytes = 0
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for doc in documents:
            source = Path(doc.file_path)
            if not source.exists():
                logger.warning("导出跳过缺失文件 document_id=%s path=%s", doc.id, source)
                continue
            ext = (doc.file_type or source.suffix.lstrip(".")).lower()
            if ext not in ALLOWED_EXTENSIONS:
                continue
            data = source.read_bytes()
            total_bytes += len(data)
            if total_bytes > MAX_TOTAL_UNCOMPRESSED:
                raise KnowledgePackageError("导出的知识包超过体积上限")
            archive_path = f"files/{doc.id}.{ext}"
            zf.writestr(archive_path, data)
            manifest["documents"].append(
                {
                    "archive_path": archive_path,
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "size": len(data),
                    "title": doc.title,
                    "journal": doc.journal,
                    "description": doc.description,
                    "doc_version": doc.doc_version,
                    "doc_category": doc.doc_category,
                    "file_name": doc.file_name,
                    "file_type": ext,
                    "research_direction": doc.research_direction,
                }
            )

        for page in pages:
            manifest["wiki_pages"].append(
                {
                    "title": page.title,
                    "content": page.content,
                    "research_direction": page.research_direction,
                }
            )

        if not manifest["documents"]:
            raise KnowledgePackageError("没有可导出的文献文件")
        zf.writestr(
            MANIFEST_NAME,
            json.dumps(manifest, ensure_ascii=False, indent=2),
        )

    return buffer.getvalue()


async def import_package(
    db: AsyncSession,
    user_id: UUID,
    data: bytes,
) -> dict[str, int]:
    """把知识包导入当前用户个人库；返回导入/跳过数量。"""
    if not data:
        raise KnowledgePackageError("知识包为空")
    if len(data) > settings.max_upload_size_bytes:
        raise KnowledgePackageError("知识包超过大小限制")

    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise KnowledgePackageError("不是有效的 zip 知识包") from exc

    with zf:
        infos = zf.infolist()
        if len(infos) > MAX_ENTRIES:
            raise KnowledgePackageError("知识包文件数量过多")
        if sum(item.file_size for item in infos) > MAX_TOTAL_UNCOMPRESSED:
            raise KnowledgePackageError("知识包解压后体积过大")
        if MANIFEST_NAME not in zf.namelist():
            raise KnowledgePackageError("知识包缺少 manifest.json")

        manifest_bytes = zf.read(MANIFEST_NAME)
        if len(manifest_bytes) > MAX_MANIFEST_BYTES:
            raise KnowledgePackageError("manifest.json 过大")
        try:
            manifest = json.loads(manifest_bytes)
        except json.JSONDecodeError as exc:
            raise KnowledgePackageError("manifest.json 格式错误") from exc
        if manifest.get("version") != PACKAGE_VERSION:
            raise KnowledgePackageError("知识包版本不兼容")

        imported_docs = 0
        skipped_docs = 0
        imported_pages = 0
        total_read = 0
        for item in manifest.get("documents") or []:
            archive_path = _safe_archive_name(str(item.get("archive_path") or ""))
            ext = str(item.get("file_type") or Path(archive_path).suffix.lstrip(".")).lower()
            if ext not in ALLOWED_EXTENSIONS:
                raise KnowledgePackageError(f"不支持的文件类型: {ext}")

            try:
                with zf.open(archive_path) as fh:
                    payload = fh.read(settings.max_upload_size_bytes + 1)
            except KeyError as exc:
                raise KnowledgePackageError(f"知识包缺少文件: {archive_path}") from exc
            if len(payload) > settings.max_upload_size_bytes:
                raise KnowledgePackageError(f"文件超过大小限制: {archive_path}")
            total_read += len(payload)
            if total_read > MAX_TOTAL_UNCOMPRESSED:
                raise KnowledgePackageError("知识包解压后体积过大")
            expected = str(item.get("sha256") or "")
            if expected and hashlib.sha256(payload).hexdigest() != expected:
                raise KnowledgePackageError(f"文件校验失败: {archive_path}")

            title = (item.get("title") or "").strip() or None
            # 同一用户同标题同大小视为重复，跳过（不覆盖已有记录）
            if title:
                dup = await db.execute(
                    select(Document.id).where(
                        Document.user_id == user_id,
                        Document.title == title,
                        Document.file_size == len(payload),
                    )
                )
                if dup.scalar_one_or_none() is not None:
                    skipped_docs += 1
                    continue

            storage = Path(settings.upload_dir)
            storage.mkdir(parents=True, exist_ok=True)
            stored_path = storage / f"{uuid.uuid4()}.{ext}"
            stored_path.write_bytes(payload)

            document = await document_service.create_document_record(
                db,
                user_id=user_id,
                title=title,
                journal=(item.get("journal") or None),
                description=(item.get("description") or None),
                doc_version=(item.get("doc_version") or None),
                doc_category=(item.get("doc_category") or None),
                file_path=stored_path,
                file_name=_safe_name(item.get("file_name"), stored_path.name),
                file_size=len(payload),
                file_type=ext,
                research_direction=item.get("research_direction"),
                visibility="personal",
            )
            from app.tasks.document_tasks import process_document

            process_document.delay(str(document.id))
            imported_docs += 1

        for item in manifest.get("wiki_pages") or []:
            title = str(item.get("title") or "").strip()
            content = str(item.get("content") or "")
            if not title or not content:
                continue
            await wiki_service.save_analysis_to_wiki(
                db,
                title=title[:255],
                content=content,
                research_direction=item.get("research_direction"),
                document_id=None,
                user_id=user_id,
            )
            imported_pages += 1

    logger.info(
        "知识包导入完成 user=%s docs=%s skipped=%s pages=%s",
        user_id,
        imported_docs,
        skipped_docs,
        imported_pages,
    )
    return {
        "documents": imported_docs,
        "skipped": skipped_docs,
        "wiki_pages": imported_pages,
    }
