"""模块 D 验收（前置级）：快速问答命中开放式信号 → 自动切换智能体。

在快速问答模式下问"这个领域都用了哪些数据集？"：
- 执行过程首行应为"已自动切换为智能体模式（开放式问题）"
- 随后出现智能体工具行，最终答案成文
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from gui_test_common import BASE_URL, check, run, shot  # noqa: E402


def case(page, failures: list[str]) -> None:
    page.goto(f"{BASE_URL}/chat", wait_until="domcontentloaded")
    page.wait_for_selector("#mode-capsule")
    # 明确处于快速问答模式
    page.click("#mode-capsule-btn")
    page.click(".mode-option[data-mode='chat']")
    check(
        failures,
        (page.text_content("#mode-capsule-label") or "").strip() == "快速问答",
        "快速问答模式未选中",
    )

    page.fill("#query", "这个领域都用了哪些数据集？")
    page.click("#send-btn")

    # 等升级首行（TRACE 工具行区域）
    deadline = time.time() + 60
    rows = []
    while time.time() < deadline:
        rows = page.locator(".chat-research-step summary").all_text_contents()
        if any("已自动切换为智能体模式" in t for t in rows):
            break
        page.wait_for_timeout(1500)
    check(
        failures,
        any("已自动切换为智能体模式" in t for t in rows),
        f"60s 内未出现自动切换提示行（rows={rows[:3]}）",
    )
    check(
        failures,
        any("开放式问题" in t for t in rows),
        f"提示行未说明切换原因：{rows[:3]}",
    )
    shot(page, "d1_escalated.png")

    # 等流结束
    deadline = time.time() + 240
    done = False
    while time.time() < deadline:
        if (page.text_content("#send-btn") or "").strip() == "↑":
            done = True
            break
        page.wait_for_timeout(2500)
    check(failures, done, "240s 内流未结束")
    answer = page.locator("#messages").inner_text()
    check(failures, len(answer) > 80, "自动升级后的回答过短")
    shot(page, "d2_answer.png")
    print("rows:", rows[:3])


if __name__ == "__main__":
    sys.exit(run(case, "模块 D：自动升级（前置级）"))
