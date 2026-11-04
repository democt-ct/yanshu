"""回路批次 1+4 端到端：ask 选项行 → 确认 → 产物卡 → 右侧预览面板。"""

from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from gui_test_common import BASE_URL, check, run, shot

QUERY = (
    "请严格按以下步骤执行：第一步用 ask_user 工具问我 PPT 标题用什么"
    "（选项：'测试标题甲'、'测试标题乙'）；第二步用我选中的标题用 run_code 调 "
    "python-pptx 生成一页 PPT（标题=我选的标题），文件名 report.pptx。"
)


def case(page, failures: list[str]) -> None:
    page.goto(f"{BASE_URL}/chat", wait_until="domcontentloaded")
    page.wait_for_selector("#mode-capsule")
    page.click("#mode-capsule-btn")
    page.click(".mode-option[data-mode='agent']")
    page.fill("#query", QUERY)
    page.click("#send-btn")

    # 1) ask 选项行
    ask_btns = page.locator(".ask-buttons .confirm-btn")
    deadline = time.time() + 120
    while time.time() < deadline:
        if ask_btns.count() >= 2 and ask_btns.first.is_visible():
            break
        page.wait_for_timeout(1500)
    check(failures, ask_btns.count() >= 2, f"120s 内未出现 ask 选项行（{ask_btns.count()}）")
    if ask_btns.count() >= 2:
        shot(page, "L1_ask_row.png")
        ask_btns.first.click()
        page.wait_for_timeout(800)

    # 2) 确认行 → 允许
    allow_btn = page.locator(".confirm-buttons .confirm-allow")
    deadline = time.time() + 120
    while time.time() < deadline:
        if allow_btn.count() > 0 and allow_btn.first.is_visible():
            break
        page.wait_for_timeout(1500)
    check(failures, allow_btn.count() > 0, "120s 内未出现确认行")
    if allow_btn.count() > 0:
        allow_btn.first.click()

    # 3) 流结束
    deadline = time.time() + 300
    while time.time() < deadline:
        if (page.text_content("#send-btn") or "").strip() == "↑":
            break
        page.wait_for_timeout(2500)
    shot(page, "L2_answer.png")

    # 4) 产物卡
    card = page.locator(".artifact-block .artifact-link")
    check(failures, card.count() >= 1, "未出现产物卡")

    # 5) 点击 → 预览面板
    if card.count() >= 1:
        card.first.click()
        panel = page.locator("#artifact-viewer")
        page.wait_for_timeout(1200)
        check(failures, panel.is_visible(), "预览面板未打开")
        slides = page.locator(".slide-card")
        check(failures, slides.count() >= 1, "面板无幻灯片卡片")
        title_text = ""
        if slides.count() >= 1:
            title_text = slides.first.inner_text()
            check(failures, "测试标题甲" in title_text, f"标题不符（应含选中项）: {title_text[:60]!r}")
        shot(page, "L3_preview.png")
        print("slide card:", title_text.replace("\n", " | ")[:80])
        page.keyboard.press("Escape")


if __name__ == "__main__":
    sys.exit(run(case, "回路端到端：ask→confirm→产物→预览"))
