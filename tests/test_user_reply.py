"""用户回复服务测试（回路批次4）。"""

import asyncio

from app.services.user_reply_service import UserReplyService


def test_resolve_before_wait_returns_false():
    svc = UserReplyService()
    assert svc.resolve("k1", "选项A") is False


def test_wait_returns_choice():
    svc = UserReplyService()

    async def main():
        task = asyncio.ensure_future(svc.wait("k1", timeout_s=2))
        await asyncio.sleep(0.05)
        svc.resolve("k1", "小目标检测")
        assert await task == "小目标检测"

    asyncio.run(main())


def test_wait_timeout_returns_none():
    svc = UserReplyService()

    async def main():
        assert await svc.wait("k2", timeout_s=0.05) is None
        assert svc.resolve("k2", "迟到的选择") is False

    asyncio.run(main())
