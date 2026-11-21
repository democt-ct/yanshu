"""复现：模式胶囊点击「快速问答」是否真的切换（一次性排查脚本）。"""

from __future__ import annotations

import sys

sys.path.insert(0, "/tmp")

from gui_test_common import check, run, shot


def case(page, failures):
    page.goto(f"{page.context._base_url if False else 'http://nginx'}/chat", wait_until="domcontentloaded")
    page.wait_for_selector("#mode-capsule-btn", timeout=10000)

    def state() -> dict:
        return page.evaluate(
            """() => ({
                label: document.getElementById('mode-capsule-label').textContent.trim(),
                active: Array.from(document.querySelectorAll('.mode-option')).map(b => [b.dataset.mode, b.classList.contains('active')]),
                stored: localStorage.getItem('chatMode'),
                sendDisabled: (() => { const b = document.getElementById('send-btn') || document.querySelector('.chat-send-btn'); return b ? b.disabled : null; })(),
                stopClass: (() => { const b = document.getElementById('send-btn'); return b ? b.classList.contains('chat-stop-btn') : null; })(),
            })"""
        )

    print("[before]", state())
    script_src = page.evaluate(
        "() => (document.querySelector('script[src*=\"chat.js\"]') || {}).src || ''"
    )
    print("[chat.js]", script_src)
    check(failures, "v=" in script_src and "chat.js" in script_src, f"chat.js 版本号未更新（浏览器会继续用坏缓存）：{script_src}")

    # 打开菜单
    page.click("#mode-capsule-btn")
    menu_hidden = page.evaluate("() => document.getElementById('mode-capsule-menu').hidden")
    print("[menu open?]", not menu_hidden)
    check(failures, not menu_hidden, "点击胶囊后菜单没有展开")

    # 先切到工作模式
    page.click(".mode-option[data-mode='agent']")
    print("[after agent]", state())

    # 再切回快速问答（用户报的操作）
    page.click("#mode-capsule-btn")
    page.click(".mode-option[data-mode='chat']")
    after = state()
    print("[after chat]", after)

    check(failures, after["label"] == "快速问答", f"标签没变：{after['label']}")
    check(failures, after["stored"] == "chat", f"localStorage 没更新：{after['stored']}")
    check(
        failures,
        any(mode == "chat" and active for mode, active in after["active"]),
        "快速问答选项没有 active 高亮",
    )
    shot(page, "mode-probe.png")


if __name__ == "__main__":
    raise SystemExit(run(case, "模式切换探针"))
