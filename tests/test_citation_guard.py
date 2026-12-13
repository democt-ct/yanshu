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


def test_zero_hits_still_forces_abstention_without_any_evidence():
    """业务提问 + 0 工具调用/0 命中：强制拒答不放水。"""
    verdict = verify_answer_citations(
        "该型号安全阀的整定压力为 1.25 MPa。",
        [],
        strict=True,
    )

    assert verdict.passed is False
    assert verdict.should_abstain is True
    assert verdict.abstained is True
    assert "当前文档未覆盖该依据" in verdict.final_answer


def test_non_retrieval_evidence_prevents_forced_abstention():
    """list_documents / analyze_image / search_conversation_history 属合法
    事实/上下文来源：查目录、看图、回查历史不被误杀成「无证据拒答」。"""
    answer = "当前文档库共收录 12 份规范，其中 3 份涉及安全阀校验。"
    verdict = verify_answer_citations(
        answer,
        [],
        strict=True,
        has_non_retrieval_evidence=True,
    )

    assert verdict.passed is True
    assert verdict.should_abstain is False
    assert verdict.final_answer == answer  # 正文未被改写


def test_soft_low_score_keeps_answer_with_low_relevance_notice():
    """有命中且 0.20 <= top_score < 0.35：保留正文，只加低置信告警。"""
    soft_matches = [
        {
            "type": "chunk",
            "doc_title": "设备维护规范",
            "citation_anchor": "[doc9#p1#c0]",
            "score": 0.27,
            "version": "v1.0",
        }
    ]
    answer = "该规范建议的校验周期约为 12 个月。"
    verdict = verify_answer_citations(answer, soft_matches, strict=True)

    assert verdict.passed is False
    assert verdict.should_abstain is False
    assert answer in verdict.final_answer  # 原回答未被销毁
    assert "低相关度核查提示" in verdict.final_answer  # 顶部温和提示
    assert any("低于置信阈值" in w for w in verdict.warnings)


def test_score_at_forced_floor_boundary_enters_soft_zone():
    """top_score == 0.20 属低相关带（>= 0.20），不再强制拒答。"""
    boundary_matches = [
        {
            "type": "chunk",
            "doc_title": "设备维护规范",
            "citation_anchor": "[doc9#p2#c1]",
            "score": 0.20,
            "version": "v1.0",
        }
    ]
    verdict = verify_answer_citations("周期约为 12 个月。", boundary_matches, strict=True)

    assert verdict.should_abstain is False
    assert "低相关度核查提示" in verdict.final_answer


def test_skip_forced_abstain_still_intercepts_fabricated_anchors():
    """寒暄轮跳过强制拒答，但伪造锚点无论何种情况照常拦截告警。"""
    verdict = verify_answer_citations(
        "你好！依据 [fake99#p9#c9] 一切正常。",
        [],
        strict=True,
        skip_forced_abstain=True,
    )

    assert verdict.should_abstain is False  # 不强制拒答
    assert verdict.ungrounded_anchors == ["fake99#p9#c9"]  # 伪造锚点照常拦
    assert verdict.passed is False


def test_code_computation_does_not_erase_retrieval_citation_requirement():
    verdict = verify_answer_citations(
        "代码计算结果为 660V，规范允许该数值。",
        [_high_score_match()],
        strict=True,
        has_code_computation=True,
    )

    assert not verdict.passed
    assert verdict.missing_citation is True
