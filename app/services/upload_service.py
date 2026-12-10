"""Shared, streaming validation and persistence for uploaded files."""

from __future__ import annotations

import os
import zipfile
from dataclasses import dataclass
from pathlib import Path

import aiofiles
from fastapi import UploadFile

CHUNK_SIZE = 1024 * 1024

CONTENT_TYPES: dict[str, set[str]] = {
    "pdf": {"application/pdf"},
    "docx": {"application/vnd.openxmlformats-officedocument.wordprocessingml.document"},
    "txt": {"text/plain"},
    "csv": {"text/csv", "application/csv", "text/plain", "application/vnd.ms-excel"},
    "zip": {"application/zip", "application/x-zip-compressed"},
    "pptx": {"application/vnd.openxmlformats-officedocument.presentationml.presentation"},
    "xlsx": {"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"},
    "png": {"image/png"},
    "jpg": {"image/jpeg"},
    "jpeg": {"image/jpeg"},
    "html": {"text/html"},
}

OFFICE_PARTS = {
    "docx": "word/document.xml",
    "pptx": "ppt/presentation.xml",
    "xlsx": "xl/workbook.xml",
}

IMAGE_TYPES = {"png", "jpg", "jpeg"}


class UploadValidationError(ValueError):
    """Raised when an uploaded file does not satisfy the upload policy."""


@dataclass(frozen=True)
class StoredUpload:
    """The path, verified size, and signature-verified type of a persisted upload."""

    path: Path
    size: int
    # 按文件内容核验后的类型：与声明类型不一致时是重判结果（如 .pdf 实为 docx）
    file_type: str = ""


def get_file_extension(filename: str | None) -> str:
    """Return a normalized filename extension without trusting the path."""
    name = (filename or "").strip()
    return name.rsplit(".", 1)[-1].lower() if "." in name else ""


def validate_upload_metadata(
    upload: UploadFile,
    file_type: str,
    allowed_extensions: set[str],
) -> None:
    """Validate extension and browser-declared MIME type before writing a file."""
    if file_type not in allowed_extensions:
        supported = ", ".join(sorted(allowed_extensions))
        raise UploadValidationError(f"Unsupported file type. Allowed types: {supported}")

    expected_types = CONTENT_TYPES[file_type]
    if upload.content_type not in expected_types:
        allowed_mimes = ", ".join(sorted(expected_types))
        raise UploadValidationError(
            f"Invalid MIME type for .{file_type}. Expected: {allowed_mimes}"
        )


def _classify_zip_payload(path: Path) -> str:
    """zip 头的 Office 文档按内部部件重判：docx / xlsx / pptx，其余返回空串。"""
    try:
        with zipfile.ZipFile(path) as archive:
            names = set(archive.namelist())
            for file_type, required_part in OFFICE_PARTS.items():
                if required_part in names:
                    return file_type
    except zipfile.BadZipFile:
        return ""
    return ""


def _validate_file_signature(path: Path, file_type: str) -> str:
    """Confirm that the on-disk payload matches its claimed type.

    Returns:
        核验后的类型；与声明一致时返回原值。声明为 pdf 但内容是
        Office/zip 包时返回重判结果（docx/xlsx），由调用方改走对应解析。
    """
    with path.open("rb") as payload:
        header = payload.read(8)
        text_sample = payload.read(65528) if file_type in ("txt", "csv", "html") else b""

    if file_type == "pdf":
        if header.startswith(b"%PDF-"):
            return "pdf"
        if header.startswith(b"PK\x03\x04"):
            # 政府网站常见「Word/Excel 内容存成 .pdf 扩展名」：按真实内容重判
            reclassified = _classify_zip_payload(path)
            if reclassified:
                return reclassified
            raise UploadValidationError(
                "文件内容与 .pdf 扩展名不符（不是 PDF，也不是可识别的 Word/Excel 文档），"
                "请核对文件本身或改用真实格式上传。"
            )
        raise UploadValidationError("文件内容不是有效的 PDF，无法入库。")

    if file_type in ("txt", "csv"):
        sample = header + text_sample
        for encoding in ("utf-8", "utf-8-sig", "gb18030"):
            try:
                sample.decode(encoding)
                return
            except UnicodeDecodeError:
                continue
        raise UploadValidationError("The text file must use UTF-8 or a supported GB encoding.")

    if file_type in IMAGE_TYPES:
        if header.startswith(b"\x89PNG\r\n\x1a\n") or header.startswith(b"\xff\xd8\xff"):
            return
        raise UploadValidationError("The uploaded file is not a valid PNG or JPEG image.")

    if file_type == "html":
        sample = header + text_sample
        try:
            sample.decode("utf-8", errors="strict")
            return
        except UnicodeDecodeError:
            pass
        try:
            sample.decode("gb18030")
            return
        except UnicodeDecodeError as exc:
            raise UploadValidationError(
                "The HTML file must use UTF-8 or a supported GB encoding."
            ) from exc

    if not header.startswith(b"PK\x03\x04"):
        raise UploadValidationError(f"The uploaded file is not a valid .{file_type} archive.")

    try:
        with zipfile.ZipFile(path) as archive:
            if archive.testzip() is not None:
                raise UploadValidationError("The uploaded archive is corrupt.")
            required_part = OFFICE_PARTS.get(file_type)
            if required_part and required_part not in archive.namelist():
                raise UploadValidationError(
                    f"The uploaded file is not a valid .{file_type} document."
                )
    except zipfile.BadZipFile as exc:
        raise UploadValidationError("The uploaded archive is corrupt.") from exc


async def save_upload_file(
    upload: UploadFile,
    destination: Path,
    *,
    file_type: str,
    allowed_extensions: set[str],
    max_size_bytes: int,
) -> StoredUpload:
    """Stream, validate, and atomically persist an uploaded file."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = destination.with_name(f".{destination.name}.uploading")
    total_size = 0

    try:
        validate_upload_metadata(upload, file_type, allowed_extensions)
        async with aiofiles.open(temporary_path, "wb") as output:
            while chunk := await upload.read(CHUNK_SIZE):
                total_size += len(chunk)
                if total_size > max_size_bytes:
                    raise UploadValidationError(
                        "The uploaded file exceeds the configured size limit."
                    )
                await output.write(chunk)

        if total_size == 0:
            raise UploadValidationError("The uploaded file is empty.")
        verified_type = _validate_file_signature(temporary_path, file_type) or file_type
        os.replace(temporary_path, destination)
        # 图片入库前剥离 EXIF/GPS 等隐私元数据（无损，失败不阻断上传）
        if verified_type in IMAGE_TYPES:
            from app.services.image_sanitizer import strip_metadata

            strip_metadata(destination, verified_type)
        return StoredUpload(path=destination, size=total_size, file_type=verified_type)
    except Exception:
        temporary_path.unlink(missing_ok=True)
        raise
    finally:
        await upload.close()
