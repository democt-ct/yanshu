"""调试：历史时间线为何不渲染（抓 console 错误 + DOM 状态）。"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, "/app")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import gui_test_common as common
from gui_test_common import BASE_URL

CID = "3f248a1f-6788-41dd-a6e8-ca4528020f44"


def _case(page, failures: list[str]) -> None:
    errors: list[str] = []
    page.on("pageerror", lambda exc: errors.append(f"pageerror: {exc}"))
    page.on("console", lambda msg: errors.append(f"console.{msg.type}: {msg.text}") if msg.type == "error" else None)
    resp = page.request.post(f"{BASE_URL}/auth/test-login")
    common.check(failures, resp.ok, "登录")
    page.goto(f"{BASE_URL}/chat?conversation_id={CID}", wait_until="domcontentloaded")
    page.wait_for_timeout(3000)
    stats = page.evaluate(
        """() => {
            const tl = document.querySelector('.history-timeline');
            const scriptEls = [...document.querySelectorAll('script[src*=\"chat.js\"]')].map(s => s.src);
            return {
                timelineFound: !!tl,
                builtFlag: tl ? tl.dataset.built : null,
                children: tl ? tl.children.length : -1,
                traceStepsLen: tl ? (tl.getAttribute('data-trace-steps') || '').length : -1,
                parseOk: (() => {
                    if (!tl) return null;
                    try { const a = JSON.parse(tl.getAttribute('data-trace-steps'));
                        return Array.isArray(a) ? a.length : 'not-array'; }
                    catch (e) { return 'parse-error: ' + e.message; }
                })(),
                scripts: scriptEls,
                toolRowsInPage: document.querySelectorAll('.msg-timeline .tl-tool').length,
            };
        }"""
    )
    print("[debug] stats=", stats, flush=True)
    # 滚到轨迹折叠行位置截图确认样式
    page.evaluate(
        """() => {
            const sum = document.querySelector('.history-trajectory > summary');
            if (sum) sum.scrollIntoView({ block: 'center' });
        }"""
    )
    page.wait_for_timeout(400)
    common.shot(page, "history-trajectory-folded.png")
    # 展开后再截一张
    page.evaluate(
        """() => {
            const d = document.querySelector('.history-trajectory');
            if (d) d.open = true;
            const sum = document.querySelector('.history-trajectory > summary');
            if (sum) sum.scrollIntoView({ block: 'start' });
        }"""
    )
    page.wait_for_timeout(400)
    common.shot(page, "history-trajectory-expanded.png")
    print("[debug] errors=", errors[:8], flush=True)
    common.shot(page, "history-timeline-debug.png")


if __name__ == "__main__":
    raise SystemExit(common.run(_case, "历史时间线调试"))
