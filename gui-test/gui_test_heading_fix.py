"""验证编号标题渲染修复：走页面真实 renderMarkdown 管线（__renderMarkdown 钩子）。"""

from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from gui_test_common import BASE_URL, check, run, shot


def case(page, failures: list[str]) -> None:
    page.goto(f"{BASE_URL}/chat", wait_until="domcontentloaded")
    page.wait_for_selector("#mode-capsule")
    page.wait_for_function("typeof window.__renderMarkdown === 'function'", timeout=8000)

    def render(md):
        # 与生产收尾路径一致：renderMarkdown(answerText + '\n\n')
        return page.evaluate("md => window.__renderMarkdown(md)", md + chr(10) * 2)

    h = render("### 2.2 区分研究与生产目标\n\n正文内容。")
    check(failures, "<h3>2.2 区分研究与生产目标</h3>" in h, f"编号标题仍被拆: {h[:200]!r}")
    check(failures, "正文内容" in h, "正文丢失")

    h2 = render("### 2. 区分研究与生产目标")
    check(failures, h2.count("<h3>") == 1 and "区分研究与生产目标" in h2, f"单编号标题被拆: {h2[:200]!r}")

    h3 = render("## 标题。这是正文")
    m = re.search(r"<h2>([^<]*)</h2>", h3)
    check(failures, bool(m) and "标题。" in m.group(1), f"粘连修复回归: {h3[:200]!r}")
    check(failures, bool(m) and "这是正文" not in m.group(1), "正文仍在标题内")
    check(failures, "这是正文" in h3, "正文丢失")

    full = render("## 二、选型方法\n\n### 2.1 明确部署边界\n\n内容一。\n\n### 2.2 区分研究与生产目标\n\n内容二。")
    check(failures, full.count("<h3>") == 2, f"两个小标题应完整，实际 {full.count('<h3>')}")
    check(failures, "2.1 明确部署边界" in full and "2.2 区分研究与生产目标" in full, "标题文本缺失")
    shot(page, "f1_heading_render.png")
    print("render ok:", full.count("<h3>"), "h3 headings")


if __name__ == "__main__":
    sys.exit(run(case, "编号标题渲染修复"))
