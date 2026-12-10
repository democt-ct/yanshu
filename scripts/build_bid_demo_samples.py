"""生成本地演示样本：报价错题 XLSX + 含超红线条款的采购合同 DOCX。

用法：
    python scripts/build_bid_demo_samples.py [--only xlsx|docx]
    （宿主机有 openpyxl、app 容器有 python-docx，两边各跑一半即可；
      不带参数时两个都生成，适合依赖齐全的环境。）

产物落在 eval/datasets/local/demo-3cases/（.gitignore 已排除 eval/datasets/local/）：
- demo-01-报价清单-含算术错误.xlsx
    品目与数量取自《03-图形工作站平台建设-采购需求.pdf》真实文件；
    故意埋两处错：图形工作站二的「合价」与单价×数量不符（-4,000），
    「总价」按正确合价之和填写（与错行合价之和差 4,000，勾稽必炸）；
    备注注明本项目最高限价。
- demo-02-设备采购合同-含超红线条款.docx
    精简采购合同（约 3 页），刻意埋两处高危红线：
    ①逾期违约金按日 1% 且累计不设上限；②预付款 85% 且质保期不写起算点；
    并故意不写「售后响应超时赔付比例」（供拒答场景实测）。
"""

from __future__ import annotations

import argparse
from pathlib import Path

OUTPUT_DIR = Path(__file__).resolve().parent.parent / "eval" / "datasets" / "local" / "demo-3cases"

# 品目/数量对齐《03-图形工作站平台建设-采购需求.pdf》（摸底实测核对的真值）
QUOTE_ROWS = [
    # (序号, 品目, 单位, 数量, 单价元, 写入合价元, 备注)
    (1, "图形工作站一", "台", 9, 55000, 495000, ""),
    (2, "图形工作站二", "台", 20, 22000, 436000, ""),  # 故意错：应为 440,000
    (3, "图形工作站三", "台", 15, 10000, 150000, ""),
    (4, "教师讲台桌", "套", 1, 6000, 6000, "含教师椅"),
    (5, "实训桌椅", "套", 30, 1200, 36000, ""),
    (6, "室内监控系统", "套", 1, 25000, 25000, "含硬盘录像机与 3 台半球摄像机"),
]
# 总价按「正确合价之和」填写（1,152,000）：与表内错行合价之和差 4,000
TOTAL_PRICE = 495000 + 440000 + 150000 + 6000 + 36000 + 25000
MAX_PRICE_NOTE = "本项目为四川工程职业技术大学图形工作站平台建设（三次），采购包最高限价 1,188,000.00 元（预算=限价，报价超限价作无效投标处理）。"


def build_quote_xlsx(path: Path) -> None:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

    wb = Workbook()
    ws = wb.active
    ws.title = "报价一览表"

    thin = Side(style="thin")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    head_fill = PatternFill("solid", fgColor="DDEBF7")
    head_font = Font(bold=True)

    ws.merge_cells("A1:G1")
    ws["A1"] = "投标报价一览表（演示样本·含算术错误）"
    ws["A1"].font = Font(bold=True, size=14)
    ws["A1"].alignment = Alignment(horizontal="center")

    headers = ["序号", "品目名称", "单位", "数量", "单价（元）", "合价（元）", "备注"]
    for col, text in enumerate(headers, start=1):
        cell = ws.cell(row=3, column=col, value=text)
        cell.font = head_font
        cell.fill = head_fill
        cell.border = border
        cell.alignment = Alignment(horizontal="center")

    for r, (no, name, unit, qty, price, subtotal, note) in enumerate(
        QUOTE_ROWS, start=4
    ):
        for col, value in enumerate((no, name, unit, qty, price, subtotal, note), start=1):
            cell = ws.cell(row=r, column=col, value=value)
            cell.border = border
            if col in (5, 6):
                cell.number_format = "#,##0.00"

    total_row = 4 + len(QUOTE_ROWS)
    ws.merge_cells(start_row=total_row, start_column=1, end_row=total_row, end_column=5)
    label = ws.cell(row=total_row, column=1, value="总计（元）")
    label.font = head_font
    label.alignment = Alignment(horizontal="center")
    total_cell = ws.cell(row=total_row, column=6, value=TOTAL_PRICE)
    total_cell.font = head_font
    total_cell.number_format = "#,##0.00"
    for col in range(1, 8):
        ws.cell(row=total_row, column=col).border = border

    ws.merge_cells(
        start_row=total_row + 2, start_column=1, end_row=total_row + 2, end_column=7
    )
    note = ws.cell(row=total_row + 2, column=1, value=f"备注：{MAX_PRICE_NOTE}")
    note.alignment = Alignment(wrap_text=True)

    widths = [6, 18, 6, 8, 14, 16, 44]
    for i, width in enumerate(widths, start=1):
        ws.column_dimensions[chr(64 + i)].width = width
    wb.save(path)


def build_contract_docx(path: Path) -> None:
    from docx import Document
    from docx.shared import Pt

    doc = Document()
    style = doc.styles["Normal"]
    style.font.name = "宋体"
    style.font.size = Pt(12)

    doc.add_heading("设备采购合同（演示样本·含超红线条款）", level=1)

    def para(text: str, bold: bool = False) -> None:
        p = doc.add_paragraph()
        run = p.add_run(text)
        run.bold = bold
        return None

    para("合同编号：DEMO-HT-2026-001")
    para("甲方（采购人）：某职业技术学院")
    para("乙方（供应商）：某科技有限公司")
    para("")
    para("甲乙双方根据《中华人民共和国政府采购法》及本项目招标文件、中标通知书，协商一致订立本合同。", bold=True)

    doc.add_heading("第一条 合同标的", level=2)
    para("乙方向甲方供应图形工作站一 9 台、图形工作站二 20 台、图形工作站三 15 台、"
         "教师讲台桌 1 套、实训桌椅 30 套、室内监控系统 1 套，含运输、安装、调试与培训。")

    doc.add_heading("第二条 合同价款", level=2)
    para("合同总价为人民币 1,148,000.00 元（大写：壹佰壹拾肆万捌仟元整），"
         "包含货物、运输、安装、调试、辅材、税费及与本项目相关的一切费用。")

    doc.add_heading("第三条 付款方式", level=2)
    para("3.1 预付款：合同签订生效后 5 个工作日内，甲方向乙方支付合同总价的 85% 作为预付款。")
    para("3.2 尾款：全部货物交付并安装调试完毕后，甲方向乙方支付合同总价的 15%。")

    doc.add_heading("第四条 交付与验收", level=2)
    para("4.1 乙方应于合同生效后 30 个日历天内将全部货物送至甲方指定地点并完成安装调试。")
    para("4.2 甲方在货物到位后 10 个工作日内组织验收，验收标准按招标文件第三章技术要求执行；"
         "验收不合格的，乙方应在 7 个工作日内更换或整改至合格。")

    doc.add_heading("第五条 质量保证", level=2)
    para("5.1 整机质保期为 2 年，质保期内非人为损坏的维修、更换费用由乙方承担。")
    para("5.2 质保期内乙方提供电话与远程技术支持服务。")

    doc.add_heading("第六条 违约责任", level=2)
    para("6.1 乙方逾期交付的，每逾期一日按合同总价的 1% 向甲方支付违约金，违约金按日累计计算，"
         "累计金额不设上限，直至乙方实际交付完毕之日止。")
    para("6.2 甲方逾期付款的，每逾期一日按未付款金额的 0.01% 向乙方支付违约金。")

    doc.add_heading("第七条 争议解决", level=2)
    para("双方因本合同发生争议的，应先协商解决；协商不成的，向甲方所在地有管辖权的人民法院提起诉讼。")

    doc.add_heading("第八条 其他", level=2)
    para("本合同一式肆份，甲乙双方各执贰份，自双方签字盖章之日起生效。")
    para("")
    para("甲方（盖章）：________________　　　　乙方（盖章）：________________")
    para("签订日期：2026 年 12 月 10 日")

    doc.save(path)


def main() -> None:
    parser = argparse.ArgumentParser(description="生成招投标演示样本")
    parser.add_argument("--only", choices=("xlsx", "docx"), default=None,
                        help="只生成其中一份（宿主机缺 python-docx、app 容器缺 openpyxl 时分开跑）")
    args = parser.parse_args()

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    xlsx = OUTPUT_DIR / "demo-01-报价清单-含算术错误.xlsx"
    docx = OUTPUT_DIR / "demo-02-设备采购合同-含超红线条款.docx"
    if args.only in (None, "xlsx"):
        build_quote_xlsx(xlsx)
        print(f"生成完成：{xlsx}")
    if args.only in (None, "docx"):
        build_contract_docx(docx)
        print(f"生成完成：{docx}")
    if args.only in (None, "xlsx"):
        print(f"埋点核对：工作站二合价写 436,000（应 440,000）；总价写 {TOTAL_PRICE:,}（错行合计 1,148,000）")


if __name__ == "__main__":
    main()
