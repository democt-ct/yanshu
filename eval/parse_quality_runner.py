"""解析质量评测：对真实 PDF 跑解析，统计表格/图注/DOI 检出与自标注召回。

运行（容器内，PDF 在 /app/uploads 下）：
    python -m eval.parse_quality_runner --dir /app/uploads

- 期望表格数：从解析文本统计「Table N」去重编号（含正文引用，可能略偏高）；
- 期望图注数：统计「Fig./Figure N」去重编号；
- 检测数：parser 产出的 kind='table' / kind='figure' 的 section 数。
报告每篇的检出与「检出/期望」召回，汇总平均值。
"""

from __future__ import annotations

import argparse
import re
from pathlib import Path

from app.services.document_parser import parse_document
from app.services.metadata_enrichment_service import extract_doi

_TABLE_NUM_RE = re.compile(r"\bTable\s+(\d+)", re.IGNORECASE)
_FIG_NUM_RE = re.compile(r"\b(?:Fig\.?|Figure)\s+(\d+)", re.IGNORECASE)


def _distinct_nums(text: str, pattern: re.Pattern[str]) -> int:
    return len(set(pattern.findall(text)))


def evaluate_pdf(path: Path) -> dict:
    """解析单篇 PDF 并返回质量统计。"""
    parsed = parse_document(path, "pdf")
    sections = parsed.sections or []
    detected_tables = sum(1 for s in sections if s.get("kind") == "table")
    detected_figures = sum(1 for s in sections if s.get("kind") == "figure")
    detected_refs = sum(1 for s in sections if s.get("kind") == "ref")
    expected_tables = _distinct_nums(parsed.text, _TABLE_NUM_RE)
    expected_figures = _distinct_nums(parsed.text, _FIG_NUM_RE)
    doi = extract_doi(parsed)
    return {
        "file": path.name,
        "pages": parsed.metadata.get("page_count") or 0,
        "text_chars": len(parsed.text),
        "expected_tables": expected_tables,
        "detected_tables": detected_tables,
        "expected_figures": expected_figures,
        "detected_figures": detected_figures,
        "detected_refs": detected_refs,
        "doi": bool(doi),
        "title": bool(parsed.metadata.get("title")),
    }


def _safe_ratio(detected: int, expected: int) -> float:
    return round(detected / expected, 4) if expected else 1.0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="解析质量评测")
    parser.add_argument("--dir", required=True, help="存放 PDF 的目录")
    parser.add_argument("--pattern", default="*.pdf", help="文件匹配（默认 *.pdf）")
    args = parser.parse_args(argv)

    files = sorted(Path(args.dir).glob(args.pattern))
    if not files:
        print(f"未找到 PDF: {args.dir}/{args.pattern}")
        return 1

    print("=" * 80)
    print("解析质量评测")
    print("=" * 80)
    header = (
        f"{'文件':<46} {'页':>3} {'表(检/期)':>12} {'表召回':>7} "
        f"{'图(检/期)':>12} {'图召回':>7} {'ref':>4} {'DOI':>4}"
    )
    print(header)
    print("-" * 80)

    totals = {
        "table_recall": [],
        "figure_recall": [],
        "tables_detected": 0,
        "tables_expected": 0,
        "figures_detected": 0,
        "figures_expected": 0,
        "with_doi": 0,
        "with_title": 0,
        "n": 0,
    }
    for f in files:
        r = evaluate_pdf(f)
        tr = _safe_ratio(r["detected_tables"], r["expected_tables"])
        fr = _safe_ratio(r["detected_figures"], r["expected_figures"])
        print(
            f"{r['file'][:44]:<46} {r['pages']:>3} "
            f"{r['detected_tables']:>4}/{r['expected_tables']:<7} {tr:>7.2f} "
            f"{r['detected_figures']:>4}/{r['expected_figures']:<7} {fr:>7.2f} "
            f"{r['detected_refs']:>4} {'Y' if r['doi'] else '-':>4}"
        )
        totals["table_recall"].append(tr)
        totals["figure_recall"].append(fr)
        totals["tables_detected"] += r["detected_tables"]
        totals["tables_expected"] += r["expected_tables"]
        totals["figures_detected"] += r["detected_figures"]
        totals["figures_expected"] += r["expected_figures"]
        totals["with_doi"] += int(r["doi"])
        totals["with_title"] += int(r["title"])
        totals["n"] += 1

    n = totals["n"]
    print("-" * 80)
    if n:
        print(
            f"汇总（{n} 篇）: 表格检出 {totals['tables_detected']}/{totals['tables_expected']} "
            f"平均召回 {sum(totals['table_recall'])/n:.2f} | "
            f"图注 {totals['figures_detected']}/{totals['figures_expected']} "
            f"平均召回 {sum(totals['figure_recall'])/n:.2f} | "
            f"DOI 抽取 {totals['with_doi']}/{n} | 标题 {totals['with_title']}/{n}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
