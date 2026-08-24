"""多模态解析（网页 HTML / 图片视觉描述）与上传签名校验单元测试。"""

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from app.services.document_parser import DocumentParseError, parse_document
from app.services.upload_service import UploadValidationError, _validate_file_signature

_SAMPLE_HTML = """<!DOCTYPE html>
<html><head><title>Deep Clustering Survey Notes</title></head>
<body>
<nav>Home | About | Contact</nav>
<article>
<h1>Deep Clustering Survey Notes</h1>
<p>Deep clustering jointly learns representations and cluster assignments with neural networks.
This note summarizes DEC, IDEC and contrastive clustering approaches for representation learning.</p>
<p>Compared with traditional clustering methods such as K-means and spectral clustering,
deep clustering scales better to high-dimensional image and text data.</p>
</article>
<footer>Copyright 2026</footer>
</body></html>"""


class TestParseHtml:
    def test_extracts_main_text(self, tmp_path: Path):
        f = tmp_path / "page.html"
        f.write_text(_SAMPLE_HTML, encoding="utf-8")
        parsed = parse_document(f, "html")
        assert "Deep clustering" in parsed.text
        assert "contrastive clustering" in parsed.text
        assert parsed.metadata["source"] == "html"
        assert parsed.sections

    def test_title_extracted(self, tmp_path: Path):
        f = tmp_path / "page.html"
        f.write_text(_SAMPLE_HTML, encoding="utf-8")
        parsed = parse_document(f, "html")
        assert "Deep Clustering" in (parsed.metadata.get("title") or "")

    def test_empty_page_raises(self, tmp_path: Path):
        f = tmp_path / "empty.html"
        f.write_text("<html><body></body></html>", encoding="utf-8")
        with pytest.raises(DocumentParseError):
            parse_document(f, "html")


class TestParseImage:
    def _mock_vision_response(self, text: str):
        response = MagicMock()
        response.raise_for_status = MagicMock()
        response.json.return_value = {"choices": [{"message": {"content": text}}]}
        return response

    def _patch_settings(self):
        """_parse_image 需要显式配置视觉模型接入。"""
        from app.config import get_settings

        settings = get_settings()
        return patch.object(settings, "vision_base_url", "http://vision.test/v1"), patch.object(
            settings, "vision_api_key", "sk-vision"
        )

    def test_vision_structured_output(self, tmp_path: Path):
        f = tmp_path / "fig.png"
        f.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 64)
        payload = (
            '{"safe": true, "category": "chart", '
            '"caption": "这是一张折线图，横轴为训练轮数，纵轴为 mAP。", '
            '"text_ocr": "mAP 0.8", "unsafe_reason": ""}'
        )
        vurl, vkey = self._patch_settings()
        with vurl, vkey, patch(
            "httpx.post", return_value=self._mock_vision_response(payload)
        ):
            parsed = parse_document(f, "png")
        assert "这是一张折线图" in parsed.text
        assert "mAP 0.8" in parsed.text  # OCR 文字并入向量文本
        assert parsed.metadata["source"] == "image"
        assert parsed.metadata["safe"] is True
        assert parsed.metadata["category"] == "chart"

    def test_unsafe_image_flagged(self, tmp_path: Path):
        f = tmp_path / "fig.jpg"
        f.write_bytes(b"\xff\xd8\xff" + b"0" * 64)
        payload = (
            '{"safe": false, "category": "photo", '
            '"caption": "图片描述", "text_ocr": "", "unsafe_reason": "涉黄"}'
        )
        vurl, vkey = self._patch_settings()
        with vurl, vkey, patch(
            "httpx.post", return_value=self._mock_vision_response(payload)
        ):
            parsed = parse_document(f, "jpg")
        assert parsed.metadata["safe"] is False
        assert parsed.metadata["unsafe_reason"] == "涉黄"
        # 仍产出描述文本（个人库可见 + 标记拦截）
        assert parsed.text == "图片描述"

    def test_vision_requires_explicit_config(self, tmp_path: Path):
        """未配置 VISION_BASE_URL/API_KEY 时不得回退 embedding/LLM 配置。"""
        from app.config import get_settings

        settings = get_settings()
        f = tmp_path / "fig.png"
        f.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 64)
        with (
            patch.object(settings, "vision_base_url", None),
            patch.object(settings, "vision_api_key", None),
            pytest.raises(DocumentParseError, match="VISION_BASE_URL"),
        ):
            parse_document(f, "png")

    def test_invalid_json_raises(self, tmp_path: Path):
        f = tmp_path / "fig.png"
        f.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 64)
        vurl, vkey = self._patch_settings()
        with vurl, vkey, patch(
            "httpx.post", return_value=self._mock_vision_response("这不是 JSON")
        ), pytest.raises(DocumentParseError):
            parse_document(f, "png")

    def test_empty_vision_response_raises(self, tmp_path: Path):
        f = tmp_path / "fig.jpg"
        f.write_bytes(b"\xff\xd8\xff" + b"0" * 64)
        vurl, vkey = self._patch_settings()
        with vurl, vkey, patch(
            "httpx.post", return_value=self._mock_vision_response("  ")
        ), pytest.raises(DocumentParseError):
            parse_document(f, "jpg")


class TestSignatureValidation:
    def test_png_magic_ok(self, tmp_path: Path):
        f = tmp_path / "a.png"
        f.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)
        _validate_file_signature(f, "png")

    def test_jpeg_magic_ok(self, tmp_path: Path):
        f = tmp_path / "a.jpg"
        f.write_bytes(b"\xff\xd8\xff\xe0" + b"0" * 32)
        _validate_file_signature(f, "jpg")

    def test_fake_png_rejected(self, tmp_path: Path):
        f = tmp_path / "a.png"
        f.write_bytes(b"not an image at all, just text bytes")
        with pytest.raises(UploadValidationError):
            _validate_file_signature(f, "png")

    def test_html_utf8_ok(self, tmp_path: Path):
        f = tmp_path / "a.html"
        f.write_text("<html><body>正文内容</body></html>", encoding="utf-8")
        _validate_file_signature(f, "html")

    def test_html_binary_rejected(self, tmp_path: Path):
        f = tmp_path / "a.html"
        f.write_bytes(b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 4)
        with pytest.raises(UploadValidationError):
            _validate_file_signature(f, "html")
