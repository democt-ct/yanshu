"""Tests for shared upload validation and streaming persistence."""

from io import BytesIO
from zipfile import ZipFile

import pytest
from docx import Document as DocxDocument
from fastapi import UploadFile
from starlette.datastructures import Headers

from app.services.document_parser import parse_document
from app.services.upload_service import UploadValidationError, save_upload_file


def make_upload(filename: str, content_type: str, payload: bytes) -> UploadFile:
    """Create an in-memory UploadFile with an explicit browser MIME type."""
    return UploadFile(
        file=BytesIO(payload),
        filename=filename,
        headers=Headers({"content-type": content_type}),
    )


def make_office_payload(required_part: str) -> bytes:
    """Create the minimal ZIP structure needed by the shared signature validator."""
    payload = BytesIO()
    with ZipFile(payload, "w") as archive:
        archive.writestr(required_part, "<xml />")
    return payload.getvalue()


@pytest.mark.asyncio
async def test_save_upload_file_streams_valid_pdf(tmp_path):
    destination = tmp_path / "paper.pdf"
    upload = make_upload("paper.pdf", "application/pdf", b"%PDF-1.7\nbody")

    stored = await save_upload_file(
        upload,
        destination,
        file_type="pdf",
        allowed_extensions={"pdf"},
        max_size_bytes=1024,
    )

    assert stored.path == destination
    assert stored.size == len(b"%PDF-1.7\nbody")
    assert destination.read_bytes().startswith(b"%PDF-")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("file_type", "content_type", "required_part"),
    [
        (
            "docx",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "word/document.xml",
        ),
        (
            "xlsx",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "xl/workbook.xml",
        ),
    ],
)
async def test_save_upload_file_accepts_valid_office_document(
    tmp_path, file_type, content_type, required_part
):
    """Real Office files start with ZIP bytes 50 4B 03 04, not literal escape text."""
    destination = tmp_path / f"document.{file_type}"
    upload = make_upload(
        destination.name,
        content_type,
        make_office_payload(required_part),
    )

    stored = await save_upload_file(
        upload,
        destination,
        file_type=file_type,
        allowed_extensions={file_type},
        max_size_bytes=1024,
    )

    assert stored.path == destination
    assert destination.read_bytes().startswith(b"PK\x03\x04")


@pytest.mark.asyncio
async def test_real_docx_passes_upload_validation_and_parses(tmp_path):
    source = DocxDocument()
    source.add_heading("设备维护规范", level=1)
    source.add_paragraph("安全阀开启压力不得超过 1.25 MPa")
    original = tmp_path / "original.docx"
    source.save(original)
    destination = tmp_path / "stored.docx"
    upload = make_upload(
        "设备维护规范.docx",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        original.read_bytes(),
    )

    await save_upload_file(
        upload,
        destination,
        file_type="docx",
        allowed_extensions={"docx"},
        max_size_bytes=1024 * 1024,
    )
    parsed = parse_document(destination, "docx")

    assert "安全阀开启压力不得超过 1.25 MPa" in parsed.text


@pytest.mark.asyncio
async def test_save_upload_file_accepts_utf8_csv(tmp_path):
    destination = tmp_path / "table.csv"
    upload = make_upload(
        destination.name,
        "text/csv",
        "设备,电压\nA-01,220\n".encode(),
    )

    stored = await save_upload_file(
        upload,
        destination,
        file_type="csv",
        allowed_extensions={"csv"},
        max_size_bytes=1024,
    )

    assert stored.size == destination.stat().st_size


@pytest.mark.asyncio
async def test_save_upload_file_rejects_mime_mismatch(tmp_path):
    destination = tmp_path / "paper.pdf"
    upload = make_upload("paper.pdf", "text/plain", b"%PDF-1.7\nbody")

    with pytest.raises(UploadValidationError, match="MIME"):
        await save_upload_file(
            upload,
            destination,
            file_type="pdf",
            allowed_extensions={"pdf"},
            max_size_bytes=1024,
        )

    assert not destination.exists()


@pytest.mark.asyncio
async def test_save_upload_file_rejects_invalid_pdf_signature(tmp_path):
    destination = tmp_path / "paper.pdf"
    upload = make_upload("paper.pdf", "application/pdf", b"not a pdf")

    # 2026-12-10：校验报错改中文（英文报错用户看不懂）
    with pytest.raises(UploadValidationError, match="不是有效的 PDF"):
        await save_upload_file(
            upload,
            destination,
            file_type="pdf",
            allowed_extensions={"pdf"},
            max_size_bytes=1024,
        )

    assert not destination.exists()


@pytest.mark.asyncio
async def test_save_upload_file_reclassifies_fake_pdf_as_docx(tmp_path):
    """政府网站常见「Word 内容存成 .pdf 扩展名」：按内容重判为 docx。"""
    payload = make_office_payload("word/document.xml")
    destination = tmp_path / "tender.pdf"
    upload = make_upload("tender.pdf", "application/pdf", payload)

    stored = await save_upload_file(
        upload,
        destination,
        file_type="pdf",
        allowed_extensions={"pdf", "docx"},
        max_size_bytes=1024 * 1024,
    )

    # 返回按内容核验后的类型；存储文件名保持调用方传入的路径
    assert stored.file_type == "docx"
    assert stored.path == destination
    assert destination.exists()


@pytest.mark.asyncio
async def test_save_upload_file_rejects_oversized_stream(tmp_path):
    destination = tmp_path / "paper.txt"
    upload = make_upload("paper.txt", "text/plain", b"x" * 32)

    with pytest.raises(UploadValidationError, match="size limit"):
        await save_upload_file(
            upload,
            destination,
            file_type="txt",
            allowed_extensions={"txt"},
            max_size_bytes=16,
        )

    assert not destination.exists()
