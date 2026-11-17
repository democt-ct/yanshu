"""可见性闸门（个人库/共享池）与网页导入单元测试。"""

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services import document_service, web_import_service


class TestVisibilityGateClause:
    def test_shared_pool_clause_sql(self):
        clause = document_service.shared_pool_clause("object_detection")
        sql = str(clause.compile(compile_kwargs={"literal_binds": True}))
        assert "object_detection" in sql
        assert "shared" in sql
        assert "auto_approved" in sql and "confirmed" in sql

    def test_gate_owner_or_shared_library(self):
        """可见性闸门 = 本人 OR 被按篇共享（实时共享，2026-11-17 起）。"""
        uid = uuid.uuid4()
        clause = document_service.visibility_gate_clause("object_detection", uid)
        sql = str(clause.compile(compile_kwargs={"literal_binds": True}))
        assert " OR " in sql.upper()
        assert "document_shares" in sql
        assert uid.hex in sql

    def test_gate_ignores_direction(self):
        clause = document_service.visibility_gate_clause(None, uuid.uuid4())
        sql = str(clause.compile(compile_kwargs={"literal_binds": True}))
        assert "research_direction" not in sql


class TestGetDocumentByIdGate:
    def _doc(self, **kwargs):
        doc = MagicMock()
        doc.user_id = kwargs.get("user_id", uuid.uuid4())
        doc.is_temporary = kwargs.get("is_temporary", False)
        doc.research_direction = kwargs.get("research_direction", "object_detection")
        doc.visibility = kwargs.get("visibility", "shared")
        doc.review_status = kwargs.get("review_status", "auto_approved")
        return doc

    async def _fetch(self, doc, **kwargs):
        db = AsyncMock()
        result = MagicMock()
        result.scalar_one_or_none.return_value = doc
        db.execute.return_value = result
        # 默认没有库级共享关系（实时共享由 tests/test_library_share.py 覆盖）
        db.scalar.return_value = None
        return await document_service.get_document_by_id(db, uuid.uuid4(), **kwargs)

    @pytest.mark.asyncio
    async def test_same_direction_approved_readable(self):
        doc = self._doc()
        fetched = await self._fetch(
            doc,
            user_id=uuid.uuid4(),
            role="student",
            viewer_research_direction="object_detection",
        )
        assert fetched is doc

    @pytest.mark.asyncio
    async def test_same_direction_rejected_not_readable(self):
        doc = self._doc(review_status="rejected")
        fetched = await self._fetch(
            doc,
            user_id=uuid.uuid4(),
            role="student",
            viewer_research_direction="object_detection",
        )
        assert fetched is None

    @pytest.mark.asyncio
    async def test_personal_doc_of_other_not_readable(self):
        doc = self._doc(visibility="personal", review_status=None)
        fetched = await self._fetch(
            doc,
            user_id=uuid.uuid4(),
            role="student",
            viewer_research_direction="object_detection",
        )
        assert fetched is None

    @pytest.mark.asyncio
    async def test_owner_always_readable(self):
        owner = uuid.uuid4()
        doc = self._doc(user_id=owner, visibility="personal", review_status="rejected")
        fetched = await self._fetch(
            doc,
            user_id=owner,
            role="student",
            viewer_research_direction="object_detection",
        )
        assert fetched is doc


class TestValidatePublicUrl:
    def test_https_ok(self):
        url = web_import_service.validate_public_url("https://example.com/a?b=1")
        assert url.startswith("https://")

    def test_rejects_non_http(self):
        with pytest.raises(web_import_service.WebImportError):
            web_import_service.validate_public_url("ftp://example.com/x")

    def test_rejects_localhost(self):
        with pytest.raises(web_import_service.WebImportError):
            web_import_service.validate_public_url("http://localhost:8000/admin")

    def test_rejects_private_ip(self):
        for url in ("http://192.168.1.1/", "http://10.0.0.5/x", "http://127.0.0.1/"):
            with pytest.raises(web_import_service.WebImportError):
                web_import_service.validate_public_url(url)

    def test_rejects_empty(self):
        with pytest.raises(web_import_service.WebImportError):
            web_import_service.validate_public_url("  ")


class TestFetchAndStoreUrl:
    @pytest.mark.asyncio
    async def test_stores_html(self, tmp_path):
        response = MagicMock()
        response.headers = {"content-type": "text/html; charset=utf-8"}
        response.content = b"<html><body>hello</body></html>"
        response.raise_for_status = MagicMock()

        client = AsyncMock()
        client.get.return_value = response
        with patch.object(web_import_service, "get_async_client", return_value=client):
            path, size = await web_import_service.fetch_and_store_url(
                "https://example.com/article", tmp_path
            )
        assert path.suffix == ".html"
        assert size == len(response.content)
        assert path.read_bytes() == response.content

    @pytest.mark.asyncio
    async def test_rejects_non_html(self, tmp_path):
        response = MagicMock()
        response.headers = {"content-type": "application/pdf"}
        response.content = b"%PDF-1.4 binary"
        response.raise_for_status = MagicMock()

        client = AsyncMock()
        client.get.return_value = response
        with patch.object(
            web_import_service, "get_async_client", return_value=client
        ), pytest.raises(web_import_service.WebImportError):
            await web_import_service.fetch_and_store_url("https://example.com/x.pdf", tmp_path)

    @pytest.mark.asyncio
    async def test_network_error_wrapped(self, tmp_path):
        import httpx

        client = AsyncMock()
        client.get.side_effect = httpx.ConnectError("boom")
        with patch.object(
            web_import_service, "get_async_client", return_value=client
        ), pytest.raises(web_import_service.WebImportError):
            await web_import_service.fetch_and_store_url("https://example.com/", tmp_path)
