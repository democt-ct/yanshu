"""报告导出测试：Markdown → docx 转换器与导出路由的鉴权/格式校验。"""

import io

import pytest
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

from docx import Document
from fastapi.testclient import TestClient

from app.services.report_export_service import markdown_to_docx

SAMPLE_MD = """# 小目标检测研究综述

## 一、现状

小目标检测是**难点**，参见 [COCO](https://cocodataset.org)。

- 要点一
- 要点二

1. 第一结论
2. 第二结论

| 综述 | 覆盖范围 |
| --- | --- |
| 通用综述 | 全场景 |
"""


class TestMarkdownToDocx:
    def test_generates_readable_docx(self):
        data = markdown_to_docx(SAMPLE_MD, title="深度研究报告")
        assert data[:2] == b"PK"  # docx 是 zip 容器

        doc = Document(io.BytesIO(data))
        texts = [p.text for p in doc.paragraphs]
        assert "深度研究报告" in texts  # title
        assert "一、现状" in texts       # H2 → heading
        assert any("小目标检测是难点" in t for t in texts)
        assert any("要点一" in t for t in texts)
        assert any("第一结论" in t for t in texts)
        # 链接保留文本并附 URL
        assert any("COCO" in t and "cocodataset.org" in t for t in texts)

    def test_table_becomes_docx_table(self):
        data = markdown_to_docx(SAMPLE_MD)
        doc = Document(io.BytesIO(data))
        assert len(doc.tables) == 1
        table = doc.tables[0]
        assert table.rows[0].cells[0].text == "综述"
        assert table.rows[1].cells[0].text == "通用综述"

    def test_empty_body_still_valid(self):
        data = markdown_to_docx("", title="空报告")
        doc = Document(io.BytesIO(data))
        assert "空报告" in [p.text for p in doc.paragraphs]


class TestExportRoute:
    @pytest.fixture
    def mock_user(self):
        from unittest.mock import MagicMock

        from app.models.user import User

        user = MagicMock(spec=User)
        user.id = uuid4()
        user.email = "export@example.com"
        user.role = "student"
        return user

    def test_route_requires_auth(self):
        """未登录访问导出 → 401/跳转（不泄露内容）。"""
        from app.main import app

        client = TestClient(app)
        cid, mid = uuid4(), uuid4()
        response = client.get(
            f"/chat/conversations/{cid}/messages/{mid}/export?format=md"
        )
        assert response.status_code in (401, 303, 307)

    def test_invalid_format_rejected_for_authenticated_user(self, mock_user):
        """已登录但格式非法 → 400（格式校验先于内容查询）。"""
        from fastapi.testclient import TestClient

        from app.dependencies import get_current_user
        from app.main import app

        async def _mock_user():
            return mock_user

        app.dependency_overrides[get_current_user] = _mock_user
        try:
            with TestClient(app) as client:
                response = client.get(
                    "/chat/conversations/"
                    f"{uuid4()}/messages/{uuid4()}/export?format=pdf"
                )
                assert response.status_code == 400
        finally:
            app.dependency_overrides.pop(get_current_user, None)

    def test_deep_message_persists_match_reason_for_export(self):
        """筛选理由随消息 meta/citations 落库，导出内容才带得走（管线联合验证）。"""
        from app.services.deep_research_service import compress_evidence

        paper = {
            "title": "综述A",
            "year": 2025,
            "venue": "CVPR",
            "abstract": "全文摘要……",
            "url": "https://example.org/a",
            "match_reason": "摘要直接研究小目标检测综述方法",
            "datasets": ["COCO"],
        }
        result = compress_evidence([], [paper], [])
        citation = next(c for c in result["citations"] if c["type"] == "web")
        assert citation["match_reason"] == paper["match_reason"]
        assert "筛选依据" in result["context_text"] or citation["match_reason"] in result["context_text"]
