"""合规/解析质量评测：固定标注样本上指标须达标（确定性回归）。"""

from pathlib import Path
from unittest.mock import patch

from app.config import get_settings
from eval.compliance_runner import TEXT_NEGATIVES, TEXT_POSITIVES, run


def _enable():
    settings = get_settings()
    return (
        patch.object(settings, "content_safety_enabled", True),
        patch.object(settings, "content_safety_words_path", "app/data/sensitive_words.txt"),
    )


class TestComplianceMetrics:
    def test_metrics_reach_thresholds(self):
        enable, words = _enable()
        with enable, words:
            results = run()
        # 敏感词 positive 全部命中；negative 零误报
        assert results["text_hit_rate"] == 1.0
        assert results["text_false_positive_rate"] == 0.0
        # 图片 unsafe 全部拦截；safe 零误杀
        assert results["image_block_rate"] == 1.0
        assert results["image_false_block_rate"] == 0.0

    def test_positive_samples_actually_hit(self):
        """标注 positive 样本应与种子词表有覆盖（防词表被清空后评测失真）。"""
        enable, words = _enable()
        from app.services import content_safety_service as css

        with enable, words:
            assert all(css.scan_text(t) for t in TEXT_POSITIVES)
            assert not any(css.scan_text(t) for t in TEXT_NEGATIVES)


class TestParseQualityEval:
    def test_table_detected_in_report(self, tmp_path: Path):
        import fitz

        from eval.parse_quality_runner import evaluate_pdf

        doc = fitz.open()
        page = doc.new_page()
        page.insert_text((72, 62), "Results are shown below.")
        page.insert_text((72, 82), "Table 1. Comparison results.")
        page.insert_text((72, 98), "Method mAP")
        page.insert_text((72, 112), "Ours 0.81")
        page.insert_text((72, 146), "Conclusion follows.")
        path = tmp_path / "eval.pdf"
        doc.save(str(path))
        doc.close()

        report = evaluate_pdf(path)
        assert report["detected_tables"] >= 1
        assert report["expected_tables"] >= 1
        assert report["file"] == "eval.pdf"
        assert "pages" in report and "doi" in report
