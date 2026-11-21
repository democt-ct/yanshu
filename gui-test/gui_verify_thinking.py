"""验证思考连续性（2026-11-20）：轮次间思考不重开，工具调用才是分段边界。

发一个"两轮 + 一个工具"的 agent 任务：修复前 round:1/round:2 各开一个思考行
（≥2 行且中间被工具折叠），修复后工具前后最多 2 段，且第 2 轮不再另开一行。
断言：.tl-thinking 行数 ≤ 工具数 + 1，且不存在"只有 0 字就折叠"的空思考行。
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, "/app")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import contextlib

import gui_test_common as common
from gui_test_common import BASE_URL

QUERY = "用 run_code 执行 python 计算 12345 * 6789，把结果数字告诉我。"


def _case(page, failures: list[str]) -> None:
    resp = page.request.post(f"{BASE_URL}/auth/test-login")
    common.check(failures, resp.ok, f"测试号登录（HTTP {resp.status}）")
    page.goto(f"{BASE_URL}/chat", wait_until="domcontentloaded")
    page.wait_for_selector("#query", state="visible", timeout=30_000)
    page.wait_for_timeout(1200)  # 前端 JS 初始化
    # 切到工作模式
    page.evaluate("window.chatMode='agent'; localStorage.setItem('chatMode','agent');")
    page.fill("#query", QUERY)
    page.click("#send-btn")
    # 等回答完成（[DONE] 后思考行会收尾）
    page.wait_for_selector("#messages .msg-timeline", timeout=300_000)
    with contextlib.suppress(Exception):
        page.wait_for_function(
            "() => { const tl = document.querySelector('#messages .msg-timeline');"
            " if (!tl) return false;"
            " const think = tl.querySelector('.tl-thinking');"
            " return !!tl && (!think || think.classList.contains('done')); }",
            timeout=300_000,
        )
    with contextlib.suppress(Exception):
        page.wait_for_function(
            "() => { const bubbles=document.querySelectorAll('#messages .msg-bubble .msg-content');"
            " return bubbles.length>0 && (bubbles[bubbles.length-1].textContent||'').length>5; }",
            timeout=120_000,
        )
    stats = page.evaluate(
        "() => { const tl = document.querySelector('#messages .msg-timeline');"
        " if (!tl) return null;"
        " const thinks = [...tl.querySelectorAll('.tl-thinking')];"
        " return {thinking_rows: thinks.length,"
        "  tools: tl.querySelectorAll('.tl-tool').length,"
        "  empty_rows: thinks.filter(t => !t.querySelector('.tl-think-body')"
        "    || (t.querySelector('.tl-think-body').textContent||'').trim().length === 0).length}; }"
    )
    print(f"[think] stats={stats}", flush=True)
    common.check(failures, bool(stats), "时间线存在")
    if stats:
        common.check(
            failures,
            stats["thinking_rows"] <= stats["tools"] + 1,
            f"思考行不随轮次重开（思考 {stats['thinking_rows']} 行 / 工具 {stats['tools']} 个）",
        )
        common.check(
            failures,
            stats["empty_rows"] == 0,
            f"无空思考行（异常 {stats['empty_rows']} 行）",
        )
    common.shot(page, "thinking-continuity.png")


if __name__ == "__main__":
    raise SystemExit(common.run(_case, "思考连续性（轮次合并/工具分段）"))
