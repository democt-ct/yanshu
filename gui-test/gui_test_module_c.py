"""模块 C 验收：工作模式（原智能体第三模式）真实 LLM + 工具时间线 + 观测页。

当前 UI：Agent 输出是时间线（`.msg-timeline`），工具调用渲染成
`<details class="tl-tool">` 卡片（`.tl-name` 中文标签 / `.tl-args` / `.tl-meta`），
执行中带 `.running`，收尾为 `.ok/.failed`；思考行为 `.tl-thinking`。
本用例用一条短问句驱动 list_documents，只验证结构与收尾，不追长研究。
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


def _presets(page) -> list[dict]:
    return page.evaluate("() => window.__MODE_PRESETS || []")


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

    # 1) 切到工作模式（标签来自预设，不硬编码「智能体」）
    page.click("#mode-capsule-btn")
    page.click('.mode-option[data-mode="agent"]')
    label = (page.text_content("#mode-capsule-label") or "").strip()
    check(
        failures,
        label == str(agent_preset.get("label") or ""),
        f"工作模式未选中（标签 {label!r}）",
    )
    saved = page.evaluate("() => localStorage.getItem('chatMode')")
    check(failures, saved == "agent", f"localStorage 应记住 agent，实际 {saved!r}")

    # 2) 一条短问句显式驱动本地工具，避免长检索
    marker = f"C{int(time.time())}"
    page.fill(
        "#query",
        f"调用 list_documents 工具列出我的文献标题；一篇都没有就直说没有。（巡检 {marker}）",
    )
    page.click("#send-btn")

    # 3) 时间线与工具卡出现；等本轮收尾（发送按钮回 ↑）
    page.wait_for_selector("#messages .msg-timeline", timeout=180000)
    page.wait_for_selector("#messages .msg-timeline .tl-tool", timeout=180000)
    page.wait_for_function(
        "() => document.querySelector('#send-btn').textContent.trim() === '↑'",
        timeout=240000,
    )

    cards = page.locator("#messages .msg-timeline .tl-tool")
    count = cards.count()
    check(failures, count >= 1, "没有渲染出工具卡")
    check(
        failures,
        page.locator("#messages .msg-timeline .tl-tool.running").count() == 0,
        "结束后仍有工具卡停在执行中",
    )
    check(
        failures,
        page.locator("#messages .tl-thinking").count() == 0,
        '结束后仍残留「思考中」呼吸行',
    )

    # 4) 工具卡结构与中文标签：状态类、名称、参数摘要、耗时/结果数
    for i in range(min(count, 5)):
        card = cards.nth(i)
        cls = (card.get_attribute("class") or "").split()
        check(
            failures,
            any(state in cls for state in ("ok", "failed", "degraded")),
            f"工具卡 {i} 收尾状态异常: {cls}",
        )
        name = (card.locator(".tl-name").inner_text() or "").strip()
        check(
            failures,
            bool(CJK_RE.search(name)) and "_" not in name and name != "工具",
            f"工具卡 {i} 标签未中文化: {name!r}",
        )
        meta = (card.locator(".tl-meta").inner_text() or "").strip()
        check(failures, "执行中" not in meta, f"工具卡 {i} 仍显示执行中: {meta!r}")
        check(failures, bool(meta), f"工具卡 {i} 缺少耗时/结果数: {meta!r}")

    # 工具卡可展开看结果摘要
    first = cards.first
    first.locator("summary").click()
    body_text = (first.locator(".tl-body").inner_text() or "").strip()
    check(failures, len(body_text) > 0, "工具卡展开后没有内容")
    shot(page, "c1_timeline.png")

    # 5) 最终答案成文，且时间线是工具卡之后还有正文块（顺序未被截断）
    text_blocks = page.locator("#messages .msg-timeline .tl-text")
    check(failures, text_blocks.count() >= 1, "时间线里没有正文块")
    last_text = (
        text_blocks.last.inner_text() if text_blocks.count() else ""
    ) or ""
    check(failures, len(last_text.strip()) >= 2, f"最终答案过短: {last_text[:80]!r}")
    order = page.evaluate(
        """() => {
            const root = document.querySelector('#messages .msg-timeline');
            if (!root) return {tool: -1, text: -1};
            const kids = Array.from(root.children);
            return {
                tool: kids.map(e => e.classList.contains('tl-tool')).lastIndexOf(true),
                text: kids.map(e => e.classList.contains('tl-text')).lastIndexOf(true),
            };
        }"""
    )
    check(
        failures,
        order["tool"] >= 0 and order["text"] > order["tool"],
        f"时间线顺序异常（工具卡之后没有正文）: {order}",
    )
    # 旧结构（轨迹盒子 / 独立步骤消息）不应再出现
    check(
        failures,
        page.locator("#messages .chat-research-step, #messages .chat-live-traj").count() == 0,
        "旧的轨迹盒子/步骤消息仍在",
    )
    check(
        failures,
        len(page.locator("#messages").inner_text() or "") > 20,
        "整轮消息文本过短",
    )
    shot(page, "c2_answer.png")

    # 6) 观测页出现本轮 kind=agent 记录（用唯一巡检号定位，避免只命中筛选按钮）
    obs = page.context.new_page()
    obs.goto(f"{BASE_URL}/qa-runs/pipeline?kind=agent", wait_until="domcontentloaded")
    obs.wait_for_selector("body", timeout=20000)
    body = ""
    for _ in range(20):
        body = obs.inner_text("body")
        if marker in body:
            break
        obs.wait_for_timeout(500)
        obs.reload(wait_until="domcontentloaded")
    check(failures, "还没有任务记录" not in body, "观测页没有本轮智能体记录")
    check(failures, marker in body, f"观测页未找到本轮巡检号 {marker}")
    shot(obs, "c3_pipeline_page.png")
    obs.close()

    names = [cards.nth(i).locator(".tl-name").inner_text().strip() for i in range(min(count, 4))]
    print("tool cards:", names)


if __name__ == "__main__":
    sys.exit(run(case, "模块 C：工作模式时间线（工具卡 + 观测）"))
