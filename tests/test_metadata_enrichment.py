"""DOI → Crossref 元数据回填单元测试（外部调用一律 mock）。"""

from unittest.mock import AsyncMock, patch

import pytest

from app.services.document_parser import ParsedDocument
from app.services.metadata_enrichment_service import enrich_metadata, extract_doi


class TestExtractDoi:
    def test_from_metadata(self):
        parsed = ParsedDocument(text="no doi here", metadata={"doi": "10.1234/abcd"})
        assert extract_doi(parsed) == "10.1234/abcd"

    def test_from_text(self):
        parsed = ParsedDocument(text="see https://doi.org/10.1000/xyz123 for details", metadata={})
        assert extract_doi(parsed) == "10.1000/xyz123"

    def test_trailing_punctuation_cleaned(self):
        parsed = ParsedDocument(text="doi: 10.1109/CVPR.2024.00001).", metadata={})
        assert extract_doi(parsed) == "10.1109/CVPR.2024.00001"

    def test_none_when_absent(self):
        parsed = ParsedDocument(text="no identifier here", metadata={})
        assert extract_doi(parsed) is None


def _crossref_message() -> dict:
    return {
        "title": ["Real-time defect detection"],
        "container-title": ["CVPR"],
        "issued": {"date-parts": [[2024]]},
        "author": [{"given": "Alice", "family": "Wang"}],
    }


class TestEnrichMetadata:
    def _patch(self):
        from app.config import get_settings

        settings = get_settings()
        return patch.object(settings, "metadata_enrichment_enabled", True)

    @pytest.mark.asyncio
    async def test_backfills_only_missing(self):
        parsed = ParsedDocument(
            text="10.1000/abc",
            metadata={"title": "已存在标题", "year": 2020},
        )
        message = _crossref_message()
        with (
            self._patch(),
            patch(
                "app.services.metadata_enrichment_service.fetch_crossref",
                new=AsyncMock(return_value=message),
            ),
        ):
            out = await enrich_metadata(parsed)
        # 已有 title/year 不覆盖；journal/author 回填
        assert "title" not in out
        assert "year" not in out
        assert out["journal"] == "CVPR"
        assert out["author"] == "Alice Wang"

    @pytest.mark.asyncio
    async def test_crossref_failure_returns_empty(self):
        parsed = ParsedDocument(text="10.1000/abc", metadata={})
        with (
            self._patch(),
            patch(
                "app.services.metadata_enrichment_service.fetch_crossref",
                new=AsyncMock(return_value=None),
            ),
        ):
            out = await enrich_metadata(parsed)
        assert out == {}

    @pytest.mark.asyncio
    async def test_no_doi_returns_empty(self):
        parsed = ParsedDocument(text="no doi", metadata={})
        with self._patch():
            out = await enrich_metadata(parsed)
        assert out == {}

    @pytest.mark.asyncio
    async def test_disabled_returns_empty(self):
        from app.config import get_settings

        settings = get_settings()
        parsed = ParsedDocument(text="10.1000/abc", metadata={})
        with patch.object(settings, "metadata_enrichment_enabled", False):
            out = await enrich_metadata(parsed)
        assert out == {}
