"""文档解析服务：从 PDF/DOCX/TXT 中提取结构化文本（含段落、页码、标题层级）。"""

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.constants import TOP_VENUES

logger = logging.getLogger(__name__)


class DocumentParseError(Exception):
    """文档解析异常。"""

    pass


@dataclass
class ParsedDocument:
    """解析后的文档结构。"""

    text: str
    metadata: dict[str, Any] = field(default_factory=dict)
    sections: list[dict[str, Any]] = field(default_factory=list)
    header_footer_text: str = ""


def parse_document(file_path: Path, file_type: str) -> ParsedDocument:
    """根据文件类型解析文档内容。

    Args:
        file_path: 文件路径
        file_type: 文件类型（pdf/docx/txt）

    Returns:
        解析后的文档结构
    """
    parser = _PARSERS.get(file_type.lower())
    if parser is None:
        raise DocumentParseError(f"不支持的文件类型: {file_type}")

    try:
        return parser(file_path)
    except Exception as exc:
        logger.exception("解析文档失败: %s", file_path)
        raise DocumentParseError(f"解析文档失败: {exc}") from exc


def extract_paper_metadata(file_path: Path, file_type: str) -> dict[str, str | None]:
    """从论文文档中提取标题和期刊/会议元数据。

    Args:
        file_path: 文件路径
        file_type: 文件类型（pdf/docx/txt）

    Returns:
        {"title": ..., "journal": ...}，未找到时值为 None
    """
    parsed = parse_document(file_path, file_type)
    text = parsed.text

    # 标题：优先使用 PDF 元数据标题，否则从文本提取
    title = parsed.metadata.get("title", "")
    if not title:
        title = _extract_title_from_text(text)
    title = title.strip() or None

    # 期刊：优先从页眉/页脚提取，再回退到标题页前部
    journal = _extract_journal_from_text(text, header_footer_text=parsed.header_footer_text)
    parsed.metadata["journal"] = journal

    return {"title": title, "journal": journal}


def _parse_txt(file_path: Path) -> ParsedDocument:
    """解析纯文本文件，自动检测编码。"""

    # 尝试常见编码
    for encoding in ("utf-8", "utf-8-sig", "gbk", "gb2312", "gb18030", "latin-1"):
        try:
            with file_path.open("r", encoding=encoding) as f:
                text = f.read()
                return ParsedDocument(
                    text=text,
                    metadata={"source": "txt", "encoding": encoding},
                )
        except UnicodeDecodeError:
            continue

    # 兜底：用 utf-8 带错误替换
    text = file_path.read_text(encoding="utf-8", errors="replace")
    return ParsedDocument(
        text=text,
        metadata={"source": "txt", "encoding": "utf-8-fallback"},
    )


def _parse_pdf(file_path: Path) -> ParsedDocument:
    """使用 PyMuPDF 解析 PDF，保留版面结构和元数据。"""
    import fitz  # noqa: N813

    text_parts = []
    sections = []
    header_footer_texts: list[str] = []
    metadata = {}

    with fitz.open(file_path) as doc:
        # 提取 PDF 元数据
        pdf_meta = doc.metadata
        metadata["title"] = pdf_meta.get("title") or ""
        metadata["author"] = pdf_meta.get("author") or ""
        metadata["subject"] = pdf_meta.get("subject") or ""
        metadata["page_count"] = len(doc)

        for page_num, page in enumerate(doc, start=1):
            # 使用 blocks 模式获取文本块，保留阅读顺序
            blocks = page.get_text("blocks")
            if not blocks:
                # 回退到普通文本提取
                text = page.get_text()
                if text.strip():
                    text_parts.append(text)
                    sections.append(
                        {
                            "type": "page",
                            "page": page_num,
                            "text": text,
                        }
                    )
                continue

            # 按 y 坐标排序（从上到下），同 y 按 x 排序（从左到右）
            blocks_sorted = sorted(blocks, key=lambda b: (round(b[1], 1), b[0]))

            page_texts = []
            for block in blocks_sorted:
                # block 格式: (x0, y0, x1, y1, text, block_no, block_type)
                x0, y0, x1, y1, text, block_no, block_type = block
                text = text.strip()
                if not text:
                    continue

                page_height = page.rect.height

                # 页眉/页脚区域（页面顶部或底部约 50pt 内）
                if y1 < 50 or y0 > page_height - 50:
                    header_footer_texts.append(text)
                    continue

                # 检测是否为标题（字体较大或加粗）
                is_heading = _is_likely_heading(page, block)

                if is_heading:
                    sections.append(
                        {
                            "type": "heading",
                            "page": page_num,
                            "text": text,
                            "level": _guess_heading_level(page, block),
                        }
                    )
                else:
                    sections.append(
                        {
                            "type": "paragraph",
                            "page": page_num,
                            "text": text,
                        }
                    )

                page_texts.append(text)

            if page_texts:
                text_parts.append("\n".join(page_texts))

    result = "\n\n".join(text_parts)

    # 如果元数据中没有标题，尝试从首页文本提取
    if not metadata.get("title"):
        metadata["title"] = _extract_title_from_text(result)
    if not metadata.get("author"):
        metadata["author"] = _extract_author_from_text(result)

    return ParsedDocument(
        text=result,
        metadata=metadata,
        sections=sections,
        header_footer_text="\n".join(header_footer_texts),
    )


def _is_likely_heading(page, block) -> bool:
    """根据字体大小判断文本块是否可能为标题。"""
    try:
        x0, y0, x1, y1, text, block_no, block_type = block
        if block_type != 0:  # 0 = text, 1 = image
            return False

        # 获取文本块的字体信息
        spans = []
        for line in page.get_text("dict")["blocks"]:
            if line.get("bbox") and _bbox_overlap(line["bbox"], (x0, y0, x1, y1)):
                for span in line.get("spans", []):
                    spans.append(span)

        if not spans:
            return False

        # 计算平均字体大小
        avg_size = sum(s["size"] for s in spans) / len(spans)
        # 页面平均字体大小
        all_spans = []
        for line in page.get_text("dict")["blocks"]:
            for span in line.get("spans", []):
                all_spans.append(span)

        if all_spans:
            page_avg_size = sum(s["size"] for s in all_spans) / len(all_spans)
            return avg_size > page_avg_size * 1.2

        return False
    except Exception:
        return False


def _guess_heading_level(page, block) -> int:
    """猜测标题层级（1-3）。"""
    try:
        x0, y0, x1, y1, text, block_no, block_type = block
        spans = []
        for line in page.get_text("dict")["blocks"]:
            if line.get("bbox") and _bbox_overlap(line["bbox"], (x0, y0, x1, y1)):
                for span in line.get("spans", []):
                    spans.append(span)

        if not spans:
            return 2

        avg_size = sum(s["size"] for s in spans) / len(spans)
        all_spans = []
        for line in page.get_text("dict")["blocks"]:
            for span in line.get("spans", []):
                all_spans.append(span)

        if not all_spans:
            return 2

        page_avg_size = sum(s["size"] for s in all_spans) / len(all_spans)
        ratio = avg_size / page_avg_size if page_avg_size > 0 else 1

        if ratio > 1.5:
            return 1
        elif ratio > 1.3:
            return 2
        else:
            return 3
    except Exception:
        return 2


def _bbox_overlap(bbox1, bbox2, tolerance: float = 2.0) -> bool:
    """判断两个 bbox 是否重叠。"""
    return (
        abs(bbox1[0] - bbox2[0]) < tolerance
        and abs(bbox1[1] - bbox2[1]) < tolerance
        and abs(bbox1[2] - bbox2[2]) < tolerance
        and abs(bbox1[3] - bbox2[3]) < tolerance
    )


def _extract_title_from_text(text: str) -> str:
    """从文本前部提取可能的标题。"""
    lines = text.strip().split("\n")[:20]  # 只看前 20 行
    for line in lines:
        line = line.strip()
        if (
            len(line) > 10
            and len(line) < 200
            and not line.startswith("http")
            and not re.match(r"^(Abstract|Introduction|Keywords|摘要|关键词)", line, re.I)
        ):
            return line
    return ""


def _extract_author_from_text(text: str) -> str:
    """从文本前部提取可能的作者。"""
    # 简单的作者模式匹配
    lines = text.strip().split("\n")[:30]
    for line in lines:
        line = line.strip()
        # 匹配 "Author Name1, Author Name2" 或中文作者行
        if re.search(r"[A-Z][a-z]+\s+[A-Z][a-z]+", line) and len(line) < 200:
            return line
    return ""


def _extract_journal_from_text(
    text: str,
    header_footer_text: str = "",
) -> str | None:
    """从文本中提取期刊或会议名称。

    优先扫描页眉/页脚，再扫描标题页前部，最后全文回退。
    """
    if not text:
        return None

    # 1. 优先从页眉/页脚提取（期刊名通常位于第一页页眉或页脚）
    if header_footer_text:
        journal = _extract_journal_from_candidates(header_footer_text)
        if journal:
            return journal

    # 2. 回退到标题页前 3000 字符
    title_page = text[:3000]
    journal = _extract_journal_from_candidates(title_page)
    if journal:
        return journal

    # 3. 兜底：全文扫描
    return _extract_journal_from_candidates(text)


def _extract_journal_from_candidates(candidate_text: str) -> str | None:
    """从候选文本中提取期刊名，按优先级返回第一个命中。"""
    if not candidate_text:
        return None

    # 1. 显式模式匹配
    explicit_patterns = [
        (r"Published in\s+([^\n,;.]+)", 1),
        (r"Proceedings of\s+([^\n,;.]+)", 1),
        (r"IEEE Transactions on\s+[^\n,;.]+", 0),
        (r"arXiv:\d+(?:\.\d+)?", 0),
        (r"Journal of\s+[^\n,;.]+", 0),
    ]
    for pattern, group in explicit_patterns:
        match = re.search(pattern, candidate_text, re.IGNORECASE)
        if match:
            if pattern.lower().startswith("arxiv"):
                return "arXiv"
            raw = match.group(group) if group > 0 else match.group(0)
            return _normalize_journal_name(raw)

    # 2. 特殊顶刊（整词匹配）
    for venue in ("Nature Communications", "Nature", "Science", "Cell"):
        if re.search(rf"\b{re.escape(venue)}\b", candidate_text, re.IGNORECASE):
            return venue

    # 3. TOP_VENUES 整词/整短语匹配
    venue = _match_top_venues(candidate_text)
    if venue:
        return venue

    # 4. 出版商标识
    publisher_match = re.search(r"\b(ACM|IEEE|Springer|Elsevier)\b", candidate_text, re.IGNORECASE)
    if publisher_match:
        return publisher_match.group(1)

    return None


def _match_top_venues(text: str) -> str | None:
    """按首次出现顺序匹配 TOP_VENUES 中的 venue（整词/整短语边界）。"""
    venues: list[str] = []
    seen: set[str] = set()
    for direction_venues in TOP_VENUES.values():
        for venue in direction_venues:
            key = venue.lower()
            if key not in seen:
                venues.append(venue)
                seen.add(key)

    for venue in venues:
        if re.search(rf"\b{re.escape(venue)}\b", text, re.IGNORECASE):
            return venue
    return None


def _normalize_journal_name(name: str) -> str:
    """清理提取出的期刊/会议名称。"""
    name = name.strip()
    name = name.split("\n")[0]
    name = re.sub(r"\s+", " ", name)
    name = name.strip(",;. ")
    return name


def _parse_docx(file_path: Path) -> ParsedDocument:
    """使用 python-docx 解析 Word 文档，保留标题层级。"""
    from docx import Document

    doc = Document(file_path)
    text_parts = []
    sections = []
    metadata = {"source": "docx"}

    for para in doc.paragraphs:
        text = para.text.strip()
        if not text:
            continue

        # 检测标题样式
        style_name = para.style.name if para.style else ""
        is_heading = style_name.startswith("Heading")
        level = 0
        if is_heading:
            match = re.search(r"Heading\s*(\d+)", style_name)
            if match:
                level = int(match.group(1))

        if is_heading:
            sections.append(
                {
                    "type": "heading",
                    "text": text,
                    "level": level,
                }
            )
        else:
            sections.append(
                {
                    "type": "paragraph",
                    "text": text,
                }
            )

        text_parts.append(text)

    return ParsedDocument(
        text="\n".join(text_parts),
        metadata=metadata,
        sections=sections,
    )


_PARSERS = {
    "pdf": _parse_pdf,
    "docx": _parse_docx,
    "txt": _parse_txt,
}
