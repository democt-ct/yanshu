"""文档入库动态语义自动归类单元测试。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

from app.services import document_auto_classify_service as svc


def test_parse_classification_json_strips_think_and_fence():
    raw = '<think>分析领域属于系统架构</think>\n```json\n{"action": "create", "library_name": "系统架构", "doc_category": "学术论文", "confidence": 0.88, "reason": "介绍DSH分布式架构"}\n```'
    parsed = svc.parse_classification_json(raw)
    assert parsed is not None
    assert parsed["action"] == "create"
    assert parsed["library_name"] == "系统架构"
    assert parsed["confidence"] == 0.88


def test_normalize_proposed_library_name_rejects_noise():
    assert svc.normalize_proposed_library_name("未分类") == ""
    assert svc.normalize_proposed_library_name("其他") == ""
    assert svc.normalize_proposed_library_name("A") == ""
    assert svc.normalize_proposed_library_name("  「系统架构」  ") == "系统架构"


async def test_auto_classify_matches_existing_library(monkeypatch):
    user_id = uuid4()
    det_lib = SimpleNamespace(id=uuid4(), name="目标检测")
    seg_lib = SimpleNamespace(id=uuid4(), name="医学图像分割")
    doc = SimpleNamespace(
        id=uuid4(),
        user_id=user_id,
        title="RT-DETRv2 Real-Time Object Detection",
        file_name="rtdetr.pdf",
        file_type="pdf",
        journal="CVPR",
        doc_category="学术论文",
        library_id=None,
        is_temporary=False,
    )
    db = MagicMock()
    db.commit = AsyncMock()

    monkeypatch.setattr(svc, "settings", SimpleNamespace(llm_api_key="sk-test", llm_base_url="http://x", llm_model="m"))
    monkeypatch.setattr(svc, "_fetch_document_excerpt", AsyncMock(return_value="We propose an improved real-time object detector..."))
    monkeypatch.setattr(svc.library_service, "list_libraries", AsyncMock(return_value=[seg_lib, det_lib]))
    monkeypatch.setattr(svc, "_build_existing_libraries_block", AsyncMock(return_value="- 医学图像分割\n- 目标检测"))
    monkeypatch.setattr(
        svc,
        "_call_classify_llm",
        AsyncMock(
            return_value={
                "action": "match",
                "library_name": "目标检测",
                "doc_category": "学术论文",
                "confidence": 0.93,
                "reason": "实时目标检测模型",
            }
        ),
    )

    result = await svc.auto_classify_document(db, doc)

    assert result == {"action": "matched", "library_name": "目标检测"}
    assert doc.library_id == det_lib.id
    db.commit.assert_awaited_once()


async def test_auto_classify_creates_new_domain_for_dsh_architecture(monkeypatch):
    """现有分组只有视觉方向时，上传 DSH 架构文章应自动新建『系统架构』分组并修正体裁。"""
    user_id = uuid4()
    seg_lib = SimpleNamespace(id=uuid4(), name="医学图像分割")
    det_lib = SimpleNamespace(id=uuid4(), name="目标检测")
    created_lib = SimpleNamespace(id=uuid4(), name="系统架构")
    doc = SimpleNamespace(
        id=uuid4(),
        user_id=user_id,
        title="DSH 高可用混合架构设计白皮书",
        file_name="dsh_arch.pdf",
        file_type="pdf",
        journal=None,
        doc_category="学术论文",
        library_id=None,
        is_temporary=False,
    )
    db = MagicMock()
    db.commit = AsyncMock()
    sync_mock = AsyncMock()

    monkeypatch.setattr(svc, "settings", SimpleNamespace(llm_api_key="sk-test", llm_base_url="http://x", llm_model="m"))
    monkeypatch.setattr(svc, "_fetch_document_excerpt", AsyncMock(return_value="本文阐述 DSH 分布式调度与存储分层架构设计规范……"))
    monkeypatch.setattr(svc.library_service, "list_libraries", AsyncMock(return_value=[seg_lib, det_lib]))
    monkeypatch.setattr(svc, "_build_existing_libraries_block", AsyncMock(return_value="- 医学图像分割\n- 目标检测"))
    monkeypatch.setattr(svc.library_service, "create_library", AsyncMock(return_value=created_lib))
    monkeypatch.setattr(svc, "_sync_chunk_doc_category", sync_mock)
    monkeypatch.setattr(
        svc,
        "_call_classify_llm",
        AsyncMock(
            return_value={
                "action": "create",
                "library_name": "系统架构",
                "doc_category": "技术规范",
                "confidence": 0.89,
                "reason": "分布式系统架构设计",
            }
        ),
    )

    result = await svc.auto_classify_document(db, doc)

    assert result == {"action": "created", "library_name": "系统架构"}
    assert doc.library_id == created_lib.id
    assert doc.doc_category == "技术规范"
    sync_mock.assert_awaited_once_with(db, doc.id, "技术规范")
    svc.library_service.create_library.assert_awaited_once()


async def test_auto_classify_degrades_gracefully_on_llm_error(monkeypatch):
    doc = SimpleNamespace(
        id=uuid4(),
        user_id=uuid4(),
        title="Some Paper",
        file_name="p.pdf",
        file_type="pdf",
        journal=None,
        doc_category="学术论文",
        library_id=None,
        is_temporary=False,
    )
    db = MagicMock()
    db.commit = AsyncMock()

    monkeypatch.setattr(svc, "settings", SimpleNamespace(llm_api_key="sk-test", llm_base_url="http://x", llm_model="m"))
    monkeypatch.setattr(svc, "_fetch_document_excerpt", AsyncMock(return_value="Valid content long enough to pass threshold."))
    monkeypatch.setattr(svc.library_service, "list_libraries", AsyncMock(return_value=[]))
    monkeypatch.setattr(svc, "_build_existing_libraries_block", AsyncMock(return_value=""))
    monkeypatch.setattr(svc, "_call_classify_llm", AsyncMock(side_effect=RuntimeError("gateway timeout")))

    result = await svc.auto_classify_document(db, doc)

    assert result["action"] == "skipped"
    assert doc.library_id is None
