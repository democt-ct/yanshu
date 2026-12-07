"""企业规范强引用锚定、低分拒答与跨版本冲突检测单测。"""

from app.services.agent_tool_helpers import summarize_item
from app.services.citation_guard_service import (
    assess_retrieval_evidence,
    build_citation_anchor,
    detect_version_conflicts,
    extract_citation_anchors,
    verify_answer_citations,
)


def test_build_and_extract_citation_anchors():
    anchor = build_citation_anchor("12345678-aaaa-bbbb", 3, page_num=12)
    assert anchor == "[12345678#p12#c3]"
    anchor_no_page = build_citation_anchor("doc01", 0)
    assert anchor_no_page == "[doc01#c0]"

    extracted = extract_citation_anchors(
        "依据规范 [12345678#p12#c3] 与补充说明 [doc01#c0]，重复 [12345678#p12#c3] 应去重。"
    )
    assert extracted == ["12345678#p12#c3", "doc01#c0"]


def test_summarize_item_carries_enterprise_metadata():
    class DocumentChunk:
        document_id = "abcd1234-5678-90ef"
        chunk_index = 4
        content = "安全阀开启压力不得超过 1.25 MPa"
        chunk_metadata = {
            "doc_title": "设备维护规范",
            "page_num": 7,
            "version": "v2.1",
            "doc_category": "技术规范",
            "block_type": "table",
        }
        similarity = 0.8123

    summary = summarize_item(DocumentChunk())
    assert summary["citation_anchor"] == "[abcd1234#p7#c4]"
    assert summary["page_num"] == 7
    assert summary["version"] == "v2.1"
    assert summary["doc_category"] == "技术规范"
    assert summary["block_type"] == "table"
    assert summary["score"] == 0.812


def test_low_score_triggers_abstention_in_strict_mode():
    low_matches = [
        {
            "type": "chunk",
            "doc_title": "设备维护规范",
            "citation_anchor": "[doc1#p2#c1]",
            "score": 0.18,
            "version": "v1.0",
        }
    ]
    assessment = assess_retrieval_evidence(low_matches, min_score=0.35)
    assert not assessment.sufficient
    assert assessment.top_score == 0.18

    verdict = verify_answer_citations(
        "该设备建议直接升温至 500℃ 运行。",
        low_matches,
        strict=True,
        min_score=0.35,
    )
    assert not verdict.passed
    assert verdict.should_abstain is True
    assert "当前文档未覆盖该依据" in verdict.final_answer


def test_ungrounded_anchor_and_version_conflict_flagged():
    matches = [
        {
            "type": "chunk",
            "doc_title": "焊接工艺规程",
            "citation_anchor": "[spec01#p3#c1]",
            "score": 0.78,
            "version": "v1.0",
        },
        {
            "type": "chunk",
            "doc_title": "焊接工艺规程",
            "citation_anchor": "[spec02#p5#c2]",
            "score": 0.74,
            "version": "v2.0",
        },
    ]
    conflicts = detect_version_conflicts(matches)
    assert len(conflicts) == 1
    assert conflicts[0]["versions"] == ["v1.0", "v2.0"]

    verdict = verify_answer_citations(
        "依据 [spec01#p3#c1] 与伪造锚点 [fake99#p9#c9] 执行。",
        matches,
        strict=True,
    )
    assert not verdict.passed
    assert verdict.ungrounded_anchors == ["fake99#p9#c9"]
    assert len(verdict.version_conflicts) == 1
    assert "跨版本冲突提示" in verdict.final_answer


def _high_score_match():
    return {
        "type": "chunk",
        "doc_title": "设备维护规范",
        "document_id": "12345678-aaaa-bbbb",
        "citation_anchor": "[12345678#p7#c4]",
        "score": 0.82,
        "version": "v2.1",
    }


def test_numeric_citation_is_not_accepted_as_grounded_anchor():
    verdict = verify_answer_citations(
        "设备电压上限为 220V [1]。",
        [_high_score_match()],
        strict=True,
    )

    assert not verdict.passed
    assert verdict.missing_citation is True
    assert verdict.ungrounded_numeric_citations == ["1"]
    assert "必须使用可映射原文" in verdict.final_answer


def test_valid_anchor_does_not_hide_extra_unmapped_numeric_citation():
    verdict = verify_answer_citations(
        "依据 [12345678#p7#c4]，另有未经核实的数据 [99]。",
        [_high_score_match()],
        strict=True,
    )

    assert not verdict.passed
    assert verdict.ungrounded_anchors == []
    assert verdict.ungrounded_numeric_citations == ["99"]


def test_pure_code_computation_can_answer_without_document_citation():
    verdict = verify_answer_citations(
        "原始表格 3 行的电压合计为 660V。",
        [],
        strict=True,
        has_code_computation=True,
    )

    assert verdict.passed is True
    assert verdict.missing_citation is False


def test_code_computation_does_not_erase_retrieval_citation_requirement():
    verdict = verify_answer_citations(
        "代码计算结果为 660V，规范允许该数值。",
        [_high_score_match()],
        strict=True,
        has_code_computation=True,
    )

    assert not verdict.passed
    assert verdict.missing_citation is True
