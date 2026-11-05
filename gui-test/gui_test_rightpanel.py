"""右侧面板合并验收：斜杠填充 / tab 切换 / 产物流自动开"产物"tab / 左栏持久化。"""

from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from gui_test_common import BASE_URL, check, run, shot

QUERY = "请用 run_code 调 python-pptx 生成一页 PPT（标题'面板测试'），文件名 report.pptx。"


def case(page, failures: list[str]) -> None:
    page.goto(f"{BASE_URL}/chat", wait_until="domcontentloaded")
    page.wait_for_selector("#mode-capsule")
    page.click("#mode-capsule-btn")
    page.click(".mode-option[data-mode='agent']")

    # 1) 斜杠菜单：/ 弹出 → 过滤 → 选中技能填 '/技能名 '
    page.fill("#query", "/")
    page.wait_for_selector(".slash-menu:not([hidden])", timeout=8000)
    page.fill("#query", "/ppt")
    page.wait_for_timeout(500)
    page.click(".slash-item >> nth=0")
    val = page.input_value("#query")
    check(failures, val.startswith("/") and " " in val, f"斜杠填充形态不对: {val!r}")
    shot(page, "r1_slash_fill.png")
    # 清空重填任务
    page.fill("#query", QUERY)

    # 2) 右侧面板默认收起、tabs 存在
    tabs = page.locator(".rightbar-tab")
    check(failures, tabs.count() == 2, f"右侧 tab 数不对: {tabs.count()}")

    page.click("#send-btn")

    # 3) 确认行 → 允许
    allow = page.locator(".confirm-btn.confirm-allow")
    deadline = time.time() + 90
    while time.time() < deadline:
        if allow.count() > 0 and allow.first.is_visible():
            allow.first.click()
            break
        page.wait_for_timeout(1500)

    # 4) 等流结束；期间持续点掉所有冒出的确认/选项按钮（模型可能先走别的工具）
    deadline = time.time() + 300
    while time.time() < deadline:
        if (page.text_content("#send-btn") or "").strip() == "↑":
            break
        btns = page.locator(".confirm-btn.confirm-allow:not([disabled])")
        if btns.count() > 0:
            try:
                btns.first.click(timeout=3000)
            except Exception:
                pass
        page.wait_for_timeout(2000)

    # 5) 产物卡出现 → 右侧面板应自动打开且切到"产物"tab
    page.wait_for_selector(".artifact-block .artifact-link", timeout=30000)
    page.wait_for_timeout(800)
    art_active = page.locator(".rightbar-tab[data-tab='artifacts']").get_attribute("class")
    check(failures, "active" in (art_active or ""), f"产物 tab 未激活: {art_active}")
    pane_visible = page.locator("#rightbar-pane-artifacts").is_visible()
    check(failures, pane_visible, "产物 pane 未显示")
    check(
        failures,
        page.locator(".rightbar.expanded, #chat-rightbar.expanded").count() >= 1,
        "右侧面板未自动展开",
    )
    shot(page, "r2_artifacts_tab.png")

    # 6) 点产物卡 → 预览渲染到产物 pane
    page.locator(".artifact-block .artifact-link").first.click()
    page.wait_for_timeout(1500)
    slides = page.locator("#rightbar-pane-artifacts .slide-card")
    check(failures, slides.count() >= 1, "产物 pane 无幻灯片卡")
    shot(page, "r3_preview_in_pane.png")

    # 7) 手动收起 → 左栏持久化
    page.click("#chat-rightbar-toggle")
    page.wait_for_timeout(300)
    check(failures, "expanded" not in (page.locator("#chat-rightbar").get_attribute("class") or ""), "右栏未收起")
    page.click("#conv-collapse-btn")
    page.wait_for_timeout(300)
    saved = page.evaluate("localStorage.getItem('convCollapsed')")
    check(failures, saved == "1", f"左栏状态未持久化: {saved}")
    page.reload(wait_until="domcontentloaded")
    page.wait_for_timeout(800)
    collapsed = page.evaluate("document.getElementById('chat-conversations').classList.contains('collapsed')")
    check(failures, collapsed, "左栏刷新后未恢复收起状态")
    shot(page, "r4_collapsed.png")


if __name__ == "__main__":
    sys.exit(run(case, "右侧面板合并 + 斜杠填充"))
