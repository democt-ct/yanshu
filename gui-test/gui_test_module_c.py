"""模块 C 验收：智能体第三模式（真实 LLM + 工具调用 + 观测页）。

问句会驱动模型调用 list_documents / search_web_papers 等工具：
- 执行过程实时滚动工具行（🤖 前缀，参数摘要/耗时/结果数）
- 最终答案成文、流正常收尾
- 观测页出现 kind=agent（智能体）记录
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
    page.click("#mode-capsule-btn")
    page.click(".mode-option[data-mode='agent']")
    check(
        failures,
        (page.text_content("#mode-capsule-label") or "").strip() == "智能体",
        "智能体模式未选中",
    )

    page.fill(
        "#query",
        "帮我看看知识库里有哪些小目标检测的文献，再联网搜两篇 2025 年的相关论文，说说研究趋势",
    )
    page.click("#send-btn")

    # 等工具行出现（🤖 前缀的步骤行）
    deadline = time.time() + 120
    tool_rows = []
    while time.time() < deadline:
        rows = page.locator(".chat-research-step summary").all_text_contents()
        tool_rows = [t for t in rows if "正在调用" in t or "✔" in t]
        if tool_rows:
            break
        page.wait_for_timeout(1500)
    check(failures, bool(tool_rows), f"120s 内未出现工具调用行（rows={tool_rows}）")
    shot(page, "c1_tool_rows.png")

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
    check(failures, len(answer) > 80, "智能体最终答案过短")
    shot(page, "c2_answer.png")

    # 观测页出现智能体记录
    obs = page.context.new_page()
    obs.goto(f"{BASE_URL}/qa-runs/pipeline", wait_until="domcontentloaded")
    body = obs.inner_text("body")
    check(failures, "智能体" in body, "观测页未见 kind=agent（智能体）记录")
    shot(obs, "c3_pipeline_page.png")
    obs.close()
    print("tool_rows:", tool_rows[:4])


if __name__ == "__main__":
    sys.exit(run(case, "模块 C：智能体第三模式"))
