"""CSV / XLSX 表格解析：仅使用标准库，输出可分块检索的 Markdown 表格。

解析结果用于阅读与 RAG 预览，单表最多索引前 1000 个非空行并明确标记截断；
需要完整数据计算时，由 run_code 将原始表格作为输入文件送入沙箱。
"""

from __future__ import annotations

import csv
import io
import posixpath
import re
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

from app.services.document_parser import DocumentParseError, ParsedDocument

MAX_ROWS_PER_SHEET = 1000
MAX_COLUMNS = 200
MAX_CELL_CHARS = 2000
MAX_SHEETS = 50
ROWS_PER_SECTION = 40
MAX_XML_BYTES = 128 * 1024 * 1024
MAX_SHARED_STRINGS = 200_000

_MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PACKAGE_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
_CELL_REF_RE = re.compile(r"^([A-Za-z]+)")


def _clean_cell(value: object) -> str:
    text = " ".join(str(value or "").replace("\x00", "").split())
    return text[:MAX_CELL_CHARS].replace("|", "\\|")


def _markdown_table(rows: list[list[str]], width: int) -> str:
    def fmt(row: list[str]) -> str:
        cells = [_clean_cell(cell) for cell in row[:width]]
        cells.extend([""] * (width - len(cells)))
        return "| " + " | ".join(cells) + " |"

    lines = [fmt(rows[0]), "| " + " | ".join("---" for _ in range(width)) + " |"]
    lines.extend(fmt(row) for row in rows[1:])
    return "\n".join(lines)


def _table_sections(
    rows: list[list[str]],
    *,
    sheet_name: str,
    sheet_index: int,
    truncated: bool,
) -> list[dict[str, object]]:
    rows = [[str(cell or "") for cell in row] for row in rows[:MAX_ROWS_PER_SHEET]]
    rows = [row for row in rows if any(row)]
    if not rows:
        return []
    width = min(max(len(row) for row in rows), MAX_COLUMNS)
    if width == 0:
        return []

    sections: list[dict[str, object]] = []
    header = rows[0]
    for start in range(0, len(rows), ROWS_PER_SECTION):
        batch = rows[start : start + ROWS_PER_SECTION]
        table_rows = batch if start == 0 else [header, *batch]
        end = start + len(batch)
        label = f"[工作表: {sheet_name} · 行 {start + 1}-{end}]"
        text = f"{label}\n{_markdown_table(table_rows, width)}"
        sections.append(
            {
                "type": "paragraph",
                "page": sheet_index,
                "kind": "table",
                "text": text,
            }
        )
    if truncated and sections:
        sections[-1]["text"] = (
            f"{sections[-1]['text']}\n\n"
            f"[检索预览仅包含前 {MAX_ROWS_PER_SHEET} 个非空行；原始文件可在沙箱中完整计算]"
        )
    return sections


def _parsed_table(
    sheets: list[tuple[str, list[list[str]], bool]],
    *,
    source: str,
) -> ParsedDocument:
    sections: list[dict[str, object]] = []
    metadata: dict[str, object] = {
        "source": source,
        "sheet_names": [name for name, _, _ in sheets],
        "truncated": any(truncated for _, _, truncated in sheets),
    }
    for sheet_index, (name, rows, truncated) in enumerate(sheets, start=1):
        sections.extend(
            _table_sections(
                rows,
                sheet_name=name,
                sheet_index=sheet_index,
                truncated=truncated,
            )
        )
    if not sections:
        raise DocumentParseError("表格中没有可读取的非空单元格")
    return ParsedDocument(
        text="\n\n".join(str(section["text"]) for section in sections),
        metadata=metadata,
        sections=sections,
    )


def parse_csv_document(file_path: Path) -> ParsedDocument:
    """解析 CSV，支持 UTF-8 / GB 系列编码与逗号、分号、制表符分隔。"""
    raw = file_path.read_bytes()
    for encoding in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            text = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise DocumentParseError("CSV 必须使用 UTF-8 或 GB18030 兼容编码")

    try:
        dialect = csv.Sniffer().sniff(text[:8192], delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    rows: list[list[str]] = []
    try:
        for row in csv.reader(io.StringIO(text), dialect=dialect):
            rows.append(row)
            if len(rows) > MAX_ROWS_PER_SHEET:
                break
    except csv.Error as exc:
        raise DocumentParseError(f"CSV 格式错误: {exc}") from exc
    truncated = len(rows) > MAX_ROWS_PER_SHEET
    return _parsed_table([("CSV", rows, truncated)], source="csv")


def _read_xml(archive: zipfile.ZipFile, name: str) -> ET.Element:
    try:
        info = archive.getinfo(name)
    except KeyError as exc:
        raise DocumentParseError(f"XLSX 缺少必要部件: {name}") from exc
    if info.file_size > MAX_XML_BYTES:
        raise DocumentParseError(f"XLSX XML 部件过大: {name}")
    try:
        return ET.fromstring(archive.read(name))
    except ET.ParseError as exc:
        raise DocumentParseError(f"XLSX XML 格式错误: {name}") from exc


def _shared_strings(archive: zipfile.ZipFile) -> list[str]:
    if "xl/sharedStrings.xml" not in archive.namelist():
        return []
    root = _read_xml(archive, "xl/sharedStrings.xml")
    strings: list[str] = []
    for item in root.findall(f"{{{_MAIN_NS}}}si"):
        strings.append("".join(item.itertext()))
        if len(strings) > MAX_SHARED_STRINGS:
            raise DocumentParseError("XLSX 共享字符串数量超过安全上限")
    return strings


def _column_number(reference: str, fallback: int) -> int:
    match = _CELL_REF_RE.match(reference or "")
    if not match:
        return fallback
    number = 0
    for char in match.group(1).upper():
        number = number * 26 + ord(char) - ord("A") + 1
    return number


def _cell_value(cell: ET.Element, shared_strings: list[str]) -> str:
    cell_type = cell.get("t", "n")
    if cell_type == "inlineStr":
        inline = cell.find(f"{{{_MAIN_NS}}}is")
        return "".join(inline.itertext()) if inline is not None else ""
    value_node = cell.find(f"{{{_MAIN_NS}}}v")
    value = value_node.text if value_node is not None and value_node.text else ""
    if cell_type == "s":
        try:
            return shared_strings[int(value)]
        except (ValueError, IndexError):
            return ""
    if cell_type == "b":
        return "TRUE" if value == "1" else "FALSE"
    return value


def _sheet_rows(root: ET.Element, shared_strings: list[str]) -> tuple[list[list[str]], bool]:
    rows: list[list[str]] = []
    truncated = False
    for row_node in root.findall(f".//{{{_MAIN_NS}}}sheetData/{{{_MAIN_NS}}}row"):
        if len(rows) >= MAX_ROWS_PER_SHEET:
            truncated = True
            break
        values_by_column: dict[int, str] = {}
        fallback_column = 1
        for cell in row_node.findall(f"{{{_MAIN_NS}}}c"):
            column = _column_number(cell.get("r", ""), fallback_column)
            fallback_column = column + 1
            if column > MAX_COLUMNS:
                continue
            value = _cell_value(cell, shared_strings)
            if value:
                values_by_column[column] = value
        if not values_by_column:
            continue
        width = min(max(values_by_column), MAX_COLUMNS)
        row = [values_by_column.get(index, "") for index in range(1, width + 1)]
        rows.append(row)
    return rows, truncated


def _sheet_targets(archive: zipfile.ZipFile) -> list[tuple[str, str]]:
    workbook = _read_xml(archive, "xl/workbook.xml")
    relationships = _read_xml(archive, "xl/_rels/workbook.xml.rels")
    targets = {
        rel.get("Id", ""): rel.get("Target", "")
        for rel in relationships.findall(f"{{{_PACKAGE_REL_NS}}}Relationship")
    }
    sheets: list[tuple[str, str]] = []
    for sheet in workbook.findall(f".//{{{_MAIN_NS}}}sheet"):
        name = sheet.get("name", "").strip() or f"Sheet{len(sheets) + 1}"
        rel_id = sheet.get(f"{{{_REL_NS}}}id", "")
        target = targets.get(rel_id) or f"worksheets/sheet{len(sheets) + 1}.xml"
        if target.startswith("/"):
            path = target.lstrip("/")
        else:
            path = posixpath.normpath(posixpath.join("xl", target))
        if not path.startswith("xl/") or ".." in Path(path).parts:
            raise DocumentParseError("XLSX 工作表路径不合法")
        sheets.append((name, path))
        if len(sheets) >= MAX_SHEETS:
            break
    return sheets


def parse_xlsx_document(file_path: Path) -> ParsedDocument:
    """解析 XLSX 工作表、共享字符串、内联字符串与稀疏单元格坐标。"""
    try:
        with zipfile.ZipFile(file_path) as archive:
            shared_strings = _shared_strings(archive)
            sheets: list[tuple[str, list[list[str]], bool]] = []
            for name, path in _sheet_targets(archive):
                root = _read_xml(archive, path)
                rows, truncated = _sheet_rows(root, shared_strings)
                sheets.append((name, rows, truncated))
    except zipfile.BadZipFile as exc:
        raise DocumentParseError("不是有效的 XLSX 文件") from exc
    return _parsed_table(sheets, source="xlsx")
