"""复现「轨迹没了」：工作模式跑一次带工具的任务，看实时与历史的轨迹行。"""

from __future__ import annotations

import sys

sys.path.insert(0, "/tmp")

from gui_test_common import check, run, shot


def wait_ready(page, timeout_ms: int) -> None:
    page.wait_for_function(
        """() => {
            const b = document.getElementById('send-btn');
            return b && !b.disabled && !b.classList.contains('chat-stop-btn');
        }""",
        timeout=timeout_ms,
    )


def inspect(page, selector: str) -> dict:
    return page.evaluate(
        """(sel) => {
            const roots = [...document.querySelectorAll(sel)];
            const rows = roots.reduce((n, r) => n + r.querySelectorAll('.tl-tool').length, 0);
            const prose = roots.reduce((n, r) => n + r.querySelectorAll('.tl-prose').length, 0);
            const texts = [...document.querySelectorAll('#messages .msg-content')];
            return {
                roots: roots.length,
                rows: rows,
                prose: prose,
                built: roots.map(r => r.dataset.built || ''),
                timelineHtml: roots.length ? roots[0].innerHTML.slice(0, 120) : '',
                answers: texts.length,
                lastAnswer: texts.length ? (texts[texts.length-1].textContent || '').trim().slice(0, 40) : '',
            };
        }""",
        selector,
    )


def case(page, failures):
    page.goto("http://nginx/chat", wait_until="domcontentloaded")
    page.wait_for_selector("#mode-capsule-btn", timeout=10000)
    page.click("#mode-capsule-btn")
    page.click(".mode-option[data-mode='agent']")

    page.fill("#query", "先用 list_documents 列出我的文献，然后用一句话总结有几篇")
    page.click("#send-btn")
    wait_ready(page, 240_000)
    page.wait_for_timeout(1000)

    live = inspect(page, "#messages .msg-timeline:not(.history-timeline)")
    print("[live]", live)
    print(
        "[timelines]",
        page.evaluate(
            """() => [...document.querySelectorAll('#messages .msg-timeline')].map(t => ({
                cls: t.className,
                rows: t.querySelectorAll('.tl-tool').length,
                text: (t.textContent || '').trim().slice(0, 30),
                msg: t.closest('.chat-message') ? t.closest('.chat-message').className : null,
                role: t.closest('.chat-message-inner') ? !!t.closest('.chat-message-inner').querySelector('.msg-role') : null,
            }))"""
        ),
    )
    check(failures, live["roots"] >= 1, "实时：没有 .msg-timeline 容器")
    check(failures, live["rows"] >= 1, f"实时：轨迹里没有工具行（{live['rows']} 行）")
    shot(page, "traj-live.png")

    # 拿会话 id 后刷新，看历史轨迹
    url = page.url
    page.reload(wait_until="domcontentloaded")
    page.wait_for_timeout(1500)
    hist = inspect(page, "#messages .history-timeline")
    print("[history]", hist)
    check(failures, hist["roots"] >= 1, f"历史：没有 .history-timeline（url={url}）")
    check(failures, hist["rows"] >= 1, f"历史：轨迹里没有工具行（{hist['rows']} 行）")
    shot(page, "traj-history.png")


if __name__ == "__main__":
    raise SystemExit(run(case, "轨迹探针"))
