"""深度研究模式服务测试：规划、并行检索、证据压缩、流式撰写。"""

from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from app.models.document_chunk import DocumentChunk
from app.models.wiki_page import WikiPage
from app.services import deep_research_service as service


def _chunk(doc_id, content, title="论文A", index=0):
    chunk = DocumentChunk(
        document_id=doc_id,
        chunk_index=index,
        content=content,
        embedding=[0.0] * 1024,
        chunk_metadata={"doc_title": title},
    )
    return chunk


def _wiki(title, slug, content):
    return WikiPage(title=title, slug=slug, page_type="analysis", content=content)


# ---------------------------------------------------------------------------
# 规划解析
# ---------------------------------------------------------------------------


def test_parse_plan_queries_plain_json():
    assert service.parse_plan_queries('{"queries": ["a", "b"]}') == ["a", "b"]


def test_parse_plan_queries_fenced_json():
    text = '```json\n{"queries": ["fpn defect detection", "small object detection"]}\n```'
    assert service.parse_plan_queries(text) == ["fpn defect detection", "small object detection"]


def test_parse_plan_queries_invalid_returns_empty():
    assert service.parse_plan_queries("抱歉我不能") == []
    assert service.parse_plan_queries('{"queries": "not-a-list"}') == []


@pytest.mark.asyncio
async def test_plan_research_falls_back_to_topic(monkeypatch):
    """规划 LLM 失败 → 回退原句检索。"""
    from app.services.agent_loop import AgentLLMError

    monkeypatch.setattr(
        service, "chat_complete", AsyncMock(side_effect=AgentLLMError("HTTP 500"))
    )
    plan = await service.plan_research("视觉缺陷检测")

    assert plan["queries"] == ["视觉缺陷检测"]
    assert plan["fallback"] is True


@pytest.mark.asyncio
async def test_plan_research_uses_llm_queries(monkeypatch):
    monkeypatch.setattr(
        service,
        "chat_complete",
        AsyncMock(
            return_value={
                "role": "assistant",
                "content": '{"queries": ["fpn defect detection", "surface defect segmentation"]}',
            }
        ),
    )
    plan = await service.plan_research("特征金字塔缺陷检测")

    assert plan["queries"] == ["fpn defect detection", "surface defect segmentation"]
    assert plan["fallback"] is False


# ---------------------------------------------------------------------------
# 并行检索
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_retrieve_evidence_isolates_failures(monkeypatch):
    local_items = [_chunk(uuid4(), "本地内容")]

    async def fake_retrieve(*args, **kwargs):
        return local_items, []

    async def fake_search(query, limit=8, **kwargs):
        if "bad" in query:
            raise ConnectionError("source down")
        return {"papers": [{"title": query, "abstract": "abs"}]}

    monkeypatch.setattr(service, "retrieve_context", fake_retrieve)
    monkeypatch.setattr(service, "search_academic", fake_search)

    evidence = await service.retrieve_evidence(
        MagicMock(),
        topic="主题",
        user_id=uuid4(),
        queries=["good", "bad"],
        research_direction=None,
    )

    assert len(evidence["local_items"]) == 1
    assert len(evidence["web_papers"]) == 1  # bad 那路失败不影响 good
    statuses = {(s["source"], s.get("query")): s["status"] for s in evidence["source_stats"]}
    assert statuses[("local", None)] == "ok"
    assert statuses[("academic", "good")] == "ok"
    assert statuses[("academic", "bad")] == "failed"


# ---------------------------------------------------------------------------
# 证据压缩
# ---------------------------------------------------------------------------


def test_compress_evidence_dedupes_and_limits_chunks():
    doc_id = str(uuid4())
    items = [
        _chunk(doc_id, f"片段{index}", index=index) for index in range(4)
    ] + [_wiki("SA-FPN", "sa-fpn", "wiki 内容")] + [_wiki("SA-FPN", "sa-fpn", "重复")]
    papers = [
        {"title": "Paper A", "abstract": "摘要 A", "url": "https://a"},
        {"title": "Paper A dup", "abstract": "摘要 A2", "url": "https://a"},  # 同 url 去重
        {"title": "No abstract", "abstract": "", "url": "https://b"},  # 无摘要丢弃
    ]

    compressed = service.compress_evidence(items, papers)

    assert compressed["stats"]["local_documents"] == 1
    assert compressed["stats"]["wiki_pages"] == 1
    assert compressed["stats"]["public_abstracts"] == 1
    # 同一文档只保留 2 个 chunk
    local_citations = [c for c in compressed["citations"] if c["type"] == "local"]
    assert len(local_citations) == 2
    # 编号连续且与上下文段落对齐
    numbers = [c["number"] for c in compressed["citations"]]
    assert numbers == list(range(1, len(numbers) + 1))
    for citation in compressed["citations"]:
        assert f"[{citation['number']}]" in compressed["context_text"]


def test_compress_evidence_caps_total_chars():
    items = [_chunk(uuid4(), "x" * 3000, index=0) for _ in range(20)]
    compressed = service.compress_evidence(items, [])
    assert compressed["stats"]["chars"] <= service.MAX_EVIDENCE_CHARS + 3000


def test_build_fallback_report_lists_citations():
    citations = [
        {"number": 1, "type": "local", "title": "论文A"},
        {"number": 2, "type": "web", "title": "Paper B", "url": "https://b"},
    ]
    report = service.build_fallback_report(citations, reason="模型生成失败")
    assert "模型生成失败" in report
    assert "论文A" in report
    assert "https://b" in report


# ---------------------------------------------------------------------------
# 流式撰写
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stream_report_yields_tokens(monkeypatch):
    captured = {}

    async def fake_stream(payload, stop_signal):
        captured["payload"] = payload
        for token in ["第一段", "第二段"]:
            yield token

    monkeypatch.setattr(
        "app.services.deep_research_service._stream_llm_with_retry", fake_stream
    )

    tokens = [t async for t in service.stream_report("主题", "[1] 证据内容")]

    assert tokens == ["第一段", "第二段"]
    payload = captured["payload"]
    assert payload["stream"] is True
    assert "证据内容" in payload["messages"][-1]["content"]
    assert "证据资料" in payload["messages"][-1]["content"]
