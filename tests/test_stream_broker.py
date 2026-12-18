"""后台解耦流式代理（stream_broker）测试：验证切页不断连与多会话并行。"""

from __future__ import annotations

import asyncio

import pytest

from app.services import stream_broker


@pytest.mark.asyncio
async def test_detached_stream_continues_after_subscriber_disconnects(monkeypatch):
    """客户端中途断开订阅（模拟切换页面/会话），后台任务必须继续跑完，后续重连能无损补全。"""
    monkeypatch.setattr(stream_broker, "append_frame", lambda _rid, _f: None)
    monkeypatch.setattr(stream_broker, "read_after", lambda _rid, _c: [])

    completed = False

    async def slow_gen():
        nonlocal completed
        yield 'data: "chunk1"\n\n'
        await asyncio.sleep(0.05)
        yield 'data: "chunk2"\n\n'
        await asyncio.sleep(0.05)
        completed = True
        yield "data: [DONE]\n\n"

    rid = "req-detach-test"
    run = stream_broker.start_detached_stream(
        request_id=rid,
        user_id="user-1",
        conversation_id="conv-A",
        mode="agent",
        generator=slow_gen(),
    )

    # 订阅者只收第 1 帧就断开（模拟切走页面）
    first_sub = stream_broker.subscribe(rid, last_event_id=0)
    first_frame = await first_sub.__anext__()
    assert '"chunk1"' in first_frame
    await first_sub.aclose()

    # 后台任务不受影响，继续运行至完成
    assert run.task is not None
    await asyncio.wait_for(run.task, timeout=2.0)
    assert completed is True
    assert run.done is True

    # 切回页面后从 last_event_id=1 续播，能收到剩余帧
    replayed = [frame async for frame in stream_broker.subscribe(rid, last_event_id=1)]
    assert len(replayed) == 2
    assert '"chunk2"' in replayed[0]
    assert "[DONE]" in replayed[1]


@pytest.mark.asyncio
async def test_multiple_conversations_run_concurrently(monkeypatch):
    """同一用户多个会话可同时在后台并行运行，且 active-runs 能准确列出全部运行中会话。"""
    monkeypatch.setattr(stream_broker, "append_frame", lambda _rid, _f: None)
    monkeypatch.setattr(stream_broker, "read_after", lambda _rid, _c: [])

    gate = asyncio.Event()

    async def gated_gen(tag: str):
        yield f'data: "{tag}-start"\n\n'
        await gate.wait()
        yield f'data: "{tag}-end"\n\n'
        yield "data: [DONE]\n\n"

    run_a = stream_broker.start_detached_stream(
        request_id="req-multi-a",
        user_id="user-multi",
        conversation_id="conv-1",
        mode="agent",
        generator=gated_gen("A"),
    )
    run_b = stream_broker.start_detached_stream(
        request_id="req-multi-b",
        user_id="user-multi",
        conversation_id="conv-2",
        mode="enterprise",
        generator=gated_gen("B"),
    )
    await asyncio.sleep(0.03)

    active = stream_broker.list_active_runs("user-multi")
    cids = {r["conversation_id"] for r in active}
    assert cids == {"conv-1", "conv-2"}
    assert stream_broker.count_user_active_runs("user-multi") == 2

    gate.set()
    await asyncio.wait_for(asyncio.gather(run_a.task, run_b.task), timeout=2.0)
    assert stream_broker.count_user_active_runs("user-multi") == 0
