"""评测指标纯函数测试。"""

import math

from eval.metrics import (
    classification_report,
    mean,
    mrr_at_k,
    ndcg_at_k,
    pass_rate,
    percentile,
    precision_at_k,
    recall_at_k,
    safe_div,
)


class TestRankingMetrics:
    def test_recall_at_k_basic(self):
        ranked = ["a", "b", "c", "d"]
        assert recall_at_k(ranked, {"a", "c"}, 2) == 0.5
        assert recall_at_k(ranked, {"a", "c"}, 4) == 1.0

    def test_recall_empty_gold(self):
        assert recall_at_k(["a"], set(), 5) == 0.0

    def test_recall_k_zero(self):
        assert recall_at_k(["a"], {"a"}, 0) == 0.0

    def test_mrr_at_k(self):
        assert mrr_at_k(["x", "a", "b"], {"a"}, 5) == 0.5
        assert mrr_at_k(["x", "a", "b"], {"a"}, 1) == 0.0
        assert mrr_at_k(["x", "a", "b"], {"z"}, 5) == 0.0

    def test_ndcg_at_k(self):
        ranked = ["a", "b", "c"]
        gold = {"a", "c"}
        dcg = 1 / math.log2(2) + 1 / math.log2(4)
        idcg = 1 / math.log2(2) + 1 / math.log2(3)
        assert abs(ndcg_at_k(ranked, gold, 3) - dcg / idcg) < 1e-9
        assert ndcg_at_k(ranked, gold, 1) == 1.0
        assert ndcg_at_k(ranked, set(), 3) == 0.0

    def test_precision_at_k(self):
        assert precision_at_k(["a", "x", "c"], {"a"}, 2) == 0.5
        assert precision_at_k([], {"a"}, 5) == 0.0

    def test_safe_div(self):
        assert safe_div(1, 0) == 0.0
        assert safe_div(3, 2) == 1.5


class TestAggregates:
    def test_mean_and_percentile(self):
        assert mean([]) == 0.0
        assert mean([1, 2, 3]) == 2.0
        assert percentile([1, 2, 3, 4], 0.5) == 2
        assert percentile([], 0.5) is None

    def test_pass_rate(self):
        assert pass_rate([5, 4, 3], 4) == 2 / 3
        assert pass_rate([], 4) == 0.0


class TestClassificationReport:
    def test_basic(self):
        report = classification_report(
            ["a", "a", "b", "b"],
            ["a", "b", "b", "b"],
            classes=["a", "b"],
        )
        assert report["accuracy"] == 0.75
        assert report["macro_f1"] > 0
        assert abs(report["per_class"]["b"]["precision"] - 2 / 3) < 1e-4
        assert report["confusion"]["a"]["b"] == 1

    def test_mismatched_length_raises(self):
        import pytest

        with pytest.raises(ValueError):
            classification_report(["a"], ["a", "b"])

    def test_empty(self):
        report = classification_report([], [])
        assert report["accuracy"] == 0.0
        assert report["macro_f1"] == 0.0
