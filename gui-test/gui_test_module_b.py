"""模块 B 验收：深度研究参数从问句解析（真实 LLM 全链路）。

问句 1"帮我调研边缘推理框架的选型"→ 无文献诉求 → 回显"本次为网页调研"，
无学术检索与筛选步骤，报告仍成文。
问句 2"找 10 篇近五年小目标检测的数据集论文"→ 回显"本次按 10 篇 / 近 5 年 /
数据集调研 筛选"，筛选漏斗可见。
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from gui_test_common import BASE_URL, check, run, shot  # noqa: E402


def _wait_for_echo(page, keywords: list[str], timeout_s: float) -> str:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        rows = page.locator(".chat-research-step summary").all_text_contents()
        hits = [t for t in rows if any(k in t for k in keywords)]
        if hits:
            return hits[0]
        page.wait_for_timeout(1500)
    return ""


def _wait_stream_done(page, timeout_s: float) -> bool:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        btn = (page.text_content("#send-btn") or "").strip()
        if btn == "↑":
            return True
        page.wait_for_timeout(2000)
    return False


def case(page, failures: list[str]) -> None:
    page.goto(f"{BASE_URL}/chat", wait_until="domcontentloaded")
    page.wait_for_selector("#mode-capsule")
    page.click("#mode-capsule-btn")
    page.click(".mode-option[data-mode='deep']")
    check(
        failures,
        (page.text_content("#mode-capsule-label") or "").strip() == "深度研究",
        "深度模式未选中",
    )

    # 问句 1：非文献调研 → 跳过文献管线
    page.fill("#query", "帮我调研边缘推理框架的选型")
    page.click("#send-btn")
    echo = _wait_for_echo(page, ["网页调研", "本次按"], 150)
    check(failures, "网页调研" in echo, f"问句1 未识别为非文献调研: {echo!r}")
    check(failures, _wait_stream_done(page, 240), "问句1 流未结束")
    shot(page, "b1_web_research.png")

    # 问句 2：显式参数 → 10 篇 / 近 5 年 / 数据集调研
    page.fill("#query", "找 10 篇近五年小目标检测的数据集论文")
    page.click("#send-btn")
    echo2 = _wait_for_echo(page, ["本次按"], 150)
    check(failures, "10 篇" in echo2, f"问句2 未解析出 10 篇: {echo2!r}")
    check(failures, "数据集调研" in echo2, f"问句2 未解析出数据集调研: {echo2!r}")
    check(failures, ("近 5 年" in echo2 or "5 年" in echo2), f"问句2 未解析出 5y: {echo2!r}")
    shot(page, "b2_params_echo.png")
    check(failures, _wait_stream_done(page, 240), "问句2 流未结束")
    print("echo1:", echo)
    print("echo2:", echo2)


if __name__ == "__main__":
    sys.exit(run(case, "模块 B：深度研究去面板化（真实 LLM）"))
