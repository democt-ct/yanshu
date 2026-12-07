"""浏览器级冒烟测试：一条命令跑完关键用户可见行为，替代人眼回归。

用法（gui-test 已挂载进容器）：
    docker compose exec -T app python /app/gui-test/smoke.py

覆盖场景（见 SCENARIOS）：
- 页面加载无 JS 错误、全站侧栏收起成图标栏、对话历史独立收起
- 斜杠命令菜单键盘导航、快速问答轨迹在回答下方
- Agent 真流式 + 轨迹答完仍在、学术搜索页默认口径、外部源探活

退出码 0 = 全绿；非 0 = 有 [FAIL]（附截图路径 /tmp/gui-shots/smoke-*.png）。
带 LLM 的两个场景每次约 10-30s，全套约 1-2 分钟。
"""

from __future__ import annotations

import asyncio
import os
import sys
import time

sys.path.insert(0, "/app")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import contextlib

import gui_test_common as common
from gui_test_common import BASE_URL
from playwright.async_api import async_playwright

FAILS: list[str] = []
SHOTS = common.SCREENSHOT_DIR


def check(name: str, ok: bool, detail: str = "") -> None:
    line = f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" | {detail}" if detail else "")
    print(line)
    if not ok:
        FAILS.append(name)


async def wait_ready(page, timeout=180_000):
    """等待流真正收尾；旧 stage-text 状态条已从界面移除，不能再作为判据。"""
    await page.wait_for_function(
        "() => { const btn=document.getElementById('send-btn');"
        " return btn && !btn.disabled && btn.getAttribute('aria-label')==='发送'"
        " && !window.activeEventSource && !window.preSSEActive; }",
        timeout=timeout,
    )


async def login(page) -> None:
    cid, code = common.get_captcha()
    await page.goto(f"{BASE_URL}/auth/login", wait_until="domcontentloaded")
    await page.fill("#email", common.EMAIL)
    await page.fill("#password", common.PASSWORD)
    await page.locator("#captcha_id").evaluate("(el,v)=>{el.value=v}", cid)
    await page.fill("#captcha_text", code)
    await page.click("button[type=submit]")
    await page.wait_for_url(lambda u: "/auth/login" not in u, timeout=15_000)


# ── 场景 ────────────────────────────────────────────────────────────────

async def s_load(p):
    await p.goto(f"{BASE_URL}/chat", wait_until="domcontentloaded")
    await p.wait_for_timeout(1000)
    errors = await p.evaluate("() => window.__errs || []")
    check("s1 页面加载无JS错误", not errors, "; ".join(errors[:2]))
    await p.screenshot(path=str(SHOTS / "smoke-s1-load.png"))


async def s_sidebar_rail(p):
    await p.goto(f"{BASE_URL}/documents", wait_until="domcontentloaded")
    await p.wait_for_timeout(800)
    st = await p.evaluate("""() => {
        const sb = document.getElementById('sidebar');
        const txt = document.querySelector('.sidebar-text');
        return {w: Math.round(sb.getBoundingClientRect().width),
                textVisible: txt ? getComputedStyle(txt).display !== 'none' : null};
    }""")
    check("s2a 侧栏默认展开260", st["w"] == 260, str(st))
    await p.click("#sidebar-toggle")
    await p.wait_for_timeout(400)
    st2 = await p.evaluate("""() => {
        const sb = document.getElementById('sidebar');
        const txt = document.querySelector('.sidebar-text');
        return {w: Math.round(sb.getBoundingClientRect().width),
                textVisible: txt ? getComputedStyle(txt).display !== 'none' : null};
    }""")
    check("s2b 三横线收起成64图标栏", st2["w"] == 64 and not st2["textVisible"], str(st2))
    await p.click("#sidebar-toggle")
    await p.wait_for_timeout(400)
    st3 = await p.evaluate(
        "() => Math.round(document.getElementById('sidebar').getBoundingClientRect().width)"
    )
    check("s2c 再点恢复260", st3 == 260)
    await p.screenshot(path=str(SHOTS / "smoke-s2-rail.png"))


async def s_conv_panel(p):
    await p.goto(f"{BASE_URL}/chat", wait_until="domcontentloaded")
    await p.wait_for_timeout(1000)
    w0 = await p.evaluate(
        "() => Math.round(document.getElementById('chat-conversations').getBoundingClientRect().width)"
    )
    await p.click("#conv-collapse-btn")
    await p.wait_for_timeout(400)
    st = await p.evaluate("""() => ({
        w: Math.round(document.getElementById('chat-conversations').getBoundingClientRect().width),
        reopen: getComputedStyle(document.getElementById('conv-reopen-btn')).display !== 'none',
    })""")
    check("s3a 对话栏独立按钮收起", w0 == 280 and st["w"] == 0 and st["reopen"], str(st))
    await p.click("#conv-reopen-btn")
    await p.wait_for_timeout(400)
    w2 = await p.evaluate(
        "() => Math.round(document.getElementById('chat-conversations').getBoundingClientRect().width)"
    )
    check("s3b 悬浮按钮恢复280", w2 == 280)
    await p.screenshot(path=str(SHOTS / "smoke-s3-conv.png"))


async def s_slash_menu(p):
    await p.click("#query")
    await p.type("#query", "/")
    await p.wait_for_timeout(800)
    info = await p.evaluate("""() => {
        const m = document.querySelector('.slash-menu');
        return {visible: m && !m.hidden, items: m ? m.querySelectorAll('.slash-item').length : 0};
    }""")
    check("s4a 斜杠菜单弹出", info["visible"] and info["items"] >= 3, str(info))
    for _ in range(12):
        await p.keyboard.press("ArrowDown")
    await p.wait_for_timeout(200)
    nav = await p.evaluate("""() => {
        const m = document.querySelector('.slash-menu');
        if (!m) return {};
        const rows = [...m.querySelectorAll('.slash-item')];
        const el = rows.find(e => e.classList.contains('active'));
        if (!el) return {active: -1};
        const mb = m.getBoundingClientRect(), eb = el.getBoundingClientRect();
        return {active: rows.indexOf(el), scrollTop: Math.round(m.scrollTop),
                visible: eb.top >= mb.top - 1 && eb.bottom <= mb.bottom + 1};
    }""")
    check("s4b 上下键选中项跟随滚动", nav.get("visible") is True, str(nav))
    await p.keyboard.press("Escape")
    await p.wait_for_timeout(200)
    hidden = await p.evaluate(
        "() => { const m=document.querySelector('.slash-menu'); return !m || m.hidden; }"
    )
    check("s4c Esc 关闭菜单", hidden)
    await p.screenshot(path=str(SHOTS / "smoke-s4-slash.png"))


async def s_qa_trace(p):
    await p.evaluate("() => { try{localStorage.setItem('chatMode','chat')}catch(e){} }")
    await p.fill("#query", "你好")
    await p.click("#send-btn")
    await wait_ready(p, 60_000)
    await p.wait_for_timeout(600)
    st = await p.evaluate("""() => {
        const panel = document.querySelector('#messages .pipeline-steps-panel');
        const rows = [...document.querySelectorAll('#messages .chat-message-row')];
        const last = rows[rows.length-1];
        const ansList = [...document.querySelectorAll('#messages .chat-message.assistant-msg .msg-content')];
        const ans = ansList[ansList.length-1] || null;
        return {panel: !!panel,
                text: panel ? (panel.querySelector('summary')||{}).textContent : null,
                above: panel && ans ? panel.getBoundingClientRect().top <= ans.getBoundingClientRect().top : null,
                answerLen: ans ? (ans.textContent||'').trim().length : 0};
    }""")
    check(
        "s5 快速问答：轨迹面板在回答上方",
        st["panel"] and st["above"] and st["answerLen"] > 0,
        str(st),
    )
    badge = await p.evaluate("""() => {
        const el = document.getElementById('ctx-badge');
        return el ? {hidden: el.hidden, text: (el.textContent||'').trim()} : null;
    }""")
    check(
        "s5b 上下文用量徽章可见",
        bool(badge and not badge["hidden"] and "token" in badge["text"]),
        str(badge),
    )
    await p.screenshot(path=str(SHOTS / "smoke-s5-qa.png"))


async def s_agent_stream(p):
    await p.click("#mode-capsule-btn")
    await p.click('.mode-option[data-mode="agent"]')
    # 动态接管 EventSource：记录文本 token 帧的到达时间
    await p.evaluate("""() => {
        window.__tok = [];
        const Orig = window.EventSource;
        function ES(url, opts) {
            const es = new Orig(url, opts);
            es.addEventListener('message', ev => {
                if (String(ev.data).startsWith('"')) window.__tok.push(performance.now());
            });
            return es;
        }
        ES.prototype = Orig.prototype;
        Object.assign(ES, Orig);
        window.EventSource = ES;
    }""")
    # 唯一后缀避开 Q&A 缓存：缓存命中会在 20ms 内回放完 18 帧，
    # 测不到“真流式”，会误报失败（2026-11-16 实测）。
    await p.fill("#query", f"用一句话介绍目标检测是什么，不要检索（{int(time.time())}）")
    await p.click("#send-btn")
    await wait_ready(p, 180_000)
    await p.wait_for_timeout(600)
    st = await p.evaluate("""() => {
        const tok = window.__tok || [];
        const panel = document.querySelector('#messages .msg-timeline');
        const rows = [...document.querySelectorAll('#messages .chat-message-row')];
        const last = rows[rows.length-1];
        const ansList = [...document.querySelectorAll('#messages .chat-message.assistant-msg .msg-content')];
        const ans = ansList[ansList.length-1] || null;
        return {frames: tok.length, spread: tok.length ? (tok[tok.length-1]-tok[0])/1000 : 0,
                traj: !!panel, trajText: panel ? ((panel.querySelector('.tl-tool')||{}).textContent||'').slice(0,30) : null,
                above: panel && last ? panel.getBoundingClientRect().top <= last.getBoundingClientRect().top : null,
                answerLen: ans ? (ans.textContent||'').trim().length : 0};
    }""")
    check(
        "s6 Agent 真流式+轨迹在上方",
        st["frames"] >= 3 and st["spread"] > 0.05 and st["traj"] and st["above"] and st["answerLen"] > 0,
        str(st),
    )
    await p.screenshot(path=str(SHOTS / "smoke-s6-agent.png"))


async def s_search_page(p):
    await p.goto(f"{BASE_URL}/search", wait_until="domcontentloaded")
    await p.wait_for_timeout(600)
    st = await p.evaluate("""() => ({
        topVenues: document.getElementById('only-top-venues-cb')
            ? document.getElementById('only-top-venues-cb').checked : null,
        hasForm: !!document.querySelector('#search-form, form'),
    })""")
    check("s7 搜索页默认不限顶刊+表单可用", st["topVenues"] is False and st["hasForm"], str(st))
    await p.screenshot(path=str(SHOTS / "smoke-s7-search.png"))


async def s_sources_probe(_p):
    from app.services.search_service import search_papers

    t0 = time.perf_counter()
    res = await search_papers("PCB defect detection deep learning", limit=3, fresh=True)
    elapsed = time.perf_counter() - t0
    statuses = {s["id"]: s["status"] for s in (res.get("source_statuses") or [])}
    structured_ok = any(
        statuses.get(k) == "searched" for k in ("openalex", "crossref")
    )
    papers = len(res.get("papers") or [])
    check(
        "s8 外部结构化源探活",
        structured_ok and papers > 0,
        f"{elapsed:.1f}s papers={papers} statuses={statuses}",
    )


SCENARIOS = [
    ("s1_load", s_load),
    ("s2_sidebar_rail", s_sidebar_rail),
    ("s3_conv_panel", s_conv_panel),
    ("s4_slash_menu", s_slash_menu),
    ("s5_qa_trace", s_qa_trace),
    ("s6_agent_stream", s_agent_stream),
    ("s7_search_page", s_search_page),
    ("s8_sources_probe", s_sources_probe),
]


async def main() -> int:
    SHOTS.mkdir(parents=True, exist_ok=True)
    started = time.perf_counter()
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        page = await (await browser.new_context(viewport={"width": 1440, "height": 900})).new_page()
        page.on("pageerror", lambda e: page.evaluate(
            "(e) => { window.__errs = window.__errs || []; window.__errs.push(String(e).slice(0,120)); }", e
        ))
        await login(page)
        # 统一干净起点：清掉侧栏/对话栏/模式的本地记忆
        await page.evaluate(
            "() => { try { localStorage.removeItem('navCollapsed');"
            " localStorage.setItem('convCollapsed','0');"
            " localStorage.setItem('chatMode','chat'); } catch(e){} }"
        )
        for name, fn in SCENARIOS:
            t0 = time.perf_counter()
            try:
                await fn(page)
            except Exception as exc:  # noqa: BLE001 —— 单场景失败不中断整轮
                check(name, False, f"{type(exc).__name__}: {str(exc)[:100]}")
                with contextlib.suppress(Exception):
                    await page.screenshot(path=str(SHOTS / f"smoke-{name}-error.png"))
            print(f"       ({name} {time.perf_counter()-t0:.1f}s)")
        await browser.close()
    total = len(SCENARIOS)
    print(f"\n===== 冒烟结果：{total - len(FAILS)}/{total} 通过，"
          f"耗时 {time.perf_counter()-started:.0f}s =====")
    if FAILS:
        print("失败场景：", ", ".join(FAILS))
        print("截图目录：/tmp/gui-shots/（smoke-*）")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
