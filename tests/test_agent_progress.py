"""断点续跑（2026-11-19）：中断轮进度摘要生成 + 下一轮装配注入。

背景：智能体被断线/停止后落库只剩一句"已中断"，之前已精读的文献要点、
子智能体结论全部丢失，用户重发等于从头再跑。这里测纯函数部分：
摘要生成（分节/去重/None）与历史注入（只注入最近一条存档、不改入参）。
"""

from __future__ import annotations

from app.services.chat_helpers import (
    build_agent_progress_summary,
    inject_progress_summaries,
)


def _read_doc(doc_id: str, title: str, text: str = "全文开头。") -> dict:
    return {
        "tool": "read_document",
        "result": {
            "found": True,
            "document_id": doc_id,
            "title": title,
            "full_text": text,
            "chars": len(text),
            "truncated": False,
        },
    }


def test_summary_none_when_no_reusable_results() -> None:
    assert build_agent_progress_summary(None) is None
    assert build_agent_progress_summary([]) is None
    # 只有失败/未命中的工具结果，没有可复用内容
    assert (
        build_agent_progress_summary(
            [
                {"tool": "read_document", "result": {"found": False, "error": "未找到"}},
                {"tool": "search_web_papers", "result": {"papers": []}},
            ]
        )
        is None
    )


def test_summary_includes_read_documents_deduplicated() -> None:
    results = [
        _read_doc("d-1", "SurfDETR", "PCB 缺陷检测，纹理感知注意力。"),
        # 同一篇重复精读（缓存命中也回喂）只记一次
        _read_doc("d-1", "SurfDETR", "PCB 缺陷检测，纹理感知注意力。"),
        _read_doc("d-2", "AM-DETR", "自适应多粒度检测 Transformer。"),
    ]
    summary = build_agent_progress_summary(results)

    assert summary is not None
    assert "已精读的文献" in summary
    assert "《SurfDETR》" in summary and "《AM-DETR》" in summary
    assert "document_id=d-1" in summary
    # 同篇只出现一次
    assert summary.count("《SurfDETR》") == 1


def test_summary_includes_subagent_and_search_findings() -> None:
    results = [
        {
            "tool": "spawn_subagent",
            "result": {
                "title": "精读SurfDETR",
                "summary": "两篇文献的对比：SurfDETR 在 mAP50 上领先 2.3%。",
            },
        },
        # 子任务没给出结论的不进摘要
        {
            "tool": "spawn_subagent",
            "result": {
                "title": "精读失败",
                "summary": "（子任务没有给出结论，请在最终回答里自行补足）",
            },
        },
        {
            "tool": "search_web_papers",
            "result": {
                "papers": [
                    {"title": "Paper A", "url": "https://a.example/1"},
                    {"title": "Paper A", "url": "https://a.example/1"},  # 去重
                    {"title": "Paper B", "url": ""},
                ]
            },
        },
        {
            "tool": "search_knowledge",
            "result": {
                "matches": [
                    {"type": "chunk", "doc_title": "本地文献X", "document_id": "dx"},
                    {"type": "chunk", "doc_title": "本地文献X", "document_id": "dx"},
                    {"type": "wiki", "title": "Wiki页"},  # wiki 不进清单
                ]
            },
        },
    ]
    summary = build_agent_progress_summary(results)

    assert "子智能体已完成的结论" in summary
    assert "精读SurfDETR" in summary
    assert "mAP50" in summary
    assert "没有给出结论" not in summary
    assert "联网检索发现的论文" in summary
    assert summary.count("Paper A") == 1
    assert "本地库检索命中的文献" in summary
    assert summary.count("本地文献X") == 1


def test_summary_includes_artifacts_from_sandbox_runs() -> None:
    results = [
        {
            "tool": "run_shell",
            "result": {"ok": True, "artifacts": [{"filename": "综述.pptx"}]},
        },
        {
            "tool": "run_code",
            "result": {"ok": True, "artifacts": [{"filename": "综述.pptx"}]},
        },
    ]
    summary = build_agent_progress_summary(results)

    assert "已生成的文件" in summary
    assert summary.count("综述.pptx") == 1


def test_summary_truncates_to_budget() -> None:
    big_text = "字" * 400
    results = [_read_doc(f"d-{i}", f"文献{i}", big_text) for i in range(30)]
    summary = build_agent_progress_summary(results)

    assert summary is not None
    assert len(summary) <= 3000 + len("\n…（超长截断）")
    assert "超长截断" in summary


def test_inject_only_latest_summary_and_keep_input_intact() -> None:
    messages = [
        {"id": "u1", "role": "user", "content": "做PPT", "meta": {}},
        {
            "id": "a1",
            "role": "assistant",
            "content": "（已中断）",
            "meta": {"progress_summary": "早期存档"},
        },
        {"id": "u2", "role": "user", "content": "继续", "meta": {}},
        {
            "id": "a2",
            "role": "assistant",
            "content": "已按停止键中断。",
            "meta": {"progress_summary": "已精读《SurfDETR》……"},
        },
    ]
    enriched = inject_progress_summaries(messages)

    # 只注入最近一条（a2），更早的存档交给既有压缩机制
    joined = "\n".join(m["content"] for m in enriched)
    assert "已精读《SurfDETR》" in joined
    assert "进度存档" in enriched[-1]["content"]
    assert "早期存档" not in joined
    # 不修改入参（a1 原文仍在，但未注入）
    assert messages[-1]["content"] == "已按停止键中断。"
    # 无摘要的消息原样保留
    assert enriched[0]["content"] == "做PPT"


def test_inject_noop_without_summaries() -> None:
    messages = [
        {"id": "u1", "role": "user", "content": "问题", "meta": {}},
        {"id": "a1", "role": "assistant", "content": "回答", "meta": {}},
    ]
    enriched = inject_progress_summaries(messages)
    assert [m["content"] for m in enriched] == ["问题", "回答"]

# ---------------------------------------------------------------------------
# 跨轮续跑（P2）：上一轮台账 → 「继续」时不重复检索
# ---------------------------------------------------------------------------


def test_resume_ledger_note_on_continuation() -> None:
    from app.services.chat_helpers import resume_ledger_note

    meta = {
        "turn_state": {
            "searched_queries": ["LIAUNet", "损失信息聚合网络"],
            "evidence_total": 5,
        }
    }
    note = resume_ledger_note("继续上面的任务", meta)
    assert note is not None
    assert "LIAUNet" in note
    assert "已有证据 5 条" in note
    assert "不要重复检索" in note


def test_resume_ledger_note_skips_new_topic() -> None:
    """新话题不注入旧关键词：把旧词当成本轮约束比漏注入更糟。"""
    from app.services.chat_helpers import resume_ledger_note

    meta = {"turn_state": {"searched_queries": ["LIAUNet"], "evidence_total": 1}}
    assert resume_ledger_note("帮我看看这篇新论文", meta) is None


def test_resume_ledger_note_requires_ledger() -> None:
    from app.services.chat_helpers import resume_ledger_note

    assert resume_ledger_note("继续", None) is None
    assert resume_ledger_note("继续", {"mode": "agent"}) is None
    assert resume_ledger_note("继续", {"turn_state": {"searched_queries": []}}) is None
