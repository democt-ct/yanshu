"""探测：打开有工具的历史会话，检查刷新后轨迹/思考的 DOM 状态。"""
import os
import sys

sys.path.insert(0, "/app")
sys.path.insert(0, "/app/gui-test")

import gui_test_common as common
from playwright.sync_api import sync_playwright

CONVS = ["8db0d899-4e8b-49ce-b26b-a59ade3cedee", "5b240d2c-0bd9-4725-be76-1a9716e710bb"]

def main():
    common.ensure_user()
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        ctx = browser.new_context(viewport={"width": 1440, "height": 900})
        ctx.add_init_script(common.CDN_STUBS)
        page = ctx.new_page()
        from app.services.auth_service import create_access_token
        tok = create_access_token(os.environ["T_UID"], os.environ["T_EMAIL"], "user")
        ctx.add_cookies([{"name": "access_token", "value": tok, "url": common.BASE_URL}])
        for cid in CONVS:
            page.goto(f"{common.BASE_URL}/chat?conversation_id={cid}", wait_until="domcontentloaded")
            page.wait_for_timeout(2500)
            info = page.evaluate("""() => {
                const msgs = [...document.querySelectorAll('#messages .chat-message')];
                return {
                    msgCount: msgs.length,
                    timelines: document.querySelectorAll('#messages .msg-timeline').length,
                    timelineRows: document.querySelectorAll('#messages .msg-timeline .tl-tool').length,
                    trajs: document.querySelectorAll('#messages .msg-traj').length,
                    thinkBlocks: document.querySelectorAll('#messages .msg-think, #messages .think-block, #messages [data-think]').length,
                    firstAssistantHTML: (() => {
                        const a = msgs.find(m => m.querySelector('[data-role="assistant"]'));
                        return a ? a.innerHTML.slice(0, 300) : null;
                    })(),
                    traceAttrLens: [...document.querySelectorAll('#messages .history-timeline')].map(el => (el.getAttribute('data-trace-steps')||'').length),
                };
            }""")
            print(f"\n### {cid}")
            for k, v in info.items():
                print(f"   {k}: {v}")
        browser.close()

main()
