"""第三轮验收：轨迹耗时/参数展开、引用角标、侧栏搜索。"""

from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from gui_test_common import BASE_URL, check, run, shot

QUERY = "总结知识库里关于小目标检测的相关工作，并给出关键文献引用编号"


def case(page, failures: list[str]) -> None:
    page.goto(f"{BASE_URL}/chat", wait_until="domcontentloaded")
    page.wait_for_selector("#mode-capsule")

    # 侧栏搜索框
    check(failures, page.locator("#conv-search").count() == 1, "侧栏搜索框缺失")

    page.click("#mode-capsule-btn")
    page.click(".mode-option[data-mode='agent']")
    page.fill("#query", QUERY)
    page.click("#send-btn")

    deadline = time.time() + 240
    done = False
    while time.time() < deadline:
        if (page.text_content("#send-btn") or "").strip() == "↑":
            done = True
            break
        page.wait_for_timeout(2500)
    check(failures, done, "240s 内流未结束")
    shot(page, "r3_transcript.png")

    # 1) 轨迹：完成步带耗时后缀（· xx s / ms）
    steps = page.locator("#messages > .chat-research-step.agent-step-msg summary")
    texts = steps.all_text_contents()
    with_ms = [t for t in texts if ("s ·" in t or "ms" in t or t.rstrip().endswith("s"))]
    check(failures, len(with_ms) >= 1, f"轨迹无耗时显示: {texts[:3]}")

    # 2) 展开一个完成步，正文应含"参数："或"结果"
    if steps.count():
        steps.last.click()
        page.wait_for_timeout(400)
        body = page.locator("#messages > .chat-research-step.agent-step-msg .chat-research-step-body").last
        body_text = body.inner_text() if body.count() else ""
        check(failures, ("参数" in body_text or "结果" in body_text), f"步详情缺参数/结果: {body_text[:60]!r}")

    # 3) 引用角标：回答含 [n] 时应渲染 sup.cite-ref
    content = page.locator("#messages .msg-content").last.inner_text()
    sup_count = page.locator("#messages sup.cite-ref").count()
    has_refs = "[" in content and "]" in content
    if has_refs:
        check(failures, sup_count >= 1, "回答含引用编号但未渲染角标")
    print("cite sup count:", sup_count, "| steps:", steps.count())


if __name__ == "__main__":
    sys.exit(run(case, "第三轮验收：轨迹/角标/侧栏"))
