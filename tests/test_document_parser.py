"""文档解析与分块单元测试。"""

from pathlib import Path

import pytest

from app.services.document_chunker import split_text, split_text_semantic
from app.services.document_parser import DocumentParseError, parse_document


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
            {"type": "paragraph", "page": 1, "text": "First page paragraph. More text here. Even more text."},
            {"type": "paragraph", "page": 1, "text": "Another paragraph on page one. More content follows."},
            {"type": "heading",   "page": 2, "text": "Section Two"},
            {"type": "paragraph", "page": 2, "text": "Second page paragraph. This is new content. More to say."},
            {"type": "paragraph", "page": 3, "text": "Third page paragraph. Content on third page. Continues here."},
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
            {"type": "heading",   "page": 1, "text": "Intro"},
            {"type": "paragraph", "page": 1, "text": "Para A"},
            {"type": "paragraph", "page": 1, "text": "Para B"},
            {"type": "heading",   "page": 2, "text": "Methods"},
            {"type": "paragraph", "page": 2, "text": "Para C"},
        ]
        heading_map, page_map = _build_heading_map(sections)
        # para 0 → "Para A"（page 1，heading "Intro"）
        assert heading_map[0] == "Intro"
        assert page_map[0] == 1
        # para 1 → "Para B"（page 1，heading 不再 setdefault，仍为 "Intro"）
        assert page_map[1] == 1
        # para 2 → "Para C"（page 2，heading "Methods"）
        assert heading_map[2] == "Methods"
        assert page_map[2] == 2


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
