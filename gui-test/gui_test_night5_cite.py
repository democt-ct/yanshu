"""夜班 5 验收：搜索结果卡片"引用"下拉（BibTeX / GB/T 7714 展示与复制）。"""

from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from gui_test_common import BASE_URL, check, run, shot  # noqa: E402


def case(page, failures: list[str]) -> None:
    # 走真实搜索页：index 壳（带 base.html/bootstrap）→ 表单提交 → htmx 换入结果
    page.goto(f"{BASE_URL}/search", wait_until="domcontentloaded")
    page.fill("#search-input", "small object detection")
    page.click("#search-form button[type=submit]")
    page.wait_for_selector(".list-group-item", timeout=30000)

    dropdowns = page.locator("[data-bs-toggle='dropdown']:has(i.bi-quote)")
    n = dropdowns.count()
    check(failures, n >= 1, f"没有引用下拉按钮（count={n}）")
    shot(page, "n5_search_cards.png")

    # 展开第一张卡的引用下拉
    dropdowns.first.click()
    first_menu = page.locator(".dropdown-menu.show").first
    first_menu.wait_for(state="visible", timeout=5000)
    text = first_menu.inner_text()
    check(failures, "BibTeX" in text, "下拉里没有 BibTeX 区块")
    check(failures, "GB/T 7714" in text, "下拉里没有 GB/T 7714 区块")
    check(failures, "@article" in text or "@misc" in text, "BibTeX 条目为空")
    shot(page, "n5_cite_dropdown.png")

    # 点击复制按钮 → toast 反馈
    first_menu.locator("[data-cite-bibtex]").first.click()
    time.sleep(0.8)
    toast_text = ""
    toasts = page.locator(".toast-container, .toast")
    if toasts.count():
        toast_text = toasts.first.inner_text()
    print("toast:", (toast_text or "(none)")[:40])
    shot(page, "n5_copied_toast.png")
    check(failures, "复制" in toast_text, f"复制后无 toast 反馈: {toast_text!r}")


if __name__ == "__main__":
    sys.exit(run(case, "夜班5：引用格式导出"))
