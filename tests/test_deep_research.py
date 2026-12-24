"""深度研究模式服务测试：规划、并行检索、证据压缩、流式撰写、文献精选。"""

import asyncio
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from app.models.document_chunk import DocumentChunk
from app.models.wiki_page import WikiPage
from app.services import deep_research_service as service
from app.services.runtime.tool_utils import AgentLLMError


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
    from app.services.runtime.tool_utils import AgentLLMError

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
# 问句参数解析（模块 B：深度研究去面板化）
# ---------------------------------------------------------------------------


def test_parse_plan_params_defaults_on_missing_or_invalid():
    assert service.parse_plan_params(None) == service.DEEP_RESEARCH_DEFAULTS
    params = service.parse_plan_params(
        {"limit": "abc", "time_range": "10y", "screen_mode": "x", "paper_intent": "maybe"}
    )
    assert params == service.DEEP_RESEARCH_DEFAULTS


def test_parse_plan_params_clamps_and_coerces():
    params = service.parse_plan_params(
        {
            "paper_intent": False,
            "limit": 99,
            "time_range": "5y",
            "screen_mode": "dataset",
            "top_venues_only": "false",
        }
    )
    assert params == {
        "paper_intent": False,
        "limit": 20,
        "time_range": "5y",
        "screen_mode": "dataset",
        "top_venues_only": False,
    }
    assert service.parse_plan_params({"limit": 1})["limit"] == 3


@pytest.mark.asyncio
async def test_plan_research_parses_paper_intent_params(monkeypatch):
    content = (
        '说明文字 {"queries": ["edge deployment benchmark"], "paper_intent": false, '
        '"limit": 10, "time_range": "5y", "screen_mode": "dataset", '
        '"top_venues_only": false} 尾部'
    )
    monkeypatch.setattr(
        service, "chat_complete", AsyncMock(return_value={"role": "assistant", "content": content})
    )
    plan = await service.plan_research("找10篇近五年小目标检测的数据集论文")

    assert plan["fallback"] is False
    assert plan["params_source"] == "parsed"
    assert plan["params"] == {
        "paper_intent": False,
        "limit": 10,
        "time_range": "5y",
        "screen_mode": "dataset",
        "top_venues_only": False,
    }


@pytest.mark.asyncio
async def test_plan_research_fallback_uses_default_params(monkeypatch):
    monkeypatch.setattr(
        service, "chat_complete", AsyncMock(side_effect=AgentLLMError("HTTP 500"))
    )
    plan = await service.plan_research("随便调研下")

    assert plan["queries"] == ["随便调研下"]
    assert plan["params"] == service.DEEP_RESEARCH_DEFAULTS
    assert plan["params_source"] == "fallback"


@pytest.mark.asyncio
async def test_retrieve_evidence_skips_academic_without_paper_intent(monkeypatch):
    async def forbidden_search(*args, **kwargs):
        raise AssertionError("非文献路径不应调用学术检索")

    async def fake_retrieve(*args, **kwargs):
        return [], []

    monkeypatch.setattr(service, "retrieve_context", fake_retrieve)
    monkeypatch.setattr(service, "search_academic", forbidden_search)
    monkeypatch.setattr(
        service,
        "search_web_general",
        AsyncMock(return_value=[{"title": "网页", "snippet": "s", "url": "https://e.com"}]),
    )

    evidence = await service.retrieve_evidence(
        MagicMock(),
        topic="边缘推理框架选型",
        user_id=uuid4(),
        queries=["q1"],
        research_direction=None,
        include_papers=False,
    )

    assert evidence["web_papers"] == []
    assert len(evidence["general_results"]) == 1
    statuses = {s["source"]: s["status"] for s in evidence["source_stats"]}
    assert statuses["academic"] == "skipped"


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
# 文献精选（阶段 5.2）：硬过滤 + 批量判摘要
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


# ---------------------------------------------------------------------------
# 深度研究分支接线（模块 B：参数解析回显 + 非文献路径跳过）
# ---------------------------------------------------------------------------


def _parse_sse_events(chunks: list[str]) -> list[tuple[str, Any]]:
    """把 SSE 帧解析为 (类型, 负载)：research/token/control。"""
    events: list[tuple[str, Any]] = []
    for chunk in chunks:
        for line in chunk.splitlines():
            if not line.startswith("data: "):
                continue
            payload = line[len("data: "):]
            if payload.startswith("[RESEARCH] "):
                events.append(("research", json.loads(payload[len("[RESEARCH] "):])))
            elif payload.startswith("[DONE]"):
                events.append(("done", None))
            elif payload.startswith("[ERROR]"):
                events.append(("error", payload[len("[ERROR]"):].strip()))
            elif payload.startswith("[RUN]"):
                events.append(("run", json.loads(payload[len("[RUN] "):])))
            elif payload.startswith("["):
                events.append(("control", payload))
            else:
                events.append(("token", json.loads(payload)))
    return events


def _stub_deep_env(monkeypatch, *, plan: dict[str, Any]) -> dict[str, Any]:
    """打桩深度研究分支的全部外呼：DB 会话、检索、筛选、撰写、落库。"""
    calls: dict[str, Any] = {"retrieve_kwargs": None, "screen_kwargs": None, "write_mode": None}
    compressed = {
        "context_text": "[1] 证据",
        "citations": [{"number": 1, "type": "web", "title": "论文", "url": "https://e.com"}],
        "stats": {
            "local_documents": 0,
            "wiki_pages": 0,
            "public_abstracts": 1,
            "public_metadata_only": 0,
            "web_pages": 0,
            "chars": 10,
        },
    }

    async def fake_retrieve(*args, **kwargs):
        calls["retrieve_kwargs"] = kwargs
        return {
            "local_items": [],
            "web_papers": [{"title": "论文", "abstract": "摘要", "year": 2025}],
            "general_results": [{"title": "网页", "snippet": "s", "url": "https://e.com"}],
            "source_stats": [],
            "elapsed_ms": 5,
        }

    async def fake_screen(*args, **kwargs):
        calls["screen_kwargs"] = kwargs
        return {
            "selected": [{"paper": {"title": "论文"}, "reason": "r", "datasets": []}],
            "stats": {"input": 5, "candidates": 3, "matched": 1},
            "fallback": False,
            "elapsed_ms": 5,
        }

    async def fake_stream_report(*args, **kwargs):
        calls["write_mode"] = kwargs.get("mode")
        yield "综述"
        yield "正文"

    async def fake_persist(**kwargs):
        calls["persist_meta"] = kwargs.get("meta")
        return SimpleNamespace(id=uuid4())

    # 拆分批 2：deep 流迁至 chat_deep_research_stream，patch 目标跟过去
    from app.services import chat_deep_research_stream as deep_stream

    monkeypatch.setattr(deep_stream, "get_conversation", AsyncMock(return_value=SimpleNamespace(id=uuid4(), document_ids=[])))
    monkeypatch.setattr(deep_stream, "add_message", AsyncMock())
    monkeypatch.setattr(deep_stream, "set_conversation_mode", AsyncMock())
    monkeypatch.setattr(deep_stream, "plan_research", AsyncMock(return_value=plan))
    monkeypatch.setattr(deep_stream, "retrieve_evidence", fake_retrieve)
    monkeypatch.setattr(deep_stream, "screen_papers", fake_screen)
    monkeypatch.setattr(deep_stream, "compress_evidence", MagicMock(return_value=compressed))
    monkeypatch.setattr(deep_stream, "stream_report", fake_stream_report)
    monkeypatch.setattr(deep_stream, "_persist_deep_research_message", fake_persist)
    finalize_calls: dict = {}

    async def fake_finalize(run_info, status, error=None):
        finalize_calls["run_info"] = run_info
        return {"run_id": "x"}

    monkeypatch.setattr(deep_stream, "_finalize_qa_run", fake_finalize)
    calls["finalize"] = finalize_calls
    return calls


def _run_deep_stream(**kwargs) -> list[str]:
    from app.routers import chat as chat_router

    async def _collect() -> list[str]:
        user = SimpleNamespace(id=uuid4(), research_direction="object_detection")
        chunks = []
        async for chunk in chat_router._deep_research_event_stream(
            conversation_id=uuid4(),
            query="测试主题",
            current_user=user,
            effective_request_id="req-b",
            skip_user_message=False,
            stop_signal=SimpleNamespace(is_set=lambda: False),
            **kwargs,
        ):
            chunks.append(chunk)
        return chunks

    return asyncio.run(_collect())


def test_deep_stream_non_paper_intent_skips_academic_and_screening(monkeypatch):
    plan = {
        "queries": ["edge inference frameworks"],
        "fallback": False,
        "params": {
            "paper_intent": False,
            "limit": 5,
            "time_range": "2y",
            "screen_mode": "survey",
            "top_venues_only": True,
        },
        "params_source": "parsed",
        "elapsed_ms": 1,
    }
    calls = _stub_deep_env(monkeypatch, plan=plan)
    events = _parse_sse_events(_run_deep_stream())

    research = [payload for kind, payload in events if kind == "research"]
    planned = next(p for p in research if p["phase"] == "planned")
    assert "网页调研" in planned["detail"]
    assert planned["params"]["paper_intent"] is False
    assert calls["retrieve_kwargs"]["include_papers"] is False
    assert all(p["phase"] != "screening" or p.get("status") == "skipped" for p in research)
    assert not any(p["phase"] == "screened" for p in research)
    assert calls["write_mode"] == "survey"  # 数据集清单只对文献调研有意义
    assert events[-1][0] == "done"
    assert calls["persist_meta"]["plan"]["resolved_params"]["paper_intent"] is False


def test_deep_stream_paper_params_echoed_and_applied(monkeypatch):
    plan = {
        "queries": ["small object detection dataset"],
        "fallback": False,
        "params": {
            "paper_intent": True,
            "limit": 10,
            "time_range": "5y",
            "screen_mode": "dataset",
            "top_venues_only": True,
        },
        "params_source": "parsed",
        "elapsed_ms": 1,
    }
    calls = _stub_deep_env(monkeypatch, plan=plan)
    events = _parse_sse_events(_run_deep_stream())

    research = [payload for kind, payload in events if kind == "research"]
    planned = next(p for p in research if p["phase"] == "planned")
    assert "10 篇" in planned["detail"] and "近 5 年" in planned["detail"]
    assert "数据集调研" in planned["detail"] and "仅顶刊顶会" in planned["detail"]
    from datetime import datetime

    assert calls["screen_kwargs"]["limit"] == 10
    assert calls["screen_kwargs"]["year_from"] == datetime.now().year - 5
    assert calls["screen_kwargs"]["mode"] == "dataset"
    assert calls["screen_kwargs"]["top_venues_only"] is True
    assert calls["write_mode"] == "dataset"
    # 文献路径同样透传资料标题清单（观测详情页"本次回答使用的资料"）
    assert calls["finalize"]["run_info"]["context_titles"] == ["论文"]


def test_deep_stream_explicit_url_params_override_parsed(monkeypatch):
    plan = {
        "queries": ["q"],
        "fallback": False,
        "params": {
            "paper_intent": True,
            "limit": 10,
            "time_range": "5y",
            "screen_mode": "dataset",
            "top_venues_only": True,
        },
        "params_source": "parsed",
        "elapsed_ms": 1,
    }
    calls = _stub_deep_env(monkeypatch, plan=plan)
    events = _parse_sse_events(_run_deep_stream(paper_limit=7, deep_range="2y"))

    research = [payload for kind, payload in events if kind == "research"]
    planned = next(p for p in research if p["phase"] == "planned")
    assert "7 篇" in planned["detail"] and "近 2 年" in planned["detail"]
    from datetime import datetime

    assert calls["screen_kwargs"]["limit"] == 7
    assert calls["screen_kwargs"]["year_from"] == datetime.now().year - 2
