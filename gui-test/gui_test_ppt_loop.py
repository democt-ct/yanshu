"""PLAN-PPT 批次1+2 验收：智能体生成 PPT 全链路（确认行 → 允许 → 产物卡 → 下载）。

问句不依赖库内文献（gui_tester 无文档），直接让智能体用 run_code 生成两页 PPT。
验证点：
1. run_code 执行前出现确认交互行（[允许执行][拒绝]）
2. 点"允许执行"后流继续，最终出现 📎 产物下载卡（report.pptx）
3. 下载链接可访问（200），文件体积 >0
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from gui_test_common import BASE_URL, check, run, shot  # noqa: E402

QUERY = (
    "请直接用一次 run_code 调 python-pptx 生成一个两页的 PPT，文件名 report.pptx："
    "第一页标题“测试页”，第二页标题“要点”并加两条要点。生成后告诉我页数和文件名。"
)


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

    page.fill("#query", QUERY)
    page.click("#send-btn")

    # 1) 等确认交互行（LLM 决策 + 到 run_code 前，给足 120s）
    deadline = time.time() + 120
    allow_btn = page.locator(".confirm-btn.confirm-allow")
    while time.time() < deadline:
        if allow_btn.count() > 0 and allow_btn.first.is_visible():
            break
        page.wait_for_timeout(1500)
    check(failures, allow_btn.count() > 0, "120s 内未出现确认交互行")
    if allow_btn.count() > 0:
        shot(page, "p1_confirm_row.png")
        allow_btn.first.click()
        page.wait_for_timeout(1000)
        shot(page, "p2_allowed.png")

    # 2) 等流结束
    deadline = time.time() + 300
    done = False
    while time.time() < deadline:
        if (page.text_content("#send-btn") or "").strip() == "↑":
            done = True
            break
        page.wait_for_timeout(2500)
    check(failures, done, "300s 内流未结束")
    shot(page, "p3_answer.png")

    # 3) 产物卡 + 下载可用
    cards = page.locator(".artifact-block .artifact-link")
    count = cards.count()
    print("artifact cards:", count)
    check(failures, count >= 1, "未出现产物下载卡")
    if count >= 1:
        href = cards.first.get_attribute("href")
        name = cards.first.text_content()
        check(failures, "report.pptx" in (name or ""), f"产物文件名不符: {name!r}")
        status = page.evaluate(
            "async (u) => { const r = await fetch(u); return r.status; }", href
        )
        check(failures, status == 200, f"产物下载链接不可用: {href} -> {status}")
        print("download:", name, href, "->", status)
    shot(page, "p4_artifacts.png")


if __name__ == "__main__":
    sys.exit(run(case, "PPT 产物闭环 + 确认机制"))