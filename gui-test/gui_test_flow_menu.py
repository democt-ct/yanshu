"""工作流/多智能体收进工作模式（F3 桥接）GUI 冒烟：

s1 普通页侧边栏不再显示「工作流」「多智能体」，其余条目健在
s2 /workflows /agents 页面撤入口后仍可直连（运行历史）
s3 快速问答模式斜杠菜单不出现流程条目（精读卡仍在）
s4 切到工作模式后斜杠菜单出现「综述」「文献对比」
s5 /chat/skills 返回 flows 目录
"""

import sys
from pathlib import Path

sys.path.insert(0, "/app")
sys.path.insert(0, str(Path(__file__).resolve().parent))

from gui_test_common import check, run, shot  # noqa: E402


def _has_flow_item(text: str) -> bool:
    """流程条目显示为「命令 · 名称」行；技能标签可能含"综述"字样，按行前缀判。"""
    return any(
        line.startswith("综述 ·") or line.startswith("文献对比 ·")
        for line in text.splitlines()
    )


def case(page, failures: list[str]) -> None:
    # s1 侧边栏撤除
    page.goto(f"{BASE}/documents", wait_until="domcontentloaded")
    page.wait_for_selector(".sidebar", timeout=10000)
    check(failures, page.locator('.sidebar a[href="/workflows"]').count() == 0, "侧边栏仍显示工作流入口")
    check(failures, page.locator('.sidebar a[href="/agents"]').count() == 0, "侧边栏仍显示多智能体入口")
    check(failures, page.locator('.sidebar a[href="/knowledge-graph"]').count() == 1, "侧边栏知识图谱入口丢失（误删相邻条目）")
    shot(page, "flow-s1-sidebar.png")

    # s2 页面直连可达
    for path in ("/workflows", "/agents"):
        resp = page.goto(f"{BASE}{path}", wait_until="domcontentloaded")
        check(failures, resp is not None and resp.status == 200, f"{path} 直连失败（{resp.status if resp else 'no resp'}）")

    # s3 快速问答模式：斜杠菜单无流程条目
    page.goto(f"{BASE}/chat", wait_until="domcontentloaded")
    page.wait_for_selector("#query", timeout=10000)
    page.fill("#query", "/")
    page.wait_for_selector(".slash-menu:not([hidden])", timeout=8000)
    # 目录是首次打开时异步 fetch 的，模式切换条目会先渲染出来：
    # 等"精读"（workflows 类目）真正出现再读，否则读到的是半空菜单
    page.wait_for_function(
        "document.querySelector('.slash-menu') && document.querySelector('.slash-menu').innerText.indexOf('精读') !== -1",
        timeout=8000,
    )
    slash_text_chat = page.locator(".slash-menu").inner_text()
    check(
        failures,
        not _has_flow_item(slash_text_chat),
        f"快速问答模式斜杠菜单出现流程条目（应只在工作模式）· 菜单文本：{slash_text_chat[:200]!r}",
    )
    check(failures, "精读" in slash_text_chat, "斜杠菜单丢失精读卡条目（回归）")
    page.keyboard.press("Escape")

    # s4 切工作模式：斜杠菜单出现流程条目
    page.click("#mode-capsule-btn")
    page.wait_for_selector('#mode-capsule-menu:not([hidden])', timeout=5000)
    page.click('.mode-option[data-mode="agent"]')
    label = page.locator("#mode-capsule-label").inner_text()
    check(failures, "工作模式" in label, f"模式胶囊未切换（当前：{label}）")
    page.fill("#query", "/")
    page.wait_for_selector(".slash-menu:not([hidden])", timeout=8000)
    slash_text_agent = page.locator(".slash-menu").inner_text()
    check(failures, _has_flow_item(slash_text_agent), "工作模式斜杠菜单缺「综述」/「文献对比」流程条目")
    shot(page, "flow-s4-agent-menu.png")

    # 选中流程 → 输入框插入 /综述 前缀
    page.locator(".slash-item", has_text="综述").first.click()
    filled = page.locator("#query").input_value()
    check(failures, filled.startswith("/综述 "), f"选中流程未插入命令前缀（当前：{filled!r}）")

    # s5 /chat/skills 带 flows 目录
    data = page.evaluate("fetch('/chat/skills').then(r => r.json())")
    flows = (data or {}).get("flows") or []
    names = {f.get("name") for f in flows}
    check(failures, {"综述", "文献对比"} <= names, f"/chat/skills flows 目录缺失（当前：{names}）")
    check(failures, all(f.get("kind") == "flow" for f in flows), "flows 条目 kind 不是 flow")


BASE = "http://nginx"

if __name__ == "__main__":
    sys.exit(run(case, "F3 桥接 GUI 冒烟"))
