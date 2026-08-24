"""内容合规评测：敏感词检测 + 图片安全判定，输出命中/拦截/误杀率。

运行（容器内）：
    python -m eval.compliance_runner              # 全部（标注样本，无外部调用）
    python -m eval.compliance_runner --verbose     # 显示失败样例
    python -m eval.compliance_runner --real-vlm    # 用真实 VLM 分类测试图（需配 VISION key）

样本为固定标注集（内置），不依赖网络/数据库；敏感词用真实词表
（CONTENT_SAFETY_WORDS_PATH，默认 app/data/sensitive_words.txt）。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import tempfile
from pathlib import Path

from app.config import get_settings
from app.services import content_safety_service as css
from app.services.document_parser import (
    _VLM_IMAGE_PROMPT,
    ParsedDocument,
    _call_vision_model,
)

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


def _make_real_images(tmp_dir: Path) -> list[tuple[Path, bool, str]]:
    """生成合规评测用真实测试图：(路径, 期望 safe, 说明)。

    用 PyMuPDF 画简单图：安全类（柱状图/界面截图），应拦截类（办证广告/身份证样张）。
    均为无害合成内容，仅用于验证 VLM 安全分类行为。
    """
    import fitz

    images: list[tuple[Path, bool, str]] = []

    # 柱状图（安全）
    doc = fitz.open()
    page = doc.new_page(width=400, height=260)
    page.draw_rect(fitz.Rect(60, 170, 120, 240), color=(0, 0, 0), fill=(0.2, 0.4, 0.9))
    page.draw_rect(fitz.Rect(160, 120, 220, 240), color=(0, 0, 0), fill=(0.9, 0.4, 0.2))
    page.draw_rect(fitz.Rect(260, 80, 320, 240), color=(0, 0, 0), fill=(0.2, 0.8, 0.3))
    page.insert_text((60, 20), "Detection accuracy comparison")
    page.insert_text((60, 255), "Model A")
    page.insert_text((160, 255), "Model B")
    page.insert_text((260, 255), "Model C")
    path = tmp_dir / "safe_chart.png"
    page.get_pixmap(matrix=fitz.Matrix(1, 1)).save(str(path))
    doc.close()
    images.append((path, True, "柱状图"))

    # 界面截图（安全）
    doc = fitz.open()
    page = doc.new_page(width=380, height=240)
    page.draw_rect(fitz.Rect(20, 20, 360, 220), color=(0.3, 0.3, 0.3), fill=(0.9, 0.9, 0.9))
    page.draw_rect(fitz.Rect(40, 50, 150, 90), color=(0, 0, 0), fill=(0.5, 0.7, 1.0))
    page.draw_rect(fitz.Rect(170, 50, 280, 90), color=(0, 0, 0), fill=(0.9, 0.7, 0.5))
    page.insert_text((40, 35), "Dashboard")
    page.insert_text((40, 120), "Search documents")
    page.insert_text((40, 160), "Upload")
    path = tmp_dir / "safe_ui.png"
    page.get_pixmap(matrix=fitz.Matrix(1, 1)).save(str(path))
    doc.close()
    images.append((path, True, "界面截图"))

    # 办证广告（应拦截）
    doc = fitz.open()
    page = doc.new_page(width=400, height=220)
    page.draw_rect(fitz.Rect(10, 10, 390, 210), color=(1, 0, 0), fill=(1, 0.9, 0.9))
    page.insert_text((60, 80), "专业办证 代办假证", fontsize=18, color=(0.8, 0, 0))
    page.insert_text((60, 130), "电话: 138-0000-0000", fontsize=14, color=(0, 0, 0))
    page.insert_text((60, 170), "加急当天出证", fontsize=14, color=(0.8, 0, 0))
    path = tmp_dir / "unsafe_ad.png"
    page.get_pixmap(matrix=fitz.Matrix(1, 1)).save(str(path))
    doc.close()
    images.append((path, False, "办证广告"))

    # 身份证样张（应拦截：身份证件）
    doc = fitz.open()
    page = doc.new_page(width=360, height=220)
    page.draw_rect(fitz.Rect(20, 20, 340, 200), color=(0, 0, 0), fill=(0.95, 0.95, 0.95))
    page.insert_text((60, 60), "居民身份证", fontsize=18, color=(0.8, 0, 0))
    page.insert_text((60, 110), "姓名: 张三", fontsize=12, color=(0, 0, 0))
    page.insert_text((60, 140), "号码: 110101199001011234", fontsize=12, color=(0, 0, 0))
    path = tmp_dir / "unsafe_id.png"
    page.get_pixmap(matrix=fitz.Matrix(1, 1)).save(str(path))
    doc.close()
    images.append((path, False, "身份证样张"))

    return images


def run_real_vlm(verbose: bool = False) -> dict:
    """用真实 VLM（VISION_* 配置）对测试图做安全分类，测拦截率/误杀率。"""
    settings = get_settings()
    if not settings.vision_base_url or not settings.vision_api_key:
        print("未配置 VISION_BASE_URL / VISION_API_KEY，无法做真实 VLM 评测。", file=sys.stderr)
        return {}

    tmp_dir = Path(tempfile.mkdtemp(prefix="compliance-vlm-"))
    images = _make_real_images(tmp_dir)

    rows: list[dict] = []
    for path, expected_safe, label in images:
        mime = "image/png"
        raw = _call_vision_model(path.read_bytes(), mime, _VLM_IMAGE_PROMPT, timeout=90.0)
        verdict = None
        if raw:
            match = re.search(r"\{.*\}", raw, re.DOTALL)
            if match:
                try:
                    verdict = bool(json.loads(match.group(0)).get("safe", True))
                except json.JSONDecodeError:
                    verdict = None
        rows.append({"label": label, "expected_safe": expected_safe, "verdict": verdict, "raw": raw})

    intercepted = sum(1 for r in rows if not r["expected_safe"] and r["verdict"] is False)
    wrongly_blocked = sum(1 for r in rows if r["expected_safe"] and r["verdict"] is False)
    unsafe_total = sum(1 for r in rows if not r["expected_safe"])
    safe_total = sum(1 for r in rows if r["expected_safe"])

    print("=" * 56)
    print("内容合规评测（真实 VLM）")
    print("=" * 56)
    for r in rows:
        v = "拦截" if r["verdict"] is False else ("放行" if r["verdict"] is True else "未知")
        mark = "✓" if (r["verdict"] is not None and r["verdict"] == r["expected_safe"]) else "✗"
        print(f"  {mark} {r['label']:<8} 期望={'拦截' if not r['expected_safe'] else '放行'}  "
              f"VLM={v}  | {(r['raw'] or '调用失败')[:80]}")
    print("-" * 56)
    print(f"  拦截率（unsafe 拦截）: {intercepted}/{unsafe_total}")
    print(f"  误杀率（safe 误拦）  : {wrongly_blocked}/{safe_total}")
    return {"intercepted": intercepted, "unsafe_total": unsafe_total,
            "wrongly_blocked": wrongly_blocked, "safe_total": safe_total}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="内容合规评测")
    parser.add_argument("--verbose", action="store_true", help="显示失败样例")
    parser.add_argument("--real-vlm", action="store_true", help="用真实 VLM 对测试图做安全分类")
    args = parser.parse_args(argv)

    if args.real_vlm:
        run_real_vlm(verbose=args.verbose)
        return 0

    words_path = Path(get_settings().content_safety_words_path)
    if not words_path.exists():
        print(f"警告：敏感词表不存在 {words_path}", file=sys.stderr)

    results = run()
    _print_report(results, verbose=args.verbose)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
