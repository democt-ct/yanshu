"""GUI 回归：① 智能体消息刷新后仍能正常回看（旧样式兜底）；② 快速问答不受时间线改动影响。"""

from __future__ import annotations

import sys

sys.path.insert(0, "/app")
sys.path.insert(0, "/app/gui-test")

from gui_test_common import BASE_URL, EMAIL, check, run, shot  # noqa: E402


def latest_agent_conversation() -> str:
    """找测试账号最近一次智能体回答所在的会话（/chat 不带 id 时是空页）。"""
    import asyncio

    from sqlalchemy import select

    from app.database import AsyncSessionLocal
    from app.models.conversation import Conversation
    from app.models.message import Message
    from app.models.user import User

    async def _get() -> str:
        async with AsyncSessionLocal() as db:
            user = (
                await db.execute(select(User).where(User.email == EMAIL))
            ).scalar_one()
            row = await db.execute(
                select(Message.conversation_id)
                .join(Conversation, Conversation.id == Message.conversation_id)
                .where(Conversation.user_id == user.id)
                .where(Message.role == "assistant")
                .where(Message.meta["mode"].astext == "agent")
                .order_by(Message.created_at.desc())
                .limit(1)
            )
            conv_id = str(row.scalar_one())
        # 释放连接池，避免后续 asyncio.run（ensure_user）复用旧事件循环
        from app.database import engine

        await engine.dispose()
        return conv_id

    return asyncio.run(_get())


def case(page, failures) -> None:
    # ① 打开上一轮智能体回答的会话：历史回看仍走「轨迹 + 答案」旧样式
    conversation_id = CONVERSATION_ID
    page.goto(
        f"{BASE_URL}/chat?conversation_id={conversation_id}",
        wait_until="domcontentloaded",
    )
    page.wait_for_selector("#messages", state="attached", timeout=20000)
    page.wait_for_timeout(1200)
    check(
        failures,
        page.locator(".msg-traj, .pipeline-steps-panel").count() >= 1,
        "历史智能体消息缺少轨迹折叠块（回看样式异常）",
    )
    shot(page, "regress_history.png")

    # ② 快速问答：仍然是「气泡 + 步骤行」的旧结构，不应出现时间线
    page.click("#mode-capsule-btn")
    page.click('.mode-option[data-mode="chat"]')
    page.fill("#query", "1+1 等于几？只回答数字。")
    page.click("#send-btn")
    page.wait_for_function(
        """() => {
            const btn = document.querySelector('#send-btn');
            const contents = document.querySelectorAll('#messages .msg-bubble .msg-content');
            const last = contents[contents.length - 1];
            return btn.textContent.trim() === '↑' && last && last.textContent.trim().length > 0;
        }""",
        timeout=180000,
    )
    check(
        failures,
        page.locator("#messages .msg-timeline").count() == 0,
        "快速问答错误地走了时间线渲染",
    )
    last_text = page.locator("#messages .msg-bubble .msg-content").last.inner_text().strip()
    check(failures, len(last_text) > 0, "快速问答没有渲染出回答正文")
    shot(page, "regress_chat_mode.png")


if __name__ == "__main__":
    # Playwright 同步 API 自带事件循环，DB 查询必须在 run() 之前完成
    CONVERSATION_ID = latest_agent_conversation()
    raise SystemExit(run(case, "时间线回归（历史回看 + 快速问答）"))
