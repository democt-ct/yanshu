"""GUI 验证：智能体时间线。

要点：
- 工具调用与模型叙述按时间顺序穿插（不再是"轨迹盒子在上、答案在下"）
- 工具卡一行高，点开可看结果摘要（后端 [TRACE].meta.result_preview）
- 结束后不存在仍在"执行中"的卡片；存知识库按钮可用
"""

from __future__ import annotations

import sys

sys.path.insert(0, "/app")
sys.path.insert(0, "/app/gui-test")

from gui_test_common import BASE_URL, check, run, shot  # noqa: E402


def case(page, failures) -> None:
    page.goto(f"{BASE_URL}/chat", wait_until="domcontentloaded")
    page.wait_for_selector("#mode-capsule-btn", timeout=20000)

    # 切到智能体模式
    page.click("#mode-capsule-btn")
    page.click('.mode-option[data-mode="agent"]')

    page.fill(
        "#query",
        "调用 search_knowledge 检索「小目标检测」，把命中的前 3 条标题列出来；"
        "没有结果就直接说没有。",
    )
    page.click("#send-btn")

    # 轮次帧到达即显示"思考中"呼吸行（工具之间不再是一段黑屏）
    page.wait_for_selector(".tl-thinking", timeout=120000)
    shot(page, "timeline_thinking.png")
    page.wait_for_selector(".msg-timeline", timeout=180000)
    page.wait_for_selector(".msg-timeline .tl-tool", timeout=180000)
    # 等本轮结束：发送按钮回到 ↑
    page.wait_for_function(
        "() => document.querySelector('#send-btn').textContent.trim() === '↑'",
        timeout=240000,
    )

    tools = page.locator(".msg-timeline .tl-tool")
    check(failures, tools.count() >= 1, "没有渲染出工具卡")
    check(
        failures,
        page.locator(".chat-live-traj").count() == 0,
        "旧的轨迹盒子仍在（应已改成时间线）",
    )
    name = tools.first.locator(".tl-name").inner_text().strip()
    check(failures, name not in ("", "工具"), f"工具卡标题异常：{name!r}")

    # 工具卡可展开看内容
    first = tools.first
    first.locator("summary").click()
    body_text = first.locator(".tl-body").inner_text().strip()
    check(failures, len(body_text) > 0, "工具卡展开后没有内容")

    # 收尾状态：不应残留"执行中"或"思考中"
    check(
        failures,
        page.locator(".msg-timeline .tl-tool.running").count() == 0,
        "结束后仍有工具卡停在执行中",
    )
    check(
        failures,
        page.locator(".tl-thinking").count() == 0,
        '结束后仍残留"思考中"呼吸行',
    )

    # [MSG_ID] 到了才会解锁"存知识库"
    check(
        failures,
        page.locator("#messages .qa-wiki-save-btn:not([disabled])").count() >= 1,
        "存知识库按钮未解锁（[MSG_ID] 未生效）",
    )

    # 时间线里第一个工具卡必须排在最后一段正文之前（顺序没有被截断到顶部）
    order_ok = page.evaluate(
        """() => {
            const root = document.querySelector('.msg-timeline');
            if (!root) return false;
            const kids = Array.from(root.children);
            const firstTool = kids.findIndex(el => el.classList.contains('tl-tool'));
            const lastText = kids.map(el => el.classList.contains('tl-text')).lastIndexOf(true);
            return firstTool >= 0 && lastText > firstTool;
        }"""
    )
    check(failures, order_ok, "时间线顺序异常：工具卡之后没有正文块")

    shot(page, "timeline_agent.png")


if __name__ == "__main__":
    raise SystemExit(run(case, "智能体时间线"))
