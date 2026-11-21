"""探测各页面滚动状态：内容超出时能否滚到底、底部是否有遮挡。"""
import sys

sys.path.insert(0, "/app")
sys.path.insert(0, "/app/gui-test")
import gui_test_common as common
from playwright.sync_api import sync_playwright

PAGES = ["/documents", "/notes", "/dashboard", "/search", "/settings", "/libraries", "/bookmarks", "/wiki", "/qa-runs/pipeline?kind=agent"]

def probe(page, path):
    page.goto(f"{common.BASE_URL}{path}", wait_until="domcontentloaded")
    page.wait_for_timeout(1200)
    info = page.evaluate("""() => {
        const se = document.scrollingElement;
        const bodyOverflow = getComputedStyle(document.body).overflow;
        const htmlOverflow = getComputedStyle(document.documentElement).overflow;
        const main = document.querySelector('main');
        const mainStyle = main ? {
            overflow: getComputedStyle(main).overflow,
            height: getComputedStyle(main).height,
            scrollH: main.scrollHeight,
            clientH: main.clientHeight,
        } : null;
        const fixedEls = [...document.querySelectorAll('*')]
            .filter(el => {
                const s = getComputedStyle(el);
                return s.position === 'fixed' && s.display !== 'none' && el.offsetHeight > 0;
            })
            .map(el => ({tag: el.tagName, cls: el.className && String(el.className).slice(0,40), h: el.offsetHeight, bottom: getComputedStyle(el).bottom}));
        return {
            path: location.pathname,
            scrollH: se.scrollHeight,
            innerH: window.innerHeight,
            canScroll: se.scrollHeight > se.clientHeight,
            bodyOverflow, htmlOverflow, main: mainStyle,
            fixedCount: fixedEls.length,
            fixedSample: fixedEls.slice(0, 5),
        };
    }""")
    # 尝试滚到底
    page.evaluate("window.scrollTo(0, document.scrollingElement.scrollHeight)")
    page.wait_for_timeout(300)
    at_bottom = page.evaluate("""() => {
        const se = document.scrollingElement;
        return {scrollTop: se.scrollTop, max: se.scrollHeight - se.clientHeight,
                reachedBottom: se.scrollTop >= se.scrollHeight - se.clientHeight - 5};
    }""")
    print(f"\n### {path} -> {info['path']}")
    print(f"  scrollH={info['scrollH']} innerH={info['innerH']} canScroll={info['canScroll']} bodyOverflow={info['bodyOverflow']} htmlOverflow={info['htmlOverflow']}")
    print(f"  main={info['main']}")
    print(f"  fixed={info['fixedCount']} sample={info['fixedSample']}")
    print(f"  scrollToBottom={at_bottom}")

def main():
    common.ensure_user()
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        ctx = browser.new_context(viewport={"width": 1440, "height": 900})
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
