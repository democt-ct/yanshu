"""SSE 断线续传测试（PLAN 批次D）：存帧编号、id 帧下发、resume 端点回放。"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

from fastapi.testclient import TestClient

from app.dependencies import get_current_user
from app.main import app


class FakeRedis:
    """内存版 Redis 列表（够 rpush/ltrim/expire/llen/lrange）。"""

    def __init__(self):
        self.lists: dict[str, list[str]] = {}

    def ping(self):
        return True

    def rpush(self, key, value):
        self.lists.setdefault(key, []).append(value)
        return len(self.lists[key])

    def ltrim(self, key, start, end):
        lst = self.lists.get(key)
        if lst is None:
            return
        self.lists[key] = lst[start:] if end == -1 else lst[start : end + 1]

    def expire(self, key, ttl):
        return True

    def llen(self, key):
        return len(self.lists.get(key, []))

    def lrange(self, key, start, end):
        lst = self.lists.get(key, [])
        return lst[start:] if end == -1 else lst[start : end + 1]


def _install_fake_redis(monkeypatch):
    import app.services.sse_replay as sr

    fake = FakeRedis()
    monkeypatch.setattr(sr, "_get_client", lambda: fake)
    monkeypatch.setattr(sr, "_client", None)
    return fake


def test_append_and_read_after(monkeypatch):
    _install_fake_redis(monkeypatch)
    from app.services.sse_replay import append_frame, read_after

    assert append_frame("req-a", "data: [START]\n\n") == 1
    assert append_frame("req-a", "data: x\n\n") == 2
    assert append_frame("req-a", "data: [DONE]\n\n") == 3

    tail = read_after("req-a", 1)
    assert [seq for seq, _ in tail] == [2, 3]
    assert tail[-1][1].startswith("data: [DONE]")
    assert read_after("req-a", 3) == []


def test_build_sse_response_adds_id_and_stores(monkeypatch):
    fake = _install_fake_redis(monkeypatch)
    from app.routers.chat import _build_sse_response

    async def gen():
        yield "data: [START]\n\n"
        yield "data: hi\n\n"
        yield "data: [DONE]\n\n"

    resp = _build_sse_response(gen(), "req-build")

    async def collect():
        chunks = []
        async for c in resp.body_iterator:
            chunks.append(c if isinstance(c, str) else c.decode())
        return chunks

    chunks = asyncio.run(collect())
    assert chunks[0].startswith("id: 1\n")
    assert chunks[1].startswith("id: 2\n")
    assert chunks[2].startswith("id: 3\n")
    assert fake.llen("sse:req-build") == 3


def test_resume_endpoint_replays_from_cursor(monkeypatch):
    _install_fake_redis(monkeypatch)
    from app.services.sse_replay import append_frame

    user = MagicMock()
    user.id = UUID("550e8400-e29b-41d4-a716-446655440041")

    async def _mock_user():
        return user

    conv_id = UUID("550e8400-e29b-41d4-a716-446655440042")
    for frame in ("data: [START]\n\n", "data: hello\n\n", "data: [DONE]\n\n"):
        append_frame("req-resume", frame)

    app.dependency_overrides[get_current_user] = _mock_user
    try:
        with patch(
            "app.routers.chat.get_conversation",
            new=AsyncMock(return_value=SimpleNamespace(id=conv_id)),
        ), TestClient(app) as client:
            resp = client.get(
                f"/chat/conversations/{conv_id}/stream/resume"
                "?request_id=req-resume&last_event_id=1"
            )
    finally:
        app.dependency_overrides.clear()

    assert resp.status_code == 200
    text = resp.text
    assert "id: 2" in text and "id: 3" in text
    assert "id: 1" not in text  # 断点之前的不重放
    assert "[DONE]" in text  # 输出后自动收尾
