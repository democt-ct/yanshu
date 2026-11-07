"""P4 会话自动短标题：清洗/回退/生成条件/改名保护。"""

from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from app.services import title_service as ts


class TestFallbackTitle:
    def test_clean_and_truncate(self):
        title = ts.fallback_title("  帮我做一个 2 页的 PPT：第 1 页封面标题「自然表达验收」  ")
        assert title
        assert len(title) <= ts.MAX_TITLE_CHARS
        assert "\n" not in title

    def test_wrapping_quotes_stripped(self):
        assert ts.fallback_title("“" + "x" * 30 + "”") == "x" * ts.MAX_TITLE_CHARS

    def test_empty_returns_default(self):
        assert ts.fallback_title("   ") == "新对话"

    def test_needs_title(self):
        assert ts._needs_title(None)
        assert ts._needs_title("新对话")
        assert ts._needs_title("  ")
        assert not ts._needs_title("小目标检测方法对比")


class TestGenerateTitle:
    @pytest.mark.asyncio
    async def test_parses_model_output(self):
        resp = MagicMock()
        resp.raise_for_status = MagicMock()
        resp.json.return_value = {"choices": [{"message": {"content": "“小目标检测综述”"}}]}
        client = MagicMock()
        client.post = AsyncMock(return_value=resp)
        with patch("app.services.http_client.get_async_client", return_value=client):
            title = await ts.generate_title("小目标检测现在有哪些主流方法？")
        assert title == "小目标检测综述"

    @pytest.mark.asyncio
    async def test_no_key_returns_none(self, monkeypatch):
        monkeypatch.setattr(ts.settings, "llm_api_key", "")
        assert await ts.generate_title("小目标检测") is None

    @pytest.mark.asyncio
    async def test_http_error_returns_none(self):
        client = MagicMock()
        client.post = AsyncMock(side_effect=RuntimeError("boom"))
        with patch("app.services.http_client.get_async_client", return_value=client):
            assert await ts.generate_title("x") is None


class TestEnsureConversationTitle:
    @pytest.mark.asyncio
    async def test_skip_when_renamed(self):
        with (
            patch.object(ts, "_load_title", AsyncMock(return_value="用户改过的标题")),
            patch.object(ts, "generate_title", AsyncMock()) as gen,
        ):
            assert await ts.ensure_conversation_title(uuid4(), "随便什么提问") is None
        gen.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_generates_and_writes_for_default_title(self):
        with (
            patch.object(ts, "_load_title", AsyncMock(return_value="新对话")),
            patch.object(ts, "generate_title", AsyncMock(return_value="小目标检测综述")),
            patch.object(ts, "_write_title", AsyncMock()) as write,
        ):
            title = await ts.ensure_conversation_title(uuid4(), "小目标检测有哪些方法")
        assert title == "小目标检测综述"
        write.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_falls_back_when_llm_fails(self):
        cid = uuid4()
        with (
            patch.object(ts, "_load_title", AsyncMock(return_value=None)),
            patch.object(ts, "generate_title", AsyncMock(return_value=None)),
            patch.object(ts, "_write_title", AsyncMock()) as write,
        ):
            title = await ts.ensure_conversation_title(cid, "帮我做一个 2 页的 PPT")
        assert title == ts.fallback_title("帮我做一个 2 页的 PPT")
        write.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_write_failure_returns_none(self):
        with (
            patch.object(ts, "_load_title", AsyncMock(return_value="新对话")),
            patch.object(ts, "generate_title", AsyncMock(return_value="标题")),
            patch.object(ts, "_write_title", AsyncMock(side_effect=RuntimeError("db down"))),
        ):
            assert await ts.ensure_conversation_title(uuid4(), "提问") is None


class TestPlausibleTitle:
    def test_related_title_accepted(self):
        assert ts._plausible_title("小目标检测主流方法", "小目标检测现在有哪些主流方法？")
        assert ts._plausible_title("两页PPT验收方案", "帮我做一个 2 页的 PPT，标题自然表达验收")
        assert ts._plausible_title("YOLO 改进", "yolo 的改进方向有哪些")

    def test_unrelated_title_rejected(self):
        assert not ts._plausible_title("文本输入框内容", "小目标检测现在有哪些主流方法？")
        assert not ts._plausible_title("", "任意提问")

    def test_unrelated_falls_back(self):
        import asyncio
        from uuid import uuid4

        async def run():
            with (
                patch.object(ts, "_load_title", AsyncMock(return_value="新对话")),
                patch.object(ts, "generate_title", AsyncMock(return_value="文本输入框内容")),
                patch.object(ts, "_write_title", AsyncMock()),
            ):
                return await ts.ensure_conversation_title(uuid4(), "小目标检测现在有哪些主流方法？")

        title = asyncio.run(run())
        assert title == ts.fallback_title("小目标检测现在有哪些主流方法？")
