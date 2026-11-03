"""GUI 黑盒测试公共设施：登录、CDN 打桩、截图。

容器内 DNS 不通 CDN（jsdelivr），chat.js 依赖的 marked/DOMPurify/hljs/KaTeX
必须在页面脚本执行前打桩，否则历史消息渲染会抛 ReferenceError。
用法：docker compose cp 进容器后 `python /tmp/gui_test_xxx.py` 运行。
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

BASE_URL = "http://nginx"
SCREENSHOT_DIR = Path("/tmp/gui-shots")
EMAIL = "gui_tester@example.com"
PASSWORD = "guitest123"

# CDN 打桩：marked 渲染纯文本、DOMPurify 放行、hljs/KaTeX 空实现
CDN_STUBS = """
window.marked = window.marked || { parse: function (t) { return '<p>' + t + '</p>'; } };
window.DOMPurify = window.DOMPurify || { sanitize: function (h) { return h; } };
window.hljs = window.hljs || {
    highlightElement: function () {},
    highlight: function (code) { return { value: code }; }
};
window.renderMathInElement = window.renderMathInElement || function () {};
"""


def ensure_user() -> None:
    """创建 GUI 测试专用账号（存在即跳过）。"""
    import asyncio

    from app.services.auth_service import get_user_by_email, pwd_context
    from app.database import AsyncSessionLocal
    from app.models.user import User

    async def _create() -> None:
        async with AsyncSessionLocal() as db:
            user = await get_user_by_email(db, EMAIL)
            if user:
                return
            db.add(
                User(
                    email=EMAIL,
                    username="GUI测试员",
                    hashed_password=pwd_context.hash(PASSWORD),
                    role="student",
                    research_direction="object_detection",
                )
            )
            await db.commit()

    asyncio.run(_create())


def get_captcha() -> tuple[str, str]:
    """直接调服务层生成验证码，返回 (captcha_id, 答案)。"""
    from app.services.captcha_service import _get_redis, generate_captcha

    captcha_id, _svg = generate_captcha()
    code = _get_redis().get(f"captcha:{captcha_id}")
    if not code:
        raise RuntimeError("验证码答案读取失败（Redis 不可用？）")
    return captcha_id, str(code)


def login(page) -> None:
    """带验证码的真实登录流程。"""
    captcha_id, code = get_captcha()
    page.goto(f"{BASE_URL}/auth/login", wait_until="domcontentloaded")
    page.fill("#email", EMAIL)
    page.fill("#password", PASSWORD)
    # 覆盖页面自带的验证码 ID，用我们已知答案的那张（hidden 输入不能用 fill）
    page.locator("#captcha_id").evaluate("(el, v) => { el.value = v; }", captcha_id)
    page.fill("#captcha_text", code)
    page.click("button[type=submit]")
    page.wait_for_url(lambda url: "/auth/login" not in url, timeout=15000)


def run(fn, label: str) -> int:
    """标准入口：建用户 → 起 Chromium → 执行用例 → 汇总。"""
    ensure_user()
    SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
    failures: list[str] = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(viewport={"width": 1440, "height": 900})
        context.add_init_script(CDN_STUBS)
        page = context.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda exc: errors.append(f"pageerror: {exc}"))
        page.on(
            "console",
            lambda msg: errors.append(f"console.{msg.type}: {msg.text}")
            if msg.type == "error" and "ERR_NAME_NOT_RESOLVED" not in msg.text
            else None,
        )
        try:
            login(page)
            print(f"[ok] 登录成功 {EMAIL}")
            fn(page, failures)
        except Exception as exc:  # noqa: BLE001
            failures.append(f"用例异常: {type(exc).__name__}: {exc}")
        finally:
            browser.close()
    if errors:
        print("── 页面错误 ──")
        for line in errors[:10]:
            print(" ", line)
    print(f"══ {label} ══")
    if failures:
        for line in failures:
            print("FAIL:", line)
        return 1
    print("ALL PASS")
    return 0


def check(failures: list[str], cond: bool, message: str) -> None:
    if not cond:
        failures.append(message)


def shot(page, name: str) -> str:
    path = str(SCREENSHOT_DIR / name)
    page.screenshot(path=path, full_page=False)
    return path
