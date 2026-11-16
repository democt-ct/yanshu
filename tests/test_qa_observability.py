"""问答质量观测（P0-4）单元测试：token 映射与 Agent 命中汇总。"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from app.services import chat_helpers


def test_finalize_qa_run_maps_tokens_to_columns(monkeypatch: Any) -> None:
    recorded: dict[str, Any] = {}

    async def fake_record(fields: dict[str, Any]) -> None:
        recorded.update(fields)

    monkeypatch.setattr(chat_helpers, "record_qa_run", fake_record)
    run_info = {
        "t0": time.perf_counter(),
        "request_id": "req-test",
        "tokens": {"prompt_tokens": 112926, "completion_tokens": 8799},
        "chunks_count": 3,
    }

    payload = asyncio.run(chat_helpers._finalize_qa_run(run_info, "completed"))

    assert recorded["prompt_tokens"] == 112926
    assert recorded["completion_tokens"] == 8799
    assert recorded["chunks_count"] == 3
    # tokens 是内部键，不能漏进 QaRun 构造
    assert "tokens" not in recorded
    assert payload["status"] == "completed"
    assert payload["chunks_count"] == 3


def test_summarize_agent_tool_results_counts_and_dedupes() -> None:
    chunk_match = {
        "type": "chunk",
        "document_id": "doc-1",
        "chunk_index": 3,
        "doc_title": "SurfDETR",
    }
    wiki_match = {"type": "wiki", "title": "AM-DETR", "slug": "am-detr"}
    tool_results = [
        {
            "tool": "search_knowledge",
            "result": {"matches": [chunk_match, wiki_match]},
        },
        # 同一 chunk 被多轮检索重复命中：计数不应翻倍
        {
            "tool": "search_knowledge",
            "result": {"matches": [chunk_match]},
        },
        {
            "tool": "search_web_papers",
            "result": {
                "papers": [
                    {"title": "A PCB Defect Review"},
                    {"title": "A PCB Defect Review"},
                ]
            },
        },
        # 无关工具/异常载荷：跳过，不炸
        {"tool": "list_documents", "result": {"documents": [{"id": "1"}]}},
        {"tool": "read_document", "result": {"found": True, "title": "t"}},
        {"tool": "search_web_papers", "result": None},
    ]

    summary = chat_helpers.summarize_agent_tool_results(tool_results)

    assert summary["chunks_count"] == 1
    assert summary["wiki_count"] == 1
    assert summary["web_papers_count"] == 1
    assert "文献《SurfDETR》" in summary["context_titles"]
    assert "知识库《AM-DETR》" in summary["context_titles"]
    assert "论文《A PCB Defect Review》" in summary["context_titles"]
    assert len(summary["context_titles"]) == len(set(summary["context_titles"]))


def test_summarize_agent_tool_results_handles_empty() -> None:
    summary = chat_helpers.summarize_agent_tool_results(None)

    assert summary == {
        "chunks_count": 0,
        "wiki_count": 0,
        "web_papers_count": 0,
        "context_titles": [],
    }


def test_degraded_notice_matches_reason() -> None:
    from app.routers.chat import _degraded_notice

    both = _degraded_notice(["embedding", "rerank"])
    rerank_only = _degraded_notice(["rerank"])
    embedding_only = _degraded_notice(["embedding"])

    assert "语义检索与精排" in both
    assert "精排降级" in rerank_only
    assert "关键词检索" in embedding_only
    # 兼容历史数据：没有 reasons 时按 embedding 降级文案展示
    assert _degraded_notice(None) == embedding_only
