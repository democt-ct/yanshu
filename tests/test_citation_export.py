"""引用格式导出测试（F1）：BibTeX / GB/T 7714 纯格式化 + 搜索路由注记。"""

from app.services.citation_export_service import (
    annotate_citations,
    paper_to_bibtex,
    paper_to_gbt7714,
)

FULL_PAPER = {
    "title": "LGP-DETR: An end-to-end object detection model",
    "authors": "Zhang San, Li Si, Wang Wu",
    "year": 2025,
    "venue": "Measurement",
    "doi": "10.1016/j.measurement.2025.01.001",
    "url": "https://example.com/paper",
}


def test_bibtex_full_fields():
    text = paper_to_bibtex(FULL_PAPER)
    assert text.startswith("@article{zhang2025lgp,")
    assert "title = {LGP-DETR" in text
    assert "author = {Zhang San and Li Si and Wang Wu}" in text
    assert "year = {2025}" in text
    assert "journal = {Measurement}" in text
    assert "doi = {10.1016/j.measurement.2025.01.001}" in text
    assert text.endswith("}")


def test_bibtex_minimal_paper_uses_misc():
    text = paper_to_bibtex({"title": "Deep Learning"})
    assert text.startswith("@misc{deep")
    assert "author" not in text and "year" not in text and "journal" not in text


def test_bibtex_year_from_published_date():
    text = paper_to_bibtex({"title": "X", "published_date": "2024-03-15"})
    assert "year = {2024}" in text


def test_gbt7714_journal_and_many_authors():
    paper = dict(FULL_PAPER)
    paper["authors"] = "Zhang San, Li Si, Wang Wu, Zhao Liu"
    text = paper_to_gbt7714(paper)
    assert text.startswith("Zhang San, Li Si, Wang Wu, 等.")
    assert "LGP-DETR: An end-to-end object detection model[J]." in text
    assert "Measurement, 2025." in text
    assert "DOI: 10.1016/j.measurement.2025.01.001." in text


def test_gbt7714_without_venue_is_ebook():
    text = paper_to_gbt7714({"title": "Some Report", "year": 2023, "url": "https://e.x/r"})
    assert "[EB/OL]." in text
    assert "https://e.x/r, 2023." in text
    assert "[J]" not in text


def test_annotate_citations_adds_both_formats():
    papers = [dict(FULL_PAPER), {"title": "Bare"}]
    result = annotate_citations(papers)
    assert result is papers  # 就地补字段
    assert "citation_bibtex" in result[0] and "citation_gbt7714" in result[0]
    assert "@article" in result[0]["citation_bibtex"]
    assert result[1]["citation_bibtex"].startswith("@misc")
    annotate_citations([])  # 空列表安全
