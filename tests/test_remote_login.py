"""远程登录会话测试（批次 6a-1）：截图取证、输入转发、超时与允许列表。"""

import pytest

from app.services.remote_login_service import RemoteLoginManager, RemoteLoginSession


def test_manager_allowlist():
    m = RemoteLoginManager()
    assert m.allowed("https://www.x-mol.com/") is True
    assert m.allowed("https://x-mol.com/paper/1") is True
    assert m.allowed("https://evil.example.com/") is False
    assert m.allowed("ftp://www.x-mol.com/") is False


@pytest.mark.asyncio
async def test_session_screenshot_and_inputs():
    session = RemoteLoginSession(
        user_id=None,
        url="data:text/html,<input id=q><script>document.title='t'</script>",
    )
    await session.start()
    try:
        frame = await session.frame()
        assert frame and frame[:2] == b"\xff\xd8"  # JPEG magic
        await session.dispatch({"type": "click", "x": 10, "y": 10})
        await session.dispatch({"type": "type", "text": "hello"})
        await session.dispatch({"type": "press", "key": "Enter"})
        await session.dispatch({"type": "down", "x": 20, "y": 20})
        await session.dispatch({"type": "move", "x": 60, "y": 20})
        await session.dispatch({"type": "up", "x": 60, "y": 20})
        # 越界坐标被钳制，不抛异常
        await session.dispatch({"type": "click", "x": 99999, "y": -5})
        assert session.expired() is False
    finally:
        await session.close()
    assert session.expired() is True
    assert await session.frame() is None


@pytest.mark.asyncio
async def test_manager_single_session_per_user():
    m = RemoteLoginManager()
    from uuid import uuid4

    user = uuid4()
    s1 = await m.create(user, "data:text/html,<b>1</b>")
    s2 = await m.create(user, "data:text/html,<b>2</b>")
    try:
        assert m.get(s1.id, user) is None  # 旧会话被关闭
        assert m.get(s2.id, user) is not None
        assert m.get(s2.id, uuid4()) is None  # 他人不可见
    finally:
        await m.close_user(user)
