"""阶段 3/4 回归：证据闸门、记忆分层、升级判定、联网触发打分。"""

from uuid import uuid4

from app.models.document import derive_memory_kind
from app.routers.chat import _evidence_all_metadata_only

# ---------------------------------------------------------------------------
# 3.1 证据准入闸门
# ---------------------------------------------------------------------------


class TestEvidenceGate:
    def test_metadata_only_candidates_trigger_gate(self):
        papers = [{"title": "Paper A", "abstract": ""}, {"title": "Paper B"}]
        assert _evidence_all_metadata_only([], papers, []) is True

    def test_abstract_paper_passes(self):
        papers = [{"title": "Paper A", "abstract": "有摘要"}]
        assert _evidence_all_metadata_only([], papers, []) is False

    def test_local_or_web_evidence_passes(self):
        papers = [{"title": "Paper A"}]
        assert _evidence_all_metadata_only(["chunk"], papers, []) is False
        assert _evidence_all_metadata_only([], papers, [{"title": "网页"}]) is False

    def test_no_candidates_at_all_not_gated(self):
        # 空结果走既有的 no_context 提示，不是本闸门的职责
        assert _evidence_all_metadata_only([], [], []) is False


# ---------------------------------------------------------------------------
# 3.3 记忆分层派生
# ---------------------------------------------------------------------------


class TestMemoryKind:
    def test_personal_visibility_wins(self):
        assert derive_memory_kind("personal", None) == "personal"

    def test_shared_approved_is_shared_reviewed(self):
        assert derive_memory_kind("shared", "auto_approved") == "shared_reviewed"
        assert derive_memory_kind("shared", "confirmed") == "shared_reviewed"

    def test_shared_pending_is_pending(self):
        assert derive_memory_kind("shared", "pending") == "shared_pending"
        assert derive_memory_kind("shared", "rejected") == "shared_pending"

    def test_unknown_falls_to_retrieved_public(self):
        assert derive_memory_kind(None, None) == "retrieved_public"


# ---------------------------------------------------------------------------
# 3.2 联网触发打分
# ---------------------------------------------------------------------------


class TestTopTextRelevance:
    def test_full_group_hit_scores_positive(self):
        from app.services.search_service import top_text_relevance

        # score_paper_relevance 是严格口径：查询的全部词元都命中才计分
        score = top_text_relevance(
            ["yolov8 brings map improvements over yolov5 baseline"],
            "yolov8 yolov5 improvements",
        )
        assert score > 0

    def test_partial_token_hit_scores_zero(self):
        """严格口径的部分命中=0：设阈值时必须考虑这一点（宁多联网不漏检）。"""
        from app.services.search_service import top_text_relevance

        assert top_text_relevance(["yolov8 improves map"], "yolov8 yolov5 improvements") == 0

    def test_irrelevant_chunk_scores_zero(self):
        from app.services.search_service import top_text_relevance

        assert top_text_relevance(["完全无关的中文段落"], "yolov8 yolov5") == 0

    def test_top1_beats_average_semantics(self):
        from app.services.search_service import top_text_relevance

        texts = ["完全无关", "mentions yolov8 backbone design"]
        assert top_text_relevance(texts, "yolov8") > 0


# ---------------------------------------------------------------------------
# 4.1 升级判定（信号 1/2；信号 3 默认关闭）
# ---------------------------------------------------------------------------


class TestEscalation:
    def test_open_ended_dataset_question(self):
        from app.services.agent_escalation import should_escalate_to_agent

        escalate, signals = should_escalate_to_agent(query="这个领域都用了哪些数据集？")
        assert escalate and "open_ended" in signals

    def test_cross_doc_serial_question(self):
        from app.services.agent_escalation import should_escalate_to_agent

        escalate, signals = should_escalate_to_agent(
            query="这两篇文献各自用了什么方法？",
            document_ids=[uuid4(), uuid4()],
        )
        assert escalate and "cross_doc" in signals

    def test_simple_question_does_not_escalate(self):
        from app.services.agent_escalation import should_escalate_to_agent

        escalate, signals = should_escalate_to_agent(query="YOLOv8 的损失函数是什么？")
        assert not escalate and signals == []

    def test_single_document_not_cross_doc(self):
        from app.services.agent_escalation import should_escalate_to_agent

        escalate, _ = should_escalate_to_agent(
            query="这两篇文献都用了什么数据集？", document_ids=[uuid4()]
        )
        assert not escalate

    def test_self_eval_signal_off_by_default(self):
        from app.services.agent_escalation import should_escalate_to_agent

        escalate, signals = should_escalate_to_agent(
            query="随便", self_eval_passed=False
        )
        assert not escalate and "self_eval_failed" not in signals

    def test_self_eval_signal_opt_in(self):
        from app.services.agent_escalation import should_escalate_to_agent

        escalate, signals = should_escalate_to_agent(
            query="随便", self_eval_passed=False, self_eval_enabled=True
        )
        assert escalate and "self_eval_failed" in signals

    def test_whitelist_excludes_run_code(self):
        """4.4：默认白名单不再含 run_code。"""
        from app.routers.agent import ALL_TOOLS

        assert "run_code" not in ALL_TOOLS
        assert "list_documents" in ALL_TOOLS
