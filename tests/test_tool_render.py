"""工具结果定型（1A）：家族覆盖、字段稳定、失败语义。"""

from app.services.agent_tools import CHAT_AGENT_TOOLS
from app.services.tool_render import _BUILDERS, build_tool_render


def test_every_whitelisted_tool_has_a_render_family():
    """17 个白名单工具 + 子智能体都必须有定型，不允许落到 JSON 兜底。"""
    missing = set(CHAT_AGENT_TOOLS) - set(_BUILDERS)
    assert not missing, f"缺少定型：{sorted(missing)}"


def test_search_papers_lists_items_and_source_failures():
    render = build_tool_render(
        "search_web_papers",
        {
            "papers": [
                {"title": "Paper A", "year": 2024, "venue": "CVPR", "url": "https://a"},
                {"title": "Paper B", "year": 2023},
            ],
            "unavailable_sources": [{"id": "openalex", "status": "timeout"}],
        },
    )

    assert render["type"] == "list"
    assert "2 篇" in render["title"]
    assert render["items"][0]["title"] == "Paper A"
    assert render["items"][0]["meta"] == "2024 · CVPR"
    assert render["items"][0]["url"] == "https://a"
    assert "OpenAlex" in render["note"]


def test_search_knowledge_includes_chunk_meta():
    render = build_tool_render(
        "search_knowledge",
        {"matches": [{"doc_title": "Doc", "chunk_index": 3, "score": 0.873,
                      "content": "正文片段"}]},
    )

    assert render["type"] == "list"
    assert render["items"][0]["meta"] == "第 3 段 · 相关度 0.87"
    assert render["items"][0]["detail"] == "正文片段"


def test_list_documents_marks_attachments():
    render = build_tool_render(
        "list_documents",
        {"documents": [{"title": "P", "file_type": "pdf", "year": 2022, "attached": True}]},
    )

    assert render["type"] == "list"
    assert render["items"][0]["badge"] == "本轮附件"
    assert render["items"][0]["meta"] == "pdf · 2022"


def test_read_document_marks_truncation():
    render = build_tool_render(
        "read_document",
        {"found": True, "title": "T", "full_text": "x" * 500, "chars": 500,
         "truncated": True},
    )

    assert render["type"] == "document"
    assert render["title"] == "T"
    assert "已截断" in render["meta"]
    assert len(render["text"]) <= 1201


def test_fetch_web_page_carries_link():
    render = build_tool_render(
        "fetch_web_page",
        {"ok": True, "title": "Page", "final_url": "https://x", "status": 200,
         "content": "body", "truncated": False},
    )

    assert render["type"] == "web"
    assert render["url"] == "https://x"
    assert render["meta"] == "HTTP 200"


def test_analyze_image_returns_description():
    render = build_tool_render(
        "analyze_image", {"ok": True, "description": "一张折线图", "model": "m"}
    )

    assert render["type"] == "image"
    assert render["text"] == "一张折线图"
    assert render["meta"] == "m"


def test_run_code_exec_terminal_and_artifacts():
    render = build_tool_render(
        "run_code",
        {
            "exit_code": 0,
            "timed_out": False,
            "stdout": "hello",
            "stderr": "",
            "duration_ms": 120,
            "artifacts": [{"filename": "a.pptx", "url": "/agent/artifacts/u/r/a.pptx",
                           "size_bytes": 10}],
        },
    )

    assert render["type"] == "exec"
    assert render["title"] == "执行完成"
    assert render["terminal"] == "hello"
    assert render["meta"] == "120ms"
    assert render["artifacts"][0]["filename"] == "a.pptx"


def test_run_shell_timeout_is_visible():
    render = build_tool_render(
        "run_shell",
        {"exit_code": None, "timed_out": True, "stdout": "partial",
         "error": "命令执行超过 20s 被终止"},
    )

    assert render["type"] == "exec"
    assert render["title"] == "执行超时"
    assert "超过 20s" in render["note"]


def test_saved_family_shapes():
    note = build_tool_render("save_note", {"note_id": "1", "title": "N", "tags": ["a"]})
    assert note["type"] == "saved" and "N" in note["text"] and "a" in note["text"]

    library = build_tool_render(
        "save_to_library", {"ok": True, "saved": True, "message": "已入库：《X》"}
    )
    assert library["type"] == "saved" and "已入库" in library["text"]

    moved = build_tool_render(
        "move_documents", {"ok": True, "moved": 3, "library": "检测"}
    )
    assert moved["type"] == "saved" and "3 篇" in moved["text"]

    citation = build_tool_render(
        "export_citation", {"bibtex": "@article{x}", "gbt7714": "X. 2020."}
    )
    assert citation["type"] == "saved"
    assert "BibTeX" in citation["text"] and "GB/T 7714" in citation["text"]


def test_artifact_pages_are_listed():
    render = build_tool_render(
        "read_artifact",
        {
            "found": True,
            "filename": "a.pptx",
            "type": "pptx",
            "total_pages": 2,
            "pages": [
                {"page": 1, "title": "封面", "texts": ["副标题"]},
                {"page": 2, "title": "方法", "texts": []},
            ],
        },
    )

    assert render["type"] == "artifact"
    assert render["meta"] == "pptx · 2 页"
    assert "第 1 页 · 封面" in render["items"][0]["title"]


def test_meta_family_load_tools_and_skill():
    tools = build_tool_render(
        "load_tools", {"ok": True, "loaded": ["run_shell"], "unknown": []}
    )
    assert tools["type"] == "meta" and "run_shell" in tools["text"]

    skill = build_tool_render(
        "load_skill",
        {"found": True, "skill": "nature-writing", "content": "方法论" * 100},
    )
    assert skill["type"] == "meta"
    assert "nature-writing" in skill["title"]
    assert len(skill["text"]) <= 601


def test_subagent_summary_and_budget_meta():
    render = build_tool_render(
        "spawn_subagent",
        {"title": "A 方向", "summary": "结论", "rounds": 2, "used_tokens": 100},
    )

    assert render["type"] == "subagent"
    assert render["title"] == "A 方向"
    assert render["text"] == "结论"
    assert "2 轮" in render["meta"] and "100 tokens" in render["meta"]


def test_failures_render_as_error():
    assert build_tool_render("run_code", {"error": "boom"}, ok=False)["type"] == "error"
    assert (
        build_tool_render("fetch_web_page", {"ok": False, "error": "内网地址"})["type"]
        == "error"
    )
    assert (
        build_tool_render("read_document", {"found": False, "error": "未找到"})["type"]
        == "error"
    )


def test_unknown_tool_falls_back_to_text():
    render = build_tool_render("mystery", {"a": 1})
    assert render["type"] == "meta"
    assert '"a": 1' in render["text"]
