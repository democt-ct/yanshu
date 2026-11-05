"""远程登录会话测试（批次 6a-1/6a-2）：截图取证、输入转发、登录检测与允许列表。"""

import pytest

from app.services.remote_login_service import (
    RemoteLoginManager,
    RemoteLoginSession,
    _is_auth_cookie,
    _looks_like_login_url,
    evaluate_login_state,
)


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
        await session.dispatch({"type": "wheel", "dx": 0, "dy": 120})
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


def test_login_url_and_cookie_helpers():
    assert _looks_like_login_url("https://www.x-mol.com/user/login") is True
    assert _looks_like_login_url("https://www.x-mol.com/paper/1") is False
    assert _is_auth_cookie("JSESSIONID") is True
    assert _is_auth_cookie("xmol_token") is True
    assert _is_auth_cookie("_ga") is False
    assert _is_auth_cookie("HM_lvt_123") is False


def test_evaluate_login_state_new_auth_cookie():
    out = evaluate_login_state(
        url="https://www.x-mol.com/",
        cookies=[{"name": "JSESSIONID", "value": "abc123456"}],
        baseline={},
        saw_login_page=False,
        on_login_page=False,
    )
    assert out["logged_in"] is True
    assert out["reason"] == "cookie"


def test_evaluate_login_state_ignores_analytics_cookie():
    out = evaluate_login_state(
        url="https://www.x-mol.com/",
        cookies=[{"name": "_ga", "value": "GA1.2.3"}],
        baseline={},
        saw_login_page=False,
        on_login_page=False,
    )
    assert out["logged_in"] is False


def test_evaluate_login_state_left_login_with_changed_cookie():
    out = evaluate_login_state(
        url="https://www.x-mol.com/",
        cookies=[{"name": "JSESSIONID", "value": "new-value"}],
        baseline={"JSESSIONID": "old-value"},
        saw_login_page=True,
        on_login_page=False,
    )
    assert out["logged_in"] is True
    assert out["reason"] == "left_login"


def test_evaluate_login_state_no_change_is_not_login():
    # 用户只是看了一眼登录页又返回，cookie 没变化 → 不判登录
    out = evaluate_login_state(
        url="https://www.x-mol.com/",
        cookies=[{"name": "JSESSIONID", "value": "same"}],
        baseline={"JSESSIONID": "same"},
        saw_login_page=True,
        on_login_page=False,
    )
    assert out["logged_in"] is False

    # 仍停在登录页 → 不判登录，但记住到过登录页
    out2 = evaluate_login_state(
        url="https://www.x-mol.com/user/login",
        cookies=[],
        baseline={},
        saw_login_page=False,
        on_login_page=True,
    )
    assert out2["logged_in"] is False
    assert out2["saw_login_page"] is True


@pytest.mark.asyncio
async def test_session_detects_login_and_exports_storage_state():
    session = RemoteLoginSession(user_id=None, url="data:text/html,<p>hi</p>")
    await session.start()
    try:
        await session._context.add_cookies(
            [
                {
                    "name": "JSESSIONID",
                    "value": "abc123456",
                    "url": "https://www.x-mol.com/",
                }
            ]
        )
        state = await session.login_state()
        assert state["logged_in"] is True
        assert state["reason"] == "cookie"

        exported = await session.storage_state()
        assert exported is not None
        assert any(c["name"] == "JSESSIONID" for c in exported["cookies"])
    finally:
        await session.close()
