"""Studio /api/v2 薄 JSON 接口与多租户隔离测试。"""

from __future__ import annotations

import uuid
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete

from app.config import get_settings
from app.database import AsyncSessionLocal
from app.dependencies import get_current_user
from app.main import app
from app.models.document import Document
from app.models.document_chunk import DocumentChunk
from app.models.message import Message
from app.models.user import User


async def _create_user(prefix: str) -> User:
    uid = uuid.uuid4()
    tag = uid.hex[:10]
    async with AsyncSessionLocal() as db:
        u = User(
            id=uid,
            email=f"{prefix}_{tag}@example.com",
            username=f"{prefix}_{tag}",
            hashed_password="x",
            role="user",
            is_active=True,
        )
        db.add(u)
        await db.commit()
        await db.refresh(u)
        return u


async def _delete_users(*uids: uuid.UUID) -> None:
    async with AsyncSessionLocal() as db:
        for uid in uids:
            await db.execute(delete(User).where(User.id == uid))
        await db.commit()


@pytest.mark.asyncio
async def test_api_v2_conversations_crud_and_multi_tenant_isolation():
    user_a = await _create_user("studio_a")
    user_b = await _create_user("studio_b")
    actor = {"user": user_a}
    app.dependency_overrides[get_current_user] = lambda: actor["user"]
    client = TestClient(app)

    try:
        # 1. User A 创建对话
        create_resp = client.post(
            "/api/v2/conversations",
            json={"title": "标书核查会话", "mode": "agent"},
        )
        assert create_resp.status_code == 201
        conv_a = create_resp.json()
        cid = conv_a["id"]
        assert conv_a["title"] == "标书核查会话"
        assert conv_a["mode"] == "agent"

        # 写入一条带 tool_trace（含 raw_args / raw_output）的助手消息
        async with AsyncSessionLocal() as db:
            db.add(
                Message(
                    conversation_id=uuid.UUID(cid),
                    role="assistant",
                    content="保证金比例为 2% [aabbccdd#p2#c1]。",
                    citations=[{"title": "招标文件"}],
                    meta={
                        "thinking": "先查招标文件",
                        "agentlens_trace_id": "trace-xyz",
                        "trace": [
                            {
                                "phase": "agent",
                                "step": "tool:1",
                                "status": "ok",
                                "detail": "read_document",
                                "meta": {
                                    "idx": 1,
                                    "round": 1,
                                    "tool": "read_document",
                                    "raw_args": '{"document_id": "doc1"}',
                                    "raw_output": '{"text": "保证金 2%"}',
                                    "ms": 120,
                                    "ok": True,
                                },
                            }
                        ],
                    },
                )
            )
            await db.commit()

        # 2. User A 列表 / 重命名 / 详情均正常
        list_a = client.get("/api/v2/conversations?q=标书").json()
        assert any(c["id"] == cid for c in list_a["conversations"])

        patch_a = client.patch(
            f"/api/v2/conversations/{cid}",
            json={"title": "重命名后的会话", "mode": "chat"},
        )
        assert patch_a.status_code == 200
        assert patch_a.json()["title"] == "重命名后的会话"
        assert patch_a.json()["mode"] == "chat"

        detail_a = client.get(f"/api/v2/conversations/{cid}")
        assert detail_a.status_code == 200
        body = detail_a.json()
        assert body["conversation"]["title"] == "重命名后的会话"
        assert len(body["messages"]) == 1
        msg = body["messages"][0]
        assert msg["thinking"] == "先查招标文件"
        assert msg["agentlens_trace_id"] == "trace-xyz"
        assert msg["tool_trace"][0]["tool"] == "read_document"
        assert msg["tool_trace"][0]["raw_args"] == '{"document_id": "doc1"}'
        assert msg["tool_trace"][0]["raw_output"] == '{"text": "保证金 2%"}'

        # 3. 多租户隔离：User B 无法读取、修改、删除 User A 的会话
        actor["user"] = user_b
        list_b = client.get("/api/v2/conversations").json()
        assert all(c["id"] != cid for c in list_b["conversations"])
        assert client.get(f"/api/v2/conversations/{cid}").status_code == 404
        assert (
            client.patch(f"/api/v2/conversations/{cid}", json={"title": "越权改名"}).status_code
            == 404
        )
        assert client.delete(f"/api/v2/conversations/{cid}").status_code == 404

        # 4. User A 删除自己的会话
        actor["user"] = user_a
        del_resp = client.delete(f"/api/v2/conversations/{cid}")
        assert del_resp.status_code == 200
        assert del_resp.json()["deleted"] is True
        assert client.get(f"/api/v2/conversations/{cid}").status_code == 404
    finally:
        app.dependency_overrides.clear()
        await _delete_users(user_a.id, user_b.id)


@pytest.mark.asyncio
async def test_api_v2_documents_and_excerpt_isolation():
    user_a = await _create_user("doc_a")
    user_b = await _create_user("doc_b")
    actor = {"user": user_a}
    app.dependency_overrides[get_current_user] = lambda: actor["user"]
    client = TestClient(app)

    dim = get_settings().embedding_dimension
    zero_vec = [0.0] * dim
    doc_id = uuid.uuid4()

    try:
        async with AsyncSessionLocal() as db:
            db.add(
                Document(
                    id=doc_id,
                    user_id=user_a.id,
                    title="政府采购招标文件",
                    file_path=f"/tmp/{doc_id}.pdf",
                    file_name="bid_spec.pdf",
                    file_size=1024,
                    file_type="pdf",
                    status="completed",
                    chunk_count=3,
                    is_temporary=False,
                )
            )
            await db.flush()
            for idx, (page, text) in enumerate(
                [(1, "第一章 采购概述"), (2, "第二章 投标保证金为 2%"), (3, "第三章 交付期限")]
            ):
                db.add(
                    DocumentChunk(
                        document_id=doc_id,
                        chunk_index=idx,
                        content=text,
                        embedding=zero_vec,
                        chunk_metadata={"page_num": page},
                    )
                )
            await db.commit()

        # User A 可列出文档并按全 UUID 或 8 位前缀查询原文片段
        docs_a = client.get("/api/v2/documents?q=bid").json()
        assert any(d["id"] == str(doc_id) for d in docs_a["documents"])

        ex_full = client.get(f"/api/v2/documents/{doc_id}/excerpt?page=2&chunk=1")
        assert ex_full.status_code == 200
        data = ex_full.json()
        assert data["target"]["chunk_index"] == 1
        assert data["target"]["page"] == 2
        assert "投标保证金为 2%" in data["target"]["content"]
        assert len(data["before"]) == 1
        assert len(data["after"]) == 1

        short_prefix = str(doc_id)[:8]
        ex_short = client.get(f"/api/v2/documents/{short_prefix}/excerpt?chunk=1")
        assert ex_short.status_code == 200
        assert ex_short.json()["document"]["id"] == str(doc_id)

        # 多租户隔离：User B 查不到 User A 的文档与原文片段
        actor["user"] = user_b
        docs_b = client.get("/api/v2/documents").json()
        assert all(d["id"] != str(doc_id) for d in docs_b["documents"])
        assert client.get(f"/api/v2/documents/{doc_id}/excerpt?chunk=1").status_code == 404
        assert client.get(f"/api/v2/documents/{short_prefix}/excerpt?chunk=1").status_code == 404
    finally:
        app.dependency_overrides.clear()
        await _delete_users(user_a.id, user_b.id)


def test_studio_spa_redirects_when_unauthenticated():
    client = TestClient(app)
    with patch("app.main._get_current_user_or_none", return_value=None):
        resp = client.get("/studio", follow_redirects=False)
    assert resp.status_code == 302
    assert resp.headers["location"] == "/auth/login"


def test_extract_tool_trace_deduplicates_by_call_id_and_preserves_args():
    from app.routers.api_v2 import _extract_tool_trace

    meta = {
        "trace": [
            {
                "step": "tool:1",
                "status": "running",
                "detail": "正在调用 search_knowledge…",
                "meta": {
                    "call_id": "call_a",
                    "idx": 1,
                    "round": 1,
                    "tool": "search_knowledge",
                    "args_summary": "query=A",
                    "raw_args": '{"query":"A"}',
                },
            },
            {
                "step": "tool:2",
                "status": "running",
                "detail": "正在调用 list_documents…",
                "meta": {
                    "call_id": "call_b",
                    "idx": 2,
                    "round": 1,
                    "tool": "list_documents",
                    "args_summary": "limit=10",
                    "raw_args": '{"limit":10}',
                },
            },
            {
                "step": "tool:1",
                "status": "ok",
                "detail": "✔ search_knowledge · 3 条结果",
                "meta": {
                    "call_id": "call_a",
                    "idx": 1,
                    "round": 1,
                    "tool": "search_knowledge",
                    "ok": True,
                    "ms": 120,
                    "result_count": 3,
                    "raw_output": '{"matches":[]}',
                },
            },
            {
                "step": "tool:2",
                "status": "ok",
                "detail": "✔ list_documents · 5 条结果",
                "meta": {
                    "call_id": "call_b",
                    "idx": 2,
                    "round": 1,
                    "tool": "list_documents",
                    "ok": True,
                    "ms": 45,
                    "result_count": 5,
                    "raw_output": '{"documents":[]}',
                },
            },
        ]
    }
    steps = _extract_tool_trace(meta)
    assert len(steps) == 2
    assert [s["call_id"] for s in steps] == ["call_a", "call_b"]
    assert all(s["status"] == "ok" for s in steps)
    assert steps[0]["raw_args"] == '{"query":"A"}'
    assert steps[0]["args_summary"] == "query=A"
    assert steps[0]["raw_output"] == '{"matches":[]}'
    assert steps[1]["ms"] == 45


def test_api_v2_scenarios_reports_supports_web_from_manifest():
    from types import SimpleNamespace

    from app.dependencies import get_current_user

    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id="550e8400-e29b-41d4-a716-446655440000",
        email="u@example.com",
        username="u",
        role="user",
    )
    try:
        client = TestClient(app)
        resp = client.get("/api/v2/scenarios")
        assert resp.status_code == 200
        by_id = {item["id"]: item for item in resp.json()["scenarios"]}
        assert by_id["enterprise"]["supports_web"] is False
        assert by_id["general_agent"]["supports_web"] is True
        assert by_id["research"]["supports_web"] is True
        assert by_id["learning_tutor"]["supports_web"] is True
    finally:
        app.dependency_overrides.clear()
