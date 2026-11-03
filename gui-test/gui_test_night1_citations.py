"""夜班 1 验收：智能体回答带引用卡（真实 LLM + 工具调用）。

问一个会触发本地检索的问题；流结束后回答下方应出现 .citation-list
（本地文献/联网论文来源），右栏资料栏同步有内容。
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
    page.fill("#query", "帮我查一下知识库里关于小目标检测的文献，列出它们的名字")
    page.click("#send-btn")

    deadline = time.time() + 300
    done = False
    while time.time() < deadline:
        if (page.text_content("#send-btn") or "").strip() == "↑":
            done = True
            break
        page.wait_for_timeout(2500)
    check(failures, done, "300s 内流未结束")

    cit_count = page.locator(".citation-list li").count()
    rightbar_items = page.locator("#rightbar-list .rightbar-item").count()
    print(f"citations={cit_count} rightbar={rightbar_items}")
    check(failures, cit_count >= 1, f"回答下方无引用列表（citations={cit_count}）")
    check(failures, rightbar_items >= 1, f"右栏无来源卡（rightbar={rightbar_items}）")
    shot(page, "n1_agent_citations.png")


if __name__ == "__main__":
    sys.exit(run(case, "夜班1：智能体引用卡"))
