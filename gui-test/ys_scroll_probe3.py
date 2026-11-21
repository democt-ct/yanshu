"""探测3：移动端视口（375x667）各页面底部可达性 + 输入区遮挡。"""
import sys

sys.path.insert(0, "/app")
sys.path.insert(0, "/app/gui-test")
import gui_test_common as common
from playwright.sync_api import sync_playwright

PAGES = ["/chat", "/documents", "/notes", "/dashboard", "/settings", "/search"]

def probe(page, path):
    page.goto(f"{common.BASE_URL}{path}", wait_until="domcontentloaded")
    page.wait_for_timeout(1500)
    info = page.evaluate("""() => {
        const se = document.scrollingElement;
        const vh = window.innerHeight;
        // 最后内容元素是否可见
        const all = [...document.querySelectorAll('main *, footer')].filter(el => el.offsetHeight > 0);
        const last = all[all.length - 1];
        const lastRect = last ? last.getBoundingClientRect() : null;
        return {
            scrollH: se.scrollHeight, vh,
            canScroll: se.scrollHeight > se.clientHeight,
            bodyH: document.body.scrollHeight,
            lastEl: last ? {tag: last.tagName, cls: String(last.className||'').slice(0, 40),
                            bottom: lasLastRect()} : null,
        };
        function lasLastRect() { return null; }
    }""")
    # 滚到底看 footer
    page.evaluate("document.scrollingElement.scrollTop = 1e9")
    page.wait_for_timeout(500)
    foot = page.evaluate("""() => {
        const f = document.querySelector('footer');
        if (!f) return {exists: false};
        const r = f.getBoundingClientRect();
        return {exists: true, top: r.top, bottom: r.bottom, vh: window.innerHeight,
                fullyVisible: r.top >= 0 && r.bottom <= window.innerHeight + 2};
    }""")
    print(f"\n### {path}  scrollH={info['scrollH']} vh={info['vh']} canScroll={info['canScroll']}")
    print(f"   footer={foot}")

def main():
    common.ensure_user()
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        ctx = browser.new_context(viewport={"width": 375, "height": 667}, is_mobile=True)
        ctx.add_init_script(common.CDN_STUBS)
        page = ctx.new_page()
        common.login(page)
        for path in PAGES:
            try:
                probe(page, path)
            except Exception as e:
                print(f"### {path} ERROR: {e}")
        browser.close()

main()
