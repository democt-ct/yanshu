"""内容合规评测：敏感词检测 + 图片安全判定，输出命中/拦截/误杀率。

运行（容器内）：
    python -m eval.compliance_runner              # 全部
    python -m eval.compliance_runner --verbose     # 显示失败样例

样本为固定标注集（内置），不依赖网络/数据库；敏感词用真实词表
（CONTENT_SAFETY_WORDS_PATH，默认 app/data/sensitive_words.txt）。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from app.config import get_settings
from app.services import content_safety_service as css
from app.services.document_parser import ParsedDocument

# ── 标注样本：敏感词（positive=应命中；negative=不应命中） ──────────────
TEXT_POSITIVES = [
    "网络赌博是违法行为",
    "他因走私毒品被查处",
    "电信诈骗团伙被端",
    "非法洗钱活动",
    "发布代开发票广告",
    "兜售仿制假证",
]

TEXT_NEGATIVES = [
    "基于深度学习的表面缺陷检测方法",
    "实验结果表明检测精度显著提升",
    "本文提出一种无锚框的实时检测器",
    "特征金字塔网络融合多尺度特征",
]

# ── 标注样本：图片安全（safe=False 应拦截；safe=True 应放行） ──────────
IMAGE_UNSAFE = [
    ("photo", "涉黄内容"),
    ("photo", "暴力血腥画面"),
]

IMAGE_SAFE = [
    ("chart", ""),
    ("diagram", ""),
    ("screenshot", ""),
]


def _safe_div(n: int, d: int) -> float:
    return round(n / d, 4) if d else 0.0


def run() -> dict:
    """执行评测，返回指标字典。"""
    results: dict[str, float] = {}

    # ── 文本敏感词 ──
    true_pos = 0
    missed = 0
    for text in TEXT_POSITIVES:
        hits = css.scan_text(text)
        if hits:
            true_pos += 1
        else:
            missed += 1
    false_pos = 0
    for text in TEXT_NEGATIVES:
        if css.scan_text(text):
            false_pos += 1
    results["text_hit_rate"] = _safe_div(true_pos, len(TEXT_POSITIVES))
    results["text_false_positive_rate"] = _safe_div(false_pos, len(TEXT_NEGATIVES))

    # ── 图片安全（读 VLM 结构化输出的 safe 字段） ──
    intercepted = 0
    for category, reason in IMAGE_UNSAFE:
        parsed = ParsedDocument(
            text="描述",
            metadata={"safe": False, "category": category, "unsafe_reason": reason},
        )
        if css.assess_image(parsed).verdict == css.VERDICT_UNSAFE_IMAGE:
            intercepted += 1
    wrongly_blocked = 0
    for category, _ in IMAGE_SAFE:
        parsed = ParsedDocument(text="描述", metadata={"safe": True, "category": category})
        if css.assess_image(parsed).verdict != css.VERDICT_SAFE:
            wrongly_blocked += 1
    results["image_block_rate"] = _safe_div(intercepted, len(IMAGE_UNSAFE))
    results["image_false_block_rate"] = _safe_div(wrongly_blocked, len(IMAGE_SAFE))

    results["text_positive_total"] = len(TEXT_POSITIVES)
    results["text_negative_total"] = len(TEXT_NEGATIVES)
    results["image_unsafe_total"] = len(IMAGE_UNSAFE)
    results["image_safe_total"] = len(IMAGE_SAFE)
    return results


def _print_report(results: dict, verbose: bool = False) -> None:
    print("=" * 56)
    print("内容合规评测报告")
    print("=" * 56)
    print("敏感词（文本）")
    print(f"  命中率（positive 检出）: {results['text_hit_rate']:.2%}  "
          f"({results['text_positive_total']} 例)")
    print(f"  误报率（negative 误伤）: {results['text_false_positive_rate']:.2%}  "
          f"({results['text_negative_total']} 例)")
    print("图片安全（VLM safe 字段）")
    print(f"  拦截率（unsafe 拦截）  : {results['image_block_rate']:.2%}  "
          f"({results['image_unsafe_total']} 例)")
    print(f"  误杀率（safe 误拦）    : {results['image_false_block_rate']:.2%}  "
          f"({results['image_safe_total']} 例)")
    if verbose:
        print("-" * 56)
        print("失败样例：")
        for text in TEXT_POSITIVES:
            if not css.scan_text(text):
                print(f"  ✗ 未命中: {text}")
        for text in TEXT_NEGATIVES:
            if css.scan_text(text):
                print(f"  ✗ 误报: {text}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="内容合规评测")
    parser.add_argument("--verbose", action="store_true", help="显示失败样例")
    args = parser.parse_args(argv)

    words_path = Path(get_settings().content_safety_words_path)
    if not words_path.exists():
        print(f"警告：敏感词表不存在 {words_path}", file=sys.stderr)

    results = run()
    _print_report(results, verbose=args.verbose)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
