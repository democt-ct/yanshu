"""混合上下文记忆方案测试（2026-12-10）。

目标一：记忆卡 6 字段泛化 + 旧卡（methods/datasets）兼容渲染 + 画像合并
适配 + 企业核查会话不污染长期画像；
目标二：search_conversation_history 只读回查工具（多关键词 ILIKE、邻近
展开去重、时间正序、无命中、跨用户/跨会话隔离）。
所有外部 LLM 调用均 mock，不触网。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import pytest

from app.services import chat_memory_service as mem
from app.services import chat_profile_service as prof
from app.services.skill_registry import SkillRegistry  # noqa: F401  (registry smoke)

CID = UUID("11111111-1111-1111-1111-111111111111")


# ---------------------------------------------------------------------------
# 目标一：6 字段记忆卡
# ---------------------------------------------------------------------------
class TestCardToMessageV6:
    def test_new_card_renders_six_fields(self):
        card = {
            "topic": "图形工作站报价核查",
            "key_entities": ["图形工作站二", "DEMO-HT-2026-001"],
            "constraints": ["总价不得超过限价 1,188,000", "不采用 supplier B 方案（已否决）"],
            "conclusions": ["报价存在 -4,000 算术错误 [84514b27#p1#c1]"],
            "open_questions": ["接口费是否含在限价内"],
            "summary": "核查某采购项目报价与红线条款。",
        }
        msg = mem.card_to_message(card)
        assert msg and msg["role"] == "system"
        text = msg["content"]
        for frag in ("主题：", "关键对象：", "用户约束与已否决方案：", "已确认结论：", "未决问题：", "摘要："):
            assert frag in text
        assert "图形工作站二" in text and "已否决" in text

    def test_legacy_card_methods_datasets_merged_into_entities(self):
        """存量旧卡（methods/datasets）零迁移兼容：兜底并入关键对象渲染。"""
        card = {
            "topic": "旧研究主题",
            "methods": ["YOLO", "RT-DETR"],
            "datasets": ["LGP-DETR 数据集"],
            "conclusions": ["消融见 docs/LEARNING.md"],
            "summary": "旧格式卡。",
        }
        text = mem.card_to_message(card)["content"]
        assert "关键对象：YOLO、RT-DETR、LGP-DETR 数据集" in text
        # 旧字段名不再单独出现
        assert "讨论方法：" not in text and "数据集：" not in text

    def test_legacy_dedup_with_key_entities(self):
        card = {
            "topic": "t",
            "key_entities": ["RT-DETR"],
            "methods": ["RT-DETR", "FasterNet"],
            "datasets": [],
            "summary": "s",
        }
        text = mem.card_to_message(card)["content"]
        assert text.count("RT-DETR") == 1
        assert "FasterNet" in text

    def test_none_and_empty(self):
        assert mem.card_to_message(None) is None
        assert mem.card_to_message({}) is None
        assert mem.card_to_message({"topic": ""}) is None


class TestCompressPromptV6:
    @pytest.mark.asyncio
    async def test_prompt_asks_for_generic_fields(self):
        """压缩提示词要求领域无关 6 字段（不再要 methods/datasets）。"""
        captured: dict = {}

        class _Resp:
            def raise_for_status(self):
                return None

            def json(self):
                return {
                    "choices": [
                        {
                            "message": {
                                "content": '{"topic":"t","key_entities":[],"constraints":[],'
                                '"conclusions":[],"open_questions":[],"summary":"s"}'
                            }
                        }
                    ]
                }

        class _Client:
            async def post(self, *a, **k):
                captured["body"] = k.get("json")
                return _Resp()

        with patch(
            "app.services.http_client.get_async_client", return_value=_Client()
        ):
            card = await mem.compress_memory_card(None, [{"role": "user", "content": "x"}])
        sent = captured["body"]["messages"][0]["content"]
        assert '"key_entities"' in sent and '"constraints"' in sent
        assert '"methods"' not in sent and '"datasets"' not in sent
        assert card["topic"] == "t"


# ---------------------------------------------------------------------------
# 目标一：画像合并适配 + 企业会话跳过
# ---------------------------------------------------------------------------
class TestProfileMergeV6:
    def test_new_card_entities_merged(self):
        profile = prof.merge_card_into_profile(
            None,
            {
                "topic": "报价核查",
                "key_entities": ["图形工作站二", "1,188,000 限价"],
                "open_questions": ["接口费口径"],
                "summary": "s",
            },
        )
        assert profile["key_entities"] == ["图形工作站二", "1,188,000 限价"]
        assert profile["topics"][0] == "报价核查"

    def test_legacy_card_methods_datasets_merged(self):
        profile = prof.merge_card_into_profile(
            None,
            {"topic": "旧研究", "methods": ["YOLO"], "datasets": ["COCO"], "summary": "s"},
        )
        assert "YOLO" in profile["key_entities"] and "COCO" in profile["key_entities"]

    def test_render_supports_new_and_legacy_profile(self):
        new_line = prof.render_profile_line(
            {"topics": ["报价核查"], "key_entities": ["工作站二"], "open_questions": ["口径"]}
        )
        assert "关注对象：工作站二" in new_line
        old_line = prof.render_profile_line(
            {"topics": ["旧研究"], "methods": ["YOLO"], "datasets": ["COCO"], "open_questions": []}
        )
        assert "YOLO" in old_line and "COCO" in old_line

    @pytest.mark.asyncio
    async def test_enterprise_mode_skips_profile_merge(self):
        """企业核查会话不并入长期画像（防污染科研画像）。"""
        info = SimpleNamespace(memory_card={"topic": "合同核查", "updated_at": "x"}, mode="enterprise")
        with patch.object(prof, "AsyncSessionLocal") as session_cls:
            db = session_cls.return_value.__aenter__.return_value
            db.execute = AsyncMock(return_value=SimpleNamespace(first=lambda: info))
            merged = await prof.maybe_merge_profile(uuid4(), CID)
        assert merged is False

    @pytest.mark.asyncio
    async def test_agent_work_mode_still_merges(self):
        """科研工作模式（agent）并入画像——12-10 验收修正，不再误伤。"""
        info = SimpleNamespace(memory_card={"topic": "论文调研", "updated_at": "x"}, mode="agent")
        saved = {}
        with (
            patch.object(prof, "AsyncSessionLocal") as session_cls,
            patch.object(prof, "_get_row", AsyncMock(return_value=None)),
        ):
            db = session_cls.return_value.__aenter__.return_value
            db.execute = AsyncMock(return_value=SimpleNamespace(first=lambda: info))
            db.add = lambda obj: saved.setdefault("added", obj)
            db.commit = AsyncMock()
            merged = await prof.maybe_merge_profile(uuid4(), CID)
        assert merged is True
        assert saved["added"].profile["topics"] == ["论文调研"]

    @pytest.mark.asyncio
    async def test_research_mode_still_merges(self):
        info = SimpleNamespace(memory_card={"topic": "研究", "updated_at": "x"}, mode="chat")
        saved = {}

        with (
            patch.object(prof, "AsyncSessionLocal") as session_cls,
            patch.object(prof, "_get_row", AsyncMock(return_value=None)),
        ):
            db = session_cls.return_value.__aenter__.return_value
            db.execute = AsyncMock(return_value=SimpleNamespace(first=lambda: info))
            db.add = lambda obj: saved.setdefault("added", obj)
            db.commit = AsyncMock()
            merged = await prof.maybe_merge_profile(uuid4(), CID)
        assert merged is True
        assert saved["added"].profile["topics"] == ["研究"]


# ---------------------------------------------------------------------------
# 目标二：search_conversation_history
# ---------------------------------------------------------------------------
def _msg_rows():
    """8 条本会话消息：含违约金 1%、无上限、以及一条不相关内容。"""
    base = datetime.now(UTC) - timedelta(hours=1)
    rows = []
    for i, (role, content) in enumerate(
        [
            ("user", "帮我核查合同里的违约金条款，重点看比例。"),
            ("assistant", "合同第六条：逾期违约金按日 1% 累计，不设上限。"),
            ("user", "预付款是多少？"),
            ("assistant", "预付款 85%，交付后付 15%。"),
            ("user", "天气怎么样"),  # 不相关
            ("assistant", "今天晴天。"),
            ("user", "质保期多久？"),
            ("assistant", "质保期 2 年，但起算点缺失。"),
        ]
    ):
        rows.append(
            SimpleNamespace(
                id=uuid4(), role=role, content=content, created_at=base + timedelta(minutes=i)
            )
        )
    return rows


class _FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows

    def scalar_one_or_none(self):
        return self._rows[0] if self._rows else None

    def first(self):
        return self._rows[0] if self._rows else None


class _FakeDB:
    """极简 DB 替身：第一次 execute 返回会话归属行，第二次返回消息行。"""

    def __init__(self, msgs):
        self.msgs = msgs

    async def execute(self, stmt, *a, **k):
        sql = str(stmt)
        if "conversations" in sql:
            return _FakeResult([SimpleNamespace(id=CID)])
        return _FakeResult(self.msgs)


def _ctx(db):
    return SimpleNamespace(db=db, user_id=uuid4(), conversation_id=CID)


class TestSearchConversationHistory:
    @pytest.mark.asyncio
    async def test_multi_keyword_hit_with_context_and_order(self):
        db = _FakeDB(_msg_rows())
        out = await mem_import()._search_conversation_history(
            _ctx(db), keywords=["违约金", "1%"], limit=3
        )
        assert out["ok"] is True and out["found"] > 0
        contents = [g["content"] for g in out["groups"]]
        # 命中的「按日 1%」消息必须在内，且带着前一条（提问）上下文
        assert any("按日 1%" in c for c in contents)
        assert any("帮我核查合同里的违约金条款" in c for c in contents)
        # 时间正序
        times = [g["created_at"] for g in out["groups"]]
        assert times == sorted(times)

    @pytest.mark.asyncio
    async def test_no_hit_returns_empty_with_hint(self):
        # 假库模拟 SQL ILIKE 过滤：只保留含关键词的消息（无命中 → 空列表）
        rows = [r for r in _msg_rows() if "不存在词" in r.content]

        async def execute(stmt, *a, **k):
            if "conversations" in str(stmt):
                return _FakeResult([SimpleNamespace(id=CID)])
            return _FakeResult(rows)

        db = _FakeDB(rows)
        db.execute = execute  # type: ignore[method-assign]
        out = await mem_import()._search_conversation_history(
            _ctx(db), keywords=["不存在词"], limit=3
        )
        assert out["ok"] is True and out["found"] == 0
        assert "同义词" in out["note"]

    @pytest.mark.asyncio
    async def test_cross_conversation_isolated(self):
        """查询语句必须限定当前会话（SQL 文本含 conversations/messages 过滤）。"""
        db = _FakeDB(_msg_rows())
        stmts: list[str] = []

        async def execute(stmt, *a, **k):
            sql = str(stmt)
            stmts.append(sql)
            if "conversations" in sql:
                return _FakeResult([SimpleNamespace(id=CID)])
            return _FakeResult(_msg_rows())

        db.execute = execute  # type: ignore[method-assign]
        await mem_import()._search_conversation_history(_ctx(db), keywords=["违约金"])
        query_sql = [s for s in stmts if "messages" in s][0]
        assert "conversation_id" in query_sql

    @pytest.mark.asyncio
    async def test_owner_check_blocks_other_users(self):
        async def execute(stmt, *a, **k):
            if "conversations" in str(stmt):
                return _FakeResult([])  # 会话不属于该用户
            return _FakeResult([])

        db = _FakeDB([])
        db.execute = execute  # type: ignore[method-assign]
        out = await mem_import()._search_conversation_history(_ctx(db), keywords=["违约金"])
        assert out["ok"] is False and "不属于当前用户" in out["error"]

    @pytest.mark.asyncio
    async def test_requires_conversation_context(self):
        ctx = SimpleNamespace(db=_FakeDB([]), user_id=uuid4(), conversation_id=None)
        out = await mem_import()._search_conversation_history(ctx, keywords=["x"])
        assert out["ok"] is False and "会话 ID" in out["error"]

    @pytest.mark.asyncio
    async def test_empty_keywords_rejected(self):
        out = await mem_import()._search_conversation_history(_ctx(_FakeDB([])), keywords=[" "])
        assert out["ok"] is False

    @pytest.mark.asyncio
    async def test_long_content_clipped_head_tail(self):
        long_text = "头" * 800 + "[中段应省略]" + "尾" * 500
        rows = [
            SimpleNamespace(
                id=uuid4(), role="user", content=long_text,
                created_at=datetime.now(UTC),
            )
        ]
        db = _FakeDB(rows)
        out = await mem_import()._search_conversation_history(
            _ctx(db), keywords=["头"], limit=3
        )
        content = out["groups"][0]["content"]
        assert "[中段省略]" in content and len(content) < 1200

    @pytest.mark.asyncio
    async def test_registered_in_work_mode_whitelist(self):
        from app.services.agent_tools import CHAT_AGENT_TOOLS, TOOL_REGISTRY

        assert "search_conversation_history" in CHAT_AGENT_TOOLS
        assert "search_conversation_history" in TOOL_REGISTRY
        # 企业模式核心清单不自动挂（按需原则）
        from app.services.agent_tools import ENTERPRISE_CORE_TOOLS

        assert "search_conversation_history" not in ENTERPRISE_CORE_TOOLS

    @pytest.mark.asyncio
    async def test_schema_mentions_on_demand_usage(self):
        from app.services.agent_tools import TOOL_REGISTRY

        desc = TOOL_REGISTRY["search_conversation_history"].description
        assert "记忆卡" in desc and "仅当" in desc


def mem_import():
    """agent_tools 延迟导入（保持与生产一致的接缝）。"""
    from app.services import agent_tools

    return agent_tools
