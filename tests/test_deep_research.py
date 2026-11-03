"""深度研究模式服务测试：规划、并行检索、证据压缩、流式撰写、文献精选。"""

import json

from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from app.models.document_chunk import DocumentChunk
from app.models.wiki_page import WikiPage
from app.services import deep_research_service as service
from app.services.agent_loop import AgentLLMError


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
    monkeypatch.setattr(
        service,
        "search_web_general",
        AsyncMock(return_value=[{"title": "网页资料", "snippet": "片段", "url": "https://example.com"}]),
    )

    evidence = await service.retrieve_evidence(
        MagicMock(),
        topic="主题",
        user_id=uuid4(),
        queries=["good", "bad"],
        research_direction=None,
    )

    assert len(evidence["local_items"]) == 1
    assert len(evidence["web_papers"]) == 1  # bad 那路失败不影响 good
    assert len(evidence["general_results"]) == 1  # 通用网页通道独立可用
    statuses = {(s["source"], s.get("query")): s["status"] for s in evidence["source_stats"]}
    assert statuses[("local", None)] == "ok"
    assert statuses[("web_general", None)] == "ok"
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
        {"title": "No abstract", "abstract": "", "url": "https://b"},  # 无摘要 → 题录证据
    ]

    compressed = service.compress_evidence(items, papers)

    assert compressed["stats"]["local_documents"] == 1
    assert compressed["stats"]["wiki_pages"] == 1
    assert compressed["stats"]["public_abstracts"] == 1
    assert compressed["stats"]["public_metadata_only"] == 1
    # 同一文档只保留 2 个 chunk
    local_citations = [c for c in compressed["citations"] if c["type"] == "local"]
    assert len(local_citations) == 2
    # 编号连续且与上下文段落对齐
    numbers = [c["number"] for c in compressed["citations"]]
    assert numbers == list(range(1, len(numbers) + 1))
    for citation in compressed["citations"]:
        assert f"[{citation['number']}]" in compressed["context_text"]


def test_compress_evidence_includes_web_pages():
    """通用网页结果作为联网兜底进入证据与引用。"""
    pages = [
        {"title": "网页资料一", "snippet": "网页摘要内容", "url": "https://example.com/1"},
        {"title": "网页资料一", "snippet": "重复", "url": "https://example.com/1"},  # 同 url 去重
        {"title": "网页资料二", "snippet": "", "url": "https://example.com/2"},
    ]

    compressed = service.compress_evidence([], [], pages)

    assert compressed["stats"]["web_pages"] == 2
    web_citations = [c for c in compressed["citations"] if c["type"] == "web_page"]
    assert len(web_citations) == 2
    assert "网页摘要内容" in compressed["context_text"]
    assert all(c["evidence_level"] == "webpage" for c in web_citations)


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


# ---------------------------------------------------------------------------
# 文献精选（PLAN 阶段 5.2）：硬过滤 + 批量判摘要
# ---------------------------------------------------------------------------


def _paper(title, year=2025, venue="CVPR", abstract="提出一种新方法。", url=None):
    return {
        "title": title,
        "year": year,
        "venue": venue,
        "abstract": abstract,
        "url": url or f"https://example.org/{abs(hash(title))}",
    }


@pytest.mark.asyncio
async def test_screen_papers_filters_year_venue_abstract(monkeypatch):
    """硬过滤：旧年份、非顶刊、无摘要的候选不进入 LLM 判摘。"""
    seen_payloads = []

    async def fake_chat_complete(messages, **kwargs):
        seen_payloads.append(messages)
        content = '[{"n": 1, "match": true, "reason": "直接相关"}, {"n": 2, "match": false, "reason": "不相关"}]'
        return {"content": content}

    monkeypatch.setattr(service, "chat_complete", fake_chat_complete)

    papers = [
        _paper("新顶刊论文A", year=2025, venue="CVPR"),
        _paper("旧论文B", year=2020, venue="CVPR"),
        _paper("非顶刊论文C", year=2025, venue="某普通期刊"),
        _paper("无摘要论文D", year=2025, venue="CVPR", abstract=""),
        _paper("新顶刊论文E", year=2024, venue="ICCV"),
    ]
    result = await service.screen_papers(
        "小目标检测综述", papers, limit=5, year_from=2024,
        top_venues_only=True, mode="survey", research_direction="object_detection",
    )

    # 只有 A/E 通过硬过滤进入判摘（编号 1/2 对应 A/E）
    assert result["stats"]["candidates"] == 2
    assert result["stats"]["no_abstract_dropped"] == 1
    assert result["fallback"] is False
    assert [item["paper"]["title"] for item in result["selected"]] == ["新顶刊论文A"]
    assert result["selected"][0]["reason"] == "直接相关"


@pytest.mark.asyncio
async def test_screen_papers_llm_failure_falls_back_to_year_order(monkeypatch):
    """LLM 失败 → 按年份取前 N（fallback=True，无理由），不抛异常。"""
    monkeypatch.setattr(
        service, "chat_complete", AsyncMock(side_effect=AgentLLMError("HTTP 500"))
    )
    papers = [
        _paper(f"论文{y}", year=y, venue="CVPR") for y in (2023, 2025, 2024)
    ]
    result = await service.screen_papers(
        "小目标检测", papers, limit=2, year_from=None,
        top_venues_only=False, mode="survey", research_direction=None,
    )

    assert result["fallback"] is True
    assert [item["paper"]["title"] for item in result["selected"]] == ["论文2025", "论文2024"]
    assert all(item["reason"] == "" for item in result["selected"])


@pytest.mark.asyncio
async def test_screen_papers_dataset_mode_extracts_datasets(monkeypatch):
    """数据集模式：判摘要同时提取数据集名称。"""
    async def fake_chat_complete(messages, **kwargs):
        prompt = messages[-1]["content"]
        assert "数据集" in prompt
        return {"content": json.dumps([
            {"n": 1, "match": True, "reason": "用了 COCO 与 DOTA", "datasets": ["COCO", "DOTA"]},
        ])}

    monkeypatch.setattr(service, "chat_complete", fake_chat_complete)
    papers = [_paper("数据集论文", year=2025, venue="CVPR")]
    result = await service.screen_papers(
        "小目标检测数据集调研", papers, limit=5, year_from=None,
        top_venues_only=False, mode="dataset", research_direction=None,
    )

    assert result["stats"]["matched"] == 1
    assert result["selected"][0]["datasets"] == ["COCO", "DOTA"]


def test_parse_screen_result_tolerates_fences_and_invalid_rows():
    """解析容错：码块围栏、越界编号、非 dict 项均不致命。"""
    text = '```json\n[{"n": 1, "match": true, "reason": "ok"}, {"n": 99, "match": true}, "junk"]\n```'
    parsed = service._parse_screen_result(text, candidate_count=3)
    assert len(parsed) == 1 and parsed[0]["n"] == 1


def test_time_range_to_year_from_mapping():
    from datetime import datetime

    this_year = datetime.now().year
    assert service.time_range_to_year_from("2y") == this_year - 2
    assert service.time_range_to_year_from("5y") == this_year - 5
    assert service.time_range_to_year_from("all") is None
    assert service.time_range_to_year_from(None) is None
