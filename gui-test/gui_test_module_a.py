"""模块 A 验收：输入区排版重构（模式胶囊 / 删联网勾选 / 删深度参数面板）。"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from gui_test_common import BASE_URL, check, run, shot  # noqa: E402

OLD_ELEMENTS = [
    "#chat-mode-switch",
    "#deep-params",
    "#chat-mode-hint",
    "#web-chip",
    "#include-web-switch",
]


def case(page, failures: list[str]) -> None:
    page.goto(f"{BASE_URL}/chat", wait_until="domcontentloaded")
    page.wait_for_selector("#mode-capsule", timeout=15000)

    # 1) 旧控件全部消失
    for sel in OLD_ELEMENTS:
        check(failures, page.locator(sel).count() == 0, f"旧控件仍存在: {sel}")

    # 2) 胶囊默认快速问答，附加文档按钮在同一行右侧
    label = page.text_content("#mode-capsule-label").strip()
    check(failures, label == "快速问答", f"默认模式标签错误: {label}")
    toolbar = page.locator(".chat-input-toolbar")
    check(failures, toolbar.count() == 1, "输入框上方工具行不存在")
    capsule_box = page.locator("#mode-capsule").bounding_box()
    attach_box = page.locator("#attach-btn").bounding_box()
    check(failures, capsule_box and attach_box, "胶囊或附件按钮未渲染")
    if capsule_box and attach_box:
        check(
            failures,
            capsule_box["y"] <= attach_box["y"] + attach_box["height"]
            and attach_box["x"] > capsule_box["x"] + capsule_box["width"],
            "胶囊应在左、附件按钮应在右且同一行",
        )
    shot(page, "a1_desktop_initial.png")

    # 3) 点击弹出三选一
    page.click("#mode-capsule-btn")
    page.wait_for_selector("#mode-capsule-menu", state="visible")
    options = page.locator(".mode-option")
    check(failures, options.count() == 3, f"弹层选项数应为 3，实际 {options.count()}")
    modes = [options.nth(i).get_attribute("data-mode") for i in range(3)]
    check(
        failures,
        modes == ["chat", "deep", "agent"],
        f"三个选项应为 chat/deep/agent，实际 {modes}",
    )
    shot(page, "a2_menu_open.png")

    # 4) 点外部关闭
    page.mouse.click(700, 200)
    check(failures, page.locator("#mode-capsule-menu").is_hidden(), "点击外部未关闭弹层")

    # 5) 切到深度研究：标签更新 + 选择被记住
    page.click("#mode-capsule-btn")
    page.click(".mode-option[data-mode='deep']")
    label = page.text_content("#mode-capsule-label").strip()
    check(failures, label == "深度研究", f"切换后标签错误: {label}")
    saved = page.evaluate("localStorage.getItem('chatMode')")
    check(failures, saved == "deep", f"localStorage 应记住 deep，实际 {saved!r}")
    shot(page, "a3_deep_selected.png")

    # 6) 刷新后仍记住
    page.reload(wait_until="domcontentloaded")
    page.wait_for_selector("#mode-capsule")
    label = page.text_content("#mode-capsule-label").strip()
    check(failures, label == "深度研究", f"刷新后未记住模式: {label}")

    # 7) 切到智能体（第三模式可选）
    page.click("#mode-capsule-btn")
    page.click(".mode-option[data-mode='agent']")
    label = page.text_content("#mode-capsule-label").strip()
    check(failures, label == "智能体", f"智能体标签错误: {label}")
    saved = page.evaluate("localStorage.getItem('chatMode')")
    check(failures, saved == "agent", f"localStorage 应记住 agent，实际 {saved!r}")
    # 切回快速问答，避免影响后续用例
    page.click("#mode-capsule-btn")
    page.click(".mode-option[data-mode='chat']")

    # 8) 移动端（375 宽）：不溢出、弹层可用
    mpage = page.context.new_page()
    mpage.set_viewport_size({"width": 375, "height": 667})
    mpage.goto(f"{BASE_URL}/chat", wait_until="domcontentloaded")
    mpage.wait_for_selector("#mode-capsule")
    overflow = mpage.evaluate(
        "document.documentElement.scrollWidth - document.documentElement.clientWidth"
    )
    check(failures, overflow <= 1, f"移动端横向溢出 {overflow}px")
    mpage.click("#mode-capsule-btn")
    menu_box = mpage.locator("#mode-capsule-menu").bounding_box()
    check(
        failures,
        menu_box and menu_box["x"] >= 0 and menu_box["x"] + menu_box["width"] <= 375,
        f"移动端弹层溢出视口: {menu_box}",
    )
    shot(mpage, "a4_mobile_menu.png")


if __name__ == "__main__":
    sys.exit(run(case, "模块 A：输入区排版重构"))
