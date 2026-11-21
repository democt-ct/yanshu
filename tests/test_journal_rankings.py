"""期刊分区服务与导入解析的单测。"""

import csv

import pytest

from app.management.import_journal_rankings import _load_fqb, _load_jcr
from app.services.journal_ranking_service import (
    is_q1_q2,
    normalize_journal_name,
    parse_cas_zone,
    score_zone_quality,
    zone_tier_label,
)
from app.services.recommendation_service import _tier_priority


def test_normalize_journal_name_handles_common_variants():
    assert normalize_journal_name("Scientific Reports") == "scientific reports"
    assert normalize_journal_name("The Lancet") == "lancet"
    assert normalize_journal_name("Computers & Education") == "computers and education"
    assert normalize_journal_name("IEEE Trans. Pattern Anal. Mach. Intell.") == (
        "ieee trans pattern anal mach intell"
    )
    assert normalize_journal_name(None) == ""


def test_parse_cas_zone_from_ranked_field():
    assert parse_cas_zone("3 [21/118]") == 3
    assert parse_cas_zone("1 [5/200]") == 1
    assert parse_cas_zone("2") == 2
    assert parse_cas_zone("") is None
    assert parse_cas_zone(None) is None
    assert parse_cas_zone("未分区") is None


def test_zone_helpers():
    assert score_zone_quality(1) > score_zone_quality(2) > score_zone_quality(3)
    assert zone_tier_label(2) == "中科院2区"
    assert zone_tier_label(None) is None
    assert is_q1_q2({"zone": 1}) is True
    assert is_q1_q2({"zone": 2}) is True
    assert is_q1_q2({"zone": 3}) is False
    assert is_q1_q2(None) is False


FQB_HEADER = [
    "Journal", "年份", "ISSN/EISSN", "Review", "OA Journal Index（OAJ）",
    "Open Access", "Web of Science", "标注", "大类", "大类分区", "Top",
    "小类1", "小类1分区", "小类2", "小类2分区", "小类3", "小类3分区",
    "小类4", "小类4分区", "小类5", "小类5分区", "小类6", "小类6分区",
]

JCR_HEADER = [
    "Journal", "ISSN", "EISSN", "Web of Science", "IF(2025)",
    "Category_1", "IF Quartile(2025)_1", "IF Rank(2025)_1",
]


def _write_csv(tmp_path, name, header, rows):
    path = tmp_path / name
    with open(path, "w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(header)
        writer.writerows(rows)
    return str(path)


def test_load_fqb_parses_zone_top_and_minor(tmp_path):
    fqb = _write_csv(
        tmp_path,
        "fqb.csv",
        FQB_HEADER,
        [
            ["Scientific Reports", "2025", "2045-2322/2045-2322", "否", "否", "是",
             "SCIE", "", "综合性期刊", "3 [21/118]", "否",
             " MULTIDISCIPLINARY SCIENCES 综合性期刊", "3 [21/140]", "", "", "", "", "", "", "", "", "", ""],
            ["Pattern Recognition", "2025", "0031-3203/0031-3203", "否", "否", "否",
             "SCIE", "", "计算机科学", "1 [3/200]", "是",
             " COMPUTER SCIENCE, AI 人工智能", "1 [5/200]", "", "", "", "", "", "", "", "", "", ""],
        ],
    )
    rows = _load_fqb(fqb, 2025, {})
    by_name = {r["name"]: r for r in rows}
    assert by_name["Scientific Reports"]["cas_zone"] == 3
    assert by_name["Scientific Reports"]["cas_top"] is False
    assert by_name["Scientific Reports"]["issn"] == "2045-2322"
    assert by_name["Pattern Recognition"]["cas_zone"] == 1
    assert by_name["Pattern Recognition"]["cas_top"] is True
    assert by_name["Pattern Recognition"]["cas_minor"][0]["zone"] == 1


def test_load_fqb_merges_jcr_metrics(tmp_path):
    fqb = _write_csv(
        tmp_path,
        "fqb.csv",
        FQB_HEADER,
        [
            ["Pattern Recognition", "2025", "0031-3203/0031-3203", "否", "否", "否",
             "SCIE", "", "计算机科学", "1 [3/200]", "是",
             "", "", "", "", "", "", "", "", "", "", "", ""],
        ],
    )
    jcr = _write_csv(
        tmp_path,
        "jcr.csv",
        JCR_HEADER,
        [
            ["Pattern Recognition", "0031-3203", "0031-3203", "SCIE", "9.1",
             "COMPUTER SCIENCE, AI", "Q1", "5/200"],
        ],
    )
    jcr_map = _load_jcr(jcr)
    rows = _load_fqb(fqb, 2025, jcr_map)
    assert rows[0]["jcr_quartile"] == "Q1"
    assert rows[0]["impact_factor"] == 9.1
    # 最佳分区：多类别时取最好的 Q 等级
    jcr2 = _write_csv(
        tmp_path,
        "jcr2.csv",
        JCR_HEADER + ["Category_2", "IF Quartile(2025)_2", "IF Rank(2025)_2"],
        [
            ["Pattern Recognition", "0031-3203", "0031-3203", "SCIE", "9.1",
             "COMPUTER SCIENCE, AI", "Q2", "50/200", "ENGINEERING, ELECTRICAL", "Q1", "10/300"],
        ],
    )
    assert _load_jcr(jcr2)[normalize_journal_name("Pattern Recognition")]["jcr_quartile"] == "Q1"


def test_tier_priority_q1q2_first():
    """推荐排序：中科院1区 > 2区 > 3区 > 4区 > 未知；CCF-A 视同 2 区以上。"""
    assert _tier_priority("中科院1区") > _tier_priority("中科院2区")
    assert _tier_priority("中科院2区") > _tier_priority("中科院3区")
    assert _tier_priority("中科院3区") > _tier_priority("中科院4区")
    assert _tier_priority("中科院4区") > _tier_priority(None)
    assert _tier_priority("CCF-A") >= _tier_priority("中科院2区")


def _fake_ranking_index() -> dict:
    return {
        "advanced materials": {
            "name": "ADVANCED MATERIALS",
            "zone": 1,
            "top": True,
            "jcr_quartile": "Q1",
            "impact_factor": 29.1,
            "category_major": "材料",
        },
        "journal of manufacturing systems": {
            "name": "Journal of Manufacturing Systems",
            "zone": 1,
            "top": False,
            "jcr_quartile": "Q1",
            "impact_factor": 12.2,
            "category_major": "工程",
        },
    }


@pytest.mark.asyncio
async def test_annotate_paper_rankings_fills_zone_and_overrides_scraped_if(monkeypatch):
    """检索结果按刊名补分区/IF；网页抓来的 IF 以本地分区表为准覆盖。"""
    import time

    from app.services import journal_ranking_service as service

    monkeypatch.setattr(service, "_index_cache", _fake_ranking_index(), raising=False)
    monkeypatch.setattr(service, "_index_loaded_at", time.monotonic(), raising=False)

    papers = [
        {"venue": "Advanced Materials", "impact_factor": 54.2},  # 抓取值应被覆盖
        {"venue": "ADVANCED MATERIALS (print)"},  # 括号差异
        {"venue": "Journal of Manufacturing Systems: Section A"},  # 冒号副标题
        {"venue": "Some Unknown Journal"},
        {"venue": None},
    ]

    hits = await service.annotate_paper_rankings(None, papers)

    assert hits == 3
    assert papers[0]["cas_zone"] == 1
    assert papers[0]["journal_top"] is True
    assert papers[0]["jcr_quartile"] == "Q1"
    assert papers[0]["impact_factor"] == 29.1
    assert papers[1]["cas_zone"] == 1
    assert papers[2]["cas_zone"] == 1
    assert "cas_zone" not in papers[3]
    assert "cas_zone" not in papers[4]


@pytest.mark.asyncio
async def test_annotate_paper_rankings_noop_without_index(monkeypatch):
    import time

    from app.services import journal_ranking_service as service

    monkeypatch.setattr(service, "_index_cache", {}, raising=False)
    monkeypatch.setattr(service, "_index_loaded_at", time.monotonic(), raising=False)

    papers = [{"venue": "Advanced Materials"}]

    assert await service.annotate_paper_rankings(None, papers) == 0
    assert "cas_zone" not in papers[0]
