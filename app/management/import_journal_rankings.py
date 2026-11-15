"""导入期刊分区表（中科院分区升级版 + JCR）到 journal_rankings。

用法（CSV 来自 hitfyd/ShowJCR 仓库的"中科院分区表及JCR原始数据文件"目录）：
    python -m app.management.import_journal_rankings \
        --fqb /tmp/FQBJCR2025-UTF8.csv --jcr /tmp/JCR2025-UTF8.csv

行为：清空 journal_rankings 后按 FQB 全量写入（每刊一行），并合并 JCR 的
影响因子与最佳分区（Q1-Q4）。只导入 FQB 里的刊（有中科院分区才有过滤意义）。
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import logging
import re

from sqlalchemy import delete, insert, select

from app.database import AsyncSessionLocal
from app.models.journal_ranking import JournalRanking
from app.services.journal_ranking_service import (
    invalidate_index_cache,
    normalize_journal_name,
    parse_cas_zone,
)

logger = logging.getLogger(__name__)


def _clean(value: str | None) -> str:
    return (value or "").strip()


def _split_issn(raw: str) -> tuple[str | None, str | None]:
    parts = [p.strip() for p in _clean(raw).replace("；", "/").split("/") if p.strip()]
    if not parts:
        return None, None
    if len(parts) == 1:
        return parts[0], None
    return parts[0], parts[1]


def _minor_zones(row: dict[str, str]) -> list[dict[str, object]]:
    minors: list[dict[str, object]] = []
    for idx in range(1, 7):
        name = _clean(row.get(f"小类{idx}"))
        zone_raw = _clean(row.get(f"小类{idx}分区"))
        zone = parse_cas_zone(zone_raw)
        if name and zone:
            rank_match = re.search(r"\[([^\]]+)\]", zone_raw)
            minors.append(
                {
                    "name": name,
                    "zone": zone,
                    "rank": rank_match.group(1) if rank_match else None,
                }
            )
    return minors


_QUARTILE_ORDER = {"Q1": 1, "Q2": 2, "Q3": 3, "Q4": 4}


def _load_jcr(path: str) -> dict[str, dict[str, object]]:
    """JCR CSV → {name_norm: {quartile, impact_factor, issn}}。"""
    out: dict[str, dict[str, object]] = {}
    with open(path, encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            name = _clean(row.get("Journal"))
            key = normalize_journal_name(name)
            if not key:
                continue
            quartiles = [
                _clean(row.get(f"IF Quartile(2025)_{idx}"))
                for idx in range(1, 7)
            ]
            quartiles = [q.upper() for q in quartiles if q.upper() in _QUARTILE_ORDER]
            best = min(quartiles, key=_QUARTILE_ORDER.__getitem__) if quartiles else None
            try:
                impact = float(_clean(row.get("IF(2025)")))
            except ValueError:
                impact = None
            out[key] = {
                "jcr_quartile": best,
                "impact_factor": impact,
                "issn": _clean(row.get("ISSN")) or None,
                "eissn": _clean(row.get("EISSN")) or None,
            }
    return out


def _load_fqb(path: str, year: int, jcr: dict[str, dict[str, object]]) -> list[dict]:
    rows: list[dict] = []
    with open(path, encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            name = _clean(row.get("Journal"))
            key = normalize_journal_name(name)
            zone = parse_cas_zone(row.get("大类分区"))
            if not key or zone is None:
                continue
            issn, eissn = _split_issn(row.get("ISSN/EISSN"))
            merged = jcr.get(key) or {}
            rows.append(
                {
                    "name": name,
                    "name_norm": key,
                    "issn": issn or merged.get("issn"),
                    "eissn": eissn or merged.get("eissn"),
                    "wos_index": _clean(row.get("Web of Science")) or None,
                    "category_major": _clean(row.get("大类")) or None,
                    "cas_zone": zone,
                    "cas_top": _clean(row.get("Top")) == "是",
                    "cas_minor": _minor_zones(row),
                    "jcr_quartile": merged.get("jcr_quartile"),
                    "impact_factor": merged.get("impact_factor"),
                    "data_year": year,
                }
            )
    # 同名（规范化后）只留一条，避免唯一索引冲突
    deduped: dict[str, dict] = {}
    for item in rows:
        deduped.setdefault(item["name_norm"], item)
    return list(deduped.values())


async def _import(fqb_path: str, jcr_path: str | None, year: int) -> None:
    jcr = _load_jcr(jcr_path) if jcr_path else {}
    rows = _load_fqb(fqb_path, year, jcr)
    if not rows:
        raise SystemExit("没有解析到任何分区记录，检查 CSV 路径与格式")

    async with AsyncSessionLocal() as db:
        await db.execute(delete(JournalRanking))
        batch_size = 2000
        for start in range(0, len(rows), batch_size):
            await db.execute(insert(JournalRanking), rows[start : start + batch_size])
        await db.commit()
        total = (await db.execute(select(JournalRanking.__table__.c.id))).all()
        zone_counts = {}
        for item in rows:
            zone_counts[item["cas_zone"]] = zone_counts.get(item["cas_zone"], 0) + 1

    invalidate_index_cache()
    print(f"导入完成：{len(rows)} 刊（库内 {len(total)} 行）")
    print("分区分布：", {f"{z}区": c for z, c in sorted(zone_counts.items())})
    print("JCR 匹配：", sum(1 for r in rows if r["jcr_quartile"]))


def main() -> None:
    parser = argparse.ArgumentParser(description="导入期刊分区表（中科院 + JCR）")
    parser.add_argument("--fqb", required=True, help="FQBJCR2025-UTF8.csv 路径")
    parser.add_argument("--jcr", default=None, help="JCR2025-UTF8.csv 路径（可选）")
    parser.add_argument("--year", type=int, default=2025)
    args = parser.parse_args()
    asyncio.run(_import(args.fqb, args.jcr, args.year))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    main()
