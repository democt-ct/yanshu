"""精读卡服务端备料：标题匹配、文献定位、注入文案。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from app.services.workflow_context import (
    deep_read_prompt,
    resolve_workflow_document,
    title_score,
)


class TestTitleScore:
    def test_english_token_match(self):
        assert title_score("LGP-DETR (real paper smoke)", "帮我精读 LGP-DETR 这篇") >= 10

    def test_unrelated_zero(self):
        assert title_score("YOLOv8 改进方法", "帮我精读 LGP-DETR") == 0

    def test_full_title_inside_query(self):
        assert title_score("小目标检测综述", "帮我精读小目标检测综述这篇") >= 100


class TestResolve:
    @pytest.mark.asyncio
    async def test_picks_best_match(self):
        docs = [
            MagicMock(title="LGP-DETR: end-to-end detection", id="doc-1"),
            MagicMock(title="YOLOv8 改进方法", id="doc-2"),
        ]
        user = SimpleNamespace(id=uuid4(), research_direction="object_detection")
        with patch(
            "app.services.document_service.list_documents",
            new=AsyncMock(return_value=docs),
        ):
            hit = await resolve_workflow_document(MagicMock(), "帮我精读 LGP-DETR", user)
        assert hit is not None
        assert hit[0] == "doc-1"

    @pytest.mark.asyncio
    async def test_no_match_returns_none(self):
        docs = [MagicMock(title="完全无关的文献", id="doc-9")]
        user = SimpleNamespace(id=uuid4(), research_direction=None)
        with patch(
            "app.services.document_service.list_documents",
            new=AsyncMock(return_value=docs),
        ):
            assert await resolve_workflow_document(MagicMock(), "帮我精读 LGP-DETR", user) is None


class TestDeepReadPrompt:
    def test_with_fragments_bans_tools(self):
        text = deep_read_prompt("doc-1", "标题", "片段一")
        assert "禁止再调用任何工具" in text
        assert "片段一" in text

    def test_without_fragments_marks_unreadable(self):
        text = deep_read_prompt("doc-1", "标题", "")
        assert "全文不可读" in text
        assert "禁止调用工具" in text
