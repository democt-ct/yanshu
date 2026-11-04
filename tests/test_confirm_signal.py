"""确认信号服务测试（PLAN-PPT 批次2）。"""

import asyncio

from app.services.confirm_signal_service import ConfirmSignalService


def test_resolve_before_wait_returns_false():
    svc = ConfirmSignalService()
    assert svc.resolve("req-x", True) is False


def test_wait_resolves_with_allow_and_deny():
    svc = ConfirmSignalService()

    async def main():
        task_allow = asyncio.ensure_future(svc.wait("req-1", timeout_s=2))
        await asyncio.sleep(0.05)
        assert svc.resolve("req-1", True) is True
        assert await task_allow is True

        task_deny = asyncio.ensure_future(svc.wait("req-2", timeout_s=2))
        await asyncio.sleep(0.05)
        svc.resolve("req-2", False)
        assert await task_deny is False

    asyncio.run(main())


def test_wait_timeout_treated_as_deny():
    svc = ConfirmSignalService()

    async def main():
        result = await svc.wait("req-3", timeout_s=0.05)
        assert result is False
        # 超时后再 resolve：等待已结束 → False
        assert svc.resolve("req-3", True) is False

    asyncio.run(main())


def test_repeated_wait_same_key_replaces_event():
    svc = ConfirmSignalService()

    async def main():
        stale = asyncio.ensure_future(svc.wait("req-4", timeout_s=0.2))
        await asyncio.sleep(0.02)
        fresh = asyncio.ensure_future(svc.wait("req-4", timeout_s=2))
        await asyncio.sleep(0.02)
        svc.resolve("req-4", True)
        assert await fresh is True
        await asyncio.wait_for(stale, timeout=2)  # 不抛错即可（旧等待被替换后自然超时）

    asyncio.run(main())
