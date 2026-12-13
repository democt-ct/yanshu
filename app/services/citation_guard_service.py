"""企业规范与文档核查：强制引用锚点校验、低分拒答判定与跨版本冲突检测。

全部采用确定性规则实现，零额外 LLM 成本：
- 锚点格式：`[doc_id#p页码#c分块]` 或 `[doc_id#c分块]`；
- 低分拒答：零命中或最高相似度 < 0.20 时强制拒答；[0.20, 0.35) 低相关带
  保留正文仅加低置信告警与顶部温和提示，交人工复核；
- 跨版本冲突：同一标题/规范编号存在多个不同 `version` 时标出冲突；
- 后置核查：校验回答里的引用锚点是否全部真实存在于检索证据池中。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

DEFAULT_MIN_EVIDENCE_SCORE = 0.35
# 强制拒答的硬下限（2026-12-13 分级改造）：零命中或最高分低于该值才覆盖为拒答；
# [0.20, min_score) 的低相关带改为「保留正文 + 低置信告警 + 顶部温和提示」，
# 交人工复核——原「一低于 0.35 就销毁好回答」的口径误杀率过高。
FORCED_ABSTAIN_SCORE = 0.20

# 支持 [abc12345#p3#c2]、[doc-01#c0] 等锚点格式
ANCHOR_RE = re.compile(r"\[([A-Za-z0-9_-]{2,64}(?:#p\d+)?#c\d+)\]")
INDEX_CITATION_RE = re.compile(r"\[(\d{1,3})\]")

ABSTENTION_PHRASES = (
    "当前文档未覆盖",
    "未在文档中找到",
    "知识库中未找到",
    "知识库里没有找到",
    "未检索到相关依据",
    "证据不足",
    "无法依据现有文档",
    "文档未提及",
    "缺乏足够依据",
    "没有找到相关依据",
)


@dataclass
class EvidenceAssessment:
    """检索证据充分性评估结果。"""

    sufficient: bool
    match_count: int
    top_score: float | None
    min_score_threshold: float
    version_conflicts: list[dict[str, Any]] = field(default_factory=list)
    missing_version_docs: list[str] = field(default_factory=list)
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "sufficient": self.sufficient,
            "match_count": self.match_count,
            "top_score": self.top_score,
            "min_score_threshold": self.min_score_threshold,
            "version_conflicts": self.version_conflicts,
            "missing_version_docs": self.missing_version_docs,
            "reason": self.reason,
        }


@dataclass
class CitationVerificationResult:
    """回答后置引用与合规核查结果。"""

    passed: bool
    cited_anchors: list[str] = field(default_factory=list)
    ungrounded_anchors: list[str] = field(default_factory=list)
    ungrounded_numeric_citations: list[str] = field(default_factory=list)
    missing_citation: bool = False
    should_abstain: bool = False
    abstained: bool = False
    version_conflicts: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    final_answer: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "cited_anchors": self.cited_anchors,
            "ungrounded_anchors": self.ungrounded_anchors,
            "ungrounded_numeric_citations": self.ungrounded_numeric_citations,
            "missing_citation": self.missing_citation,
            "should_abstain": self.should_abstain,
            "abstained": self.abstained,
            "version_conflicts": self.version_conflicts,
            "warnings": self.warnings,
        }


def build_citation_anchor(
    document_id: Any,
    chunk_index: Any,
    page_num: Any = None,
) -> str:
    """生成规范化的确定性引用锚点：`[doc_id#p页码#c分块]` 或 `[doc_id#c分块]`。"""
    raw_id = str(document_id or "").strip()
    short_id = raw_id[:8] if len(raw_id) > 12 else (raw_id or "doc")
    c_idx = 0 if chunk_index is None else chunk_index
    if page_num is not None and str(page_num).strip().isdigit():
        return f"[{short_id}#p{int(str(page_num).strip())}#c{c_idx}]"
    return f"[{short_id}#c{c_idx}]"


def extract_citation_anchors(text: str) -> list[str]:
    """抽取回答中去重保序的 `[doc_id#...#cN]` 引用锚点（不含外层方括号）。"""
    seen: set[str] = set()
    out: list[str] = []
    for match in ANCHOR_RE.finditer(text or ""):
        anchor = match.group(1)
        if anchor not in seen:
            seen.add(anchor)
            out.append(anchor)
    return out


def is_abstention_answer(text: str) -> bool:
    """判断回答是否已明确执行无证据拒答。"""
    normalized = (text or "").strip()
    if not normalized:
        return False
    return any(phrase in normalized for phrase in ABSTENTION_PHRASES)


def detect_version_conflicts(matches: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """检测同一文档标题下是否存在多个不同版本号的片段。"""
    by_title: dict[str, set[str]] = {}
    display_titles: dict[str, str] = {}
    for item in matches:
        title = str(item.get("doc_title") or "").strip()
        version = str(item.get("version") or "").strip()
        if not title or title.casefold() in {"(untitled)", "未知标题"} or not version:
            continue
        normalized_title = " ".join(title.casefold().split())
        display_titles.setdefault(normalized_title, title)
        by_title.setdefault(normalized_title, set()).add(version)

    conflicts: list[dict[str, Any]] = []
    for title, versions in by_title.items():
        if len(versions) > 1:
            conflicts.append({"doc_title": display_titles[title], "versions": sorted(versions)})
    return conflicts


def assess_retrieval_evidence(
    matches: list[dict[str, Any]],
    *,
    min_score: float = DEFAULT_MIN_EVIDENCE_SCORE,
) -> EvidenceAssessment:
    """根据检索命中数、最高相关度与版本信息评估证据充分性。"""
    if not matches:
        return EvidenceAssessment(
            sufficient=False,
            match_count=0,
            top_score=None,
            min_score_threshold=min_score,
            reason="知识库未检索到任何匹配片段，建议拒答并提示补充文档或精确型号。",
        )

    scores: list[float] = []
    missing_ver: list[str] = []
    seen_missing: set[str] = set()
    for item in matches:
        score = item.get("score")
        if isinstance(score, (int, float)):
            scores.append(float(score))
        title = str(item.get("doc_title") or "").strip()
        if (
            item.get("type") == "chunk"
            and title
            and title.casefold() not in {"(untitled)", "未知标题"}
            and not item.get("version")
            and title not in seen_missing
        ):
            seen_missing.add(title)
            missing_ver.append(title)

    top_score = round(max(scores), 3) if scores else None
    conflicts = detect_version_conflicts(matches)
    if top_score is not None and top_score < min_score:
        return EvidenceAssessment(
            sufficient=False,
            match_count=len(matches),
            top_score=top_score,
            min_score_threshold=min_score,
            version_conflicts=conflicts,
            missing_version_docs=missing_ver,
            reason=(
                f"检索最高相关度 {top_score:.3f} 低于阈值 {min_score:.2f}，"
                "当前文档可能未覆盖该依据，建议拒答。"
            ),
        )

    return EvidenceAssessment(
        sufficient=True,
        match_count=len(matches),
        top_score=top_score,
        min_score_threshold=min_score,
        version_conflicts=conflicts,
        missing_version_docs=missing_ver,
        reason="证据充分",
    )


def verify_answer_citations(
    answer: str,
    matches: list[dict[str, Any]],
    *,
    strict: bool = False,
    min_score: float = DEFAULT_MIN_EVIDENCE_SCORE,
    has_code_computation: bool = False,
    has_non_retrieval_evidence: bool = False,
    skip_forced_abstain: bool = False,
) -> CitationVerificationResult:
    """对最终回答执行确定性后置引用与合规核查。

    Args:
        answer: 模型生成的最终文本。
        matches: 本轮 `search_knowledge` 返回的所有匹配条目。
        strict: 企业核查模式下为 True，启用未拒答拦截与强引用告警。
        min_score: 检索最低相关性阈值。
        has_code_computation: 本轮是否通过沙箱代码完成了独立计算（纯数据表计算不强制要求文档检索命中）。
        has_non_retrieval_evidence: 本轮是否有非文本检索的合法事实/上下文来源
            （`list_documents` / `analyze_image` / `search_conversation_history` 成功调用），
            视为有据，不再触发「无证据拒答」误杀。
        skip_forced_abstain: 跳过强制拒答覆盖（纯寒暄/系统能力询问轮）；
            锚点真伪、编号引用等其余核查照常执行。
    """
    assessment = assess_retrieval_evidence(matches, min_score=min_score)
    abstained = is_abstention_answer(answer)
    cited = extract_citation_anchors(answer)

    valid_anchors: set[str] = set()
    for item in matches:
        anchor = str(item.get("citation_anchor") or "").strip()
        if anchor.startswith("[") and anchor.endswith("]"):
            valid_anchors.add(anchor[1:-1])
        elif anchor:
            valid_anchors.add(anchor)

    ungrounded = [a for a in cited if a not in valid_anchors]
    warnings: list[str] = []
    final_answer = answer or ""

    # 两档分级：零命中或 top < FORCED_ABSTAIN_SCORE 才强制拒答；
    # 有命中且 [FORCED_ABSTAIN_SCORE, min_score) 属低相关带——保留正文只告警。
    hard_insufficient = assessment.match_count == 0 or (
        assessment.top_score is not None
        and assessment.top_score < FORCED_ABSTAIN_SCORE
    )
    soft_low_relevance = (not assessment.sufficient) and not hard_insufficient
    should_abstain = (
        strict
        and not skip_forced_abstain
        and not has_code_computation
        and not has_non_retrieval_evidence
        and hard_insufficient
    )

    if should_abstain and not abstained:
        warnings.append(assessment.reason or "检索证据不足，已触发无证据拒答保护。")
        final_answer = (
            "当前文档未覆盖该依据，无法给出确定结论。\n\n"
            f"> 核查说明：{assessment.reason}\n"
            "> 建议：请补充对应版本的规范/手册文档，或提供更具体的型号、条款编号后重新核查。"
        )
        return CitationVerificationResult(
            passed=False,
            cited_anchors=cited,
            ungrounded_anchors=ungrounded,
            missing_citation=False,
            should_abstain=True,
            abstained=True,
            version_conflicts=assessment.version_conflicts,
            warnings=warnings,
            final_answer=final_answer,
        )

    # 低相关带：只在「原本会被销毁」的场景下加温和提示；模型自己已拒答、
    # 或有代码计算/非检索证据兜底时保持原样，不叠加新告警。
    low_confidence_notice = (
        strict
        and not abstained
        and soft_low_relevance
        and not skip_forced_abstain
        and not has_code_computation
        and not has_non_retrieval_evidence
    )
    if low_confidence_notice:
        hint = (
            f"检索最高相关度 {assessment.top_score:.3f} 低于置信阈值 {min_score:.2f}，"
            "以下回答与知识库证据相关性较弱，请人工复核后再采用。"
        )
        warnings.append(hint)
        final_answer = f"> ⚠️ **低相关度核查提示**：{hint}\n\n{final_answer}"

    if ungrounded:
        warnings.append(
            f"检测到 {len(ungrounded)} 处未在检索证据池中出现的引用锚点："
            + "、".join(f"[{a}]" for a in ungrounded[:5])
        )

    numeric_citations = INDEX_CITATION_RE.findall(answer or "") if strict and not abstained else []
    if numeric_citations:
        warnings.append(
            "检测到普通编号引用 ["
            + "、".join(numeric_citations[:5])
            + "]，企业模式必须使用可映射原文的 [doc_id#p页码#c分块] 锚点。"
        )

    has_any_citation = bool(cited)
    missing_citation = (
        strict
        and not abstained
        and assessment.sufficient
        and not has_any_citation
        and (not has_code_computation or bool(matches))
    )
    if missing_citation:
        warnings.append("回答未包含显式引用锚点，请对照检索来源核验原文。")

    if assessment.version_conflicts:
        conflict_desc = "；".join(
            f"《{c['doc_title']}》存在多版本（{' / '.join(c['versions'])}）"
            for c in assessment.version_conflicts
        )
        warnings.append(f"跨版本冲突提示：{conflict_desc}，请确认当前适用版本。")

    if strict and warnings:
        notice = "\n".join(f"- {w}" for w in warnings)
        final_answer = f"{final_answer.rstrip()}\n\n---\n**合规核查提示**：\n{notice}"

    passed = (not ungrounded) and (not numeric_citations) and (not missing_citation)
    if low_confidence_notice:
        # 低相关带不算通过：保留正文供人工复核，但不放行为「已核实」结论。
        passed = False
    return CitationVerificationResult(
        passed=passed,
        cited_anchors=cited,
        ungrounded_anchors=ungrounded,
        ungrounded_numeric_citations=numeric_citations,
        missing_citation=missing_citation,
        should_abstain=should_abstain,
        abstained=abstained,
        version_conflicts=assessment.version_conflicts,
        warnings=warnings,
        final_answer=final_answer,
    )
