"""共享文献方向自动审核单元测试（embedding/LLM 均 mock，不依赖外部 API）。"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services import document_audit_service as audit
from app.services.document_parser import ParsedDocument


def _parsed_with_abstract(abstract: str, heading: str = "Abstract") -> ParsedDocument:
    return ParsedDocument(
        text=f"Title\n{abstract}",
        metadata={"title": "Paper Title"},
        sections=[
            {"type": "heading", "text": heading, "page": 1},
            {"type": "paragraph", "text": abstract, "page": 1},
            {"type": "heading", "text": "1. Introduction", "page": 1},
            {"type": "paragraph", "text": "Body text.", "page": 1},
        ],
    )


_LONG_ABSTRACT = (
    "This paper proposes a novel YOLO-based object detection method for PCB "
    "defect inspection. We improve the feature pyramid network and achieve "
    "state-of-the-art mAP on our dataset."
)


class TestExtractAbstract:
    def test_from_abstract_heading(self):
        parsed = _parsed_with_abstract(_LONG_ABSTRACT)
        assert audit._extract_abstract(parsed) == _LONG_ABSTRACT

    def test_stops_at_next_heading(self):
        parsed = _parsed_with_abstract(_LONG_ABSTRACT)
        result = audit._extract_abstract(parsed)
        assert "Body text" not in result

    def test_fallback_regex_span(self):
        # 无 sections 时从全文中定位 abstract…introduction 区间
        text = f"Some Journal\nAbstract {_LONG_ABSTRACT}\n1. Introduction\nBody"
        parsed = ParsedDocument(text=text, metadata={}, sections=[])
        result = audit._extract_abstract(parsed)
        assert "YOLO-based object detection" in result
        assert "Body" not in result

    def test_too_short_returns_empty(self):
        parsed = ParsedDocument(text="short", metadata={}, sections=[])
        assert audit._extract_abstract(parsed) == ""


def _unit_vec(i: int, dim: int = 8) -> list[float]:
    v = [0.0] * dim
    v[i] = 1.0
    return v


class TestClassify:
    """用正交单位向量精确控制相似度：命中方向=1.0，其余=0.0。"""

    def _mock_embeddings(self, query_vec, profile_vecs):
        """profile_vecs: {direction: vec}；按调用顺序返回 query + 缺失画像。"""

        async def fake_embed(texts):
            results = []
            for t in texts:
                matched = None
                for d, vec in profile_vecs.items():
                    if audit._profile_reference_text(d) == t:
                        matched = vec
                        break
                results.append(matched if matched is not None else query_vec)
            return results

        return fake_embed

    def _doc(self, direction="object_detection"):
        doc = MagicMock()
        doc.research_direction = direction
        doc.title = "PCB defect detection"
        doc.file_path = "/tmp/x.pdf"
        doc.file_type = "pdf"
        return doc

    @pytest.mark.asyncio
    async def test_auto_approved_when_high_similarity(self, tmp_path):
        directions = list(audit.DIRECTION_AUDIT_PROFILES)
        profiles = {d: _unit_vec(i + 1) for i, d in enumerate(directions)}
        doc = self._doc()
        f = tmp_path / "x.pdf"
        f.write_text("fake")
        doc.file_path = str(f)

        with (
            patch.object(
                audit, "parse_document", return_value=_parsed_with_abstract(_LONG_ABSTRACT)
            ),
            patch.object(
                audit, "embed_texts", side_effect=self._mock_embeddings(_unit_vec(1), profiles)
            ),
            patch.object(audit, "_profile_embeddings", {}),
        ):
            status, reason = await audit._classify(doc)
        assert status == "auto_approved"
        assert "1.00" in reason

    @pytest.mark.asyncio
    async def test_rejected_with_better_direction_suggestion(self, tmp_path):
        directions = list(audit.DIRECTION_AUDIT_PROFILES)
        profiles = {d: _unit_vec(i + 1) for i, d in enumerate(directions)}
        doc = self._doc(direction="object_detection")
        f = tmp_path / "x.pdf"
        f.write_text("fake")
        doc.file_path = str(f)

        # 查询向量与 embodied_intelligence（最后一个方向）完全重合
        with (
            patch.object(
                audit, "parse_document", return_value=_parsed_with_abstract(_LONG_ABSTRACT)
            ),
            patch.object(
                audit,
                "embed_texts",
                side_effect=self._mock_embeddings(_unit_vec(len(directions)), profiles),
            ),
            patch.object(audit, "_profile_embeddings", {}),
        ):
            status, reason = await audit._classify(doc)
        assert status == "rejected"
        assert "具身智能" in reason

    @pytest.mark.asyncio
    async def test_band_goes_to_llm(self, tmp_path):
        directions = list(audit.DIRECTION_AUDIT_PROFILES)
        profiles = {d: _unit_vec(i + 1) for i, d in enumerate(directions)}
        doc = self._doc()
        f = tmp_path / "x.pdf"
        f.write_text("fake")
        doc.file_path = str(f)

        # 与目标方向相似度 0.5（0.45~0.62 之间）：构造单位向量叠加
        import math

        target = profiles["object_detection"]
        other = _unit_vec(0)
        query = [0.5 * t + math.sqrt(0.75) * o for t, o in zip(target, other, strict=False)]

        with (
            patch.object(
                audit, "parse_document", return_value=_parsed_with_abstract(_LONG_ABSTRACT)
            ),
            patch.object(audit, "embed_texts", side_effect=self._mock_embeddings(query, profiles)),
            patch.object(audit, "_profile_embeddings", {}),
            patch.object(audit, "_llm_judge", new=AsyncMock(return_value=(True, "属于目标检测"))),
        ):
            status, reason = await audit._classify(doc)
        assert status == "auto_approved"
        assert "LLM" in reason

    @pytest.mark.asyncio
    async def test_pending_when_no_abstract(self, tmp_path):
        doc = self._doc()
        f = tmp_path / "x.pdf"
        f.write_text("fake")
        doc.file_path = str(f)

        empty = ParsedDocument(text="", metadata={}, sections=[])
        with patch.object(audit, "parse_document", return_value=empty):
            status, reason = await audit._classify(doc)
        assert status == "pending"
        assert "摘要" in reason

    @pytest.mark.asyncio
    async def test_audit_disabled(self):
        doc = self._doc()
        with patch.object(audit.settings, "audit_enabled", False):
            status, _ = await audit._classify(doc)
        assert status == "auto_approved"


class TestAuditEntryPoint:
    @pytest.mark.asyncio
    async def test_personal_document_skipped(self):
        doc = MagicMock()
        doc.visibility = "personal"
        db = AsyncMock()
        result = await audit.audit_document_direction(db, doc)
        assert result.review_status != "pending"  # 未被触碰（MagicMock 原样返回）
        db.flush.assert_not_called()

    @pytest.mark.asyncio
    async def test_exception_degrades_to_pending(self):
        doc = MagicMock()
        doc.visibility = "shared"
        doc.research_direction = "object_detection"
        doc.id = "abc"
        db = AsyncMock()
        with patch.object(audit, "_classify", side_effect=RuntimeError("boom")):
            result = await audit.audit_document_direction(db, doc)
        assert result.review_status == "pending"
        assert "异常" in result.review_reason
        assert result.reviewed_at is not None
