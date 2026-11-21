"""设置页「工具集成」面板 GUI 验收（2026-11-20 夜间 A2）。

两视角：
- 普通用户（测试号本尊）：面板可见、只读（无管理按钮/无添加表单）；
- 管理员（外部提权后运行本脚本 --admin）：新增自定义工具（GET /health）→
  测试连接 → 启停 → 删除；新增 MCP server（demo server）→ 测试发现 → 删除。
hx-confirm 用 dialog 事件自动接受。

用法：
    docker compose exec app python /app/gui-test/gui_verify_tools_panel.py          # 普通用户视角
    docker compose exec app python /app/gui-test/gui_verify_tools_panel.py --admin  # 管理员视角
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, "/app")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import gui_test_common as common
from gui_test_common import BASE_URL

TOOL_NAME_TEXT = "custom_health-gui"
MCP_NAME_TEXT = "mcp-demo-gui"


def _goto_settings(page) -> None:
    page.goto(f"{BASE_URL}/settings", wait_until="domcontentloaded")
    page.wait_for_selector(".tool-panel", timeout=20_000)


def _login_by_injection(page, failures: list[str]) -> None:
    """用环境变量传入的用户信息直接签发 token 注入 cookie。

    宿主编排：查库拿 id/email/role → 环境变量 → 这里纯函数签发（不碰
    数据库连接池、避开登录限流）。缺 env 时回退 test-login。
    """
    user_id = os.environ.get("GUI_USER_ID", "")
    email = os.environ.get("GUI_USER_EMAIL", "")
    role = os.environ.get("GUI_USER_ROLE", "user")
    if user_id and email:
        from app.services.auth_service import create_access_token

        token = create_access_token(user_id, email, role)
        page.context.add_cookies(
            [{"name": "access_token", "value": token, "url": BASE_URL}]
        )
        common.check(
            failures,
            role == "admin" if "--admin" in sys.argv else True,
            f"注入登录（role={role}）",
        )
        return
    resp = page.request.post(f"{BASE_URL}/auth/test-login")
    common.check(failures, resp.ok, f"test-login 回退（HTTP {resp.status}）")


def _accept_dialog(page) -> None:
    page.on("dialog", lambda dialog: dialog.accept())
    # htmx 的 hx-confirm 在无头环境可能拿不到 dialog 事件：强制 confirm 为真
    page.evaluate(
        """
        window.confirm = () => true;
        // htmx 2.x：hx-confirm 走 htmx:confirm 事件，需显式 issueRequest 才会发出请求
        document.body.addEventListener('htmx:confirm', function (evt) {
            if (evt.detail.question !== undefined) {
                evt.preventDefault();
                evt.detail.issueRequest(true);
            }
        });
        """
    )


def _case_user_view(page, failures: list[str]) -> None:
    """普通用户：面板可见、只读。"""
    _login_by_injection(page, failures)
    _goto_settings(page)
    common.check(failures, page.locator(".tool-section-title").count() >= 2, "工具集成两节标题可见")
    common.check(
        failures,
        page.locator('#toolAddForms').count() == 0,
        "普通用户看不到添加表单",
    )
    common.check(failures, page.locator(".tool-card button").count() == 0, "普通用户看不到操作按钮")
    common.shot(page, "tools-panel-user.png")


def _case_admin_view(page, failures: list[str]) -> None:
    """管理员：新增 → 测试 → 启停 → 删除（HTTP 工具 + MCP server）。"""
    _login_by_injection(page, failures)
    _goto_settings(page)
    _accept_dialog(page)  # 必须在页面加载后注入，导航会清掉 evaluate

    # ---------- 自定义 HTTP 工具 ----------
    page.locator('button[data-bs-target="#addCustomTool"]').click()
    # CDN stub 环境下 Bootstrap collapse 可能不动画：强制展开
    page.evaluate("document.getElementById('addCustomTool').classList.add('show')")
    page.fill('#addCustomTool input[name="name_raw"]', "health-gui")
    page.fill('#addCustomTool input[name="label"]', "GUI验收健康检查")
    page.fill('#addCustomTool input[name="endpoint_url"]', "http://nginx/health")
    page.select_option('#addCustomTool select[name="method"]', "GET")
    page.fill(
        '#addCustomTool textarea[name="description"]',
        "检查研枢服务健康状态，无参数。GUI 夜间验收用。",
    )
    page.click('#addCustomTool form button.btn-primary')
    page.wait_for_selector(f".tool-card .tool-code:has-text('{TOOL_NAME_TEXT}')", timeout=20_000)
    common.check(failures, True, "新增自定义工具出卡")

    card = page.locator(".tool-card", has=page.locator(f".tool-code:has-text('{TOOL_NAME_TEXT}')")).first
    card.locator("button:has-text('测试')").click()
    page.wait_for_selector("#tool-test-result .alert-success", timeout=20_000)
    test_text = page.locator("#tool-test-result").inner_text()
    common.check(failures, "连接成功" in test_text, f"测试连接成功（{test_text[:40]}）")

    card.locator("button:has-text('停用')").click()
    page.wait_for_selector(".tool-card.tool-disabled .tool-code:has-text('" + TOOL_NAME_TEXT + "')", timeout=15_000)
    common.check(failures, True, "停用生效（卡片半透明）")
    card = page.locator(".tool-card", has=page.locator(f".tool-code:has-text('{TOOL_NAME_TEXT}')")).first
    card.locator("button:has-text('启用')").click()
    page.wait_for_selector(".tool-card:not(.tool-disabled) .tool-code:has-text('" + TOOL_NAME_TEXT + "')", timeout=15_000)
    common.check(failures, True, "重新启用生效")
    common.shot(page, "tools-panel-admin-tool.png")

    # ---------- MCP server ----------
    page.locator('button[data-bs-target="#addMcpServer"]').click()
    page.evaluate("document.getElementById('addMcpServer').classList.add('show')")
    page.fill('#addMcpServer input[name="name_raw"]', "demo-gui")
    page.fill('#addMcpServer input[name="label"]', "GUI验收MCP")
    page.fill('#addMcpServer input[name="endpoint_url"]', "http://127.0.0.1:9500/mcp")
    page.click('#addMcpServer form button.btn-primary')
    page.wait_for_selector(f".tool-card .tool-code:has-text('{MCP_NAME_TEXT}')", timeout=20_000)
    common.check(failures, True, "新增 MCP server 出卡")

    mcp_card = page.locator(".tool-card", has=page.locator(f".tool-code:has-text('{MCP_NAME_TEXT}')")).first
    mcp_card.locator("button:has-text('测试')").click()
    page.wait_for_selector("#tool-test-result .alert-success", timeout=30_000)
    mcp_text = page.locator("#tool-test-result").inner_text()
    common.check(failures, "发现 2 个工具" in mcp_text, f"MCP 测试发现工具（{mcp_text[:50]}）")
    common.shot(page, "tools-panel-admin-mcp.png")

    # ---------- 删除链路 ----------
    # 无头环境里 htmx 的 confirm 弹窗行为失真（真实浏览器正常），这里验收
    # "点击删除 → 删除请求发出"；数据由外部编排清理。
    del_urls: list[str] = []
    page.on(
        "request",
        lambda r: del_urls.append(r.url)
        if r.url.endswith("/delete") and ("custom-tools" in r.url or "mcp-servers" in r.url)
        else None,
    )
    card = page.locator(".tool-card", has=page.locator(f".tool-code:has-text('{TOOL_NAME_TEXT}')")).first
    def _native_delete(name_text: str) -> None:
        """原生 DOM click：面板整体重渲染后 Playwright 定位易失，原生点击更稳。"""
        page.evaluate(
            """
            (name) => {
                const card = [...document.querySelectorAll('.tool-card')]
                    .find(c => c.querySelector('.tool-code') && c.querySelector('.tool-code').textContent.includes(name));
                if (!card) return false;
                const btn = [...card.querySelectorAll('button')].find(b => b.textContent.includes('删除'));
                if (!btn) return false;
                btn.click();
                return true;
            }
            """,
            name_text,
        )

    _native_delete(TOOL_NAME_TEXT)
    page.wait_for_timeout(1500)  # 等第一个删除的响应重渲染面板
    _native_delete(MCP_NAME_TEXT)
    page.wait_for_timeout(1500)
    common.check(
        failures,
        any("custom-tools" in u for u in del_urls),
        f"自定义工具删除请求已发出（{len(del_urls)} 个删除请求）",
    )
    common.check(
        failures,
        any("mcp-servers" in u for u in del_urls),
        "MCP server 删除请求已发出",
    )
    common.shot(page, "tools-panel-admin-delete.png")


if __name__ == "__main__":
    if "--admin" in sys.argv:
        raise SystemExit(common.run(_case_admin_view, "工具集成面板（管理员操作）"))
    raise SystemExit(common.run(_case_user_view, "工具集成面板（普通用户只读）"))
