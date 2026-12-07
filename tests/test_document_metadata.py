"""文档版本/类型从上传记录到检索分块的结构化传递测试。"""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

from app.models.document import Document
from app.services import document_service
from app.services.document_parser import ParsedDocument


async def test_create_document_record_stores_structured_metadata():
    added = []
    db = MagicMock()
    db.commit = AsyncMock()
    db.refresh = AsyncMock()
    db.add.side_effect = added.append

    document = await document_service.create_document_record(
        db,
        user_id=uuid4(),
        title="设备维护规范",
        journal=None,
        description="适用范围说明",
        doc_version="  2026-RevA  ",
        doc_category="  设备手册  ",
        file_path=Path("uploads/spec.docx"),
        file_name="spec.docx",
        file_size=100,
        file_type="docx",
    )

    assert isinstance(document, Document)
    assert document.doc_version == "2026-RevA"
    assert document.doc_category == "设备手册"
    assert document.description == "适用范围说明"
    assert added == [document]


async def test_processing_copies_version_and_category_into_chunks(tmp_path, monkeypatch):
    source = tmp_path / "spec.csv"
    source.write_text("设备,电压\nA-01,220\n", encoding="utf-8")
    document = SimpleNamespace(
        id=uuid4(),
        file_path=str(source),
        file_name="spec.csv",
        file_type="csv",
        title="设备维护规范",
        description=None,
        journal=None,
        doc_version="v2.1",
        doc_category="技术规范",
        doi=None,
        year=None,
        content_safety=None,
        review_reason=None,
        status="pending",
        processing_step=None,
        processing_progress=0,
        chunk_count=0,
        error_message=None,
    )
    parsed = ParsedDocument(
        text="设备表",
        metadata={"title": "设备维护规范"},
        sections=[{"type": "paragraph", "kind": "table", "page": 1, "text": "设备表"}],
    )
    chunk = SimpleNamespace(
        content="设备表",
        embed_content="设备表",
        metadata={"kind": "table", "page": 1},
        kind="table",
    )
    added = []
    db = MagicMock()
    db.commit = AsyncMock()
    db.refresh = AsyncMock()
    db.add.side_effect = added.append
    monkeypatch.setattr(
        document_service,
        "settings",
        SimpleNamespace(
            metadata_enrichment_enabled=False,
            max_chunks_per_doc=200,
            embedding_batch_size=50,
        ),
    )
    monkeypatch.setattr(document_service, "parse_document", lambda *args, **kwargs: parsed)
    monkeypatch.setattr(document_service, "delete_document_chunks", AsyncMock())
    monkeypatch.setattr(document_service, "embed_texts", AsyncMock(return_value=[[0.1, 0.2]]))
    monkeypatch.setattr(
        "app.services.document_chunker.split_text_semantic",
        lambda *args, **kwargs: [chunk],
    )
    monkeypatch.setattr(
        "app.services.content_safety_service.assess_content",
        lambda *args, **kwargs: SimpleNamespace(verdict="safe", reason=""),
    )

    await document_service.process_and_store_document(db, document)

    stored_chunk = next(item for item in added if hasattr(item, "chunk_metadata"))
    assert stored_chunk.chunk_metadata["version"] == "v2.1"
    assert stored_chunk.chunk_metadata["doc_category"] == "技术规范"
    assert stored_chunk.chunk_metadata["doc_title"] == "设备维护规范"
    assert stored_chunk.chunk_metadata["kind"] == "table"
    assert document.status == "completed"


def test_infer_doc_category_and_bucket():
    # 1) CSV / XLSX 自动识别为数据表格
    csv_doc = SimpleNamespace(file_type="csv", title="实验记录", file_name="exp.csv", journal=None, doi=None, doc_category=None)
    assert document_service.effective_doc_category(csv_doc) == "数据表格"
    assert document_service.doc_category_bucket(csv_doc) == "sheet"

    # 2) 标题含规范/手册关键词自动识别为技术规范 -> spec 桶
    spec_doc = SimpleNamespace(file_type="pdf", title="高压设备安全操作规程 v2", file_name="sop.pdf", journal=None, doi=None, doc_category=None)
    assert document_service.effective_doc_category(spec_doc) == "技术规范"
    assert document_service.doc_category_bucket(spec_doc) == "spec"

    # 3) 普通 PDF / 带期刊论文自动识别为学术论文 -> paper 桶
    paper_doc = SimpleNamespace(file_type="pdf", title="Attention Is All You Need", file_name="paper.pdf", journal="NeurIPS", doi=None, doc_category=None)
    assert document_service.effective_doc_category(paper_doc) == "学术论文"
    assert document_service.doc_category_bucket(paper_doc) == "paper"

    # 4) 显式标注优先（如设备手册归入 spec 桶）
    manual_doc = SimpleNamespace(file_type="docx", title="A100 说明", file_name="a100.docx", journal=None, doi=None, doc_category="设备手册")
    assert document_service.effective_doc_category(manual_doc) == "设备手册"
    assert document_service.doc_category_bucket(manual_doc) == "spec"
