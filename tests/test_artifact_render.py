"""文档真实渲染（2026-11-19）：缓存目录、渲染落盘、缓存复用、工具层自检。

背景：沙箱装 LibreOffice 后，模型用 render_preview 把文档渲染成逐页图"看图"
检查版式；右侧产物/文件面板复用同一渲染管线出缩略图。这里测确定性部分：
缓存目录命名、沙箱响应→落盘、二次调用复用缓存、失败分支、工具封装。
"""

from __future__ import annotations

import base64
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.services import agent_tools, artifact_render_service


def _png_bytes() -> bytes:
    # 最小合法 PNG 头（_png_size 只需 IHDR 偏移；沙箱渲染返回的是真 PNG）
    return (
        b"\x89PNG\r\n\x1a\n"
        + b"\x00" * 8
        + (100).to_bytes(4, "big")
        + (60).to_bytes(4, "big")
        + b"\x00" * 16
    )


def test_render_cache_dir_stable_per_name_and_mtime(tmp_path, monkeypatch):
    monkeypatch.setattr(
        artifact_render_service,
        "get_settings",
        lambda: MagicMock(upload_dir=str(tmp_path)),
    )
    a = artifact_render_service.render_cache_dir("u1", "run1", "报告.pptx", mtime=100)
    b = artifact_render_service.render_cache_dir("u1", "run1", "报告.pptx", mtime=100)
    c = artifact_render_service.render_cache_dir("u1", "run1", "报告.pptx", mtime=200)
    assert a == b
    assert a != c  # 文件更新 => 新缓存目录（重渲染）
    assert ".thumbs" in str(a)


def test_cached_thumbs_sorted_by_page(tmp_path):
    cache = tmp_path / "thumbs"
    cache.mkdir()
    for n in (3, 1, 2):
        (cache / f"p{n}.png").write_bytes(_png_bytes())
    pages = artifact_render_service.cached_thumbs(cache)
    assert [p.name for p in pages] == ["p1.png", "p2.png", "p3.png"]
    assert artifact_render_service.cached_thumbs(tmp_path / "nope") == []


class _FakeResponse:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload or {}

    def json(self):
        return self._payload


class _FakeClient:
    def __init__(self, response):
        self._response = response

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def post(self, url, headers=None, json=None):
        return self._response


@pytest.mark.asyncio
async def test_render_document_pages_writes_cache(tmp_path, monkeypatch):
    png = _png_bytes()
    monkeypatch.setattr(
        artifact_render_service,
        "get_settings",
        lambda: MagicMock(sandbox_url="http://sb", sandbox_token="t"),
    )
    monkeypatch.setattr(
        artifact_render_service.httpx,
        "AsyncClient",
        lambda timeout=None: _FakeClient(
            _FakeResponse(
                payload={
                    "ok": True,
                    "total_pages": 2,
                    "pages": [
                        {"page": 1, "width": 100, "height": 60, "png_b64": base64.b64encode(png).decode()},
                        {"page": 2, "width": 100, "height": 60, "png_b64": base64.b64encode(png).decode()},
                    ],
                }
            )
        ),
    )
    cache_dir = tmp_path / "cache"
    result = await artifact_render_service.render_document_pages(
        workspace="u/c", filename="报告.pptx", cache_dir=cache_dir
    )
    assert result["ok"] is True
    assert result["total_pages"] == 2
    assert (cache_dir / "p1.png").is_file() and (cache_dir / "p2.png").is_file()

    # 二次调用直接复用缓存，不再请求沙箱
    def _boom(*a, **k):
        raise AssertionError("不应再次调用沙箱渲染")

    monkeypatch.setattr(artifact_render_service.httpx, "AsyncClient", _boom)
    again = await artifact_render_service.render_document_pages(
        workspace="u/c", filename="报告.pptx", cache_dir=cache_dir
    )
    assert again["ok"] is True
    assert again["cached"] is True


@pytest.mark.asyncio
async def test_render_document_pages_error_paths(tmp_path, monkeypatch):
    monkeypatch.setattr(
        artifact_render_service,
        "get_settings",
        lambda: MagicMock(sandbox_url="http://sb", sandbox_token="t"),
    )

    def _client_with(response):
        return lambda timeout=None: _FakeClient(response)

    monkeypatch.setattr(
        artifact_render_service.httpx,
        "AsyncClient",
        _client_with(_FakeResponse(status_code=404)),
    )
    r1 = await artifact_render_service.render_document_pages(
        workspace="u/c", filename="a.pptx", cache_dir=tmp_path / "c1"
    )
    assert r1["ok"] is False and "镜像" in r1["error"]

    monkeypatch.setattr(
        artifact_render_service.httpx,
        "AsyncClient",
        _client_with(_FakeResponse(payload={"ok": False, "error": "文件不存在或为空"})),
    )
    r2 = await artifact_render_service.render_document_pages(
        workspace="u/c", filename="a.pptx", cache_dir=tmp_path / "c2"
    )
    assert r2["ok"] is False and "文件不存在" in r2["error"]


@pytest.mark.asyncio
async def test_render_preview_tool_writes_images_and_urls(tmp_path, monkeypatch):
    png = _png_bytes()
    monkeypatch.setattr(
        agent_tools,
        "get_settings",
        lambda: MagicMock(upload_dir=str(tmp_path), sandbox_token="t"),
    )

    async def fake_once(path, payload, timeout_s):
        assert path == "/render"
        assert payload["workspace"] == f"{ctx.user_id}/{ctx.conversation_id}"
        return {
            "ok": True,
            "pages": [
                {"page": 1, "width": 100, "height": 60, "png_b64": base64.b64encode(png).decode()},
            ],
        }

    monkeypatch.setattr(agent_tools, "_sandbox_once", fake_once)
    ctx = SimpleNamespace(
        user_id="u-1",
        conversation_id="c-1",
    )
    result = await agent_tools._render_preview(ctx, "报告.pptx")
    assert result["ok"] is True
    assert result["total_pages"] == 1
    url = result["pages"][0]["url"]
    assert url.startswith("/agent/artifacts/u-1/") and url.endswith("preview-p1.png")
    # 落盘位置可被 analyze_image 的 artifact_url 解析读取
    run_id = url.split("/")[4]
    assert (tmp_path / "sandbox" / "u-1" / run_id / "preview-p1.png").is_file()


@pytest.mark.asyncio
async def test_render_preview_requires_workspace(monkeypatch):
    monkeypatch.setattr(
        agent_tools,
        "get_settings",
        lambda: MagicMock(upload_dir="/tmp", sandbox_token="t"),
    )
    ctx = SimpleNamespace(user_id="u-1", conversation_id=None)
    result = await agent_tools._render_preview(ctx, "报告.pptx")
    assert result["ok"] is False
    assert "会话工作区" in result["error"]
