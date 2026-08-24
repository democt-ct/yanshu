"""pdf-struct（marker sidecar）客户端与块映射单元测试。"""

from pathlib import Path
from unittest.mock import patch

import pytest

from app.services.pdf_struct_client import (
    map_struct_to_parsed,
    parse_with_pdf_struct,
)


class TestMapStructToParsed:
    def test_maps_blocks_with_kind_and_page(self):
        payload = {
            "metadata": {"title": "Paper"},
            "blocks": [
                {"kind": "heading", "text": "Abstract", "page": 1},
                {"kind": "text", "text": "Body text.", "page": 1},
                {"kind": "table", "text": "| a | b |", "page": 2},
                {"kind": "figure", "text": "[图1] 架构图", "page": 3},
                {"kind": "formula", "text": "E=mc^2", "page": 3},
            ],
        }
        parsed = map_struct_to_parsed(payload)
        kinds = [s["kind"] for s in parsed.sections]
        assert kinds == ["heading", "text", "table", "figure", "formula"]
        assert parsed.sections[0]["type"] == "heading"
        assert parsed.sections[2]["type"] == "paragraph"
        assert parsed.sections[2]["page"] == 2
        assert parsed.metadata["title"] == "Paper"

    def test_unknown_kind_falls_back_to_text(self):
        payload = {"metadata": {}, "blocks": [{"kind": "unknown", "text": "x"}]}
        parsed = map_struct_to_parsed(payload)
        assert parsed.sections[0]["kind"] == "text"

    def test_empty_blocks_raises(self):
        # fail-closed：空结果视为解析失败
        with pytest.raises(ValueError):
            map_struct_to_parsed({"metadata": {}, "blocks": []})

    def test_empty_text_raises(self):
        with pytest.raises(ValueError):
            map_struct_to_parsed({"metadata": {}, "blocks": [{"kind": "text", "text": "  "}]})


class TestParseWithPdfStruct:
    def test_posts_pdf_and_returns_json(self, tmp_path: Path):
        f = tmp_path / "p.pdf"
        f.write_bytes(b"%PDF-1.4 x")
        mock_response = type("R", (), {"raise_for_status": lambda self: None, "json": lambda self: {"blocks": []}})()
        with patch("httpx.Client") as mock_client:
            mock_client.return_value.__enter__ = lambda self: self
            mock_client.return_value.__exit__ = lambda *a: None
            mock_client.return_value.post.return_value = mock_response
            out = parse_with_pdf_struct(f, "http://pdf-struct:8001")
        assert out == {"blocks": []}
        posted = mock_client.return_value.post.call_args
        assert posted[0][0] == "http://pdf-struct:8001/parse"
        assert "file" in posted[1]["files"]
