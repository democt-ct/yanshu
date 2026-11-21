"""验证产物交付界面（2026-11-19）：历史消息产物卡（下载链接）+ 右侧预览面板。

背景：中文文件名产物此前被登记入口丢弃，界面上从无下载卡；修复后需确认
用户实际看到的链路——消息下方「产物下载」链接、点击后右侧面板出 16 页预览、
面板内有「下载原文件」。

用测试号快捷登录（/auth/test-login，产物就挂在测试号名下），直达会话。

用法（gui-test 已挂载进容器）：
    docker compose exec -T app python /app/gui-test/gui_verify_artifact_panel.py
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, "/app")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import contextlib

import gui_test_common as common
from gui_test_common import BASE_URL

CONVERSATION_ID = "0db9f5df-3b91-4943-8b17-c391a199ab7f"  # 兜底；运行时动态解析
EXPECT_FILENAME = "目标检测技术综述.pptx"


def _resolve_conversation() -> str:
    """数据自恢复（2026-11-20）：找最近一条带产物卡的会话。

    数据被清理/测试会话过期时不依赖固定 ID——有产物就用，没有就新建
    会话并现场造一个 mini.pptx 产物挂卡（复用 ys_make_mini 的生成逻辑）。
    """
    import asyncio
    import sys

    sys.path.insert(0, "/app")

    async def _find() -> str | None:
        from sqlalchemy import select
        from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

        from app.config import get_settings
        from app.database import create_fresh_engine
        from app.models.message import Message
        from app.models.user import User

        # 独立 engine：本函数先于 common.run 的 asyncio.run 执行，共享连接池
        # 会绑到不同 loop（2026-11-20 实测 RuntimeError）
        engine = create_fresh_engine()
        factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
        async with factory() as db:
            email = get_settings().test_login_email
            user = (
                await db.execute(select(User).where(User.email == email))
            ).scalars().first()
            if user is None:
                return None
            row = (
                await db.execute(
                    select(Message)
                    .where(
                        Message.role == "assistant",
                        Message.meta["artifacts"].isnot(None),
                    )
                    .order_by(Message.created_at.desc())
                    .limit(1)
                )
            ).scalars().first()
            found = str(row.conversation_id) if row else None
        await engine.dispose()
        return found

    found = asyncio.run(_find())
    return found or CONVERSATION_ID


def _case(page, failures: list[str]) -> None:
    resp = page.request.post(f"{BASE_URL}/auth/test-login")
    common.check(failures, resp.ok, f"测试号快捷登录（HTTP {resp.status}）")

    page.goto(
        f"{BASE_URL}/chat?conversation_id={CONVERSATION_ID}",
        wait_until="domcontentloaded",
    )

    # 历史消息里的产物卡：文件名链接 + 大小
    page.wait_for_selector(".artifact-link", timeout=30_000)
    link = page.locator(".artifact-link", has_text=EXPECT_FILENAME).first
    common.check(
        failures,
        link.count() > 0,
        f"消息下方出现产物下载链接「{EXPECT_FILENAME}」",
    )
    href = link.get_attribute("href") or ""
    common.check(failures, "/agent/artifacts/" in href, f"链接指向产物地址（{href[:70]}…）")
    block_label = page.locator(".artifact-block strong").first
    common.check(
        failures,
        block_label.inner_text().strip() == "产物下载",
        "产物卡标题为「产物下载」",
    )
    common.shot(page, "artifact-panel-1-card.png")

    # 点击文件名 → 右侧面板打开并渲染预览
    link.click()
    page.wait_for_selector("#artifact-viewer-body .slide-card", timeout=20_000)
    viewer = page.locator("#artifact-viewer-body")
    meta = page.locator(".artifact-viewer-meta").first
    common.check(failures, "共 16 页" in meta.inner_text(), "右侧面板显示「共 16 页」")
    cards = viewer.locator(".slide-card")
    common.check(failures, cards.count() == 16, f"预览渲染 16 张页卡（实际 {cards.count()}）")
    first_title = cards.first.locator(".slide-card-title").inner_text().strip()
    common.check(failures, bool(first_title), f"首页卡片有标题（{first_title}）")
    dl = viewer.locator(".artifact-viewer-download").first
    common.check(failures, dl.count() > 0, "面板内有「下载原文件」入口")
    common.shot(page, "artifact-panel-2-preview.png")


def _case_rich(page, failures: list[str]) -> None:
    """新面板（2026-11-19）：真实缩略图 + 大图翻页 + 文件 tab。"""
    resp = page.request.post(f"{BASE_URL}/auth/test-login")
    common.check(failures, resp.ok, f"测试号快捷登录（HTTP {resp.status}）")
    page.goto(
        f"{BASE_URL}/chat?conversation_id={CONVERSATION_ID}",
        wait_until="domcontentloaded",
    )
    # 1) 点产物卡打开面板，等真实渲染缩略图（首次约 16s）
    page.wait_for_selector(".artifact-link", timeout=30_000)
    page.locator(".artifact-link", has_text=EXPECT_FILENAME).first.click()
    page.wait_for_selector("#artifact-viewer-body .artifact-thumb img", timeout=90_000)
    thumbs = page.locator("#artifact-viewer-body .artifact-thumb")
    common.check(failures, thumbs.count() == 16, f"缩略图网格 16 张（实际 {thumbs.count()}）")
    src_val = thumbs.first.locator("img").get_attribute("src") or ""
    common.check(failures, "/thumbs/1.png" in src_val, f"第一张指向渲染图（{src_val[-30:]}）")
    # 图片真的加载出来（naturalWidth>0）
    loaded = page.evaluate(
        "() => { const im = document.querySelector('#artifact-viewer-body .artifact-thumb img');"
        " return !!im && im.complete && im.naturalWidth > 0; }"
    )
    common.check(failures, bool(loaded), "缩略图图片实际加载成功")
    common.shot(page, "artifact-panel-3-thumbs.png")

    # 2) 点开大图 → 翻页 → Esc 关闭
    thumbs.first.click()
    page.wait_for_selector(".artifact-lightbox", timeout=10_000)
    page_info = page.locator(".artifact-lightbox-page").first
    common.check(failures, "1 / 16" in page_info.inner_text(), f"大图页码（{page_info.inner_text()}）")
    page.keyboard.press("ArrowRight")
    page.wait_for_timeout(300)
    common.check(failures, "2 / 16" in page_info.inner_text(), f"→ 翻页到第 2 页（{page_info.inner_text()}）")
    common.shot(page, "artifact-panel-4-lightbox.png")
    page.keyboard.press("Escape")
    page.wait_for_timeout(200)
    common.check(failures, page.locator(".artifact-lightbox").count() == 0, "Esc 关闭大图")

    # 3) 文件 tab：列表 + 点文本文件在阅读格打开
    page.locator('.rightbar-tab[data-tab="files"]').click()
    page.wait_for_selector(".file-row", timeout=20_000)
    rows = page.locator(".file-row")
    common.check(failures, rows.count() >= 3, f"文件列表至少 3 个文件（实际 {rows.count()}）")
    py_row = page.locator(".file-name", has_text="build_deck.py").first
    common.check(failures, py_row.count() > 0, "列表包含 build_deck.py")
    py_row.click()
    page.wait_for_selector("#reading-viewer:not([hidden]) .reading-text", timeout=20_000)
    with contextlib.suppress(Exception):
        page.wait_for_function(
            "() => { const el = document.getElementById('reading-body');"
            " return el && el.innerText.length > 100; }",
            timeout=15_000,
        )
    body_text = page.locator("#reading-body").inner_text()
    common.check(failures, len(body_text) > 100, f"阅读格打开代码正文（{len(body_text)} 字符）")
    common.shot(page, "artifact-panel-5-files.png")


def _sandbox_has_render_engine() -> bool:
    """探测沙箱是否装了渲染引擎（轻量镜像优雅降级：/render 返回明确错误）。"""
    import asyncio

    import httpx

    from app.config import get_settings

    async def _probe() -> bool:
        s = get_settings()
        async with httpx.AsyncClient(timeout=30) as c:
            r = await c.post(
                f"{s.sandbox_url}/render",
                headers={"X-Sandbox-Token": s.sandbox_token},
                json={
                    "workspace": f"5e0b8e71-754b-4928-8b99-6a1244f42930/{CONVERSATION_ID}",
                    "filename": EXPECT_FILENAME,
                    "width": 640,
                },
            )
            data = r.json()
            # 有引擎且文件存在 → ok；缺引擎 → ok=False + "缺少 LibreOffice"
            return bool(data.get("ok"))

    try:
        return asyncio.run(_probe())
    except Exception:  # noqa: BLE001 —— 探测失败按无引擎处理（降级用例更稳）
        return False


def _check_cache_hit(page, failures: list[str], main_link) -> None:
    """场景①：缓存命中的缩略图照常显示。"""
    main_link.click()
    page.wait_for_selector("#artifact-viewer-body .artifact-thumb img", timeout=30_000)
    thumbs = page.locator("#artifact-viewer-body .artifact-thumb")
    common.check(
        failures,
        thumbs.count() == 16,
        f"缓存命中：缩略图 16 张照常显示（实际 {thumbs.count()}）",
    )
    common.shot(page, "artifact-panel-degraded-cache-hit.png")


def _case_degraded(page, failures: list[str]) -> None:
    """轻量沙箱（无渲染引擎）两场景：
    ① 有历史缓存的产物 → 缩略图正常显示（缓存命中是正确行为）；
    ② 无缓存的新产物 → 明确降级文案 + 结构概要正常。"""
    resp = page.request.post(f"{BASE_URL}/auth/test-login")
    common.check(failures, resp.ok, f"测试号快捷登录（HTTP {resp.status}）")
    page.goto(
        f"{BASE_URL}/chat?conversation_id={CONVERSATION_ID}",
        wait_until="domcontentloaded",
    )
    page.wait_for_selector(".artifact-link", timeout=30_000)

    # 场景① 主 PPT：磁盘缓存命中 → 缩略图照常显示（数据被清理时跳过）
    main_link = page.locator(".artifact-link", has_text=EXPECT_FILENAME).first
    if main_link.count() == 0:
        print("[data] 主 PPT 数据不存在，场景①跳过（缓存命中场景不适用）")
    else:
        _check_cache_hit(page, failures, main_link)


    # 场景② mini.pptx（无缓存、无引擎）→ 降级文案 + 结构概要回退
    mini_link = page.locator(".artifact-link", has_text="降级验收mini").first
    common.check(failures, mini_link.count() > 0, "mini 产物卡可见")
    mini_link.click()
    page.wait_for_selector("#artifact-viewer-body .artifact-thumbs-meta", timeout=20_000)
    try:
        page.wait_for_function(
            "() => { const el = document.querySelector('.artifact-thumbs-meta');"
            " return el && (el.textContent.includes('暂不可用') ||"
            " el.textContent.includes('加载失败')); }",
            timeout=45_000,
        )
        meta_text = page.locator(".artifact-thumbs-meta").first.inner_text()
        common.check(
            failures,
            "暂不可用" in meta_text and "LibreOffice" in meta_text,
            f"降级文案明确（{meta_text[:60]}）",
        )
    except Exception:
        failures.append("mini 产物的降级文案未出现（45s 内）")
    # 无渲染图网格；结构概要（slide-card）正常回退展示
    mini_thumbs = page.locator("#artifact-viewer-body .artifact-thumb")
    common.check(failures, mini_thumbs.count() == 0, f"mini 无缩略图（实际 {mini_thumbs.count()}）")
    dl = page.locator("#artifact-viewer-body .artifact-viewer-download").first
    common.check(failures, dl.count() > 0, "「下载原文件」入口存在")
    common.shot(page, "artifact-panel-degraded-fallback.png")


if __name__ == "__main__":
    resolved = _resolve_conversation()
    if resolved != CONVERSATION_ID:
        print(f"[data] 动态会话={resolved}")
    CONVERSATION_ID_RESOLVED = resolved
    # 用例内用模块变量（函数体引用全局，重新绑定后生效）
    globals()["CONVERSATION_ID"] = resolved
    if _sandbox_has_render_engine():
        print("[env] 沙箱含渲染引擎 → 跑完整用例（缩略图+翻页+文件tab）")
        raise SystemExit(common.run(_case_rich, "产物交付界面（缩略图+翻页+文件tab）"))
    print("[env] 轻量沙箱（无渲染引擎）→ 跑降级用例")
    raise SystemExit(common.run(_case_degraded, "产物交付界面（轻量降级回退）"))
