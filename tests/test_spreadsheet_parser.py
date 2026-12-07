"""CSV / XLSX 解析与检索预览回归。"""

from __future__ import annotations

import zipfile

import pytest

from app.services import spreadsheet_parser
from app.services.document_parser import DocumentParseError, extract_paper_metadata, parse_document


def _xlsx_file(path):
    files = {
        "xl/workbook.xml": """<?xml version="1.0" encoding="UTF-8"?>
<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"
 xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
 <sheets>
  <sheet name="设备表" sheetId="1" r:id="rId1" />
  <sheet name="复核表" sheetId="2" r:id="rId2" />
 </sheets>
</workbook>""",
        "xl/_rels/workbook.xml.rels": """<?xml version="1.0" encoding="UTF-8"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
 <Relationship Id="rId1" Type="worksheet" Target="worksheets/sheet1.xml" />
 <Relationship Id="rId2" Type="worksheet" Target="worksheets/sheet2.xml" />
</Relationships>""",
        "xl/sharedStrings.xml": """<?xml version="1.0" encoding="UTF-8"?>
<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
 <si><t>设备</t></si><si><t>电压</t></si><si><t>A-01</t></si>
</sst>""",
        "xl/worksheets/sheet1.xml": """<?xml version="1.0" encoding="UTF-8"?>
<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
 <sheetData>
  <row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c></row>
  <row r="2"><c r="A2" t="s"><v>2</v></c><c r="C2"><v>220</v></c></row>
  <row r="3"><c r="A3" t="inlineStr"><is><t>含|管道</t></is></c><c r="B3" t="b"><v>1</v></c></row>
 </sheetData>
</worksheet>""",
        "xl/worksheets/sheet2.xml": """<?xml version="1.0" encoding="UTF-8"?>
<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
 <sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>结论</t></is></c></row>
 <row r="2"><c r="A2" t="inlineStr"><is><t>通过</t></is></c></row></sheetData>
</worksheet>""",
    }
    with zipfile.ZipFile(path, "w") as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return path


def test_parse_csv_with_semicolon_and_chinese(tmp_path):
    path = tmp_path / "devices.csv"
    path.write_text("设备;电压\nA-01;220\n", encoding="utf-8")

    parsed = parse_document(path, "csv")

    assert parsed.metadata["source"] == "csv"
    assert "A-01" in parsed.text and "220" in parsed.text
    assert parsed.sections[0]["kind"] == "table"
    assert parsed.sections[0]["page"] == 1
    assert extract_paper_metadata(path, "csv") == {"title": None, "journal": None}


def test_parse_xlsx_shared_inline_sparse_and_multiple_sheets(tmp_path):
    path = _xlsx_file(tmp_path / "devices.xlsx")

    parsed = parse_document(path, "xlsx")

    assert parsed.metadata["sheet_names"] == ["设备表", "复核表"]
    assert "A-01" in parsed.text and "220" in parsed.text
    assert "含\\|管道" in parsed.text and "TRUE" in parsed.text
    assert "复核表" in parsed.text and "通过" in parsed.text
    assert {section["kind"] for section in parsed.sections} == {"table"}
    assert {section["page"] for section in parsed.sections} == {1, 2}
    assert extract_paper_metadata(path, "xlsx") == {"title": None, "journal": None}


def test_long_csv_preview_is_explicitly_truncated(tmp_path, monkeypatch):
    monkeypatch.setattr(spreadsheet_parser, "MAX_ROWS_PER_SHEET", 3)
    path = tmp_path / "long.csv"
    path.write_text("name,value\na,1\nb,2\nc,3\nd,4\n", encoding="utf-8")

    parsed = parse_document(path, "csv")

    assert parsed.metadata["truncated"] is True
    assert "检索预览仅包含前 3 个非空行" in parsed.text
    assert "| d | 4 |" not in parsed.text


def test_invalid_xlsx_has_readable_parse_error(tmp_path):
    path = tmp_path / "broken.xlsx"
    path.write_bytes(b"not a zip")

    with pytest.raises(DocumentParseError, match="解析文档失败"):
        parse_document(path, "xlsx")
