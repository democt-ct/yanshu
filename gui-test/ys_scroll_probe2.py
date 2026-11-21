"""探测2：找出内容溢出但无法滚动的容器（被裁/溢出），并复核 qa-runs 页滚动。"""
import sys

sys.path.insert(0, "/app")
sys.path.insert(0, "/app/gui-test")
import gui_test_common as common
from playwright.sync_api import sync_playwright

PAGES = ["/documents", "/notes", "/notes/cards", "/dashboard", "/settings", "/libraries", "/qa-runs/pipeline?kind=agent", "/chat"]

SCAN = """() => {
    const bad = [];
    for (const el of document.querySelectorAll('div,section,aside,main,ul,ol,table')) {
        const s = getComputedStyle(el);
        if (s.display === 'none' || s.visibility === 'hidden') continue;
        const overflowY = s.overflowY;
        const diff = el.scrollHeight - el.clientHeight;
        if (diff > 60 && el.clientHeight > 120) {
            // 溢出且自身不滚（visible/hidden）——内容会被裁掉或溢出父级
            if (overflowY === 'hidden' || overflowY === 'visible') {
                bad.push({
                    tag: el.tagName, cls: String(el.className||'').slice(0,60),
                    id: el.id, diff, clientH: el.clientHeight, overflowY,
                    parentScrollable: (() => {
                        let p = el.parentElement;
                        while (p && p !== document.body) {
                            const ps = getComputedStyle(p);
                            if (['auto','scroll'].includes(ps.overflowY)) return true;
                            p = p.parentElement;
                        }
                        return false;
                    })(),
                });
            }
        }
    }
    // 去重（同类路径只留第一个）
    const seen = new Set();
    return bad.filter(b => {
        const k = b.tag + '|' + b.cls + '|' + b.id;
        if (seen.has(k)) return false; seen.add(k); return true;
    }).slice(0, 12);
}"""

def probe(page, path):
    page.goto(f"{common.BASE_URL}{path}", wait_until="domcontentloaded")
    page.wait_for_timeout(1500)
    bad = page.evaluate(SCAN)
    se = page.evaluate("() => ({h: document.scrollingElement.scrollHeight, c: document.scrollingElement.clientHeight})")
    page.evaluate("document.scrollingElement.scrollTop = document.scrollingElement.scrollHeight")
    page.wait_for_timeout(800)
    after = page.evaluate("() => { const se=document.scrollingElement; return {top: se.scrollTop, max: se.scrollHeight-se.clientHeight}; }")
    print(f"\n### {path}  scrollH={se['h']} clientH={se['c']}  afterScroll={after}")
    if not bad:
        print("   no clipped-scroll containers")
    for b in bad:
        print(f"   LEAK {b['tag']}.{b['cls']}#{b['id']} diff={b['diff']} clientH={b['clientH']} overflowY={b['overflowY']} parentScrollable={b['parentScrollable']}")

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
