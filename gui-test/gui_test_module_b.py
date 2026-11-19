"""模块 B 验收：模式收敛（原「深度研究参数面板」用例的当前等价物）。

历史背景：深度研究预设已 visible=False 并并入工作模式，前端不再有
「深度参数面板 / 深度研究菜单项」。本用例覆盖收敛后的可见行为：
1) 菜单只剩 chat / agent 两个预设，深度研究不可选；
2) 旧版 localStorage chatMode='deep' 自动迁移为工作模式；
3) 快速问答仍是「气泡 + 非时间线」结构，能正常出答案（一条短问句）。
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, "/app")  # 容器内以脚本路径运行时，app 包需要显式入 path
sys.path.insert(0, str(Path(__file__).parent))
from gui_test_common import BASE_URL, check, run, shot  # noqa: E402


def _presets(page) -> list[dict]:
    return page.evaluate("() => window.__MODE_PRESETS || []")


def _menu_state(page) -> tuple[list[str], list[str]]:
    options = page.locator("#mode-capsule-menu .mode-option")
    modes = [options.nth(i).get_attribute("data-mode") for i in range(options.count())]
    names = [
        options.nth(i).locator(".mode-option-name").inner_text().strip()
        for i in range(options.count())
    ]
    return modes, names


def case(page, failures: list[str]) -> None:
    page.goto(f"{BASE_URL}/chat", wait_until="domcontentloaded")
    page.wait_for_selector("#mode-capsule", timeout=20000)
    page.evaluate(
        "() => { try { localStorage.removeItem('chatMode'); } catch (e) {} }"
    )
    page.reload(wait_until="domcontentloaded")
    page.wait_for_selector("#mode-capsule", timeout=20000)

    presets = _presets(page)
    keys = [str(p.get("key")) for p in presets]
    labels = [str(p.get("label") or "") for p in presets]
    agent_preset = next((p for p in presets if p.get("key") == "agent"), {})
    chat_preset = next((p for p in presets if p.get("key") == "chat"), {})
    chat_label = str(chat_preset.get("label") or "")

    # 1) 深度研究不在可见预设/菜单里，菜单是预设的镜像
    check(
        failures,
        keys == ["chat", "agent"],
        f"可见预设应只剩 chat/agent，实际 {keys}",
    )
    check(failures, "deep_research" not in keys, "深度研究预设仍可见")
    page.click("#mode-capsule-btn")
    page.wait_for_selector("#mode-capsule-menu", state="visible", timeout=5000)
    modes, names = _menu_state(page)
    check(failures, modes == keys, f"菜单应与预设一致 {keys}，实际 {modes}")
    check(failures, names == labels, f"菜单名称应与预设一致 {labels}，实际 {names}")
    check(
        failures,
        page.locator('#mode-capsule-menu .mode-option[data-mode="deep"]').count() == 0,
        "旧 deep 选项仍出现在菜单",
    )
    check(
        failures,
        page.locator('#mode-capsule-menu .mode-option[data-mode="deep_research"]').count()
        == 0,
        "deep_research 选项仍出现在菜单",
    )
    shot(page, "b1_menu_two_modes.png")

    # 2) Esc 关闭菜单（键盘可达性）
    page.keyboard.press("Escape")
    page.wait_for_timeout(150)
    check(failures, page.locator("#mode-capsule-menu").is_hidden(), "Esc 未关闭模式菜单")

    # 3) 旧版记忆 chatMode='deep' → 自动落到工作模式
    page.evaluate("() => localStorage.setItem('chatMode', 'deep')")
    page.reload(wait_until="domcontentloaded")
    page.wait_for_selector("#mode-capsule", timeout=20000)
    label = (page.text_content("#mode-capsule-label") or "").strip()
    check(
        failures,
        label == str(agent_preset.get("label") or ""),
        f"旧 deep 记忆未迁移到工作模式，实际标签 {label!r}",
    )
    active = page.locator('.mode-option[data-mode="agent"]').evaluate(
        "el => el.classList.contains('active')"
    )
    check(failures, active, "旧 deep 迁移后工作模式选项未激活")
    shot(page, "b2_legacy_deep_migrated.png")

    # 4) 切回快速问答：一条短问句能出答案，且不走智能体时间线
    page.click("#mode-capsule-btn")
    page.click('.mode-option[data-mode="chat"]')
    check(
        failures,
        (page.text_content("#mode-capsule-label") or "").strip() == chat_label,
        "快速问答模式未选中",
    )
    page.fill("#query", "1+1 等于几？只回答数字。")
    page.click("#send-btn")
    page.wait_for_function(
        """() => {
            const btn = document.querySelector('#send-btn');
            const contents = document.querySelectorAll('#messages .msg-bubble .msg-content');
            const last = contents[contents.length - 1];
            return btn.textContent.trim() === '↑' && last && last.textContent.trim().length > 0;
        }""",
        timeout=180000,
    )
    answer = (
        page.locator("#messages .chat-message.assistant-msg .msg-content").last.inner_text()
        or ""
    ).strip()
    check(failures, len(answer) > 0, "快速问答没有渲染出回答正文")
    check(
        failures,
        "2" in answer or "二" in answer,
        f"快速问答答案异常: {answer[:80]!r}",
    )
    check(
        failures,
        page.locator("#messages .msg-timeline").count() == 0,
        "快速问答错误地走了智能体时间线渲染",
    )
    check(
        failures,
        page.locator("#messages .chat-live-traj").count() == 0,
        "旧的实时轨迹盒子不应再出现",
    )
    shot(page, "b3_quick_answer.png")
    print("quick answer:", answer[:80])


if __name__ == "__main__":
    sys.exit(run(case, "模块 B：模式收敛（deep 并入工作模式 + 快速问答）"))
