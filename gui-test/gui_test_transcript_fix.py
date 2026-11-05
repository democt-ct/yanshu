"""反馈修复验收：围栏不再整段塞代码框 / 轨迹逐条独立 / 无 emoji / 无复述开场。"""

from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from gui_test_common import BASE_URL, check, run, shot

QUERY = (
    "/nature-citation 为这篇论文生成引用条目：标题 Accurate detection of small objects，"
    "作者 Zhang San、Li Si，年份 2025，期刊 Measurement，DOI 10.1016/j.m.2025.01。"
    "给出 BibTeX 和 GB/T 7714 两种格式。"
)
EMOJIS = ["🤖", "⚙️", "🧭", "🔍", "📚", "✍️", "🎯", "🔬", "📎", "⬇"]


def case(page, failures: list[str]) -> None:
    page.goto(f"{BASE_URL}/chat", wait_until="domcontentloaded")
    page.wait_for_selector("#mode-capsule")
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
    shot(page, "t1_transcript.png")

    # 1) 轨迹逐条独立：.agent-step-msg 是 #messages 的直接子级、数量>=3
    steps = page.locator("#messages > .chat-research-step.agent-step-msg")
    n = steps.count()
    print("transcript steps:", n)
    check(failures, n >= 3, f"独立轨迹消息不足（{n}）")

    # 2) 无 emoji：整个消息区文本不含常见 emoji
    body = page.locator("#messages").inner_text()
    found = [e for e in EMOJIS if e in body]
    check(failures, not found, f"仍有 emoji: {found}")

    # 3) 回答开头无复述（"已加载"字样不得作为答案开头）
    answer_head = ""
    bubbles = page.locator("#messages .msg-content")
    if bubbles.count():
        answer_head = (bubbles.last.inner_text() or "")[:120]
    check(failures, not answer_head.startswith("已加载"), f"回答仍在复述加载: {answer_head!r}")

    # 4) 整段答案不再被塞进一个横向滚动代码框：
    #    检查任何 pre 不得同时包含 BibTeX 与 GB/T 两段正文（旧 bug 特征）
    pre_texts = page.evaluate(
        """() => Array.from(document.querySelectorAll('#messages pre')).map(p => p.innerText.slice(0, 4000))"""
    )
    swallowed = [t for t in pre_texts if "GB/T 7714" in t and "bibtex" in t.lower() and len(t) > 600]
    check(failures, not swallowed, "回答整段被塞进代码框（未闭合围栏 bug 仍在）")
    print("pre count:", len(pre_texts))


if __name__ == "__main__":
    sys.exit(run(case, "反馈修复：轨迹逐条/围栏/无emoji/无复述"))
