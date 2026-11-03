"""夜班 2 验收：CDN 资产本地化——不打桩的真实加载测试。

与既有 GUI 测试的关键区别：不注入 marked/DOMPurify/hljs/KaTeX 打桩，
让页面真正加载 /static/vendor/ 下的本地资产。断言：
- 全局库全部就位（marked/DOMPurify/hljs/katex/renderMathInElement/htmx/Alpine）
- 控制台无资源加载错误（ERR_NAME_NOT_RESOLVED 等）
- 聊天页正常渲染（含公式渲染管线可用）
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from gui_test_common import BASE_URL, check, login, run, shot  # noqa: E402
from playwright.sync_api import sync_playwright  # noqa: E402


def case_nostub(page, failures: list[str]) -> None:
    page.goto(f"{BASE_URL}/chat", wait_until="domcontentloaded")
    page.wait_for_selector("#mode-capsule", timeout=15000)

    libs = page.evaluate(
        """() => ({
            marked: typeof window.marked === 'object' || typeof window.marked === 'function',
            DOMPurify: typeof window.DOMPurify === 'object' || typeof window.DOMPurify === 'function',
            hljs: typeof window.hljs === 'object',
            katex: typeof window.katex === 'object',
            renderMathInElement: typeof window.renderMathInElement === 'function',
            htmx: typeof window.htmx === 'object',
            Alpine: typeof window.Alpine === 'object',
            bootstrap: typeof window.bootstrap === 'object',
        })"""
    )
    missing = [k for k, ok in libs.items() if not ok]
    check(failures, not missing, f"本地资产未就位: {missing}")
    shot(page, "n2_vendor_chat.png")

    # 用真实 marked 渲染一段 Markdown（含公式占位还原路径）
    html = page.evaluate(
        """() => {
            const md = '# 标题\\n\\n**加粗** 与 $E=mc^2$';
            return window.DOMPurify.sanitize(window.marked.parse(md)).slice(0, 120);
        }"""
    )
    check(failures, "<strong>" in html and "<h1>" in html, f"marked+DOMPurify 渲染异常: {html!r}")
    shot(page, "n2_render_ok.png")


if __name__ == "__main__":
    failures: list[str] = []
    from gui_test_common import ensure_user

    ensure_user()
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        # 关键：不 add_init_script 打桩
        context = browser.new_context(viewport={"width": 1440, "height": 900})
        page = context.new_page()
        console_errors: list[str] = []
        page.on(
            "console",
            lambda msg: console_errors.append(msg.text) if msg.type == "error" else None,
        )
        page.on("pageerror", lambda exc: console_errors.append(f"pageerror: {exc}"))
        try:
            login(page)
            case_nostub(page, failures)
        except Exception as exc:  # noqa: BLE001
            failures.append(f"用例异常: {type(exc).__name__}: {exc}")
        finally:
            browser.close()
    net_errors = [e for e in console_errors if "ERR_" in e or "net::" in e]
    print("console_errors:", console_errors[:6])
    check(failures, not net_errors, f"仍有资源加载失败: {net_errors[:3]}")
    print("══ 夜班2：CDN 本地化（无桩真加载）══")
    if failures:
        for line in failures:
            print("FAIL:", line)
        sys.exit(1)
    print("ALL PASS")
