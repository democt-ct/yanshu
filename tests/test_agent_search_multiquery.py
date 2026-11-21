"""检索工具多 query 支持（P0-2）单测。

背景：模型「换 7 个说法搜 7 次」是循环搜索的主因。三个检索工具改为接受
`queries: string[]`：去重 → 并发（受限）→ 轮询合并 → 按 limit 截断。
"""

from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from app.services.agent_tools import (
    ToolContext,
    _search_knowledge,
    _search_web,
    _search_web_papers,
    merge_query_terms,
    paper_identity,
    round_robin_merge,
)


def _ctx() -> ToolContext:
    return ToolContext(db=MagicMock(), user_id=uuid4())


# ---------------------------------------------------------------------------
# 纯函数：合并 / 轮询去重
# ---------------------------------------------------------------------------


def test_merge_query_terms_dedupes_case_and_keeps_order():
    terms = merge_query_terms(
        "YOLOv8 改进", ["yolov8 改进 ", "小目标检测", "", "a"], cap=5, min_chars=2
    )
    assert terms[0] == "yolov8 改进"  # queries 优先，query 补位
    assert "小目标检测" in terms
    assert len(terms) == len({t.casefold() for t in terms})
    assert "a" not in terms  # 短于下限丢弃（网页搜索用 2）


def test_merge_query_terms_keeps_single_char_by_default():
    """本地/学术检索保留 1 字词，兼容既有行为。"""
    assert merge_query_terms("x", None, cap=5) == ["x"]


def test_merge_query_terms_caps_at_limit():
    terms = merge_query_terms(None, [f"query {i}" for i in range(10)], cap=3)
    assert terms == ["query 0", "query 1", "query 2"]


def test_round_robin_merge_interleaves_and_dedupes():
    groups = [
        [{"t": "a1"}, {"t": "a2"}],
        [{"t": "b1"}, {"t": "a1"}],
    ]
    merged = round_robin_merge(groups, limit=4, key_fn=lambda x: x["t"])
    # 轮询：a1, b1, a2（b1 的第二条 a1 与首条重复被丢弃）
    assert [m["t"] for m in merged] == ["a1", "b1", "a2"]


def test_paper_identity_prefers_stable_fields():
    assert paper_identity({"doi": "10.1/x"}).startswith("doi:")
    assert paper_identity({"url": "https://a"}).startswith("url:")
    assert paper_identity({"title": "T"}) == "title:t"
    assert paper_identity({}) == ""


# ---------------------------------------------------------------------------
# search_web：多词并发 + 合并去重
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_search_web_runs_each_query_and_merges():
    calls: list[str] = []

    async def fake_searxng(query, limit=6, time_range=None):
        calls.append(query)
        return [
            {"title": f"{query}-1", "url": f"https://example.com/{query}", "snippet": "s"},
            {"title": "shared", "url": "https://shared.example/x", "snippet": "s"},
        ]

    with patch("app.services.search_service.search_searxng", new=fake_searxng):
        payload = await _search_web(
            _ctx(), queries=["alpha", "beta"], limit=4
        )

    assert calls == ["alpha", "beta"]
    assert payload["ok"] is True
    assert payload["queries"] == ["alpha", "beta"]
    urls = [row["url"] for row in payload["results"]]
    assert urls.count("https://shared.example/x") == 1  # 跨词去重
    assert len(urls) <= 4


@pytest.mark.asyncio
async def test_search_web_rejects_empty_terms():
    payload = await _search_web(_ctx(), query=" ", queries=["a"])
    assert payload["ok"] is False
    assert "query 不能为空" in payload["error"]


# ---------------------------------------------------------------------------
# search_web_papers：只有首词访问浏览器源，单词失败不拖垮整批
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_search_web_papers_only_first_term_uses_browser_source():
    seen: list[tuple[str, str | None]] = []

    async def fake_academic(query, limit, **kwargs):
        seen.append((query, kwargs.get("browser_source")))
        if query == "boom":
            raise RuntimeError("source down")
        return {
            "papers": [
                {"title": f"{query} paper", "doi": f"10.1/{query}"},
                {"title": "shared", "doi": "10.1/shared"},
            ],
            "source_statuses": [],
            "source_contribution": {"openalex": 2},
        }

    with (
        patch("app.services.agent_tools.search_academic", new=fake_academic),
        patch(
            "app.services.agent_tools.load_storage_state",
            new=AsyncMock(return_value=None),
        ),
    ):
        payload = await _search_web_papers(
            _ctx(), queries=["alpha", "boom", "beta"], limit=5
        )

    assert [q for q, _ in seen] == ["alpha", "boom", "beta"]
    assert [src for _, src in seen] == ["x_mol", None, None]
    assert payload.get("ok") is not False  # 有部分结果就正常返回
    titles = [p["title"] for p in payload["papers"]]
    assert titles.count("shared") == 1
    assert payload["failed_queries"] == 1


@pytest.mark.asyncio
async def test_search_web_papers_all_failed_returns_error():
    async def fake_academic(query, limit, **kwargs):
        raise RuntimeError("down")

    with (
        patch("app.services.agent_tools.search_academic", new=fake_academic),
        patch(
            "app.services.agent_tools.load_storage_state",
            new=AsyncMock(return_value=None),
        ),
    ):
        payload = await _search_web_papers(_ctx(), query="alpha")

    assert payload["ok"] is False
    assert "所有来源均不可用" in payload["error"]


# ---------------------------------------------------------------------------
# search_knowledge：多词合并 + 按块去重 + 总条数截断
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_search_knowledge_merges_and_dedupes_chunks():
    class Chunk:
        def __init__(self, doc, idx, text):
            self.document_id = doc
            self.chunk_index = idx
            self.content = text
            self.chunk_metadata = {"doc_title": "paper"}

    # summarize_item / item_identity 按类名识别 DocumentChunk（真实模型即此名）
    Chunk.__name__ = "DocumentChunk"

    calls: list[str] = []

    async def fake_retrieve(db, query, user_id, **kwargs):
        calls.append(query)
        # 两个词都命中同一块 → 合并后只留一份
        return [Chunk("doc-1", 0, "shared"), Chunk("doc-1", 1, query)], []

    with (
        patch("app.services.agent_tools.retrieve_context", new=fake_retrieve),
        patch(
            "app.services.agent_tools.kg_service.get_profile",
            new=AsyncMock(return_value=None),
        ),
    ):
        payload = await _search_knowledge(_ctx(), queries=["alpha", "beta"], top_k=8)

    assert calls == ["alpha", "beta"]
    assert payload["queries"] == ["alpha", "beta"]
    keys = [
        (m["document_id"], m["chunk_index"]) for m in payload["matches"]
    ]
    assert len(keys) == len(set(keys))  # 跨词去重
    assert len(keys) <= 8

def test_tool_descriptions_quote_the_same_query_caps():
    """工具说明里的关键词上限必须来自同一个常量，防止文案与实现漂移。"""
    from app.services.agent_tools import MAX_QUERIES_PER_CALL, TOOL_REGISTRY

    for name, cap in MAX_QUERIES_PER_CALL.items():
        assert f"最多 {cap} 个" in TOOL_REGISTRY[name].description
