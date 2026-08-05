"""评测指标计算（纯函数，便于确定性单测）。

所有函数不依赖数据库或外部调用，输入为排名后的 id 列表与黄金 id 集合。
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from typing import Any


def safe_div(numerator: float, denominator: float, default: float = 0.0) -> float:
    """安全除法：分母为 0 时返回 default。"""
    if not denominator:
        return default
    return numerator / denominator


def recall_at_k(ranked_ids: Sequence[str], gold_ids: set[str], k: int) -> float:
    """Top-k 召回率：命中的 gold 数占 gold 总数的比例。gold 为空返回 0。"""
    if not gold_ids or k <= 0:
        return 0.0
    hits = sum(1 for item in ranked_ids[:k] if item in gold_ids)
    return safe_div(hits, len(gold_ids))


def mrr_at_k(ranked_ids: Sequence[str], gold_ids: set[str], k: int) -> float:
    """MRR@k：第一个命中 gold 的位置倒数，未命中返回 0。"""
    for rank, item in enumerate(ranked_ids[:k], start=1):
        if item in gold_ids:
            return 1.0 / rank
    return 0.0


def ndcg_at_k(ranked_ids: Sequence[str], gold_ids: set[str], k: int) -> float:
    """NDCG@k（二值相关性）：衡量排序质量，黄金条目排得越靠前得分越高。"""
    if not gold_ids or k <= 0:
        return 0.0
    dcg = 0.0
    for rank, item in enumerate(ranked_ids[:k], start=1):
        if item in gold_ids:
            dcg += 1.0 / math.log2(rank + 1)
    ideal = min(len(gold_ids), k)
    idcg = sum(1.0 / math.log2(rank + 1) for rank in range(1, ideal + 1))
    return safe_div(dcg, idcg)


def precision_at_k(ranked_ids: Sequence[str], gold_ids: set[str], k: int) -> float:
    """Precision@k：Top-k 结果中 gold 占比。"""
    top = ranked_ids[:k]
    if not top:
        return 0.0
    hits = sum(1 for item in top if item in gold_ids)
    return safe_div(hits, len(top))


def mean(values: Iterable[float]) -> float:
    """算术平均，空序列返回 0。"""
    values = list(values)
    return sum(values) / len(values) if values else 0.0


def percentile(values: Sequence[float], ratio: float) -> float | None:
    """最近秩法分位数，空序列返回 None。"""
    sorted_values = sorted(values)
    if not sorted_values:
        return None
    index = max(0, math.ceil(ratio * len(sorted_values)) - 1)
    return sorted_values[index]


def pass_rate(values: Sequence[float], threshold: float) -> float:
    """达到阈值的比例（0-1），空序列返回 0。"""
    if not values:
        return 0.0
    return safe_div(sum(1 for v in values if v >= threshold), len(values))


def classification_report(
    labels_true: Sequence[str],
    labels_pred: Sequence[str],
    classes: Sequence[str] | None = None,
) -> dict[str, Any]:
    """分类指标：准确率、各类别 P/R/F1、macro-F1 与混淆矩阵。"""
    if len(labels_true) != len(labels_pred):
        raise ValueError("labels_true 与 labels_pred 长度不一致")
    if not labels_true:
        return {"accuracy": 0.0, "macro_f1": 0.0, "per_class": {}, "confusion": {}}

    all_classes = sorted(classes) if classes is not None else sorted(set(labels_true) | set(labels_pred))
    confusion = {c: dict.fromkeys(all_classes, 0) for c in all_classes}
    for true, pred in zip(labels_true, labels_pred, strict=False):
        confusion[true][pred] = confusion[true][pred] + 1

    total = len(labels_true)
    correct = sum(1 for t, p in zip(labels_true, labels_pred, strict=False) if t == p)
    per_class: dict[str, dict[str, float]] = {}
    f1_values: list[float] = []
    for cls in all_classes:
        tp = confusion[cls][cls]
        fp = sum(confusion[other][cls] for other in all_classes if other != cls)
        fn = sum(confusion[cls][other] for other in all_classes if other != cls)
        precision = safe_div(tp, tp + fp)
        recall = safe_div(tp, tp + fn)
        f1 = safe_div(2 * precision * recall, precision + recall)
        per_class[cls] = {
            "precision": round(precision, 4),
            "recall": round(recall, 4),
            "f1": round(f1, 4),
            "support": tp + fn,
        }
        f1_values.append(f1)

    return {
        "accuracy": round(safe_div(correct, total), 4),
        "macro_f1": round(mean(f1_values), 4),
        "per_class": per_class,
        "confusion": confusion,
    }
