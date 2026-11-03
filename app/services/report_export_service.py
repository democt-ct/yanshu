"""深度研究报告导出：Markdown → docx（PLAN 阶段 5.3）。

按用户拍板：产物**不入文献库**，仅作为可下载附件提供。
转换覆盖报告实际出现的 Markdown 子集：标题、段落、无序/有序列表、
表格、引用块；行内 **加粗** 与 [链接](url) 转为对应 run，其余标记剥除。
"""

import io
import re
from typing import Any

from docx import Document
from docx.shared import Pt

_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")
_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")


def _add_inline_runs(paragraph: Any, text: str) -> None:
    """行内格式：[文本](链接) 保留文本并附链接；**加粗** 转粗体 run。"""
    pos = 0
    for match in _LINK_RE.finditer(text):
        if match.start() > pos:
            _add_bold_runs(paragraph, text[pos:match.start()])
        label = match.group(1)
        url = match.group(2)
        run = paragraph.add_run(label)
        run.bold = True
        tail = paragraph.add_run(f"（{url}）")
        tail.font.color.rgb = None
        pos = match.end()
    if pos < len(text):
        _add_bold_runs(paragraph, text[pos:])


def _add_bold_runs(paragraph: Any, text: str) -> None:
    # 剥除剩余的单星/反引号标记（报告正文不依赖斜体/行内代码样式）
    text = text.replace("`", "")
    pos = 0
    for match in _BOLD_RE.finditer(text):
        if match.start() > pos:
            paragraph.add_run(text[pos:match.start()].replace("*", ""))
        paragraph.add_run(match.group(1)).bold = True
        pos = match.end()
    if pos < len(text):
        paragraph.add_run(text[pos:].replace("*", ""))


def _add_table(doc: Any, rows: list[list[str]]) -> None:
    if not rows:
        return
    table = doc.add_table(rows=len(rows), cols=len(rows[0]))
    table.style = "Table Grid"
    for r_idx, row in enumerate(rows):
        for c_idx, cell_text in enumerate(row):
            if c_idx >= len(table.rows[r_idx].cells):
                break
            cell = table.rows[r_idx].cells[c_idx]
            cell.text = ""
            _add_inline_runs(cell.paragraphs[0], cell_text.strip())
            for paragraph in cell.paragraphs:
                for run in paragraph.runs:
                    run.font.size = Pt(10)
                    if r_idx == 0:
                        run.bold = True


def markdown_to_docx(md_text: str, *, title: str | None = None) -> bytes:
    """把深度研究报告的 Markdown 子集转换为 docx 字节流。"""
    doc = Document()
    lines = md_text.split("\n")
    idx = 0
    if title:
        doc.add_heading(title, level=0)

    while idx < len(lines):
        line = lines[idx].rstrip()

        # 表格块：| 开头 + 下一行是分隔行（|---|）
        if line.startswith("|") and idx + 1 < len(lines) and re.match(r"^\s*\|?[\s:|-]+\|?\s*$", lines[idx + 1]):
            rows: list[list[str]] = []
            while idx < len(lines) and lines[idx].strip().startswith("|"):
                raw = lines[idx].strip().strip("|")
                cells = [c.strip() for c in raw.split("|")]
                if not re.match(r"^[\s:|-]+$", lines[idx].strip()):
                    rows.append(cells)
                idx += 1
            _add_table(doc, rows)
            continue

        stripped = line.strip()
        if not stripped:
            idx += 1
            continue

        heading = re.match(r"^(#{1,4})\s+(.*)$", stripped)
        if heading:
            level = min(len(heading.group(1)), 3)
            doc.add_heading(heading.group(2), level=level)
            idx += 1
            continue

        if stripped.startswith("> "):
            paragraph = doc.add_paragraph()
            paragraph.paragraph_format.left_indent = Pt(18)
            _add_inline_runs(paragraph, stripped[2:])
            idx += 1
            continue

        if re.match(r"^[-*]\s+", stripped):
            paragraph = doc.add_paragraph(style="List Bullet")
            _add_inline_runs(paragraph, re.sub(r"^[-*]\s+", "", stripped))
            idx += 1
            continue

        if re.match(r"^\d+[.、)]\s+", stripped):
            paragraph = doc.add_paragraph(style="List Number")
            _add_inline_runs(paragraph, re.sub(r"^\d+[.、)]\s+", "", stripped))
            idx += 1
            continue

        if re.match(r"^(-{3,}|\*{3,})$", stripped):
            idx += 1
            continue

        paragraph = doc.add_paragraph()
        _add_inline_runs(paragraph, stripped)
        idx += 1

    buffer = io.BytesIO()
    doc.save(buffer)
    return buffer.getvalue()
