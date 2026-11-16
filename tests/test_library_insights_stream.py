"""文献库洞察 SSE 协议回归测试：会话帧、阶段帧、心跳、隔离与回滚。"""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from app.routers import library

USER = SimpleNamespace(id=uuid4(), research_direction="object_detection", role="user")
CONV = SimpleNamespace(id=uuid4())


def _plan(**overrides):
    base = {
        "use_local_docs": True,
        "use_academic_search": False,
        "use_general_web": False,
        "use_wiki": True,
        "retrieval_query": None,
        "question_type": "general",
    }
    base.update(overrides)
    return SimpleNamespace(**base)


async def _collect(response) -> list[str]:
    frames: list[str] = []
    async for chunk in response.body_iterator:
        frames.append(chunk if isinstance(chunk, str) else chunk.decode())
    return frames


def _mock_db(doc_count: int = 3) -> AsyncMock:
    """DB mock：所有查询共用同一结果（文档计数 + 空列表）。"""
    db = AsyncMock()
    result = MagicMock()
    result.scalar.return_value = doc_count
    result.scalars.return_value.all.return_value = []
    db.execute.return_value = result
    return db


async def _default_stream(*args, **kwargs):
    yield "答"


def _mocks(**overrides) -> dict[str, AsyncMock]:
    async def fake_assemble(conversation_id, messages):
        # 与真实实现相同的收口语义：按历史顺序转成 role/content
        return [{"role": m["role"], "content": m["content"]} for m in messages]

    base = {
        "create_conversation": AsyncMock(return_value=CONV),
        "add_message": AsyncMock(),
        "get_messages": AsyncMock(return_value=[]),
        "get_conversation": AsyncMock(),
        "set_mode": AsyncMock(),
        "assemble": AsyncMock(side_effect=fake_assemble),
        "analyze": AsyncMock(return_value=(None, _plan())),
        "retrieve": AsyncMock(return_value=([], [])),
        "stream": _default_stream,
        "citations": MagicMock(return_value=[]),
        "rate_limit": AsyncMock(),
        "daily_quota": AsyncMock(),
    }
    base.update(overrides)
    return base


def _start(mocks: dict) -> list:
    patchers = [
        patch(
            "app.services.conversation_service.create_conversation",
            mocks["create_conversation"],
        ),
        patch("app.services.conversation_service.add_message", mocks["add_message"]),
        patch(
            "app.services.conversation_service.get_messages", mocks["get_messages"]
        ),
        patch(
            "app.services.conversation_service.get_conversation",
            mocks["get_conversation"],
        ),
        patch(
            "app.services.conversation_service.set_conversation_mode",
            mocks["set_mode"],
        ),
        patch(
            "app.services.chat_memory_service.assemble_previous_messages",
            mocks["assemble"],
        ),
        patch("app.services.intent_service.analyze_query", mocks["analyze"]),
        patch("app.services.rag_service.retrieve_context", mocks["retrieve"]),
        patch("app.services.rag_service.stream_answer", mocks["stream"]),
        patch("app.services.rag_service.build_citations_list", mocks["citations"]),
        patch("app.routers.library.check_stream_rate_limit", mocks["rate_limit"]),
        patch("app.routers.library.check_daily_chat_quota", mocks["daily_quota"]),
    ]
    for p in patchers:
        p.start()
    return patchers


def _stop(patchers: list) -> None:
    for p in patchers:
        p.stop()


async def _run(*, query="有哪些创新点？", conversation_id=None, db=None, mocks):
    patchers = _start(mocks)
    try:
        response = await library.library_insights_stream(
            request=MagicMock(),
            query=query,
            conversation_id=conversation_id,
            db=db or _mock_db(),
            current_user=USER,
        )
        return await _collect(response)
    finally:
        _stop(patchers)


async def test_stream_sends_conv_and_status_frames_before_tokens():
    async def fake_stream(*args, **kwargs):
        yield "创新点："
        yield "自适应多粒度检测。"

    frames = await _run(
        mocks=_mocks(stream=fake_stream),
    )

    assert frames[0] == f"data: [CONV] {CONV.id}\n\n"
    assert frames[1] == "data: [STATUS] 正在理解问题…\n\n"
    assert "data: [STATUS] 正在检索文献库…\n\n" in frames
    assert "data: [STATUS] 正在生成回答…\n\n" in frames
    assert f"data: {json.dumps('创新点：', ensure_ascii=False)}\n\n" in frames
    assert f"data: {json.dumps('自适应多粒度检测。', ensure_ascii=False)}\n\n" in frames
    assert frames[-1] == "data: [DONE]\n\n"
    assert not any("[PING]" in frame for frame in frames)


async def test_stream_json_encodes_newlines_in_tokens():
    """token 含换行时必须编码成单行，否则 EventSource 会丢掉换行后的内容。"""

    async def fake_stream(*args, **kwargs):
        yield "第一行\n第二行"

    frames = await _run(mocks=_mocks(stream=fake_stream))

    encoded = f"data: {json.dumps('第一行\n第二行', ensure_ascii=False)}\n\n"
    assert encoded in frames
    # 只有帧尾两个换行；token 内部的换行必须是转义后的 \\n
    assert encoded.count("\n") == 2


async def test_stream_reports_retrieval_failure_without_leaking_details():
    mocks = _mocks(retrieve=AsyncMock(side_effect=RuntimeError("vendor secret stack")))
    frames = await _run(mocks=mocks)

    joined = "".join(frames)
    assert "data: [ERROR] 检索失败，请稍后重试\n\n" in frames
    assert "vendor secret stack" not in joined
    assert frames[-1] == "data: [DONE]\n\n"


async def test_stream_emits_ping_while_generation_is_silent():
    """生成阶段长时间无 token 时必须发心跳，前端才不会被误判为卡死。"""
    import asyncio

    async def slow_stream(*args, **kwargs):
        await asyncio.sleep(6.2)
        yield "迟到"

    frames = await _run(mocks=_mocks(analyze=AsyncMock(return_value=(None, _plan(use_local_docs=False))), stream=slow_stream))

    assert "data: [PING] 5\n\n" in frames
    assert f"data: {json.dumps('迟到', ensure_ascii=False)}\n\n" in frames
    assert frames[-1] == "data: [DONE]\n\n"


async def test_stream_reuses_conversation_and_passes_history():
    history = [
        SimpleNamespace(id=uuid4(), role="user", content="上一个问题"),
        SimpleNamespace(id=uuid4(), role="assistant", content="上一个回答"),
        SimpleNamespace(id=uuid4(), role="user", content="追问问"),  # 本次提问（最后一条）
    ]
    existing = SimpleNamespace(id=uuid4(), mode="insight")
    mocks = _mocks(
        get_messages=AsyncMock(return_value=history),
        get_conversation=AsyncMock(return_value=existing),
    )

    frames = await _run(
        query="追问问",
        conversation_id=str(existing.id),
        mocks=mocks,
    )

    assert frames[0] == f"data: [CONV] {existing.id}\n\n"
    mocks["create_conversation"].assert_not_awaited()
    _, kwargs = mocks["analyze"].await_args
    assert kwargs["previous_messages"] == [
        {"role": "user", "content": "上一个问题"},
        {"role": "assistant", "content": "上一个回答"},
    ]


async def test_stream_does_not_reuse_non_insight_conversation():
    existing = SimpleNamespace(id=uuid4(), mode="chat")
    mocks = _mocks(get_conversation=AsyncMock(return_value=existing))

    frames = await _run(conversation_id=str(existing.id), mocks=mocks)

    # 普通聊天会话不能被洞察复用：应新建并标记为 insight
    mocks["create_conversation"].assert_awaited_once()
    mocks["set_mode"].assert_awaited_once()
    assert mocks["set_mode"].await_args.args[2] == "insight"
    assert frames[0] == f"data: [CONV] {CONV.id}\n\n"


async def test_empty_library_answers_without_retrieval_or_llm():
    """0 篇文献时直接提示先上传，不让模型凭空编造创新点。"""
    mocks = _mocks()
    frames = await _run(db=_mock_db(doc_count=0), mocks=mocks)

    joined = "".join(frames)
    assert "文献库还没有文献" in joined
    assert frames[-1] == "data: [DONE]\n\n"
    mocks["analyze"].assert_not_awaited()
    mocks["retrieve"].assert_not_awaited()


async def test_degraded_retrieval_emits_notice_frame():
    async def fake_retrieve(*args, **kwargs):
        status = kwargs.get("retrieval_status")
        if status is not None:
            status["embedding_degraded"] = True
        return ([], [])

    frames = await _run(mocks=_mocks(retrieve=AsyncMock(side_effect=fake_retrieve)))

    assert any(frame.startswith("data: [NOTICE] ") for frame in frames)


async def test_failed_stream_rolls_back_user_message():
    """生成失败时回滚用户提问，避免会话里留下无回答的孤立记录。"""
    db = _mock_db()
    mocks = _mocks(retrieve=AsyncMock(side_effect=RuntimeError("boom")))
    await _run(db=db, mocks=mocks)

    deletes = [str(call.args[0]) for call in db.execute.await_args_list]
    assert any("DELETE FROM messages" in sql for sql in deletes)


async def test_successful_stream_keeps_user_message():
    db = _mock_db()
    await _run(db=db, mocks=_mocks())

    deletes = [str(call.args[0]) for call in db.execute.await_args_list]
    assert not any("DELETE FROM messages" in sql for sql in deletes)
