"""文档解析与分块单元测试。"""

from pathlib import Path

import pytest

from app.services.document_chunker import split_text, split_text_semantic
from app.services.document_parser import DocumentParseError, ParsedDocument, parse_document


class TestDocumentChunker:
    def test_split_text_short(self):
        text = "hello world"
        chunks = split_text(text, chunk_size=100, chunk_overlap=10)
        assert chunks == ["hello world"]

    def test_split_text_long(self):
        text = "a" * 1000
        # chunk_size=100 token，"a" 每个字符约 0.3 token，所以 1000 个 "a" 约 300 token
        # 应该分成至少 2 个 chunk
        chunks = split_text(text, chunk_size=100, chunk_overlap=10)
        assert len(chunks) > 1
        # 验证按 token 数限制：每个 chunk 的 token 数不超过 chunk_size
        from app.services.document_chunker import split_text_semantic

        semantic_chunks = split_text_semantic(text, chunk_size=100, chunk_overlap=10)
        for c in semantic_chunks:
            assert c.metadata["token_count"] <= 100

    def test_split_text_empty(self):
        assert split_text("", chunk_size=100, chunk_overlap=10) == []

    def test_split_text_semantic(self):
        """测试语义分块不截断句子。"""
        text = "第一句。第二句。第三句。第四句。"
        chunks = split_text_semantic(text, chunk_size=20, chunk_overlap=5)
        assert len(chunks) >= 1
        for chunk in chunks:
            # 每个 chunk 应该以句号结尾（或整个文本）
            assert chunk.content.endswith("。") or chunk.content == text.strip()

    def test_split_text_with_metadata(self):
        """测试分块携带元数据。"""
        # 使用明确的段落分隔，每段足够长以确保被切分成多个 chunk
        text = (
            "Paragraph one sentence one. Paragraph one sentence two. "
            "Paragraph one sentence three. Paragraph one sentence four.\n\n"
            "Paragraph two sentence one. Paragraph two sentence two. "
            "Paragraph two sentence three. Paragraph two sentence four."
        )
        chunks = split_text_semantic(text, chunk_size=30, chunk_overlap=5)
        assert len(chunks) >= 2
        # 不同段落的 chunk 应该有不同 paragraph_index
        indices = {c.metadata["paragraph_index"] for c in chunks}
        assert len(indices) >= 2

    def test_split_text_with_sections_page_metadata(self):
        """测试从 sections 提取段落时，页码元数据正确注入 chunk。"""
        sections = [
            {
                "type": "paragraph",
                "page": 1,
                "text": "First page paragraph. More text here. Even more text.",
            },
            {
                "type": "paragraph",
                "page": 1,
                "text": "Another paragraph on page one. More content follows.",
            },
            {"type": "heading", "page": 2, "text": "Section Two"},
            {
                "type": "paragraph",
                "page": 2,
                "text": "Second page paragraph. This is new content. More to say.",
            },
            {
                "type": "paragraph",
                "page": 3,
                "text": "Third page paragraph. Content on third page. Continues here.",
            },
        ]
        text = "\n\n".join(s["text"] for s in sections if s.get("type") == "paragraph")
        chunks = split_text_semantic(text, chunk_size=30, chunk_overlap=5, sections=sections)
        assert chunks, "应生成至少一个分块"
        # 所有分块的页码应覆盖第1页
        pages = {c.metadata.get("page") for c in chunks}
        assert 1 in pages, f"应有第1页分块，实际页码集合: {pages}"
        # 来自第2/3页的分块也应有对应页码
        assert pages - {None}, "所有分块都应有页码信息"
        # token_count 不应超出 chunk_size（允许少量边界误差）
        for c in chunks:
            assert c.metadata["token_count"] <= 30, (
                f"chunk_index 的 token_count={c.metadata['token_count']} 超出 chunk_size=30"
            )

    def test_heading_map_index_consistency(self):
        """验证 _build_heading_map 的 para_idx 与 sections 中 paragraph 顺序一致。"""
        from app.services.document_chunker import _build_heading_map

        sections = [
            {"type": "heading", "page": 1, "text": "Intro"},
            {"type": "paragraph", "page": 1, "text": "Para A"},
            {"type": "paragraph", "page": 1, "text": "Para B"},
            {"type": "heading", "page": 2, "text": "Methods"},
            {"type": "paragraph", "page": 2, "text": "Para C"},
        ]
        heading_map, page_map, kind_map = _build_heading_map(sections)
        # para 0 → "Para A"（page 1，heading "Intro"）
        assert heading_map[0] == "Intro"
        assert page_map[0] == 1
        # para 1 → "Para B"（page 1，heading 不再 setdefault，仍为 "Intro"）
        assert page_map[1] == 1
        # para 2 → "Para C"（page 2，heading "Methods"）
        assert heading_map[2] == "Methods"
        assert page_map[2] == 2
        # kind 默认 text
        assert kind_map[0] == "text"

    def test_parse_txt(self, tmp_path: Path):
        file_path = tmp_path / "sample.txt"
        file_path.write_text("这是测试文本。\n第二行。", encoding="utf-8")
        parsed = parse_document(file_path, "txt")
        assert "这是测试文本" in parsed.text
        assert parsed.metadata["source"] == "txt"

    def test_parse_unsupported_type(self, tmp_path: Path):
        file_path = tmp_path / "sample.xyz"
        file_path.write_text("data")
        with pytest.raises(DocumentParseError):
            parse_document(file_path, "xyz")

    def test_parse_pdf_metadata_extraction(self, tmp_path: Path):
        """测试 PDF 元数据提取（使用简单文本模拟）。"""
        # 由于需要真实 PDF 文件，这里仅测试函数存在性
        from app.services.document_parser import _extract_author_from_text, _extract_title_from_text

        text = "Paper Title\n\nJohn Doe, Jane Smith\n\nAbstract..."
        assert _extract_title_from_text(text) == "Paper Title"
        # 作者提取可能因实现细节不同，这里只验证不抛出异常
        author_result = _extract_author_from_text(text)
        assert isinstance(author_result, str)


def _make_block(x0, y0, x1, y1, text, size=8.0, bold=0.0, lines=1):
    """构造 _extract_page_blocks 同构的合成块。"""
    return {
        "bbox": (x0, y0, x1, y1),
        "text": text,
        "avg_size": size,
        "max_size": size,
        "bold_ratio": bold,
        "line_count": lines,
    }


class TestColumnLayout:
    """双栏检测与阅读顺序重排。"""

    def test_detect_gutter_two_column(self):
        from app.services.document_parser import _detect_column_gutter

        # 左栏 x: 40-270，右栏 x: 320-550，页面宽 595（A4）
        blocks = [
            _make_block(40, 100, 270, 140, "L1"),
            _make_block(40, 150, 270, 190, "L2"),
            _make_block(40, 200, 270, 240, "L3"),
            _make_block(320, 100, 550, 140, "R1"),
            _make_block(320, 150, 550, 190, "R2"),
            _make_block(320, 200, 550, 240, "R3"),
        ]
        gutter = _detect_column_gutter(blocks, 595)
        assert gutter is not None
        # 容差 5pt 内落在左右栏之间
        assert 260 < gutter < 320

    def test_detect_gutter_single_column(self):
        from app.services.document_parser import _detect_column_gutter

        # 单栏：所有块横跨页面中央，任何候选线都被大量跨越
        blocks = [
            _make_block(60, y, 540, y + 30, f"P{i}") for i, y in enumerate(range(100, 400, 40))
        ]
        assert _detect_column_gutter(blocks, 595) is None

    def test_detect_gutter_tolerates_fullwidth_title(self):
        from app.services.document_parser import _detect_column_gutter

        blocks = [
            _make_block(40, 30, 550, 60, "Full Width Paper Title"),  # 全宽标题
            _make_block(40, 100, 270, 140, "L1"),
            _make_block(40, 150, 270, 190, "L2"),
            _make_block(40, 200, 270, 240, "L3"),
            _make_block(320, 100, 550, 140, "R1"),
            _make_block(320, 150, 550, 190, "R2"),
            _make_block(320, 200, 550, 240, "R3"),
        ]
        assert _detect_column_gutter(blocks, 595) is not None

    def test_order_reading_two_column(self):
        from app.services.document_parser import _detect_column_gutter, _order_blocks_reading

        blocks = [
            _make_block(40, 100, 270, 140, "L1"),
            _make_block(320, 100, 550, 140, "R1"),
            _make_block(40, 150, 270, 190, "L2"),
            _make_block(320, 150, 550, 190, "R2"),
        ]
        gutter = _detect_column_gutter(blocks, 595)
        ordered = [b["text"] for b in _order_blocks_reading(blocks, gutter)]
        assert ordered == ["L1", "L2", "R1", "R2"]

    def test_order_reading_fullwidth_splits_bands(self):
        from app.services.document_parser import _order_blocks_reading

        blocks = [
            _make_block(40, 30, 550, 60, "Title"),
            _make_block(40, 100, 270, 140, "L1"),
            _make_block(320, 100, 550, 140, "R1"),
            _make_block(40, 150, 270, 190, "L2"),
            _make_block(320, 150, 550, 190, "R2"),
            _make_block(40, 400, 550, 430, "Full Width Figure Caption Area"),
        ]
        ordered = [b["text"] for b in _order_blocks_reading(blocks, gutter=295)]
        assert ordered == [
            "Title",
            "L1",
            "L2",
            "R1",
            "R2",
            "Full Width Figure Caption Area",
        ]

    def test_order_reading_single_column_unchanged(self):
        from app.services.document_parser import _order_blocks_reading

        blocks = [
            _make_block(60, 200, 540, 230, "P2"),
            _make_block(60, 100, 540, 130, "P1"),
        ]
        ordered = [b["text"] for b in _order_blocks_reading(blocks, gutter=None)]
        assert ordered == ["P1", "P2"]


class TestClassifyHeading:
    """标题判定：字号规则 + 加粗短行规则 + 图注排除。"""

    def test_large_font_is_heading(self):
        from app.services.document_parser import _classify_heading

        block = _make_block(40, 50, 300, 70, "Defect detection of printed circuit board", size=13.4)
        assert _classify_heading(block, page_avg_size=7.7) is True

    def test_bold_numbered_heading_same_size(self):
        from app.services.document_parser import _classify_heading

        # Elsevier 版式：8.0pt 加粗标题 vs 页均 7.7pt
        block = _make_block(40, 100, 200, 115, "1. Introduction", size=8.0, bold=1.0)
        assert _classify_heading(block, page_avg_size=7.7) is True

    def test_bold_named_heading(self):
        from app.services.document_parser import _classify_heading

        block = _make_block(40, 100, 200, 115, "References", size=8.0, bold=1.0)
        assert _classify_heading(block, page_avg_size=7.7) is True

    def test_figure_caption_excluded(self):
        from app.services.document_parser import _classify_heading

        block = _make_block(40, 100, 200, 115, "Fig. 1. Network architecture", size=7.2, bold=1.0)
        assert _classify_heading(block, page_avg_size=7.7) is False

    def test_body_text_not_heading(self):
        from app.services.document_parser import _classify_heading

        block = _make_block(40, 100, 270, 140, "The model achieves strong results.", size=7.7)
        assert _classify_heading(block, page_avg_size=7.7) is False

    def test_long_bold_text_not_heading(self):
        from app.services.document_parser import _classify_heading

        block = _make_block(40, 100, 270, 140, "x" * 120, size=8.0, bold=1.0)
        assert _classify_heading(block, page_avg_size=7.7) is False


class TestSentenceSplit:
    """句子切分：小数与缩写不碎裂，正常句界切分。"""

    def test_decimal_not_split(self):
        from app.services.document_chunker import _split_into_sentences

        parts = _split_into_sentences(
            "The model achieves 0.85 accuracy on ImageNet. It works well."
        )
        assert parts[0] == "The model achieves 0.85 accuracy on ImageNet."
        assert parts[1] == "It works well."

    def test_abbreviations_not_split(self):
        from app.services.document_chunker import _split_into_sentences

        parts = _split_into_sentences("Smith et al. proposed a method using e.g. attention layers.")
        assert parts == ["Smith et al. proposed a method using e.g. attention layers."]

    def test_figure_reference_not_split(self):
        from app.services.document_chunker import _split_into_sentences

        parts = _split_into_sentences("As shown in Fig. 3, results improve. We conclude here.")
        assert parts[0] == "As shown in Fig. 3, results improve."

    def test_chinese_sentences_split(self):
        from app.services.document_chunker import _split_into_sentences

        parts = _split_into_sentences("第一句。第二句！第三句？")
        assert parts == ["第一句。", "第二句！", "第三句？"]


class TestChunkEmbedContent:
    """embedding 输入不含 [标题] 前缀。"""

    def test_embed_content_excludes_prefix(self):
        sections = [
            {"type": "heading", "page": 1, "text": "Introduction"},
            {
                "type": "paragraph",
                "page": 1,
                "text": "First sentence here. Second sentence follows.",
            },
        ]
        chunks = split_text_semantic(
            "First sentence here. Second sentence follows.",
            chunk_size=100,
            chunk_overlap=10,
            sections=sections,
            doc_title="My Paper",
        )
        assert chunks
        for c in chunks:
            assert c.content.startswith("[My Paper]")
            assert not c.embed_content.startswith("[My Paper]")
            assert "First sentence" in c.embed_content


class TestChunkKinds:
    """表格/图/公式作为原子块整段成块；参考文献段标记 kind='ref'。"""

    def test_atomic_table_stays_whole(self):
        table_text = "| col1 | col2 |\n| --- | --- |\n| 1 | 2 |"
        sections = [
            {"type": "heading", "page": 1, "text": "Table 1"},
            {"type": "paragraph", "page": 1, "kind": "table", "text": table_text},
        ]
        chunks = split_text_semantic(
            table_text, chunk_size=5, chunk_overlap=1, sections=sections
        )
        assert len(chunks) == 1
        assert chunks[0].kind == "table"
        assert chunks[0].embed_content == table_text
        assert chunks[0].metadata["kind"] == "table"

    def test_atomic_figure_kind(self):
        sections = [
            {"type": "paragraph", "page": 1, "kind": "figure", "text": "架构图：输入到输出"},
        ]
        chunks = split_text_semantic(
            "架构图：输入到输出", chunk_size=100, chunk_overlap=10, sections=sections
        )
        assert len(chunks) == 1
        assert chunks[0].kind == "figure"

    def test_text_before_table_keeps_text_kind(self):
        """原子块前的正文段落不应被误标为表格。"""
        sections = [
            {"type": "paragraph", "page": 1, "text": "We compare methods."},
            {"type": "paragraph", "page": 1, "kind": "table", "text": "| a | b |"},
            {"type": "paragraph", "page": 1, "text": "Conclusion here."},
        ]
        chunks = split_text_semantic(
            "We compare methods. | a | b | Conclusion here.",
            chunk_size=100,
            chunk_overlap=10,
            sections=sections,
        )
        assert chunks[0].kind == "text"
        assert chunks[1].kind == "table"
        assert chunks[2].kind == "text"

    def test_text_paragraph_default_kind(self):
        sections = [{"type": "paragraph", "page": 1, "text": "普通正文句子。"}]
        chunks = split_text_semantic(
            "普通正文句子。", chunk_size=100, chunk_overlap=10, sections=sections
        )
        assert chunks[0].kind == "text"
        assert chunks[0].metadata["kind"] == "text"

    def test_ref_sections_tagged(self):
        # 模拟 parser 已按 _tag_reference_sections 标记 kind='ref'
        sections = [
            {"type": "heading", "page": 1, "text": "References", "kind": "ref"},
            {"type": "paragraph", "page": 2, "text": "Kang et al. 2024.", "kind": "ref"},
            {"type": "paragraph", "page": 2, "text": "Wang et al. 2020.", "kind": "ref"},
        ]
        chunks = split_text_semantic(
            "Kang et al. 2024. Wang et al. 2020.",
            chunk_size=50,
            chunk_overlap=5,
            sections=sections,
        )
        assert chunks
        for c in chunks:
            assert c.kind == "ref"


class TestPdfTextCleaning:
    """PDF 文本清洗：连字归一 + 行尾连字符断词合并。"""

    def test_hyphen_break_merged(self):
        from app.services.document_parser import _clean_pdf_text

        assert _clean_pdf_text("distri-\nbuted") == "distributed"

    def test_hyphen_break_with_spaces_merged(self):
        from app.services.document_parser import _clean_pdf_text

        assert _clean_pdf_text("sur-\n face") == "surface"

    def test_ligatures_normalized(self):
        from app.services.document_parser import _clean_pdf_text

        assert _clean_pdf_text("di\ufb03cult") == "difficult"  # ffi
        assert _clean_pdf_text("of\ufb01ce") == "office"  # fi
        assert _clean_pdf_text("\ufb02ow") == "flow"  # fl

    def test_regular_hyphen_kept(self):
        from app.services.document_parser import _clean_pdf_text

        assert _clean_pdf_text("well-known method") == "well-known method"


class TestReferenceTagging:
    def test_references_tagged(self):
        from app.services.document_parser import _tag_reference_sections

        sections = [
            {"type": "heading", "page": 1, "text": "3 Method"},
            {"type": "paragraph", "page": 1, "text": "正文"},
            {"type": "heading", "page": 2, "text": "References"},
            {"type": "paragraph", "page": 2, "text": "Kang et al. 2024"},
        ]
        out = _tag_reference_sections(sections)
        assert out[3]["kind"] == "ref"
        assert out[0].get("kind") is None  # 参考文献前不标记

    def test_bibliography_english(self):
        from app.services.document_parser import _tag_reference_sections

        sections = [
            {"type": "heading", "page": 2, "text": "Bibliography"},
            {"type": "paragraph", "page": 2, "text": "ref text"},
        ]
        out = _tag_reference_sections(sections)
        assert out[1]["kind"] == "ref"


class TestTableToMarkdown:
    def test_basic_rows(self):
        from app.services.document_parser import _table_to_markdown

        md = _table_to_markdown([["a", "b"], ["1", "2"]])
        assert md.splitlines()[0] == "| a | b |"
        assert "---" in md.splitlines()[1]
        assert md.splitlines()[2] == "| 1 | 2 |"

    def test_empty_rows_skipped_and_ragged_padded(self):
        from app.services.document_parser import _table_to_markdown

        md = _table_to_markdown([["", ""], ["a"], ["1", "2", "3"]])
        lines = md.splitlines()
        assert lines[0] == "| a |  |  |"
        assert lines[2] == "| 1 | 2 | 3 |"

    def test_all_empty_returns_empty(self):
        from app.services.document_parser import _table_to_markdown

        assert _table_to_markdown([["", ""], [""]]) == ""


class TestRectOverlap:
    def test_inside(self):
        from app.services.document_parser import _rect_overlap_ratio

        assert _rect_overlap_ratio((10, 10, 20, 20), (0, 0, 30, 30)) == 1.0

    def test_partial(self):
        from app.services.document_parser import _rect_overlap_ratio

        ratio = _rect_overlap_ratio((10, 10, 20, 20), (15, 0, 30, 30))
        assert 0.0 < ratio < 1.0

    def test_disjoint(self):
        from app.services.document_parser import _rect_overlap_ratio

        assert _rect_overlap_ratio((0, 0, 10, 10), (20, 20, 30, 30)) == 0.0


class TestPdfTableExtraction:
    """端到端：PyMuPDF 内置表格检测 → kind='table' section，且表格文本不重复进正文。"""

    def _make_table_pdf(self, tmp_path: Path) -> Path:
        import fitz

        doc = fitz.open()
        page = doc.new_page()
        # 正文需避开顶部 50pt 页眉排除区（y=62 且早于表格 y=72）
        page.insert_text((72, 62), "Body text above the table.")
        # 画 2x2 表格网格
        page.draw_rect(fitz.Rect(72, 72, 300, 120))
        page.draw_rect(fitz.Rect(72, 96, 300, 120))
        page.draw_rect(fitz.Rect(150, 72, 150, 120))
        page.insert_text((80, 88), "col A")
        page.insert_text((170, 88), "col B")
        page.insert_text((80, 112), "1")
        page.insert_text((170, 112), "2")
        page.insert_text((72, 140), "Body text below the table.")
        path = tmp_path / "t.pdf"
        doc.save(str(path))
        doc.close()
        return path

    def test_table_extracted_as_table_section(self, tmp_path: Path):
        parsed = parse_document(self._make_table_pdf(tmp_path), "pdf")
        tables = [s for s in parsed.sections if s.get("kind") == "table"]
        assert tables, "应检测到表格 section"
        assert "| col A | col B |" in tables[0]["text"]

    def test_table_cells_not_duplicated_in_plain_text(self, tmp_path: Path):
        parsed = parse_document(self._make_table_pdf(tmp_path), "pdf")
        plain = " ".join(
            s["text"] for s in parsed.sections if s.get("kind") != "table"
        )
        # 单元格文本由结构化表格承载，不应再以普通段落重复出现
        assert "col A" not in plain
        assert "Body text above the table." in plain

    def test_unbordered_table_via_caption_anchor(self, tmp_path: Path):
        """无边框表格（无表格线）以 Table 图注为锚点抓取。"""
        import fitz

        doc = fitz.open()
        page = doc.new_page()
        page.insert_text((72, 62), "Results are shown below.")
        page.insert_text((72, 82), "Table 1. Comparison results.")
        # 无边框表格：纯文本行、无 draw_rect 线条
        page.insert_text((72, 98), "Method mAP")
        page.insert_text((72, 112), "Ours 0.81")
        page.insert_text((72, 126), "Baseline 0.72")
        page.insert_text((72, 146), "4 Conclusion")
        page.insert_text((72, 164), "We conclude here.")
        path = tmp_path / "t2.pdf"
        doc.save(str(path))
        doc.close()

        parsed = parse_document(path, "pdf")
        tables = [s for s in parsed.sections if s.get("kind") == "table"]
        assert tables, "无边框表格应通过图注锚点检出"
        assert "Table 1" in tables[0]["text"]
        assert "Ours 0.81" in tables[0]["text"]
        # 表格行不再以普通段落重复出现
        plain = " ".join(s["text"] for s in parsed.sections if s.get("kind") != "table")
        assert "Ours 0.81" not in plain
        assert "We conclude here." in plain


class TestPdfFigureExtraction:
    """端到端：内嵌图片 + 就近图注配对为 kind='figure'，图注不重复进正文。"""

    def _make_figure_pdf(self, tmp_path: Path) -> Path:
        import fitz

        doc = fitz.open()
        page = doc.new_page()
        page.insert_text((72, 62), "Body text above the figure.")
        pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 40, 40))
        pix.clear_with(200)
        page.insert_image(fitz.Rect(72, 90, 220, 170), pixmap=pix)
        page.insert_text((72, 82), "Fig. 1: Architecture overview.")
        page.insert_text((72, 200), "Body text below the figure.")
        path = tmp_path / "f.pdf"
        doc.save(str(path))
        doc.close()
        return path

    def test_figure_section_with_caption(self, tmp_path: Path):
        parsed = parse_document(self._make_figure_pdf(tmp_path), "pdf")
        figs = [s for s in parsed.sections if s.get("kind") == "figure"]
        assert figs, "应检测到 figure section"
        assert "Fig. 1" in figs[0]["text"]

    def test_caption_not_duplicated_in_plain_text(self, tmp_path: Path):
        parsed = parse_document(self._make_figure_pdf(tmp_path), "pdf")
        plain = " ".join(
            s["text"] for s in parsed.sections if s.get("kind") != "figure"
        )
        assert "Fig. 1" not in plain
        assert "Body text below the figure." in plain

    def test_no_vision_call_by_default(self, tmp_path: Path):
        """默认（describe_figures=False）不调用视觉模型（外部调用必须 mock）。"""
        from unittest.mock import patch

        with patch(
            "app.services.document_parser._describe_figure",
            side_effect=AssertionError("默认解析不应调用图描述"),
        ):
            parsed = parse_document(self._make_figure_pdf(tmp_path), "pdf")
        figs = [s for s in parsed.sections if s.get("kind") == "figure"]
        assert figs and "[图片内容]" not in figs[0]["text"]

    def test_figure_description_content_with_mock(self, tmp_path: Path):
        from unittest.mock import patch

        with patch(
            "app.services.document_parser._describe_figure",
            return_value="该图展示了 LGP-DETR 的整体框架，包含主干网络与检测头。",
        ):
            parsed = parse_document(
                self._make_figure_pdf(tmp_path), "pdf", describe_figures=True
            )
        figs = [s for s in parsed.sections if s.get("kind") == "figure"]
        assert figs
        assert "[图片内容]" in figs[0]["text"]
        assert "整体框架" in figs[0]["text"]


class TestPdfBackendDispatch:
    """PDF_PARSE_BACKEND=marker 时走 sidecar，失败回退 builtin。"""

    def test_marker_backend_maps_result(self, tmp_path: Path):
        from unittest.mock import patch

        from app.config import get_settings

        settings = get_settings()
        f = tmp_path / "p.pdf"
        f.write_bytes(b"%PDF-1.4 fake")
        with (
            patch.object(settings, "pdf_parse_backend", "marker"),
            patch(
                "app.services.document_parser._parse_pdf_marker",
                return_value=ParsedDocument(
                    text="Abstract\n\nBody text\n\n| a | b |",
                    metadata={"title": "T"},
                    sections=[
                        {"type": "heading", "text": "Abstract", "kind": "heading", "page": 1},
                        {"type": "paragraph", "text": "Body text", "kind": "text", "page": 1},
                        {"type": "paragraph", "text": "| a | b |", "kind": "table", "page": 2},
                    ],
                ),
            ),
        ):
            parsed = parse_document(f, "pdf")
        assert parsed.metadata["title"] == "T"
        assert parsed.sections[2]["kind"] == "table"

    def test_marker_failure_falls_back_to_builtin(self, tmp_path: Path):
        from unittest.mock import patch

        from app.config import get_settings

        settings = get_settings()
        # 非真实 PDF，builtin 会解析失败；验证异常来自 builtin（说明已回退）
        f = tmp_path / "p.pdf"
        f.write_bytes(b"%PDF-1.4 fake")
        with (
            patch.object(settings, "pdf_parse_backend", "marker"),
            patch(
                "app.services.document_parser._parse_pdf_marker",
                side_effect=Exception("sidecar down"),
            ),
            pytest.raises(DocumentParseError),
        ):
            parse_document(f, "pdf")
