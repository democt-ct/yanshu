"""模块 A 验收：输入区排版（模式胶囊两个可见预设 / 胶囊在左附件在右 / 移动端不溢出）。

当前 UI：模式收敛为「快速问答(chat)」与「工作模式(agent)」两个可见预设，
菜单文案与标签的唯一事实源是 `window.__MODE_PRESETS`（服务端注入）。
本用例不硬编码中文标签，全部与预设比对；深度研究预设 visible=False，不在菜单。
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, "/app")  # 容器内以脚本路径运行时，app 包需要显式入 path
sys.path.insert(0, str(Path(__file__).parent))
from gui_test_common import BASE_URL, check, run, shot  # noqa: E402

OLD_ELEMENTS = [
    "#chat-mode-switch",
    "#deep-params",
    "#chat-mode-hint",
    "#web-chip",
    "#include-web-switch",
]


def _presets(page) -> list[dict]:
    return page.evaluate("() => window.__MODE_PRESETS || []")


def _clear_mode_memory(page) -> None:
    page.evaluate(
        "() => { try { localStorage.removeItem('chatMode'); } catch (e) {} }"
    )


def case(page, failures: list[str]) -> None:
    page.goto(f"{BASE_URL}/chat", wait_until="domcontentloaded")
    page.wait_for_selector("#mode-capsule", timeout=20000)
    # 干净起点：清掉其他用例留下的模式记忆
    _clear_mode_memory(page)
    page.reload(wait_until="domcontentloaded")
    page.wait_for_selector("#mode-capsule", timeout=20000)

    # 1) 旧控件全部消失
    for sel in OLD_ELEMENTS:
        check(failures, page.locator(sel).count() == 0, f"旧控件仍存在: {sel}")

    # 2) 可见预设只有 chat / agent，标签默认取第一个预设
    presets = _presets(page)
    keys = [str(p.get("key")) for p in presets]
    labels = [str(p.get("label") or "") for p in presets]
    check(failures, keys == ["chat", "agent"], f"可见模式应为 chat/agent，实际 {keys}")
    check(failures, all(labels), f"预设标签为空: {labels}")
    agent_preset = next((p for p in presets if p.get("key") == "agent"), {})
    label = (page.text_content("#mode-capsule-label") or "").strip()
    check(
        failures,
        label == (labels[0] if labels else ""),
        f"默认模式标签应与第一个预设一致，实际 {label!r}",
    )

    # 3) 胶囊在左、附加文档按钮在右且同一行
    toolbar = page.locator(".chat-input-toolbar")
    check(failures, toolbar.count() == 1, "输入框上方工具行不存在")
    capsule_box = page.locator("#mode-capsule").bounding_box()
    attach_box = page.locator("#attach-btn").bounding_box()
    check(failures, bool(capsule_box and attach_box), "胶囊或附件按钮未渲染")
    if capsule_box and attach_box:
        same_row = capsule_box["y"] < attach_box["y"] + attach_box["height"] and (
            attach_box["y"] < capsule_box["y"] + capsule_box["height"]
        )
        check(failures, same_row, "胶囊与附件按钮不在同一行")
        check(
            failures,
            attach_box["x"] >= capsule_box["x"] + capsule_box["width"] - 1,
            "附件按钮应在胶囊右侧",
        )
    shot(page, "a1_desktop_initial.png")

    # 4) 菜单选项与可见预设一一对应（隐藏的深度研究预设不应出现）
    page.click("#mode-capsule-btn")
    page.wait_for_selector("#mode-capsule-menu", state="visible", timeout=5000)
    options = page.locator("#mode-capsule-menu .mode-option")
    check(
        failures,
        options.count() == len(presets),
        f"弹层选项数应等于可见预设数 {len(presets)}，实际 {options.count()}",
    )
    modes = [options.nth(i).get_attribute("data-mode") for i in range(options.count())]
    names = [
        options.nth(i).locator(".mode-option-name").inner_text().strip()
        for i in range(options.count())
    ]
    check(failures, modes == keys, f"弹层 data-mode 应为 {keys}，实际 {modes}")
    check(failures, names == labels, f"弹层名称应为 {labels}，实际 {names}")
    shot(page, "a2_menu_open.png")

    # 5) 点外部关闭
    page.mouse.click(700, 200)
    page.wait_for_timeout(200)
    check(failures, page.locator("#mode-capsule-menu").is_hidden(), "点击外部未关闭弹层")

    # 6) 切到工作模式：标签/记忆/激活态/状态条都跟随预设
    page.click("#mode-capsule-btn")
    page.click('.mode-option[data-mode="agent"]')
    label = (page.text_content("#mode-capsule-label") or "").strip()
    check(
        failures,
        label == str(agent_preset.get("label") or ""),
        f"切换后标签错误: {label!r}",
    )
    saved = page.evaluate("() => localStorage.getItem('chatMode')")
    check(failures, saved == "agent", f"localStorage 应记住 agent，实际 {saved!r}")
    active = page.locator('.mode-option[data-mode="agent"]').evaluate(
        "el => el.classList.contains('active')"
    )
    check(failures, active, "工作模式选项未显示激活态")
    stage = (page.text_content("#stage-text") or "").strip()
    check(
        failures,
        stage == str(agent_preset.get("status") or ""),
        f"状态条未跟随模式: {stage!r}",
    )
    shot(page, "a3_agent_selected.png")

    # 7) 刷新后仍记住
    page.reload(wait_until="domcontentloaded")
    page.wait_for_selector("#mode-capsule", timeout=20000)
    label = (page.text_content("#mode-capsule-label") or "").strip()
    check(
        failures,
        label == str(agent_preset.get("label") or ""),
        f"刷新后未记住模式: {label!r}",
    )
    # 切回快速问答，避免影响后续用例
    page.click("#mode-capsule-btn")
    page.click('.mode-option[data-mode="chat"]')
    saved = page.evaluate("() => localStorage.getItem('chatMode')")
    check(failures, saved == "chat", f"切回快速问答后 localStorage 应为 chat，实际 {saved!r}")

    # 8) 移动端（375 宽）：不溢出、弹层可用
    mpage = page.context.new_page()
    mpage.set_viewport_size({"width": 375, "height": 667})
    mpage.goto(f"{BASE_URL}/chat", wait_until="domcontentloaded")
    mpage.wait_for_selector("#mode-capsule", timeout=20000)
    overflow = mpage.evaluate(
        "document.documentElement.scrollWidth - document.documentElement.clientWidth"
    )
    check(failures, overflow <= 1, f"移动端横向溢出 {overflow}px")
    check(
        failures,
        mpage.locator("#mode-capsule").is_visible()
        and mpage.locator("#attach-btn").is_visible(),
        "移动端胶囊或附件按钮不可见",
    )
    mpage.click("#mode-capsule-btn")
    mpage.wait_for_selector("#mode-capsule-menu", state="visible", timeout=5000)
    menu_box = mpage.locator("#mode-capsule-menu").bounding_box()
    check(
        failures,
        bool(menu_box)
        and menu_box["x"] >= 0
        and menu_box["x"] + menu_box["width"] <= 375,
        f"移动端弹层溢出视口: {menu_box}",
    )
    shot(mpage, "a4_mobile_menu.png")


if __name__ == "__main__":
    sys.exit(run(case, "模块 A：输入区排版（两模式胶囊）"))
