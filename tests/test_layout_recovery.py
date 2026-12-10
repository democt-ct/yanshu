"""无损版面还原 v1（2026-12-10）：读文件层的设计约束测试。

设计四层中的第 1 层（版面还原）与第 2 层（入库事实）的入口约束：
- 页面上的字必须有归属：贴边认领把线框外的短文本归回表格，不静默丢弃；
- 底部页脚区不再一刀切：跨页重复或形如页码才算页脚，一次性内容保留；
- 单元格换行拼接：金额、序号不被拆成两半；
- 部首形字符归一（①、全角标点保持原样，引用必须与原文一致）；
- Word 按原文顺序读段落与表格；
- 上传标题裁决：章节名/字段行不当文档名；
- 入库事实抽取：数量/金额/期限/★ 整理成可直查清单；
- 按页精读渲染：锚点照抄、可续读；
- 架构守护：解析器源码不得出现场景专名（基座不认识场景）。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest


class TestNormalizeCompatChars:
    def test_radical_to_cjk(self):
        from app.services.document_parser import normalize_compat_chars

        assert normalize_compat_chars("采购⼈") == "采购人"
        assert normalize_compat_chars("最⾼限价") == "最高限价"

    def test_simplified_radical_to_cjk(self):
        # 简化部首区（2E80 块）：NFKC 无映射，靠显式映射表
        from app.services.document_parser import normalize_compat_chars

        assert normalize_compat_chars("-第19⻚-") == "-第19页-"
        assert normalize_compat_chars("⼈⺠医院") == "人民医院"
        assert normalize_compat_chars("⻓⻛⻋⻔") == "长风车门"

    def test_circled_number_unchanged(self):
        from app.services.document_parser import normalize_compat_chars

        # ①②③ 是正文符号，全局 NFKC 会把 ① 变 1——禁止
        assert normalize_compat_chars("①②③") == "①②③"

    def test_fullwidth_punct_unchanged(self):
        from app.services.document_parser import normalize_compat_chars

        assert normalize_compat_chars("！（）；：。、") == "！（）；：。、"


class TestJoinCellLines:
    def test_amount_across_lines(self):
        from app.services.document_parser import _join_cell_lines

        assert _join_cell_lines("700,000.\n00") == "700,000.00"

    def test_row_number_across_lines(self):
        from app.services.document_parser import _join_cell_lines

        assert _join_cell_lines("1\n0") == "10"

    def test_cjk_glued(self):
        from app.services.document_parser import _join_cell_lines

        assert _join_cell_lines("采购\n人") == "采购人"

    def test_english_words_keep_space(self):
        from app.services.document_parser import _join_cell_lines

        assert _join_cell_lines("Section\nNotes") == "Section Notes"

    def test_mixed_alnum_glued(self):
        from app.services.document_parser import _join_cell_lines

        assert _join_cell_lines("USB\n3.2") == "USB3.2"

    def test_empty(self):
        from app.services.document_parser import _join_cell_lines

        assert _join_cell_lines("") == ""
        assert _join_cell_lines("  \n  ") == ""


class TestClaimAdjacentText:
    """贴边认领（纯函数）：用真实标书第 4/6 页的几何坐标做回归。"""

    def _table(self, bbox, text, columns):
        return {"bbox": bbox, "text": text, "columns": columns}

    def test_inside_bbox_missed_by_grid(self):
        # 第 4 页真实坐标：「9」「台」在线框内、却没被收进单元格——两边都不收即整字消失
        from app.services.document_parser import _claim_adjacent_text

        tables = [self._table((197, 29, 541, 796), "| a | 采购数量 |", [("采购数量", 502, 541)])]
        blocks = [
            {"bbox": (526, 765, 532, 776), "text": "9"},
            {"bbox": (525, 785, 534, 795), "text": "台"},
        ]
        annotations, claimed = _claim_adjacent_text(blocks, tables)
        assert annotations[0] == ["（补录·采购数量）9台"]
        assert len(claimed) == 2

    def test_below_bbox_with_column(self):
        # 第 6 页真实坐标：「20台」在线框下缘外，正对「采购数量」列
        from app.services.document_parser import _claim_adjacent_text

        tables = [self._table((197, 29, 541, 774), "| a | 采购数量 |", [("采购数量", 502, 541)])]
        blocks = [{"bbox": (511, 789, 533, 800), "text": "20台"}]
        annotations, claimed = _claim_adjacent_text(blocks, tables)
        assert annotations[0] == ["（补录·采购数量）20台"]
        assert claimed

    def test_left_side_row_name(self):
        # 第 6 页真实坐标：产品名在表格左侧、页脚区上缘
        # （此处是纯函数层，部首归一发生在 parse_document 出口，故期望原样部首字符）
        from app.services.document_parser import _claim_adjacent_text

        tables = [self._table((197, 29, 541, 774), "| a |", [("参数", 197, 226)])]
        blocks = [{"bbox": (44, 807, 160, 818), "text": "5 图形⼯作站⼆"}]
        annotations, claimed = _claim_adjacent_text(blocks, tables)
        assert annotations[0] == ["（补录·行名）5 图形⼯作站⼆"]
        assert claimed

    def test_covered_text_not_claimed(self):
        # 已在表格 markdown 里的字不产出补录行；但块仍被表格吸收（从正文排除），
        # claimed 语义是「该块由表格承载」，不是「产出了补录行」。
        from app.services.document_parser import _claim_adjacent_text

        tables = [self._table((197, 29, 541, 774), "| 主板 |", [("参数", 197, 226)])]
        blocks = [{"bbox": (210, 100, 260, 115), "text": "主板"}]
        annotations, claimed = _claim_adjacent_text(blocks, tables)
        assert annotations[0] == []
        assert claimed == [(210, 100, 260, 115)]

    def test_caption_and_long_prose_not_claimed(self):
        from app.services.document_parser import _claim_adjacent_text

        tables = [self._table((197, 29, 541, 774), "| a |", [("参数", 197, 226)])]
        blocks = [
            {"bbox": (210, 780, 400, 795), "text": "Table 3. Results of ablation study"},
            {"bbox": (210, 780, 540, 795), "text": "这一行是很长的正文段落，不应该被认领进表格" * 3},
        ]
        annotations, claimed = _claim_adjacent_text(blocks, tables)
        assert annotations[0] == []
        assert claimed == []

    def test_borderless_table_skipped(self):
        # 无边框表（论文场景）不参与认领，避免把下方正文卷进表格
        from app.services.document_parser import _claim_adjacent_text

        tables = [{"bbox": (0, 100, 612, 300), "text": "rows"}]
        blocks = [{"bbox": (300, 310, 340, 322), "text": "20台"}]
        annotations, claimed = _claim_adjacent_text(blocks, tables)
        assert annotations[0] == []
        assert claimed == []


def _make_footer_pdf(tmp_path: Path) -> Path:
    """合成三页 ASCII PDF，验证底部页脚的两条规则。

    fitz 默认页高 842pt，页脚区为 y>792；注意 fitz 会把页脚区里相距较近
    的多行合并成一个文本块，合并后「页码+刊物行」整块既不像页码也不
    跨页重复，两条规则都不命中——所以每页只放一个底部元素，规则分开验证；
    「一次性内容保留」由真实标书回归里的行名断言覆盖。
    """
    import fitz

    doc = fitz.open()
    p1 = doc.new_page()  # 595x842，底部 792 以下算页脚区
    p1.insert_text((30, 90), "Body paragraph one.")
    p1.insert_text((200, 830), "Journal of Testing 2026")
    p2 = doc.new_page()
    p2.insert_text((30, 90), "Body paragraph two.")
    p2.insert_text((200, 830), "Journal of Testing 2026")  # 与第 1 页重复 → 页脚
    p3 = doc.new_page()
    p3.insert_text((30, 90), "Body paragraph three.")
    p3.insert_text((200, 830), "- 20 -")  # 形如页码 → 页脚
    path = tmp_path / "footer.pdf"
    doc.save(str(path))
    doc.close()
    return path


class TestBottomFooterRule:
    def test_repeated_and_page_numbers_dropped(self, tmp_path: Path):
        from app.services.document_parser import parse_document

        parsed = parse_document(_make_footer_pdf(tmp_path), "pdf")
        assert "Journal of Testing 2026" not in parsed.text  # 跨页重复 → 页脚
        assert "- 20 -" not in parsed.text  # 形如页码 → 页脚
        assert "Body paragraph one." in parsed.text
        assert "Body paragraph two." in parsed.text
        assert "Body paragraph three." in parsed.text


def _tender_sample_path() -> Path | None:
    """真实标书样本（2026-12-09 摸底入库的四川政府采购文件）。

    样本不入库（个人数据），克隆环境没有时跳过；本机/容器内存在时
    作为最强回归——摸底实测的四种丢字全部要在这里复检。
    """
    name = "03-图形工作站平台建设-采购需求.pdf"
    for base in (
        Path("/app/eval"),
        Path("/workspace/eval"),
        Path("eval"),
        Path("../eval"),
    ):
        candidate = base / "datasets" / "local" / "tender-20261209" / name
        if candidate.is_file():
            return candidate
    return None


class TestRealTenderRegression:
    """真实标书回归：数量列找回、行名找回、页脚丢弃、部首归一。"""

    def test_quantities_row_names_recovered_and_footer_dropped(self):
        from app.services.document_parser import parse_document

        sample = _tender_sample_path()
        if sample is None:
            pytest.skip("真实标书样本不在本环境（eval/datasets/local/tender-20261209）")
        parsed = parse_document(sample, "pdf")

        # 1) 三种工作站的采购数量必须被找回（摸底实测全部丢失）
        table_texts = [s["text"] for s in parsed.sections if s.get("kind") == "table"]
        joined = "\n".join(table_texts)
        assert "20台" in joined and "补录" in joined, "第 6 页 20台 未找回"
        assert "9台" in joined and "补录" in joined, "第 4 页 9台 未找回"
        assert "15台" in joined, "第 9 页 15台 未找回"

        # 2) 行名归位：产品名跟参数表走（数字+汉字按单元格规则直连，部首已归一）
        assert "（补录·行名）5图形工作站二" in joined
        assert "（补录·行名）4图形工作站一" in joined
        assert "（补录·行名）6图形工作站三" in joined

        # 3) 页脚（含部首形「第19⻚-」）不再混进正文
        assert "-第19页-" not in parsed.text
        assert "第19⻚" not in parsed.text

        # 4) 部首归一：正文里能搜到正常汉字
        assert "采购人" in parsed.text or "投标人" in parsed.text

        # 5) ★ 总量不丢不重（原文 72 处，允许认领补录带来的少量标注重复）
        star_count = parsed.text.count("★")
        assert 72 <= star_count <= 80, f"★ 数量异常: {star_count}"


class TestDocxTablesInOrder:
    def test_paragraphs_and_tables_interleaved(self, tmp_path: Path):
        from docx import Document as DocxDocument

        from app.services.document_parser import parse_document

        doc = DocxDocument()
        doc.add_paragraph("第一段正文")
        table = doc.add_table(rows=2, cols=2)
        table.cell(0, 0).text = "名称"
        table.cell(0, 1).text = "数量"
        table.cell(1, 0).text = "工作站\n型号A"
        table.cell(1, 1).text = "700,000.\n00"
        doc.add_paragraph("第二段正文")
        path = tmp_path / "t.docx"
        doc.save(str(path))

        parsed = parse_document(path, "docx")
        texts = [s.get("text", "") for s in parsed.sections]
        table_secs = [s for s in parsed.sections if s.get("kind") == "table"]
        assert len(table_secs) == 1, "Word 表格应产出 kind=table 的结构化块"
        assert "| 名称 | 数量 |" in table_secs[0]["text"]
        assert "700,000.00" in table_secs[0]["text"]
        # 顺序：表格必须夹在两段正文之间
        first = next(i for i, t in enumerate(texts) if "第一段正文" in t)
        second = next(i for i, t in enumerate(texts) if "第二段正文" in t)
        tbl = next(i for i, s in enumerate(parsed.sections) if s.get("kind") == "table")
        assert first < tbl < second


class TestUploadTitleResolution:
    def test_chapter_title_rejected(self):
        from app.routers.documents import _resolve_upload_title

        assert (
            _resolve_upload_title("第三章 技术、服务及其他要求", "采购需求-医保平台.pdf", None)
            == "采购需求-医保平台"
        )

    def test_field_line_rejected(self):
        from app.routers.documents import _resolve_upload_title

        assert (
            _resolve_upload_title("采购单位：若尔盖县人民法院", "采购需求-科技法庭.pdf", None)
            == "采购需求-科技法庭"
        )

    def test_paper_title_kept(self):
        from app.routers.documents import _resolve_upload_title

        assert (
            _resolve_upload_title("Attention Is All You Need", "1706.03762.pdf", None)
            == "Attention Is All You Need"
        )

    def test_non_paper_category_prefers_filename(self):
        from app.routers.documents import _resolve_upload_title

        assert (
            _resolve_upload_title("某个像样的标题", "设备清单-2026.xlsx", "数据表格")
            == "设备清单-2026"
        )

    def test_structural_detection(self):
        from app.services.document_parser import looks_like_structural_heading

        assert looks_like_structural_heading("第三章 技术、服务及其他要求")
        assert looks_like_structural_heading("三、总体要求")
        assert looks_like_structural_heading("（注：本章的带★要求为实质性要求）")
        assert looks_like_structural_heading("采购单位：若尔盖县人民法院")
        assert looks_like_structural_heading("采购包预算金额（元）: 700,000.00")
        assert not looks_like_structural_heading("Attention Is All You Need")
        assert not looks_like_structural_heading("一种用于工业缺陷检测的多级动态自蒸馏网络")


class TestDocumentFacts:
    def _parsed(self, sections):
        from app.services.document_parser import ParsedDocument

        return ParsedDocument(text="\n".join(s.get("text", "") for s in sections),
                              metadata={}, sections=sections)

    def test_quantity_money_term_star(self):
        from app.services.document_facts_service import extract_document_facts

        sections = [
            {"type": "paragraph", "page": 1, "text": "采购包预算金额（元）: 1,188,000.00 采购包最高限价（元）: 1,188,000.00"},
            {
                "type": "paragraph",
                "page": 6,
                "kind": "table",
                "text": "| ★ | 参数 | 序号 |\n（补录·行名）5 图形工作站二\n（补录·采购数量）20台",
            },
            {"type": "paragraph", "page": 12, "kind": "table", "text": "| 6 | ★ | 质量保修范围 | 质保期：自验收合格之日起，整机质保三年 |"},
        ]
        lines = extract_document_facts(self._parsed(sections), doc_title="图形工作站")
        assert any("图形工作站二" in ln and "20台" in ln and "第6页" in ln for ln in lines), lines
        assert any("1,188,000.00" in ln and "第1页" in ln for ln in lines), lines
        assert any("质保" in ln and "第12页" in ln for ln in lines), lines
        assert any("★" in ln and ("6" in ln and "12" in ln) for ln in lines), lines

    def test_dedupe_and_cap(self):
        from app.services.document_facts_service import extract_document_facts

        sections = [
            {"type": "paragraph", "page": i + 1, "text": f"第{i}行 服务期限：自合同签订之日起180日内完成"}
            for i in range(60)
        ]
        lines = extract_document_facts(self._parsed(sections))
        assert len(lines) <= 40
        assert len(set(lines)) == len(lines)


class TestRenderReadingView:
    def test_pages_anchors_and_next_page(self):
        from app.services.agent_tools import render_reading_view

        entries = [(0, "a" * 100, 1), (1, "b" * 100, 2), (2, "c" * 100, 7)]
        view = render_reading_view(entries, "b2fb050a-eb5f-4b63-bba8-eb7d9eb7c079", max_chars=250)
        assert "[b2fb050a#p1#c0]" in view["text"]
        assert "[b2fb050a#p2#c1]" in view["text"]
        assert "第1–2页" in view["pages_read"]
        assert view["next_page"] == 7
        assert view["truncated"] is True

    def test_start_page_skips_earlier(self):
        from app.services.agent_tools import render_reading_view

        entries = [(0, "a" * 50, 1), (1, "b" * 50, 2)]
        view = render_reading_view(entries, "b2fb050a-eb5f-4b63-bba8-eb7d9eb7c079",
                                   max_chars=1000, start_page=2)
        assert "c0" not in view["text"]
        assert "#p2#c1" in view["text"]

    def test_no_page_metadata(self):
        from app.services.agent_tools import render_reading_view

        entries = [(0, "无页码文档内容", None)]
        view = render_reading_view(entries, "b2fb050a-eb5f-4b63-bba8-eb7d9eb7c079", max_chars=1000)
        assert "无页码文档内容" in view["text"]
        assert view["next_page"] is None


class TestEnterpriseBudgetCaps:
    def test_enterprise_mode_has_hard_caps(self):
        from app.services.mode_presets import MODE_PRESETS

        preset = MODE_PRESETS["enterprise"]
        assert preset.max_rounds is not None and preset.max_rounds <= 12
        assert preset.budget_s is not None and preset.budget_s <= 420
        assert preset.token_budget is not None and preset.token_budget <= 400_000


class TestParserScenarioAgnostic:
    def test_parser_source_has_no_scenario_names(self):
        """架构守护：解析器是基座，不得出现招投标场景专名。"""
        src = Path("app/services/document_parser.py").read_text(encoding="utf-8")
        assert not re.search(r"招标|标书|废标|评标|投标", src), "解析器混入了场景专名，违反分层设计"
