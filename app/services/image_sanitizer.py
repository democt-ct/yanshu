"""图片元数据无损剥离：移除 JPEG/PNG 中的 EXIF、XMP、IPTC 等隐私元数据。

采用「字节级段/块过滤」而非重编码：只删除元数据段，不动像素数据，
既避免重编码带来的画质/分辨率损失，也不引入 Pillow 等新依赖。
"""

from __future__ import annotations

import logging
from pathlib import Path

logger = logging.getLogger(__name__)

_JPEG_APP1 = b"Exif\x00\x00"
_JPEG_APP1_XMP = b"http://ns.adobe.com/xap/1.0/\x00"
_PNG_DROP_CHUNKS = {b"eXIf", b"tEXt", b"zTXt", b"iTXt", b"tIME"}


def _strip_jpeg(data: bytes) -> bytes:
    """删除 JPEG 的 APP1(Exif/XMP) 与 APP13(IPTC) 段，保留 SOI/EOI 与像素段。"""
    if len(data) < 4 or data[:2] != b"\xff\xd8":
        return data
    out = bytearray(data[:2])  # SOI
    i = 2
    n = len(data)
    while i + 1 < n:
        if data[i] != 0xFF:
            out += data[i:]
            break
        marker = data[i + 1]
        # 无长度段：SOI/EOI/RSTn
        if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
            out += data[i : i + 2]
            i += 2
            continue
        if i + 3 >= n:
            out += data[i:]
            break
        length = (data[i + 2] << 8) | data[i + 3]
        seg_end = i + 2 + length
        if seg_end > n:
            out += data[i:]
            break
        payload = data[i + 4 : seg_end]
        strip = (marker == 0xE1 and (
            payload.startswith(_JPEG_APP1) or payload.startswith(_JPEG_APP1_XMP)
        )) or marker == 0xED
        if not strip:
            out += data[i:seg_end]
        i = seg_end
    return bytes(out)


def _strip_png(data: bytes) -> bytes:
    """删除 PNG 的 eXIf/tEXt/zTXt/iTXt/tIME 辅助块，保留像素与色彩块。"""
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        return data
    out = bytearray(data[:8])
    i = 8
    n = len(data)
    while i + 12 <= n:
        length = int.from_bytes(data[i : i + 4], "big")
        ctype = data[i + 4 : i + 8]
        end = i + 12 + length
        if end > n:
            out += data[i:]
            break
        if ctype not in _PNG_DROP_CHUNKS:
            out += data[i:end]
        i = end
    return bytes(out)


def strip_metadata(path: Path, file_type: str) -> None:
    """就地剥离图片元数据；失败时保留原文件并记录告警，不阻断上传。"""
    try:
        original = path.read_bytes()
        if file_type in ("jpg", "jpeg"):
            cleaned = _strip_jpeg(original)
        elif file_type == "png":
            cleaned = _strip_png(original)
        else:
            return
        if cleaned != original:
            path.write_bytes(cleaned)
            logger.info("已剥离图片元数据: %s", path.name)
    except Exception:
        logger.exception("图片元数据剥离失败，保留原文件: %s", path.name)
