"""反馈修复验收：实时时间线 + 历史轨迹的渲染一致性。

覆盖原用例的四个关注点（按当前 UI 重写）：
1) 轨迹逐条独立：实时是 `.msg-timeline` 里的 `.tl-tool` / `.tl-text` 兄弟块，
   刷新后是 `details.msg-traj → .traj-panel → details.traj-row`，不再是旧
   `.chat-research-step.agent-step-msg`；
2) 无 emoji：消息区文本不含常见 emoji；
3) 回答开头无「已加载」式复述；
4) 围栏不再整段吞进代码框（用「单个 pre 不得占到整条消息」的通用断言）。
用一条短问句驱动 list_documents，避免长研究。
"""

from __future__ import annotations

import re
import sys
import time
from pathlib import Path

sys.path.insert(0, "/app")  # 容器内以脚本路径运行时，app 包需要显式入 path
sys.path.insert(0, str(Path(__file__).parent))
from gui_test_common import BASE_URL, check, run, shot  # noqa: E402

CJK_RE = re.compile(r"[\u4e00-\u9fff]")
EMOJIS = ["🤖", "⚙️", "🧭", "🔍", "📚", "✍️", "🎯", "🔬", "📎", "⬇"]


def _presets(page) -> list[dict]:
    return page.evaluate("() => window.__MODE_PRESETS || []")


def _wait_done(page, timeout_ms: int = 240000) -> None:
    page.wait_for_function(
        "() => document.querySelector('#send-btn').textContent.trim() === '↑'",
        timeout=timeout_ms,
    )


def case(page, failures: list[str]) -> None:
    page.goto(f"{BASE_URL}/chat", wait_until="domcontentloaded")
    page.wait_for_selector("#mode-capsule", timeout=20000)
    page.evaluate(
        "() => { try { localStorage.removeItem('chatMode'); } catch (e) {} }"
    )
    page.reload(wait_until="domcontentloaded")
    page.wait_for_selector("#mode-capsule", timeout=20000)

    presets = _presets(page)
    agent_preset = next((p for p in presets if p.get("key") == "agent"), {})
    page.click("#mode-capsule-btn")
    page.click('.mode-option[data-mode="agent"]')
    check(
        failures,
        (page.text_content("#mode-capsule-label") or "").strip()
        == str(agent_preset.get("label") or ""),
        "工作模式未选中",
    )

    marker = f"T{int(time.time())}"
    page.fill(
        "#query",
        f"调用 list_documents 工具列出我的文献标题；一篇都没有就直说没有。（巡检 {marker}）",
    )
    page.click("#send-btn")
    page.wait_for_selector("#messages .msg-timeline", timeout=180000)
    page.wait_for_selector("#messages .msg-timeline .tl-tool", timeout=180000)
    _wait_done(page)
    shot(page, "t1_live_timeline.png")

    # 1) 实时轨迹逐条独立：时间线直接子级里既有工具卡也有正文块
    blocks = page.evaluate(
        """() => {
            const root = document.querySelector('#messages .msg-timeline');
            if (!root) return null;
            const kids = Array.from(root.children);
            return {
                tools: kids.filter(e => e.classList.contains('tl-tool')).length,
                texts: kids.filter(e => e.classList.contains('tl-text')).length,
                oldSteps: document.querySelectorAll(
                    '#messages .chat-research-step, #messages .agent-step-msg'
                ).length,
            };
        }"""
    )
    check(failures, bool(blocks), "实时时间线不存在")
    if blocks:
        check(failures, blocks["tools"] >= 1, f"实时时间线工具卡不足: {blocks}")
        check(failures, blocks["texts"] >= 1, f"实时时间线正文块不足: {blocks}")
        check(failures, blocks["oldSteps"] == 0, "旧步骤消息结构仍存在")

    # 2) 无 emoji
    body = page.locator("#messages").inner_text()
    found = [e for e in EMOJIS if e in body]
    check(failures, not found, f"仍有 emoji: {found}")

    # 3) 回答开头无复述
    live_texts = page.locator("#messages .msg-timeline .tl-text")
    live_answer = (live_texts.last.inner_text() if live_texts.count() else "") or ""
    check(failures, len(live_answer.strip()) >= 2, "实时时间线最终答案过短")
    check(
        failures,
        not live_answer.startswith("已加载"),
        f"回答仍在复述加载: {live_answer[:80]!r}",
    )

    # 4) 整段答案不再被塞进一个横向滚动代码框
    live_pre = page.evaluate(
        """() => {
            const total = (document.querySelector('#messages').innerText || '').length;
            return {
                total,
                pres: Array.from(document.querySelectorAll('#messages pre')).map(
                    p => (p.innerText || '').length
                ),
            };
        }"""
    )
    swallowed = [
        n for n in live_pre["pres"] if n > 600 and live_pre["total"] and n >= live_pre["total"] * 0.8
    ]
    check(failures, not swallowed, f"回答整段被塞进代码框（pre 长度 {swallowed}）")

    # 5) 刷新回历史：轨迹折叠块、逐条行、中文工具名、结果摘要都必须在
    conv_url = page.url
    check(failures, "conversation_id=" in conv_url, f"会话 URL 缺少 conversation_id: {conv_url}")
    page.goto(conv_url, wait_until="domcontentloaded")
    page.wait_for_selector("#messages", state="attached", timeout=20000)
    page.wait_for_selector("details.msg-traj", timeout=20000)
    page.wait_for_timeout(600)

    check(
        failures,
        page.locator("#messages .msg-timeline").count() == 0,
        "历史消息错误地复用了实时时间线结构",
    )
    page.locator("details.msg-traj summary").first.click()
    page.wait_for_timeout(300)
    check(
        failures,
        page.locator("details.msg-traj .traj-panel").count() >= 1,
        "历史轨迹缺少 .traj-panel",
    )
    rows = page.locator("details.msg-traj .traj-panel .traj-row")
    check(failures, rows.count() >= 1, "历史轨迹没有逐条行")
    tool_labels = [
        (rows.nth(i).locator(".traj-tool").inner_text() or "").strip()
        for i in range(rows.count())
    ]
    check(
        failures,
        all(CJK_RE.search(t) and "_" not in t for t in tool_labels if t),
        f"历史工具标签未中文化: {tool_labels}",
    )
    detail_rows = page.locator("details.msg-traj details.traj-row")
    if detail_rows.count():
        detail_rows.first.locator("summary").click()
        page.wait_for_timeout(200)
        preview = (detail_rows.first.locator(".traj-preview").inner_text() or "").strip()
        check(failures, len(preview) > 0, "历史轨迹步骤展开后没有结果摘要")
    shot(page, "t2_history_traj.png")

    # 历史视图同样复查 emoji / 复述
    hist_body = page.locator("#messages").inner_text()
    found = [e for e in EMOJIS if e in hist_body]
    check(failures, not found, f"历史消息仍有 emoji: {found}")
    hist_texts = page.locator("#messages .msg-content")
    hist_answer = (hist_texts.last.inner_text() if hist_texts.count() else "") or ""
    check(failures, len(hist_answer.strip()) > 0, "历史消息没有回答正文")
    check(
        failures,
        not hist_answer.startswith("已加载"),
        f"历史回答仍在复述加载: {hist_answer[:80]!r}",
    )

    print("live blocks:", blocks, "| history rows:", rows.count())


if __name__ == "__main__":
    sys.exit(run(case, "反馈修复：时间线/历史轨迹/无emoji/无复述"))
