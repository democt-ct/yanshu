"""Tests for shared upload validation and streaming persistence."""

from io import BytesIO

import pytest
from fastapi import UploadFile
from starlette.datastructures import Headers

from app.services.upload_service import UploadValidationError, save_upload_file


def make_upload(filename: str, content_type: str, payload: bytes) -> UploadFile:
    """Create an in-memory UploadFile with an explicit browser MIME type."""
    return UploadFile(
        file=BytesIO(payload),
        filename=filename,
        headers=Headers({"content-type": content_type}),
    )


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

    with pytest.raises(UploadValidationError, match="valid PDF"):
        await save_upload_file(
            upload,
            destination,
            file_type="pdf",
            allowed_extensions={"pdf"},
            max_size_bytes=1024,
        )

    assert not destination.exists()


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
