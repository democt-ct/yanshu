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
            blocks = _extract_page_blocks(page)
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

            page_height = page.rect.height

            # 页眉/页脚区域（页面顶部或底部约 50pt 内）
            body_blocks = []
            for block in blocks:
                x0, y0, x1, y1 = block["bbox"]
                if y1 < 50 or y0 > page_height - 50:
                    header_footer_texts.append(block["text"])
                else:
                    body_blocks.append(block)

            if not body_blocks:
                continue

            # 页面正文字号（按字符数加权），用于标题判定
            total_chars = sum(len(b["text"]) for b in body_blocks) or 1
            page_avg_size = sum(b["avg_size"] * len(b["text"]) for b in body_blocks) / total_chars

            # 双栏检测 + 阅读顺序重排（单栏时保持 y/x 排序）
            gutter = _detect_column_gutter(body_blocks, page.rect.width)
            page_texts = []
            for block in _order_blocks_reading(body_blocks, gutter):
                text = block["text"]

                if _classify_heading(block, page_avg_size):
                    sections.append(
                        {
                            "type": "heading",
                            "page": page_num,
                            "text": text,
                            "level": _guess_heading_level(block, page_avg_size),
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


def _extract_page_blocks(page) -> list[dict[str, Any]]:
    """单遍提取页面文本块及字体统计（供双栏检测与标题判定复用）。

    Returns:
        [{bbox, text, avg_size, max_size, bold_ratio, line_count}]
        avg_size / bold_ratio 均按字符数加权；bold 取 span flags 第 4 位。
    """
    result: list[dict[str, Any]] = []
    for block in page.get_text("dict")["blocks"]:
        if block.get("type", 0) != 0:  # 0 = text, 1 = image
            continue
        lines = block.get("lines", [])
        spans = [s for line in lines for s in line.get("spans", [])]
        if not spans:
            continue
        text = "\n".join(
            "".join(s["text"] for s in line.get("spans", [])) for line in lines
        ).strip()
        if not text:
            continue
        total_chars = sum(len(s["text"]) for s in spans) or 1
        result.append(
            {
                "bbox": tuple(block["bbox"]),
                "text": text,
                "avg_size": sum(s["size"] * len(s["text"]) for s in spans) / total_chars,
                "max_size": max(s["size"] for s in spans),
                "bold_ratio": sum(len(s["text"]) for s in spans if s["flags"] & 16) / total_chars,
                "line_count": len(lines),
            }
        )
    return result


def _detect_column_gutter(
    blocks: list[dict[str, Any]],
    page_width: float,
    tol: float = 5.0,
) -> float | None:
    """检测双栏排版的栏间中线 x 坐标；单栏或证据不足时返回 None。

    在页面宽度 30%-70% 的中央带内扫描候选竖线，取跨越块最少的候选；
    要求两侧各有至少 2 个块、且跨越块占比不超过 30%（全宽标题/摘要
    允许少量跨越，由 _order_blocks_reading 分段处理）。
    """
    if len(blocks) < 4:
        return None

    best_x: float | None = None
    best_cross: int | None = None
    x = page_width * 0.3
    hi = page_width * 0.7
    while x <= hi:
        cross = sum(1 for b in blocks if b["bbox"][0] < x - tol and b["bbox"][2] > x + tol)
        left = sum(1 for b in blocks if b["bbox"][2] <= x + tol)
        right = sum(1 for b in blocks if b["bbox"][0] >= x - tol)
        if left >= 2 and right >= 2 and (best_cross is None or cross < best_cross):
            best_cross, best_x = cross, x
        x += 2.0

    if best_x is None or best_cross is None:
        return None
    if best_cross > max(1, int(len(blocks) * 0.3)):
        return None
    return best_x


def _order_blocks_reading(
    blocks: list[dict[str, Any]],
    gutter: float | None,
    tol: float = 5.0,
) -> list[dict[str, Any]]:
    """按阅读顺序重排文本块。

    单栏（gutter=None）：保持原来的 (y, x) 排序。
    双栏：跨越 gutter 的全宽块（标题/摘要）把页面切成纵向段，段内先输出
    左栏（按 y）再输出右栏（按 y），全宽块按 y 穿插在原位。
    """
    if gutter is None:
        return sorted(blocks, key=lambda b: (round(b["bbox"][1], 1), b["bbox"][0]))

    full: list[dict[str, Any]] = []
    columns: list[tuple[dict[str, Any], str]] = []  # (block, "left" | "right")
    for b in blocks:
        x0, _, x1, _ = b["bbox"]
        if x0 < gutter - tol and x1 > gutter + tol:
            full.append(b)
        elif x1 <= gutter + tol:
            columns.append((b, "left"))
        else:
            columns.append((b, "right"))

    ordered: list[dict[str, Any]] = []
    pending = sorted(columns, key=lambda item: item[0]["bbox"][1])
    for fb in sorted(full, key=lambda b: b["bbox"][1]):
        fb_y = fb["bbox"][1]
        band = [item for item in pending if item[0]["bbox"][1] < fb_y - 1]
        pending = [item for item in pending if item[0]["bbox"][1] >= fb_y - 1]
        # 左栏优先，栏内按 y；右栏同理
        band.sort(key=lambda item: (item[1] != "left", item[0]["bbox"][1]))
        ordered.extend(b for b, _ in band)
        ordered.append(fb)

    pending.sort(key=lambda item: (item[1] != "left", item[0]["bbox"][1]))
    ordered.extend(b for b, _ in pending)
    return ordered


# 编号式章节标题："1. Introduction"、"2.1 Related Work"、"3 Method"
_HEADING_NUMBER_RE = re.compile(r"^\d+(\.\d+)*\.?\s+\S")
# 常见章节名开头
_HEADING_WORDS_RE = re.compile(
    r"^(abstract|introduction|background|related\s+work|preliminar|method|methodology|"
    r"approach|experiment|evaluation|result|discussion|conclusion|reference|"
    r"acknowledg|appendix|摘要|引言|背景|相关工作|方法|实验|结果|讨论|结论|参考文献)",
    re.IGNORECASE,
)
# 图注/表注也常是加粗短行，需排除
_CAPTION_RE = re.compile(
    r"^(fig\.?|figure|table|algorithm|listing|equation|eq\.|图|表)\s*[\dA-ZIVX]",
    re.IGNORECASE,
)


def _classify_heading(block: dict[str, Any], page_avg_size: float) -> bool:
    """判断文本块是否为章节标题。

    规则：
    A. 字号显著大于页面均值（>1.2 倍）——保留原判定；
    B. 加粗（bold_ratio ≥ 0.5）、字号不低于页面均值、短行（≤2 行、<100 字符）
       且形如章节标题（编号式或常见章节名开头）——覆盖"同字号加粗标题"
       的版式（Elsevier/IEEE 常见）。
    图注/表注（Fig./Table/Algorithm 开头）始终排除。
    """
    text = block["text"]
    if not text or len(text) > 100:
        return False
    if _CAPTION_RE.match(text):
        return False
    # 标题必含字母或汉字，排除纯数字块（页码、公式编号、引用标号等）
    if not re.search(r"[A-Za-z一-鿿]", text):
        return False

    if page_avg_size > 0 and block["avg_size"] > page_avg_size * 1.2:
        return True

    return (
        block["bold_ratio"] >= 0.5
        and page_avg_size > 0
        and block["avg_size"] >= page_avg_size * 0.95
        and block["line_count"] <= 2
        and bool(_HEADING_NUMBER_RE.match(text) or _HEADING_WORDS_RE.match(text))
    )


def _guess_heading_level(block: dict[str, Any], page_avg_size: float) -> int:
    """根据字号比例猜测标题层级（1-3）。目前下游未消费 level，仅作元数据保留。"""
    ratio = block["avg_size"] / page_avg_size if page_avg_size > 0 else 1
    if ratio > 1.5:
        return 1
    elif ratio > 1.3:
        return 2
    return 3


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


def _parse_html(file_path: Path) -> ParsedDocument:
    """使用 trafilatura 从网页 HTML 中提取正文（个人知识库网页导入）。"""
    import trafilatura

    raw = file_path.read_bytes()
    for encoding in ("utf-8", "gb18030"):
        try:
            html = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        html = raw.decode("utf-8", errors="replace")

    text = trafilatura.extract(html, include_comments=False, include_tables=True) or ""
    text = text.strip()
    metadata: dict[str, Any] = {"source": "html"}
    title = trafilatura.extract_metadata(html)
    if title and title.title:
        metadata["title"] = title.title.strip()

    if not text:
        raise DocumentParseError("未能从网页中提取正文内容")

    sections = [{"type": "paragraph", "text": p} for p in re.split(r"\n\s*\n", text) if p.strip()]
    return ParsedDocument(text=text, metadata=metadata, sections=sections)


def _parse_image(file_path: Path) -> ParsedDocument:
    """调用视觉模型为图片生成文字描述（个人知识库图片导入）。

    描述文本进入正常切分/embedding 流水线，使图片内容可被问答检索。
    """
    import base64

    import httpx

    from app.config import get_settings

    settings = get_settings()
    base_url = settings.vision_base_url or settings.embedding_base_url or settings.llm_base_url
    api_key = settings.vision_api_key or settings.embedding_api_key or settings.llm_api_key
    if not base_url or not api_key:
        raise DocumentParseError("未配置视觉模型接入（VISION_BASE_URL / VISION_API_KEY）")

    suffix = file_path.suffix.lower()
    mime = "image/png" if suffix == ".png" else "image/jpeg"
    b64 = base64.b64encode(file_path.read_bytes()).decode()

    response = httpx.post(
        f"{base_url.rstrip('/')}/chat/completions",
        headers={"Authorization": f"Bearer {api_key}"},
        json={
            "model": settings.vision_model,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": (
                                "请详细描述这张图片的内容。如果是论文图表（折线图、柱状图、"
                                "架构图、流程图等），请说明图的类型、坐标轴含义、主要趋势"
                                "或结构要点；如果是照片或截图，描述主体与关键信息。"
                                "用中文回答，200-400 字。"
                            ),
                        },
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:{mime};base64,{b64}"},
                        },
                    ],
                }
            ],
            "max_tokens": 800,
            "stream": False,
        },
        timeout=120.0,
    )
    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        raise DocumentParseError(f"视觉模型调用失败: HTTP {exc.response.status_code}") from exc
    text = response.json().get("choices", [{}])[0].get("message", {}).get("content", "").strip()
    if not text:
        raise DocumentParseError("视觉模型未返回有效的图片描述")

    return ParsedDocument(
        text=text,
        metadata={"source": "image", "vision_model": settings.vision_model},
        sections=[{"type": "paragraph", "text": text}],
    )


_PARSERS = {
    "pdf": _parse_pdf,
    "docx": _parse_docx,
    "txt": _parse_txt,
    "html": _parse_html,
    "png": _parse_image,
    "jpg": _parse_image,
    "jpeg": _parse_image,
}
