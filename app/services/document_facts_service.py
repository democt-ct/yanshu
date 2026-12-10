"""文档结构化事实抽取（第 2 层）：入库时把确定性信息整理成可直查清单。

设计（2026-12-10）：
- 文件里写死的信息（数量、金额、期限、★ 分布）不需要模型找——摸底实测
  「查数量」类问题会让模型翻找 35 分钟。入库时用本地规则一次性整理成
  一张带页码的清单块（kind='facts'），检索与精读都能直接命中；
- 只做确定性规则（正则 + 解析层的补录标签），零模型调用、零网络；
- 基座通用：不认识任何场景专名（招标/投标），按「数量/金额/期限/强调符」
  这类通用形态抽取，论文等场景由调用方决定是否启用。
"""

from __future__ import annotations

import re
from typing import Any

FACTS_HEADER = "【结构化事实】"

# 数量：数字 + 计量单位（通用量词，不区分业务）
_QUANTITY_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*(台|套|批|个|件|箱|张|块|路|支|把|间|名|位|册|平米|㎡|km)"
)

# 金额：常见金额字段 + 数字（真实文本常为「预算金额（元）: 700,000.00」，单位在标签里）。
# 字段与数字必须在同一行短距离内（30 字符），防止跨句掐头（实测把
# 「保修期内…只收取…20元维修费」抽成了「总价：20 元」）。
_MONEY_RE = re.compile(
    r"(最高限价|采购包预算金额|预算金额|标的金额|合同金额|单价|总价|合计)"
    r"[^\d\n]{0,12}([\d,]{3,}(?:\.\d+)?)\s*元?"
)

# 期限：常见期限字段及其后的短句
_TERM_RE = re.compile(
    r"(质保期|保修期|服务期限|履约期限|合同履行期限|交货时间|交付时间|工期)"
    r"[^。；\n]{0,48}"
)

# 解析层贴边认领的标签行（见 document_parser._claim_adjacent_text）
_CLAIM_RE = re.compile(r"（补录·([^）]+)）\s*(.+)")

_ROW_INDEX_RE = re.compile(r"^\s*\d+\s*")

_MAX_FACTS = 40


def _clean_row_name(name: str) -> str:
    """行名去掉序号前缀：「5 图形工作站二」→「图形工作站二」。"""
    return _ROW_INDEX_RE.sub("", name).strip() or name.strip()


def extract_document_facts(parsed: Any, doc_title: str = "") -> list[str]:
    """从解析结果抽取确定性事实清单（每行自带页码）。

    Args:
        parsed: ParsedDocument（只用 text 无关的 sections 与 page）
        doc_title: 文档标题，仅用于清单首行

    Returns:
        事实行列表（≤40 行），空列表表示无可抽取事实。
    """
    lines: list[str] = []
    seen: set[str] = set()

    def add(line: str) -> None:
        if line and line not in seen and len(lines) < _MAX_FACTS:
            seen.add(line)
            lines.append(line)

    star_pages: list[int] = []
    current_page = 1

    for section in parsed.sections or []:
        if not isinstance(section, dict):
            continue
        page = section.get("page")
        if isinstance(page, int):
            current_page = page
        text = section.get("text") or ""
        if not text:
            continue

        if "★" in text and current_page not in star_pages:
            star_pages.append(current_page)

        # 1) 贴边认领行：行名 × 数量 配对成「采购数量」事实
        claims = _CLAIM_RE.findall(text)
        if claims:
            names = [_clean_row_name(v) for k, v in claims if k == "行名"]
            quantities = [
                m
                for m in (
                    _QUANTITY_RE.search(v) for k, v in claims if k != "行名"
                )
                if m
            ]
            for name in names:
                for m in quantities:
                    add(f"采购数量：{name} {m.group(1)}{m.group(2)}（第{current_page}页）")
            if not names:
                for m in quantities:
                    add(f"采购数量：{m.group(1)}{m.group(2)}（第{current_page}页）")

        # 2) 金额事实
        for m in _MONEY_RE.finditer(text):
            add(f"{m.group(1)}：{m.group(2)} 元（第{current_page}页）")

        # 3) 期限事实
        for m in _TERM_RE.finditer(text):
            add(f"{m.group(0).strip()}（第{current_page}页）")

    if star_pages:
        pages_str = "、".join(str(p) for p in star_pages[:12])
        add(f"★ 强调要求：分布于第 {pages_str} 页（共 {len(star_pages)} 个页码）")

    return lines
