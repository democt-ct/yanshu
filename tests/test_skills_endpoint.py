"""斜杠菜单数据源接口测试。"""
from unittest.mock import MagicMock
from uuid import UUID

from fastapi.testclient import TestClient

from app.dependencies import get_current_user
from app.main import app
from app.models.user import User


def test_skills_endpoint_lists_installed(monkeypatch):
    user = MagicMock(spec=User)
    user.id = UUID("550e8400-e29b-41d4-a716-446655440010")
    user.email = "s@example.com"
    user.role = "student"
    user.research_direction = "object_detection"

    async def _mock():
        return user

    app.dependency_overrides[get_current_user] = _mock
    try:
        with TestClient(app) as client:
            resp = client.get("/chat/skills")
    finally:
        app.dependency_overrides.clear()

    assert resp.status_code == 200
    names = {s["name"] for s in resp.json()["skills"]}
    assert "nature-paper2ppt" in names and len(names) >= 12
    assert all(s.get("label") for s in resp.json()["skills"])
