"""知识包导出/导入回归：包结构、校验、归属与目录穿越防护。"""

import hashlib
import io
import json
import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from app.services import knowledge_package_service as pkg


def _doc(tmp_path, *, title="论文 A", payload=b"%PDF-1.4 test"):
    path = tmp_path / "source.pdf"
    path.write_bytes(payload)
    return SimpleNamespace(
        id=uuid4(),
        title=title,
        journal=None,
        description=None,
        doc_version="v2.1",
        doc_category="技术规范",
        file_path=str(path),
        file_name="source.pdf",
        file_type="pdf",
        research_direction=None,
        is_temporary=False,
    )


def _db_with(results):
    db = AsyncMock()
    db.execute.side_effect = results
    return db


def _result(items):
    result = MagicMock()
    result.scalars.return_value.all.return_value = items
    result.scalar_one_or_none.return_value = None
    return result


def _package(manifest, files):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        zf.writestr(pkg.MANIFEST_NAME, json.dumps(manifest))
        for name, data in files.items():
            zf.writestr(name, data)
    return buffer.getvalue()


async def test_export_contains_manifest_and_file(tmp_path):
    doc = _doc(tmp_path)
    pages = [
        SimpleNamespace(
            title="分析页",
            content="# 分析",
            research_direction=None,
        )
    ]
    db = _db_with([_result([doc]), _result(pages)])

    data = await pkg.export_package(db, uuid4())

    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        names = zf.namelist()
        manifest = json.loads(zf.read(pkg.MANIFEST_NAME))
    assert pkg.MANIFEST_NAME in names
    assert f"files/{doc.id}.pdf" in names
    assert manifest["documents"][0]["title"] == "论文 A"
    assert manifest["documents"][0]["doc_version"] == "v2.1"
    assert manifest["documents"][0]["doc_category"] == "技术规范"
    assert manifest["documents"][0]["sha256"] == hashlib.sha256(b"%PDF-1.4 test").hexdigest()
    assert manifest["wiki_pages"][0]["title"] == "分析页"


async def test_import_creates_personal_document_and_wiki_page(tmp_path):
    payload = b"%PDF-1.4 imported"
    doc_id = uuid4()
    manifest = {
        "version": 1,
        "documents": [
            {
                "archive_path": f"files/{doc_id}.pdf",
                "sha256": hashlib.sha256(payload).hexdigest(),
                "size": len(payload),
                "title": "导入论文",
                "journal": None,
                "description": None,
                "doc_version": "2026-RevA",
                "doc_category": "设备手册",
                "file_name": "导入论文.pdf",
                "file_type": "pdf",
                "research_direction": None,
            }
        ],
        "wiki_pages": [{"title": "导入分析", "content": "内容", "research_direction": None}],
    }
    data = _package(manifest, {f"files/{doc_id}.pdf": payload})
    db = _db_with([_result([])])
    uploaded = []

    async def fake_create(db, **kwargs):
        uploaded.append(kwargs)
        return SimpleNamespace(id=uuid4())

    with (
        patch.object(
            pkg,
            "settings",
            SimpleNamespace(upload_dir=str(tmp_path), max_upload_size_bytes=10 * 1024 * 1024),
        ),
        patch.object(pkg.document_service, "create_document_record", side_effect=fake_create),
        patch.object(pkg.wiki_service, "save_analysis_to_wiki", AsyncMock()) as save_page,
        patch("app.tasks.document_tasks.process_document.delay") as enqueue,
    ):
        result = await pkg.import_package(db, uuid4(), data)

    assert result["documents"] == 1
    assert result["skipped"] == 0
    assert result["wiki_pages"] == 1
    assert uploaded[0]["visibility"] == "personal"
    assert uploaded[0]["doc_version"] == "2026-RevA"
    assert uploaded[0]["doc_category"] == "设备手册"
    assert uploaded[0]["file_path"].exists()
    save_page.assert_awaited_once()
    enqueue.assert_called_once()


async def test_import_rejects_path_traversal(tmp_path):
    manifest = {
        "version": 1,
        "documents": [
            {
                "archive_path": "files/../evil.pdf",
                "sha256": "",
                "file_type": "pdf",
                "title": "evil",
            }
        ],
        "wiki_pages": [],
    }
    data = _package(manifest, {"files/../evil.pdf": b"x"})

    with (
        patch.object(
            pkg,
            "settings",
            SimpleNamespace(upload_dir=str(tmp_path), max_upload_size_bytes=10 * 1024 * 1024),
        ),
        pytest.raises(pkg.KnowledgePackageError),
    ):
        await pkg.import_package(_db_with([_result([])]), uuid4(), data)


async def test_import_rejects_checksum_mismatch(tmp_path):
    manifest = {
        "version": 1,
        "documents": [
            {
                "archive_path": "files/doc.pdf",
                "sha256": "deadbeef",
                "size": 1,
                "title": "x",
                "file_type": "pdf",
            }
        ],
        "wiki_pages": [],
    }
    data = _package(manifest, {"files/doc.pdf": b"x"})

    with (
        patch.object(
            pkg,
            "settings",
            SimpleNamespace(upload_dir=str(tmp_path), max_upload_size_bytes=10 * 1024 * 1024),
        ),
        pytest.raises(pkg.KnowledgePackageError),
    ):
        await pkg.import_package(_db_with([_result([])]), uuid4(), data)
