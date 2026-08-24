"""图片元数据剥离单元测试：JPEG EXIF/XMP/IPTC、PNG 辅助块。"""

from pathlib import Path

from app.services.image_sanitizer import _strip_jpeg, _strip_png, strip_metadata

_SOI = b"\xff\xd8"
_EOI = b"\xff\xd9"


def _jpeg_seg(marker: int, payload: bytes) -> bytes:
    length = len(payload) + 2
    return bytes([0xFF, marker]) + length.to_bytes(2, "big") + payload


class TestStripJpeg:
    def test_exif_app1_removed(self):
        data = _SOI + _jpeg_seg(0xE1, b"Exif\x00\x00" + b"\x00" * 12) + _EOI
        out = _strip_jpeg(data)
        assert out == _SOI + _EOI

    def test_xmp_app1_removed(self):
        xmp = b"http://ns.adobe.com/xap/1.0/\x00" + b"<x:xmpmeta/>"
        data = _SOI + _jpeg_seg(0xE1, xmp) + _EOI
        assert _strip_jpeg(data) == _SOI + _EOI

    def test_non_exif_app1_kept(self):
        app1 = b"JFIF\x00" + b"\x00" * 8
        data = _SOI + _jpeg_seg(0xE1, app1) + _EOI
        assert _strip_jpeg(data) == data

    def test_pixel_segments_kept(self):
        sos = _jpeg_seg(0xDA, b"\x00" * 8)  # SOS，像素数据紧随
        data = _SOI + _jpeg_seg(0xE1, b"Exif\x00\x00" + b"\x00" * 12) + sos + b"\x01\x02\x03" + _EOI
        out = _strip_jpeg(data)
        assert _SOI + sos + b"\x01\x02\x03" + _EOI == out

    def test_missing_soi_returns_unchanged(self):
        assert _strip_jpeg(b"not a jpeg") == b"not a jpeg"


def _png_chunk(ctype: bytes, data: bytes) -> bytes:
    return len(data).to_bytes(4, "big") + ctype + data + b"\x00\x00\x00\x00"


_PNG_SIG = b"\x89PNG\r\n\x1a\n"


class TestStripPng:
    def test_metadata_chunks_removed_pixels_kept(self):
        data = (
            _PNG_SIG
            + _png_chunk(b"IHDR", b"\x00" * 13)
            + _png_chunk(b"tEXt", b"Comment\x00secret")
            + _png_chunk(b"eXIf", b"\x00" * 4)
            + _png_chunk(b"IDAT", b"\x01\x02\x03")
            + _png_chunk(b"IEND", b"")
        )
        out = _strip_png(data)
        assert b"tEXt" not in out
        assert b"eXIf" not in out
        assert b"IDAT" in out
        assert b"IEND" in out

    def test_non_metadata_chunks_kept(self):
        data = _PNG_SIG + _png_chunk(b"IHDR", b"\x00" * 13) + _png_chunk(b"IDAT", b"\x01") + _png_chunk(b"IEND", b"")
        assert _strip_png(data) == data

    def test_not_png_returns_unchanged(self):
        assert _strip_png(b"nope") == b"nope"


class TestStripMetadataFile:
    def test_strips_in_place(self, tmp_path: Path):
        f = tmp_path / "x.png"
        f.write_bytes(
            _PNG_SIG
            + _png_chunk(b"IHDR", b"\x00" * 13)
            + _png_chunk(b"tEXt", b"Comment\x00secret")
            + _png_chunk(b"IDAT", b"\x01")
            + _png_chunk(b"IEND", b"")
        )
        strip_metadata(f, "png")
        assert b"tEXt" not in f.read_bytes()

    def test_non_image_is_noop(self, tmp_path: Path):
        f = tmp_path / "a.txt"
        f.write_text("hello", encoding="utf-8")
        strip_metadata(f, "txt")  # 不应抛异常
        assert f.read_text(encoding="utf-8") == "hello"
