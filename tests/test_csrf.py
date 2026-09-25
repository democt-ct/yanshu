"""CSRF 同源校验中间件测试。"""


def _client():
    from fastapi.testclient import TestClient

    from app.main import app

    return TestClient(app)


def test_post_with_cross_origin_rejected():
    """跨源写请求（Origin 与 Host 不一致）应被 403 拒绝。"""
    client = _client()
    response = client.post(
        "/auth/login",
        data={"email": "a@b.c", "password": "x"},
        headers={"Origin": "https://evil.example.com"},
    )
    assert response.status_code == 403
    assert "跨站请求被拒绝" in response.text


def test_post_without_origin_passes_middleware():
    """非浏览器客户端（无 Origin）不被 CSRF 中间件拦截（由认证层保护）。"""
    client = _client()
    response = client.post(
        "/auth/login",
        data={"email": "a@b.c", "password": "x"},
    )
    # 未触发 CSRF 403：进入业务层后因验证码缺失返回 200 错误提示
    assert response.status_code == 200
    assert "跨站请求被拒绝" not in response.text


def test_get_with_cross_origin_not_blocked():
    """GET 请求不做同源校验。"""
    client = _client()
    response = client.get(
        "/auth/login",
        headers={"Origin": "https://evil.example.com"},
    )
    assert response.status_code == 200
