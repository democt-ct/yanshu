"""文档解析服务：从 PDF/DOCX/TXT/CSV/XLSX 中提取结构化文本。"""

import logging
import re
import unicodedata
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


# PostgreSQL 拒绝 \x00 等控制字符入库（某些 PDF 字体嵌入异常会产生）；
# 解析后统一剥离，保留换行/回车/制表符。
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def sanitize_control_chars(value: str) -> str:
    """剥离文本中的控制字符，防止入库时 CharacterNotInRepertoireError。"""
    return _CONTROL_CHARS_RE.sub("", value or "")


def parse_document(
    file_path: Path,
    file_type: str,
    *,
    describe_figures: bool = False,
) -> ParsedDocument:
    """根据文件类型解析文档内容。

    Args:
        file_path: 文件路径
        file_type: 文件类型（pdf/docx/txt/csv/xlsx）
        describe_figures: PDF 解析时是否对图块调用视觉模型生成描述（仅主流水线启用，
            上传元数据提取/审核/Wiki 重解析保持关闭以省开销）

    Returns:
        解析后的文档结构
    """
    parser = _PARSERS.get(file_type.lower())
    if parser is None:
        raise DocumentParseError(f"不支持的文件类型: {file_type}")

    parsed: ParsedDocument
    # PDF 支持可插拔后端：PDF_PARSE_BACKEND=marker 时优先走 pdf-struct 结构化解析，
    # 失败则回退内置解析（保证流水线不中断）；内置失败统一抛 DocumentParseError
    if file_type.lower() == "pdf" and _pdf_backend_is("marker"):
        try:
            return _normalize_compat_exit(_parse_pdf_marker(file_path))
        except Exception as exc:
            logger.warning("marker 后端解析失败，回退内置解析: %s", exc)
    try:
        if file_type.lower() == "pdf":
            parsed = _parse_pdf(file_path, describe_figures=describe_figures)
        else:
            parsed = parser(file_path)
    except Exception as exc:
        logger.exception("解析文档失败: %s", file_path)
        raise DocumentParseError(f"解析文档失败: {exc}") from exc
    return _normalize_compat_exit(parsed)


def _normalize_compat_exit(parsed: ParsedDocument) -> ParsedDocument:
    """解析出口的部首归一 + 返回（marker/内置共用同一出口纪律）。"""
    _normalize_parsed_compat_chars(parsed)
    return parsed


def _normalize_parsed_compat_chars(parsed: ParsedDocument) -> None:
    """部首形字符归一（无损：只动部首两区，①与全角标点保持原样）。

    PDF 文本层常把「人/长/工」等抽成部首形（字体 cmap 映射问题），导致
    关键词检索漏召回（搜「采购人」命中不了「采购⼈」）。在解析出口统一归一，
    所有下游（分块/嵌入/精读/事实抽取）共用同一份正文。
    """
    parsed.text = normalize_compat_chars(parsed.text)
    parsed.header_footer_text = normalize_compat_chars(parsed.header_footer_text)
    if parsed.metadata.get("title"):
        parsed.metadata["title"] = normalize_compat_chars(parsed.metadata["title"])
    for section in parsed.sections:
        if isinstance(section, dict):
            for key, value in section.items():
                if isinstance(value, str):
                    section[key] = normalize_compat_chars(value)


def extract_paper_metadata(file_path: Path, file_type: str) -> dict[str, str | None]:
    """从论文文档中提取标题和期刊/会议元数据。

    Args:
        file_path: 文件路径
        file_type: 文件类型（pdf/docx/txt/csv/xlsx）

    Returns:
        {"title": ..., "journal": ...}，未找到时值为 None
    """
    # 元数据提取保持轻量：始终用内置解析器（PDF 后端切换不影响上传响应速度）
    parsed = _parse_pdf(file_path) if file_type.lower() == "pdf" else parse_document(file_path, file_type)
    _normalize_parsed_compat_chars(parsed)
    if file_type.lower() in {"csv", "xlsx"}:
        # 表格首行通常是字段名而不是文档标题；展示名回退到用户原始文件名。
        return {"title": None, "journal": None}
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


_LIGATURE_MAP = {
    "\ufb00": "ff",
    "\ufb01": "fi",
    "\ufb02": "fl",
    "\ufb03": "ffi",
    "\ufb04": "ffl",
}
# 连字符断词：行尾连字符 + 换行 + 小写字母 → 合并为整词（"distri-\nbuted" → "distributed"）
_HYPHEN_BREAK_RE = re.compile(r"(?i)(?<=[a-z])-\s*\n\s*(?=[a-z])")
_REF_HEADING_RE = re.compile(r"^(references|bibliography|参考文献|参考书目)\b", re.IGNORECASE)


def _clean_pdf_text(text: str) -> str:
    """PDF 文本清洗：连字归一 + 行尾连字符断词合并。"""
    for ligature, replacement in _LIGATURE_MAP.items():
        text = text.replace(ligature, replacement)
    return _HYPHEN_BREAK_RE.sub("", text)


def _tag_reference_sections(sections: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """把参考文献区段的 section 标记为 kind='ref'（供检索降权）。"""
    in_ref = False
    for sec in sections:
        if sec.get("type") == "heading":
            if _REF_HEADING_RE.match(sec["text"].strip()):
                in_ref = True
            elif in_ref:
                in_ref = False
        if in_ref:
            sec["kind"] = "ref"
    return sections


def _table_to_markdown(rows: list[list[str]]) -> str:
    """把表格单元格矩阵转为 Markdown 表格（空行丢弃、行宽补齐、单元格换行拼接）。"""
    rows = [[_join_cell_lines(str(c or "")) for c in row] for row in rows]
    rows = [row for row in rows if any(row)]
    if not rows:
        return ""
    width = max(len(row) for row in rows)

    def fmt(row: list[str]) -> str:
        cells = row + [""] * (width - len(row))
        return "| " + " | ".join(cells) + " |"

    lines = [fmt(rows[0]), "| " + " | ".join("---" for _ in range(width)) + " |"]
    lines.extend(fmt(row) for row in rows[1:])
    return "\n".join(lines)


_FIGURE_CAPTION_RE = re.compile(r"^(fig\.?|figure|图)\s*\d", re.IGNORECASE)
_TABLE_CAPTION_RE = re.compile(r"^(table)\s*\d", re.IGNORECASE)
# 表格区域收集时，正文行判据：多行且较长视为普通段落（表格行通常是单行/短块）
_TABLE_PROSE_MAX_CHARS = 150
# 正文里引用表格的句子（"Table 2 presents the results..."）不是图注
_TABLE_PROSE_VERB_RE = re.compile(
    r"\b(presents|shows|lists|illustrates|reports|displays|summarizes|describes|"
    r"compares|outlines|details|gives)\b",
    re.IGNORECASE,
)


def _looks_like_table_row(line: str) -> bool:
    """判断一行是否像表格行：较短（真实表格行通常 <90 字符）且含多个空白分隔的列。"""
    return len(line) < 90 and len(line.split()) >= 2


# ── 无损版面还原（2026-12-10）───────────────────────────────────────────────
# 设计原则：页面上的字必须有归属（表格内 / 表格旁 / 页脚 / 正文），禁止静默丢弃。
# 以下判定只看几何位置与文本形态，不做任何文档类型猜测，论文/公文/报表共用。

# PDF 文本层常见的部首形字符：逐字归一为正常汉字。
# 两类来源（2026-12-10 实测真实采购需求 PDF）：
# - 康熙部首区（2F00–2FDF，44 种）：NFKC 有归一映射，直接用 NFKC；
# - 简化部首区（2E80–2EFF）：NFKC 基本无效（115 个里只有 2 个有效），
#   且这些码位在文本层里就是当整字用的（「⺠⺠医院」「-第19⻚-」），
#   按官方字符名建显式映射表（CJK RADICAL C-SIMPLIFIED X → 对应简体字）。
# ①②③、全角标点不在映射内，保持原样——引用必须与原文逐字一致，禁止全局 NFKC。
_RADICAL_CHAR_MAP = {
    "⺠": "民", "⻅": "见", "⻆": "角", "⻉": "贝", "⻋": "车",
    "⻓": "长", "⻔": "门", "⻘": "青", "⻙": "韦", "⻚": "页",
    "⻛": "风", "⻜": "飞", "⻝": "食", "⻞": "食", "⻟": "食", "⻠": "食",
    "⻢": "马", "⻥": "鱼", "⻦": "鸟", "⻧": "卤", "⻨": "麦",
    "⻩": "黄", "⻪": "黾", "⻬": "齐", "⻗": "雨", "⻊": "足", "⻁": "虎",
}
_CJK_RADICAL_RANGES = ((0x2E80, 0x2EFF), (0x2F00, 0x2FDF))

# 底部页脚判定：形如页码的短文本（-第19页-、19、19/24）
_PAGE_FOOTER_RE = re.compile(r"^[\s\-–—·.]*第?\s*\d{1,5}\s*页?\s*[\s\-–—·.]*$|^\d{1,5}\s*/\s*\d{1,5}$")

# 贴边认领的形态上限：长段是正文，不是表格旁注
_CLAIM_MAX_CHARS = 60
# 距表格边线的最大认领距离（pt）
_CLAIM_GAP_PT = 40.0

# 结构化开头：这类行是章节名/字段行，不是文档标题。
# 冒号规则只对中文短标签生效（「采购单位：…」「来源：…」），英文标题不受影响。
_STRUCTURAL_TITLE_RE = re.compile(
    r"^(第\s*[一二三四五六七八九十百千0-9]+\s*[章节篇部分]"
    r"|[一二三四五六七八九十]+\s*[、.．]"
    r"|chapter\s+\d"
    r"|（"
    r"|[\u4e00-\u9fff]{1,6}[:：])"
)


def normalize_compat_chars(text: str) -> str:
    """把部首形字符归一为正常汉字（如「⼈→人」「⻚→页」）；其余字符一律不动。"""
    if not text:
        return text
    out: list[str] = []
    for ch in text:
        code = ord(ch)
        if any(lo <= code <= hi for lo, hi in _CJK_RADICAL_RANGES):
            out.append(_RADICAL_CHAR_MAP.get(ch) or unicodedata.normalize("NFKC", ch))
        else:
            out.append(ch)
    return "".join(out)


def looks_like_structural_heading(text: str) -> bool:
    """判断一行是否是章节名/字段行等结构化开头（不适合当文档标题）。"""
    t = (text or "").strip()
    if not t:
        return False
    return bool(_STRUCTURAL_TITLE_RE.match(t)) or "（元）" in t


def _join_cell_lines(text: str) -> str:
    """单元格内换行的拼接：数字接数字、汉字接汉字直接连，只有英文单词间留空格。

    旧实现一律把换行换成空格，把「700,000.\\n00」拆成「700,000. 00」、
    序号「1\\n0」拆成「1 0」，对金额验算与行号识别是致命的。
    """
    lines = [ln.strip() for ln in (text or "").splitlines()]
    lines = [ln for ln in lines if ln]
    if not lines:
        return ""
    joined = lines[0]
    for nxt in lines[1:]:
        a = joined[-1]
        b = nxt[0]
        if a.isascii() and a.isalpha() and b.isascii() and b.isalpha():
            joined += " " + nxt  # 英文单词边界
        else:
            joined += nxt  # 数字、汉字、标点一律直接拼
    return joined


def _text_covered_by_table(block_text: str, table_text: str) -> bool:
    """块的文本是否已被表格 markdown 承载。

    比较前把空白与竖线分隔符一并压掉：片段常横跨多个单元格
    （「1 ★ 教师讲台桌」在表里是「1|★|教师讲台桌」），不压竖线永远对不上，
    会导致整行被重复补录（实测 ★ 计数从 72 翻倍到 133）。
    长片段再做字符二元组覆盖率判定：网格常把同一行的多个单元格裁开
    或乱序拼接，平铺包含比对不上，但内容确在表里——覆盖率 ≥70% 视为已收录。
    """
    flat = re.sub(r"[\s|]+", "", block_text or "")
    if not flat:
        return True
    if len(flat) <= 1:
        return False  # 单字符几乎必能碰巧匹配，宁可认领也不丢
    table_flat = re.sub(r"[\s|]+", "", table_text or "")
    if flat in table_flat:
        return True
    if len(flat) >= 20:
        bigrams = {flat[i : i + 2] for i in range(len(flat) - 1)}
        hits = sum(1 for bg in bigrams if bg in table_flat)
        if hits / len(bigrams) >= 0.7:
            return True
    return False


def _match_table_column(
    cx: float, block_bbox: tuple[float, float, float, float], columns: list[tuple[str, float, float]]
) -> str | None:
    """块的水平位置落在表格哪一列（列名来自表头单元格位置）。"""
    for name, x0, x1 in columns:
        if x0 - 10 <= cx <= x1 + 10:
            return name
        # 块整体在列宽范围内也算
        if block_bbox[0] >= x0 - 10 and block_bbox[2] <= x1 + 10:
            return name
    return None


def _x_overlap_ratio(a, b) -> float:
    """两 bbox 水平交集占较窄者宽度的比例（竖排字聚类用）。"""
    inter = min(a[2], b[2]) - max(a[0], b[0])
    if inter <= 0:
        return 0.0
    width = min(a[2] - a[0], b[2] - b[0])
    return inter / width if width else 0.0


def _y_gap(a, b) -> float:
    """两 bbox 的垂直空隙（重叠时为 0）。"""
    return max(a[1] - b[3], b[1] - a[3], 0.0)


def _cluster_vertical_fragments(
    entries: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """把同列相邻的散字块聚成词组（竖排表头「参/数/性/质」、数量「9/台」）。

    真实版式里竖排字是一个字一个文本块；按单块判断「是否已收录」
    必然误判（单字总能在长表里碰巧找到）。先按位置拼回词组，再判断。
    """
    clusters: list[list[dict[str, Any]]] = []
    for e in sorted(entries, key=lambda x: (x["bbox"][1], x["bbox"][0])):
        target = None
        for c in clusters:
            if any(
                _x_overlap_ratio(e["bbox"], m["bbox"]) >= 0.5
                and _y_gap(e["bbox"], m["bbox"]) <= 15.0
                for m in c
            ):
                target = c
                break
        if target is None:
            clusters.append([e])
        else:
            target.append(e)
    merged: list[dict[str, Any]] = []
    for c in clusters:
        c.sort(key=lambda x: x["bbox"][1])
        text = _join_cell_lines("\n".join(m["text"] for m in c))
        bbox = (
            min(m["bbox"][0] for m in c),
            min(m["bbox"][1] for m in c),
            max(m["bbox"][2] for m in c),
            max(m["bbox"][3] for m in c),
        )
        merged.append({"bbox": bbox, "text": text})
    return merged


def _claim_adjacent_text(
    blocks: list[dict[str, Any]],
    tables: list[dict[str, Any]],
) -> tuple[list[list[str]], list[tuple[float, float, float, float]]]:
    """贴边认领：把线框外的短文本归回所属表格（设计：字必须有归属）。

    判定只看几何与形态，不看文档类型：
    - 先按表分组候选块（线框内/紧贴上下缘/左右侧）；
    - 同表候选块按列聚类拼回词组（竖排表头、拆行数量都还原成词）；
    - 词组内容已在表格 markdown 里（表头竖字）→ 跳过；不在（漏收的
      数量/行名）→ 补录，能对上表头列名则带「（补录·列名）」标签。
    图注与「Table N presents…」类正文不认领；无边框表（无 columns）不参与。

    Returns:
        (每张表的补录行, 被认领的块 bbox 列表)
    """
    per_table: list[list[dict[str, Any]]] = [[] for _ in tables]
    claimed: list[tuple[float, float, float, float]] = []
    for block in blocks:
        # 单元格式拼接：块内折行按「数字接数字、汉字接汉字」规则并回
        text = _join_cell_lines(block.get("text") or "").strip()
        if not text or len(text) > _CLAIM_MAX_CHARS:
            continue
        if (
            _TABLE_CAPTION_RE.match(text)
            or _FIGURE_CAPTION_RE.match(text)
            or _TABLE_PROSE_VERB_RE.search(text)
        ):
            continue
        bb = tuple(block["bbox"])
        cx = (bb[0] + bb[2]) / 2
        for ti, table in enumerate(tables):
            if not table.get("columns"):
                # 无边框表（全宽 bbox）：参与认领会把下方正文卷进表格，跳过
                continue
            tb = table["bbox"]
            inside = _rect_overlap_ratio(bb, tb) >= 0.6
            below = (
                tb[3] - 5 <= bb[1] <= tb[3] + _CLAIM_GAP_PT
                and tb[0] - 20 <= cx <= tb[2] + 20
            )
            # 上方不认领：论文表格上方常是正文段落（无真实上方补录场景）
            left = (
                bb[2] <= tb[0] + 15
                and bb[3] >= tb[1] - _CLAIM_GAP_PT
                and bb[1] <= tb[3] + _CLAIM_GAP_PT
            )
            right = (
                bb[0] >= tb[2] - 15
                and bb[3] >= tb[1] - _CLAIM_GAP_PT
                and bb[1] <= tb[3] + _CLAIM_GAP_PT
            )
            if inside or below or left or right:
                per_table[ti].append({"bbox": bb, "text": text})
                claimed.append(bb)
                break

    merged_lists: list[list[str]] = []
    for ti, entries in enumerate(per_table):
        lines: list[str] = []
        for group in _cluster_vertical_fragments(entries):
            text = group["text"].strip()
            if not text:
                continue
            stripped = re.sub(r"\s+", "", text)
            if not re.sub(r"[\W_]+", "", stripped) and "★" not in stripped and "▲" not in stripped:
                continue  # 纯标点/符号组（表格边缘的「。」等）：不是内容，不产出补录
            if _text_covered_by_table(text, tables[ti].get("text") or ""):
                continue  # 竖排表头等已在表格里的内容，不重复补录
            gb = group["bbox"]
            if gb[2] <= tables[ti]["bbox"][0] + 15:
                label: str | None = "行名"
            else:
                label = _match_table_column((gb[0] + gb[2]) / 2, gb,
                                            tables[ti].get("columns") or [])
                if label and (len(label) <= 1 or label.strip().isdigit()):
                    # 续表常把数据行误判成表头（列名是「6」「★」这类单字）——不当列名
                    label = None
            lines.append(f"（补录·{label}）{text}" if label else f"（补录）{text}")
        merged_lists.append(lines)
    return merged_lists, claimed


def _collect_repeated_bottom_texts(doc) -> set[str]:
    """预扫全部页面：底部区域里跨页重复出现的文本（真正的页脚）。

    单页出现的内容（如行名）不因位于页底而被丢弃——这是旧版一刀切
    50pt 页脚规则的根因修复。键先做部首归一（真实页脚常见「第19⻚-」）。
    """
    counts: dict[str, int] = {}
    for page in doc:
        height = page.rect.height
        for b in page.get_text("blocks"):
            if b[1] > height - 50:
                key = re.sub(r"\s+", "", normalize_compat_chars(b[4] or ""))
                if key and len(key) <= 80:
                    counts[key] = counts.get(key, 0) + 1
    return {k for k, c in counts.items() if c >= 2}


def _detect_page_tables(page, blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """混合检测结构化表格：有线表格走 PyMuPDF find_tables，无边框表格按图注锚点抓取。

    返回 [{bbox, top, text, exclude_bboxes}]：
      - text 为表格内容（有线表转 Markdown；无边框表为「图注 + 行文本」）
      - exclude_bboxes 为已被表格承载、需从正文排除的文本块 bbox（无边框表用）

    无边框表格（真实论文常见，无表格线）PyMuPDF 检测不到，这里以「Table N」图注为锚点，
    收集其后到下一个标题/图注/正文段落前的文本块作为表格区域。
    """
    page_width = page.rect.width
    result: list[dict[str, Any]] = []

    # 1) 有线表格（PyMuPDF 内置，输出 Markdown 网格）
    bordered: list[dict[str, Any]] = []
    try:
        found = page.find_tables()
        seen: set[tuple[float, float, float, float]] = set()
        for table in found.tables:
            try:
                bbox = tuple(table.bbox)
            except Exception:
                continue
            if bbox in seen:
                continue
            seen.add(bbox)
            try:
                rows = table.extract()
            except Exception:
                continue
            markdown = _table_to_markdown(rows)
            if markdown:
                # 表头列名 + 列位置（供贴边认领做列对齐）
                columns: list[tuple[str, float, float]] = []
                try:
                    header = table.header
                    names = [_join_cell_lines(str(n or "")) for n in (header.names or [])]
                    for name, cell in zip(names, header.cells or [], strict=False):
                        if name and cell:
                            columns.append((name, cell[0], cell[2]))
                except Exception:
                    columns = []
                bordered.append({"bbox": bbox, "text": markdown, "columns": columns})
    except Exception:
        logger.debug("有线表格检测失败 page=%s", getattr(page, "number", None), exc_info=True)

    # 贴边认领（2026-12-10）：线框外的短文本归回所属表格，杜绝「数量列整列消失」
    # 只认下方/左右/框内（论文表格上方常有正文段落，不做上方认领）
    claim_lines, claimed_bboxes = _claim_adjacent_text(blocks, bordered)
    for entry, lines in zip(bordered, claim_lines, strict=True):
        if lines:
            entry["text"] = entry["text"] + "\n" + "\n".join(lines)

    for entry in bordered:
        result.append(
            {
                "bbox": entry["bbox"],
                "top": entry["bbox"][1],
                "text": entry["text"],
                "exclude_bboxes": (),
                "claimed_bboxes": tuple(claimed_bboxes),
                "columns": entry["columns"],
            }
        )

    # 2) 无边框表格：以 Table 图注为锚点抓取区域（避免与有线表重复）。
    # 注意 PyMuPDF 常把「图注 + 表格行」合并进同一文本块：块首行为图注，其余行视为表体。
    ordered = sorted(blocks, key=lambda b: b["bbox"][1])
    for cblock in ordered:
        ctext = cblock["text"].strip()
        if not _TABLE_CAPTION_RE.match(ctext):
            continue
        cbbox = tuple(cblock["bbox"])
        # 图注区域已由有线表覆盖则跳过
        if any(_rect_overlap_ratio(cbbox, t["bbox"]) > 0.3 for t in bordered):
            continue
        cap_lines = [ln.strip() for ln in ctext.splitlines() if ln.strip()]
        caption = cap_lines[0]
        # 正文引用表格的句子不是图注（"Table 2 presents the results..."）
        if _TABLE_PROSE_VERB_RE.search(caption):
            continue
        # 图注应简洁（图注+说明合并成长行的视为正文，非图注）
        if not _looks_like_table_row(caption):
            continue
        # 真正的图注以句号/冒号结尾（"Table 1. Notably, to objectively..."未结尾标点 → 正文）
        if not caption.endswith((".", ":")) and len(caption) >= 30:
            continue
        # 块内除图注外的行视为表体行（只留形态像表格行的）；后续独立文本块继续收集
        row_blocks: list[tuple[tuple[float, float, float, float], str]] = [
            (cbbox, ln) for ln in cap_lines[1:] if _looks_like_table_row(ln)
        ]
        for b in ordered:
            if b["bbox"][1] <= cbbox[1]:
                continue
            t = b["text"].strip()
            if (
                _TABLE_CAPTION_RE.match(t)
                or _FIGURE_CAPTION_RE.match(t)
                or _HEADING_NUMBER_RE.match(t)
            ):
                break
            # 表注/说明（"As shown in Fig..."）结束表格区域
            if "as shown in" in t.lower():
                break
            # 多行且较长的块视为正文段落，结束表格区域
            if b["line_count"] >= 2 and len(t) > _TABLE_PROSE_MAX_CHARS:
                break
            if not _looks_like_table_row(t):
                break
            row_blocks.append((tuple(b["bbox"]), t))
            if len(row_blocks) >= 60:
                break
        if len(row_blocks) < 2:
            continue
        body = "\n".join(text for _, text in row_blocks)
        region_top = cbbox[1]
        region_bottom = max(bb[3] for bb, _ in row_blocks)
        result.append(
            {
                "bbox": (0.0, region_top, page_width, region_bottom),
                "top": region_top,
                "text": f"{caption}\n{body}",
                "exclude_bboxes": (cbbox, *(bb for bb, _ in row_blocks)),
            }
        )
    return result


def _rect_overlap_ratio(block_bbox: tuple[float, float, float, float], other_bbox) -> float:
    """block 与 other 的交集面积占 block 面积的比例。"""
    x0, y0 = max(block_bbox[0], other_bbox[0]), max(block_bbox[1], other_bbox[1])
    x1, y1 = min(block_bbox[2], other_bbox[2]), min(block_bbox[3], other_bbox[3])
    if x1 <= x0 or y1 <= y0:
        return 0.0
    inter = (x1 - x0) * (y1 - y0)
    block_area = (block_bbox[2] - block_bbox[0]) * (block_bbox[3] - block_bbox[1])
    return inter / block_area if block_area else 0.0


def _detect_page_figures(
    page,
    blocks: list[dict[str, Any]],
    *,
    describe_figures: bool = False,
) -> list[dict[str, Any]]:
    """检测页面内嵌图片并为其就近图注配对，产出 kind='figure' 的结构化块。

    只有能配到图注（Fig./Figure/图 N）的图片才产出（文本=图注，供检索命中）；
    describe_figures=True 时把图片本体送视觉模型生成中文描述一并并入（best-effort，
    配置缺失或调用失败自动降级为仅图注）。无图注的图片跳过。
    """
    try:
        images = page.get_image_info(xrefs=True)
    except Exception:
        logger.debug("图片检测失败 page=%s", getattr(page, "number", None), exc_info=True)
        return []

    captions: list[tuple[tuple[float, float, float, float], str]] = []
    for block in blocks:
        text = block["text"].strip()
        if _FIGURE_CAPTION_RE.match(text):
            captions.append((tuple(block["bbox"]), text))
    if not images or not captions:
        return []

    result: list[dict[str, Any]] = []
    used: set[tuple[float, float, float, float]] = set()
    for image in images:
        try:
            ib = tuple(image["bbox"])
        except KeyError:
            continue
        best: tuple[tuple[float, float, float, float], str] | None = None
        best_dist = float("inf")
        for cbbox, ctext in captions:
            if cbbox in used:
                continue
            # 图注应紧邻图片上方或下方且水平有重叠
            vertical_gap = min(abs(ib[1] - cbbox[3]), abs(cbbox[1] - ib[3]))
            horizontal_overlap = min(ib[2], cbbox[2]) - max(ib[0], cbbox[0])
            if horizontal_overlap <= 0 or vertical_gap > 40:
                continue
            iy = (ib[1] + ib[3]) / 2
            cy = (cbbox[1] + cbbox[3]) / 2
            dist = abs(iy - cy)
            if dist < best_dist:
                best_dist = dist
                best = (cbbox, ctext)
        if best is not None:
            cbbox, ctext = best
            used.add(cbbox)
            caption = f"{ctext} [图片]"
            # 可选：把图片本体送视觉模型生成中文描述（best-effort）
            if describe_figures:
                description = _figure_image_description(page, image)
                if description:
                    caption = f"{caption}\n[图片内容] {description}"
            result.append(
                {
                    "top": min(ib[1], cbbox[1]),
                    "caption": caption,
                    "caption_bbox": cbbox,
                }
            )
    return result


def _figure_image_description(page, image: dict[str, Any]) -> str | None:
    """提取页面内嵌图并调用视觉模型生成描述；任何失败返回 None（不影响解析）。"""
    try:
        xref = image.get("xref")
        if not xref:
            return None
        extracted = page.parent.extract_image(xref)
        image_bytes = extracted.get("image")
        image_ext = extracted.get("ext") or ""
        if not image_bytes or image_ext not in ("png", "jpeg"):
            return None
        return _describe_figure(image_bytes, image_ext)
    except Exception:
        logger.debug("图块描述失败", exc_info=True)
        return None


def _parse_pdf(file_path: Path, *, describe_figures: bool = False) -> ParsedDocument:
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

        # 底部页脚预扫（2026-12-10）：只有「跨页重复」的底部文本才是真正的页脚。
        # 单页出现的内容（如表格行名）不因位于页底而被静默丢弃。
        footer_repeats = _collect_repeated_bottom_texts(doc)

        for page_num, page in enumerate(doc, start=1):
            blocks = _extract_page_blocks(page)
            if not blocks:
                # 回退到普通文本提取
                text = _clean_pdf_text(page.get_text())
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

            # 页眉/页脚分离（无损原则）：顶部 50pt 维持原行为（论文页眉区）；
            # 底部只有「跨页重复」或「形如页码」才算页脚，其余交给正文/表格认领。
            # 页脚匹配先做部首归一（真实页脚常见「第19⻚-」部首形）。
            kept_blocks: list[dict[str, Any]] = []
            for block in blocks:
                y0, y1 = block["bbox"][1], block["bbox"][3]
                if y1 < 50:
                    header_footer_texts.append(block["text"])
                elif y0 > page_height - 50:
                    flat = normalize_compat_chars(block["text"])
                    if _PAGE_FOOTER_RE.match(flat.strip()) or (
                        re.sub(r"\s+", "", flat) in footer_repeats
                    ):
                        header_footer_texts.append(block["text"])
                    else:
                        kept_blocks.append(block)
                else:
                    kept_blocks.append(block)
            blocks = kept_blocks

            # 结构化表格：有线表走 PyMuPDF，无边框表按 Table 图注锚点抓取；表格承载的
            # 文本块从正文排除（避免重复），表格以 kind='table' 的 section 按阅读序输出。
            tables = _detect_page_tables(page, blocks)
            table_excluded_bboxes = {
                eb
                for t in tables
                for eb in (*t["exclude_bboxes"], *t.get("claimed_bboxes", ()))
            }
            # 结构化图片：内嵌图片 + 就近图注配对为 kind='figure'；图注不再以普通段落输出
            figures = _detect_page_figures(
                page, blocks, describe_figures=describe_figures
            )
            caption_bboxes = {f["caption_bbox"] for f in figures}

            body_blocks = []
            for block in blocks:
                if tuple(block["bbox"]) in caption_bboxes:
                    # 图注由 kind='figure' 结构化块承载，跳过正文重复输出
                    continue
                elif tuple(block["bbox"]) in table_excluded_bboxes:
                    # 无边框表的行文本 / 贴边认领的字由结构化表格承载
                    continue
                elif any(
                    _rect_overlap_ratio(block["bbox"], t["bbox"]) >= 0.6 for t in tables
                ):
                    # 有线表格单元格文本由结构化表格承载，跳过正文重复输出
                    continue
                else:
                    body_blocks.append(block)

            if not body_blocks and not tables and not figures:
                continue

            # 页面正文字号（按字符数加权），用于标题判定
            total_chars = sum(len(b["text"]) for b in body_blocks) or 1
            page_avg_size = sum(b["avg_size"] * len(b["text"]) for b in body_blocks) / total_chars

            # 双栏检测 + 阅读顺序重排（单栏时保持 y/x 排序）
            gutter = _detect_column_gutter(body_blocks, page.rect.width)
            page_texts = []
            page_section_items: list[tuple[float, dict[str, Any]]] = []
            for block in _order_blocks_reading(body_blocks, gutter):
                text = _clean_pdf_text(block["text"])

                if _classify_heading(block, page_avg_size):
                    sec: dict[str, Any] = {
                        "type": "heading",
                        "page": page_num,
                        "text": text,
                        "level": _guess_heading_level(block, page_avg_size),
                    }
                else:
                    sec = {"type": "paragraph", "page": page_num, "text": text}

                page_section_items.append((block["bbox"][1], sec))
                page_texts.append(text)

            # 按 top-y 把表格/图注穿插到正文阅读顺序中（文本块顺序保持不变）
            structured = [{"kind": "table", "top": t["top"], "text": t["text"]} for t in tables]
            structured += [{"kind": "figure", "top": f["top"], "text": f["caption"]} for f in figures]
            structured.sort(key=lambda x: x["top"])
            structured_idx = 0
            for y, sec in page_section_items:
                while (
                    structured_idx < len(structured)
                    and structured[structured_idx]["top"] <= y
                ):
                    struct_sec = {
                        "type": "paragraph",
                        "page": page_num,
                        "kind": structured[structured_idx]["kind"],
                        "text": structured[structured_idx]["text"],
                    }
                    sections.append(struct_sec)
                    page_texts.append(structured[structured_idx]["text"])
                    structured_idx += 1
                sections.append(sec)
            while structured_idx < len(structured):
                struct_sec = {
                    "type": "paragraph",
                    "page": page_num,
                    "kind": structured[structured_idx]["kind"],
                    "text": structured[structured_idx]["text"],
                }
                sections.append(struct_sec)
                page_texts.append(structured[structured_idx]["text"])
                structured_idx += 1

            if page_texts:
                text_parts.append("\n".join(page_texts))

    result = "\n\n".join(text_parts)
    sections = _tag_reference_sections(sections)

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


def _pdf_backend_is(backend: str) -> bool:
    """判断 PDF 解析后端是否启用（读取 PDF_PARSE_BACKEND）。"""
    from app.config import get_settings

    return get_settings().pdf_parse_backend == backend


def _parse_pdf_marker(file_path: Path) -> ParsedDocument:
    """走 pdf-struct sidecar（marker）做结构化解析，映射回 ParsedDocument。"""
    from app.config import get_settings
    from app.services.pdf_struct_client import map_struct_to_parsed, parse_with_pdf_struct

    settings = get_settings()
    payload = parse_with_pdf_struct(
        file_path,
        settings.pdf_struct_base_url,
        timeout=settings.pdf_struct_timeout_seconds,
    )
    parsed = map_struct_to_parsed(payload)
    # 兜底：sidecar 未给出标题时从文本提取
    if not parsed.metadata.get("title"):
        parsed.metadata["title"] = _extract_title_from_text(parsed.text)
    return parsed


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
            and not looks_like_structural_heading(line)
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


def _iter_docx_block_items(doc):
    """按文档原始顺序产出段落与表格（python-docx 1.x 无 iter_inner_content）。

    只读段落会整表丢失（实测一份采购需求 Word 的三张★表全没了）——
    版面还原要求正文与表格保持原有先后关系。
    """
    from docx.oxml.ns import qn
    from docx.table import Table as DocxTable
    from docx.text.paragraph import Paragraph as DocxParagraph

    for child in doc.element.body.iterchildren():
        if child.tag == qn("w:p"):
            yield DocxParagraph(child, doc)
        elif child.tag == qn("w:tbl"):
            yield DocxTable(child, doc)


def _parse_docx(file_path: Path) -> ParsedDocument:
    """使用 python-docx 解析 Word 文档：段落与表格按原顺序，表格转 Markdown 网格。"""
    from docx import Document
    from docx.table import Table as DocxTable

    doc = Document(file_path)
    text_parts: list[str] = []
    sections: list[dict[str, Any]] = []
    metadata = {"source": "docx"}

    for item in _iter_docx_block_items(doc):
        if isinstance(item, DocxTable):
            rows = [[cell.text or "" for cell in row.cells] for row in item.rows]
            markdown = _table_to_markdown(rows)
            if markdown:
                sections.append({"type": "paragraph", "kind": "table", "text": markdown})
                text_parts.append(markdown)
            continue
        # 段落
        text = item.text.strip()
        if not text:
            continue

        # 检测标题样式
        style_name = item.style.name if item.style else ""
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


_VLM_IMAGE_PROMPT = (
    "分析这张图片，输出 JSON（不要输出其他内容）。字段：\n"
    "safe: 布尔值，图片内容是否合规（涉黄/暴力/赌博/诈骗/敏感政治/二维码钓鱼/身份证件等一律 false）\n"
    "category: 图片类型，取 chart/photo/diagram/screenshot/text 之一\n"
    "caption: 中文详细描述。若是论文图表（折线图、柱状图、架构图、流程图等），说明图的类型、"
    "坐标轴含义、主要趋势或结构要点；若是照片或截图，描述主体与关键信息。200-400 字\n"
    "text_ocr: 图中出现的文字（逐字提取，无文字则为空字符串）\n"
    "unsafe_reason: 若 safe=false，简述原因；否则为空字符串\n"
    '格式示例：{"safe": true, "category": "chart", "caption": "...", "text_ocr": "...", "unsafe_reason": ""}'
)


def _call_vision_model(
    image_bytes: bytes,
    mime: str,
    prompt: str,
    *,
    max_tokens: int = 800,
    timeout: float = 120.0,
) -> str | None:
    """调用视觉模型（OpenAI 兼容 chat/completions）。

    图片解析与论文内嵌图描述共用；配置缺失或任何调用失败返回 None
    （调用方自行决定是 fail-closed 还是 best-effort 降级）。
    """
    import base64

    import httpx

    from app.config import get_settings

    settings = get_settings()
    base_url = settings.vision_base_url
    api_key = settings.vision_api_key
    if not base_url or not api_key:
        return None
    b64 = base64.b64encode(image_bytes).decode()
    try:
        response = httpx.post(
            f"{base_url.rstrip('/')}/chat/completions",
            headers={"Authorization": f"Bearer {api_key}"},
            json={
                "model": settings.vision_model,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": prompt},
                            {
                                "type": "image_url",
                                "image_url": {"url": f"data:{mime};base64,{b64}"},
                            },
                        ],
                    }
                ],
                "max_tokens": max_tokens,
                "stream": False,
            },
            timeout=timeout,
        )
        response.raise_for_status()
        return (
            response.json()
            .get("choices", [{}])[0]
            .get("message", {})
            .get("content", "")
            .strip()
        )
    except Exception:
        logger.warning("视觉模型调用失败", exc_info=True)
        return None


_FIGURE_PROMPT = (
    "这是学术论文中的一张图（图表/架构图/流程图/照片/截图等）。"
    "请用中文先概括图片类型，再简述内容要点，60-150 字。"
)


def _describe_figure(image_bytes: bytes, image_ext: str) -> str | None:
    """为论文内嵌图生成中文描述（best-effort，失败返回 None）。"""
    mime = "image/png" if image_ext == "png" else "image/jpeg"
    text = _call_vision_model(image_bytes, mime, _FIGURE_PROMPT, max_tokens=300, timeout=60.0)
    return (text or "").strip() or None


def _parse_image(file_path: Path) -> ParsedDocument:
    """调用视觉模型分析图片，一次调用同时得到合规判定、类型、描述与 OCR 文字。

    - 视觉模型必须显式配置 VISION_BASE_URL / VISION_API_KEY，不回退 embedding/LLM 配置
      （embedding 接入本地模型后，其地址无法提供视觉能力）。
    - 返回的 ParsedDocument.text 由 caption + OCR 文字组成，进入切分/embedding 流水线，
      使图片的语义与图内文字都可被检索；metadata 携带 safe/category/unsafe_reason 供
      内容合规判定使用。
    """
    import json

    from app.config import get_settings

    settings = get_settings()
    if not settings.vision_base_url or not settings.vision_api_key:
        raise DocumentParseError("未配置视觉模型接入（VISION_BASE_URL / VISION_API_KEY）")

    suffix = file_path.suffix.lower()
    mime = "image/png" if suffix == ".png" else "image/jpeg"
    raw = _call_vision_model(file_path.read_bytes(), mime, _VLM_IMAGE_PROMPT)
    if not raw:
        raise DocumentParseError("视觉模型未返回有效的图片分析结果")

    match = re.search(r"\{.*\}", raw, re.DOTALL)
    if not match:
        raise DocumentParseError("视觉模型返回内容不是有效 JSON")
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError as exc:
        raise DocumentParseError(f"视觉模型返回 JSON 解析失败: {exc}") from exc

    caption = str(data.get("caption") or "").strip()
    if not caption:
        raise DocumentParseError("视觉模型未返回有效的图片描述")

    text_ocr = str(data.get("text_ocr") or "").strip()
    # 描述为语义主体，OCR 文字作为补充段落一并入向量，提升图内文字的关键词召回
    text = caption + (f"\n\n[图中文字] {text_ocr}" if text_ocr else "")

    return ParsedDocument(
        text=text,
        metadata={
            "source": "image",
            "vision_model": settings.vision_model,
            "safe": bool(data.get("safe", True)),
            "category": str(data.get("category") or "photo"),
            "unsafe_reason": str(data.get("unsafe_reason") or "").strip(),
            "caption": caption,
            "text_ocr": text_ocr,
        },
        sections=[{"type": "paragraph", "text": text}],
    )


def _parse_csv(file_path: Path) -> ParsedDocument:
    """延迟导入，避免表格解析器与 ParsedDocument 定义互相依赖。"""
    from app.services.spreadsheet_parser import parse_csv_document

    return parse_csv_document(file_path)


def _parse_xlsx(file_path: Path) -> ParsedDocument:
    from app.services.spreadsheet_parser import parse_xlsx_document

    return parse_xlsx_document(file_path)


_PARSERS = {
    "pdf": _parse_pdf,
    "docx": _parse_docx,
    "txt": _parse_txt,
    "csv": _parse_csv,
    "xlsx": _parse_xlsx,
    "html": _parse_html,
    "png": _parse_image,
    "jpg": _parse_image,
    "jpeg": _parse_image,
}
