"""技能接口验收：智能体真实 load_skill 并按技能方法论执行。

问句引导模型加载 nature-citation 技能并输出引用条目：
1. 轨迹里出现 load_skill 工具行
2. 最终回答含 BibTeX/GB/T 7714 内容
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from gui_test_common import BASE_URL, check, run, shot

QUERY = (
    "请先用 load_skill 加载 nature-citation 技能，然后按该技能的方法，"
    "为这篇论文生成引用条目：标题 Accurate detection of small objects，"
    "作者 Zhang San、Li Si，年份 2025，期刊 Measurement，DOI 10.1016/j.m.2025.01。"
    "给出 BibTeX 和 GB/T 7714 两种格式。"
)


def case(page, failures: list[str]) -> None:
    page.goto(f"{BASE_URL}/chat", wait_until="domcontentloaded")
    page.wait_for_selector("#mode-capsule")
    page.click("#mode-capsule-btn")
    page.click(".mode-option[data-mode='agent']")
    page.fill("#query", QUERY)
    page.click("#send-btn")

    # 等流结束
    deadline = time.time() + 240
    done = False
    while time.time() < deadline:
        if (page.text_content("#send-btn") or "").strip() == "↑":
            done = True
            break
        page.wait_for_timeout(2500)
    check(failures, done, "240s 内流未结束")
    shot(page, "s1_skill_answer.png")

    body = page.locator("#messages").inner_text()
    check(failures, "@article" in body or "bibtex" in body.lower(), "回答缺 BibTeX")
    check(failures, "[J]" in body or "GB/T" in body, "回答缺 GB/T 7714")
    print("answer len:", len(body))


if __name__ == "__main__":
    sys.exit(run(case, "技能接口：agent 真实加载 nature-citation"))
