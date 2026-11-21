"""P1 记忆重构测试：记忆卡装配（落库/增量/预算）+ agent loop 工具结果剪枝。"""

import uuid
from unittest.mock import AsyncMock, patch

import pytest

from app.services import chat_memory_service as mem
from app.services.agent_loop import _prune_old_tool_results

CID = uuid.uuid4()


def _msgs(n: int, chars: int = 100, role: str = "user") -> list[dict]:
    return [
        {"id": str(uuid.uuid4()), "role": role, "content": f"m{i}-" + "字" * chars}
        for i in range(n)
    ]


class TestAssemblePreviousMessages:
    @pytest.mark.asyncio
    async def test_short_conversation_no_compression(self):
        msgs = _msgs(5)
        with (
            patch.object(mem, "_load_memory_card", AsyncMock(return_value=None)),
            patch.object(mem, "_save_memory_card", AsyncMock()) as save,
            patch.object(mem, "compress_memory_card", AsyncMock(return_value=None)) as compress,
        ):
            out = await mem.assemble_previous_messages(CID, msgs)
        compress.assert_not_awaited()
        save.assert_not_awaited()
        assert len(out) == 5
        assert out[0]["role"] == "user"

    @pytest.mark.asyncio
    async def test_first_compression_persists_card(self):
        msgs = _msgs(18)
        card = {"topic": "小目标检测", "summary": "摘要", "methods": ["YOLO"]}
        with (
            patch.object(mem, "_load_memory_card", AsyncMock(return_value=None)),
            patch.object(mem, "_save_memory_card", AsyncMock()) as save,
            patch.object(mem, "compress_memory_card", AsyncMock(return_value=card)) as compress,
        ):
            out = await mem.assemble_previous_messages(CID, msgs)
        compress.assert_awaited_once()
        assert len(compress.await_args.args[1]) == 10  # 只压最近 8 条之前的部分
        save.assert_awaited_once()
        saved = save.await_args.args[1]
        assert saved["covered_message_id"] == msgs[9]["id"]
        assert saved["covered_count"] == 10
        # 输出 = 记忆卡 system 消息 + 最近 8 条原文
        assert out[0]["role"] == "system"
        assert "主题：小目标检测" in out[0]["content"]
        assert len(out) == 9

    @pytest.mark.asyncio
    async def test_incremental_only_compresses_uncovered(self):
        msgs = _msgs(30, chars=800)
        old_card = {"topic": "旧主题", "covered_message_id": msgs[9]["id"], "covered_count": 10}
        with (
            patch.object(mem, "_load_memory_card", AsyncMock(return_value=old_card)),
            patch.object(mem, "_save_memory_card", AsyncMock()) as save,
            patch.object(mem, "compress_memory_card", AsyncMock(return_value={"topic": "新"})) as compress,
        ):
            out = await mem.assemble_previous_messages(CID, msgs)
        compress.assert_awaited_once()
        existing_arg, passed_msgs = compress.await_args.args
        assert existing_arg == old_card  # 旧卡参与合并
        assert passed_msgs[0]["id"] == msgs[10]["id"]  # 只压未覆盖的
        assert len(passed_msgs) == 12  # 20 条未覆盖 - 8 条保留
        saved = save.await_args.args[1]
        assert saved["covered_count"] == 22
        assert out[0]["role"] == "system"

    @pytest.mark.asyncio
    async def test_compression_failure_keeps_messages(self):
        msgs = _msgs(18)
        with (
            patch.object(mem, "_load_memory_card", AsyncMock(return_value=None)),
            patch.object(mem, "_save_memory_card", AsyncMock()) as save,
            patch.object(mem, "compress_memory_card", AsyncMock(return_value=None)),
        ):
            out = await mem.assemble_previous_messages(CID, msgs)
        save.assert_not_awaited()
        # 压缩失败不能丢上下文：全部消息仍在（1800 字未超预算）
        assert len(out) == 18
        assert all(m["role"] == "user" for m in out)

    @pytest.mark.asyncio
    async def test_budget_trim_drops_oldest(self):
        msgs = _msgs(30, chars=500)  # 15000 字，超出 8000 预算
        with (
            patch.object(mem, "_load_memory_card", AsyncMock(return_value=None)),
            patch.object(mem, "_save_memory_card", AsyncMock()),
            patch.object(mem, "compress_memory_card", AsyncMock(return_value=None)),
        ):
            out = await mem.assemble_previous_messages(CID, msgs)
        total = sum(len(m["content"]) for m in out)
        assert total <= mem.MAX_RECENT_CHARS
        assert out[-1]["content"] == msgs[-1]["content"]  # 最新的保留
        assert out[0]["content"] != msgs[0]["content"]  # 最旧的已丢弃

    @pytest.mark.asyncio
    async def test_covered_card_reused_without_compression(self):
        """卡覆盖了大部分消息、剩余未覆盖不足预算 → 不再调 LLM。"""
        msgs = _msgs(12)
        card = {"topic": "已整理", "covered_message_id": msgs[5]["id"], "covered_count": 6}
        with (
            patch.object(mem, "_load_memory_card", AsyncMock(return_value=card)),
            patch.object(mem, "_save_memory_card", AsyncMock()) as save,
            patch.object(mem, "compress_memory_card", AsyncMock()) as compress,
        ):
            out = await mem.assemble_previous_messages(CID, msgs)
        compress.assert_not_awaited()
        save.assert_not_awaited()
        assert out[0]["role"] == "system"
        assert "主题：已整理" in out[0]["content"]
        assert len(out) == 1 + 6  # 卡 + 未覆盖的 6 条


class TestToolResultPruning:
    def test_below_threshold_untouched(self):
        msgs = [
            {"role": "tool", "tool_call_id": f"c{i}", "content": "x" * 2000}
            for i in range(10)
        ]  # 20000 字 < 60000
        assert _prune_old_tool_results(msgs) == 0
        assert all(len(m["content"]) == 2000 for m in msgs)

    def test_above_threshold_prunes_old_keeps_recent(self):
        msgs = [
            {"role": "tool", "tool_call_id": f"c{i}", "content": "x" * 10000}
            for i in range(10)
        ]  # 100000 字 > 60000
        pruned = _prune_old_tool_results(msgs)
        assert pruned == 2  # 10 - 保留的 8
        assert "[早期工具结果已裁剪" in msgs[0]["content"]
        # 头 4000 + 尾 1000 + 标记：远小于原文 10000
        assert 4000 < len(msgs[0]["content"]) < 6000
        assert msgs[0]["tool_call_id"] == "c0"  # 配对字段保留
        assert len(msgs[-1]["content"]) == 10000  # 最近 8 条不动
        # 幂等：再剪一次无变化
        assert _prune_old_tool_results(msgs) == 0

    def test_pruned_result_keeps_tail(self):
        """尾部（结论/数字/链接）必须保留：旧实现只留开头 400 字。"""
        content = "HEAD" + "x" * 20000 + "TAIL_LINK"
        msgs = [
            {"role": "tool", "tool_call_id": f"c{i}", "content": content}
            for i in range(10)
        ]
        _prune_old_tool_results(msgs)
        assert msgs[0]["content"].startswith("HEAD")
        assert msgs[0]["content"].endswith("TAIL_LINK")
