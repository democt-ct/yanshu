"""Rerank 服务单元测试（无需数据库）。"""

import json
from contextlib import ExitStack
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

import app.services.rerank_service
from app.services.rerank_service import (
    _local_lexical_rerank,
    get_rerank_health,
    rerank_chunks,
    reset_rerank_health,
)


def _make_chunk(content: str, chunk_id: str) -> MagicMock:
    chunk = MagicMock()
    chunk.content = content
    chunk.id = chunk_id
    return chunk


@pytest.fixture(autouse=True)
def _isolate_rerank_health():
    """每个用例前后重置精排健康单例，避免冷却状态串到后续用例。"""
    reset_rerank_health()
    yield
    reset_rerank_health()


# 测试环境 .env 里的真实配置可能变化，这里把精排相关配置钉成确定性值，
# 保证测试不依赖真实密钥/网络/余额。
_RERANK_SETTINGS: dict = {
    "rag_rerank_enabled": True,
    "rag_local_rerank_enabled": True,
    "rag_rerank_transient_cooldown_s": 60.0,
    "rag_rerank_hard_cooldown_s": 600.0,
    "rag_rerank_base_url": "https://api.example.com/v1",
    "rag_rerank_api_key": "sk-unit-test",
    "embedding_base_url": "http://embed:11434/v1",
    "embedding_api_key": "ollama",
}


def _settings_patches(**overrides) -> list[patch]:
    """返回一组 patch 对象，把 rerank 配置固定为确定性值。"""
    values = dict(_RERANK_SETTINGS)
    values.update(overrides)
    return [
        patch.object(app.services.rerank_service.settings, name, value)
        for name, value in values.items()
    ]


def _http_status_error(status_code: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://api.example.com/v1/rerank")
    response = httpx.Response(status_code, request=request)
    return httpx.HTTPStatusError(
        f"HTTP {status_code}", request=request, response=response
    )


def _mock_client(stack: ExitStack, post: AsyncMock) -> MagicMock:
    """把 get_async_client 替换成带指定 post 的客户端并返回 mock。"""
    mock_client = stack.enter_context(
        patch("app.services.rerank_service.get_async_client")
    )
    mock_client.return_value.post = post
    return mock_client


@pytest.mark.asyncio
async def test_reorders_chunks_by_relevance_score():
    c1 = _make_chunk("第一个分块", "c1")
    c2 = _make_chunk("第二个分块", "c2")
    response = MagicMock()
    response.json.return_value = {
        "results": [
            {"index": 1, "relevance_score": 0.9},
            {"index": 0, "relevance_score": 0.1},
        ]
    }
    with patch("app.services.rerank_service.get_async_client") as mock_client:
        mock_client.return_value.post = AsyncMock(return_value=response)
        out = await rerank_chunks("查询", [c1, c2], top_n=2)

    assert out == [c2, c1]


@pytest.mark.asyncio
async def test_limits_to_top_n():
    chunks = [_make_chunk(f"分块{i}", f"c{i}") for i in range(4)]
    response = MagicMock()
    response.json.return_value = {
        "results": [
            {"index": 3, "relevance_score": 1.0},
            {"index": 0, "relevance_score": 0.5},
            {"index": 1, "relevance_score": 0.4},
            {"index": 2, "relevance_score": 0.3},
        ]
    }
    with patch("app.services.rerank_service.get_async_client") as mock_client:
        mock_client.return_value.post = AsyncMock(return_value=response)
        out = await rerank_chunks("查询", chunks, top_n=2)

    assert out == [chunks[3], chunks[0]]


@pytest.mark.asyncio
async def test_falls_back_to_original_order_on_error():
    c1 = _make_chunk("分块一", "c1")
    c2 = _make_chunk("分块二", "c2")
    with patch("app.services.rerank_service.get_async_client") as mock_client:
        mock_client.return_value.post = AsyncMock(side_effect=Exception("API down"))
        out = await rerank_chunks("查询", [c1, c2], top_n=1)

    assert out == [c1]


def _capture_post(mock_client):
    response = MagicMock()
    response.json.return_value = {
        "results": [{"index": 0, "relevance_score": 0.5}]
    }
    mock_client.return_value.post = AsyncMock(return_value=response)
    return mock_client.return_value.post


def _posted_url(post) -> str:
    return post.call_args[0][0]


def _posted_auth(post) -> str:
    return post.call_args[1]["headers"]["Authorization"]


@pytest.mark.asyncio
async def test_explicit_params_take_priority():
    """显式传入的 base_url/api_key 优先于所有配置。"""
    c1 = _make_chunk("分块一", "c1")
    with patch("app.services.rerank_service.get_async_client") as mock_client:
        post = _capture_post(mock_client)
        out = await rerank_chunks(
            "查询", [c1], top_n=1, base_url="http://custom:9999/v1", api_key="rk-custom"
        )

    assert out == [c1]
    assert _posted_url(post) == "http://custom:9999/v1/rerank"
    assert _posted_auth(post) == "Bearer rk-custom"


@pytest.mark.asyncio
async def test_rerank_config_precedes_embedding_config():
    """RAG_RERANK_* 配置优先于 EMBEDDING_* 配置（embedding 切本地后精排仍走外部）。"""
    c1 = _make_chunk("分块一", "c1")
    with (
        patch("app.services.rerank_service.get_async_client") as mock_client,
        patch.object(
            app.services.rerank_service.settings,
            "rag_rerank_base_url",
            "https://api.siliconflow.cn/v1",
        ),
        patch.object(
            app.services.rerank_service.settings,
            "rag_rerank_api_key",
            "sk-rerank",
        ),
        patch.object(
            app.services.rerank_service.settings,
            "embedding_base_url",
            "http://ollama:11434/v1",
        ),
        patch.object(
            app.services.rerank_service.settings,
            "embedding_api_key",
            "ollama",
        ),
    ):
        post = _capture_post(mock_client)
        out = await rerank_chunks("查询", [c1], top_n=1)

    assert out == [c1]
    assert _posted_url(post) == "https://api.siliconflow.cn/v1/rerank"
    assert _posted_auth(post) == "Bearer sk-rerank"


@pytest.mark.asyncio
async def test_falls_back_to_embedding_config():
    """未配置 RAG_RERANK_* 时回退 EMBEDDING_* 配置（旧部署兼容）。"""
    c1 = _make_chunk("分块一", "c1")
    with (
        patch("app.services.rerank_service.get_async_client") as mock_client,
        patch.object(
            app.services.rerank_service.settings, "rag_rerank_base_url", None
        ),
        patch.object(
            app.services.rerank_service.settings, "rag_rerank_api_key", None
        ),
        patch.object(
            app.services.rerank_service.settings,
            "embedding_base_url",
            "http://embed:11434/v1",
        ),
        patch.object(
            app.services.rerank_service.settings,
            "embedding_api_key",
            "sk-embed",
        ),
    ):
        post = _capture_post(mock_client)
        out = await rerank_chunks("查询", [c1], top_n=1)

    assert out == [c1]
    assert _posted_url(post) == "http://embed:11434/v1/rerank"
    assert _posted_auth(post) == "Bearer sk-embed"


# ---------------------------------------------------------------------------
# 健康状态与冷却：失败不再静默，402 立即长冷却，超时累计 3 次短冷却
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_hard_failure_402_enters_cooldown_and_skips_next_http_call():
    """402 余额不足：标记降级 + 立即冷却，第二次调用不再发外部 HTTP。"""
    other = _make_chunk("普通分块，无关内容", "c1")
    target = _make_chunk("NH1 电池的循环寿命测试", "c2")
    response = MagicMock()
    response.raise_for_status = MagicMock(side_effect=_http_status_error(402))

    with ExitStack() as stack:
        for settings_patch in _settings_patches():
            stack.enter_context(settings_patch)
        post = AsyncMock(return_value=response)
        _mock_client(stack, post)

        status: dict = {}
        out = await rerank_chunks(
            "NH1 电池循环寿命", [other, target], top_n=2, status=status
        )
        health = get_rerank_health()

        first_calls = post.await_count
        status2: dict = {}
        out2 = await rerank_chunks(
            "NH1 电池循环寿命", [other, target], top_n=2, status=status2
        )
        second_calls = post.await_count

    # 首次：降级标记 + 硬失败冷却；last_error 只含类型/状态码，不含密钥
    assert first_calls == 1
    assert status["rerank_degraded"] is True
    assert status["rerank_cooldown"] is True  # 本次失败即进入冷却
    assert health["state"] == "cooldown"
    assert health["cooldown_reason"] == "hard"
    assert health["cooldown_remaining_s"] > 0
    assert health["cooldown_until"] is not None
    assert health["consecutive_failures"] == 1
    assert health["last_error"] == {
        "type": "HTTPStatusError",
        "status_code": 402,
        "reason": "HTTP 402",
    }
    assert "sk-unit-test" not in json.dumps(health)
    # 本地兜底：含技术 token NH1 的分块被提前
    assert out[0] is target

    # 冷却期内：直接跳过外部 HTTP，仍标记降级 + 冷却
    assert second_calls == 1
    assert status2["rerank_degraded"] is True
    assert status2["rerank_cooldown"] is True
    assert out2[0] is target


@pytest.mark.asyncio
async def test_timeout_uses_local_fallback_and_marks_degraded():
    """超时（瞬时失败首犯）：不立即冷却，但必须标记降级并走本地兜底。"""
    plain = _make_chunk("无关内容", "c1")
    target = _make_chunk("YOLOv8 在 COCO 上的 mAP@0.5 更高", "c2")

    with ExitStack() as stack:
        for settings_patch in _settings_patches():
            stack.enter_context(settings_patch)
        post = AsyncMock(side_effect=httpx.TimeoutException("timeout"))
        _mock_client(stack, post)

        status: dict = {}
        out = await rerank_chunks(
            "YOLOv8 的 mAP@0.5 怎么样", [plain, target], top_n=1, status=status
        )
        health = get_rerank_health()

    assert post.await_count == 1
    assert out == [target]
    assert status["rerank_degraded"] is True
    assert "rerank_cooldown" not in status
    assert health["state"] == "degraded"
    assert health["consecutive_failures"] == 1
    assert health["cooldown_remaining_s"] == 0
    assert health["last_error"]["reason"] == "timeout"


@pytest.mark.asyncio
async def test_three_transient_failures_enter_transient_cooldown():
    """连续 3 次瞬时失败后进入短冷却，第 4 次不再发 HTTP。"""
    chunks = [_make_chunk("分块内容", "c1")]
    with ExitStack() as stack:
        for settings_patch in _settings_patches():
            stack.enter_context(settings_patch)
        post = AsyncMock(side_effect=httpx.ConnectError("network down"))
        _mock_client(stack, post)

        for _ in range(3):
            await rerank_chunks("NH1 分块", chunks, top_n=1)
        health = get_rerank_health()
        calls_after_three = post.await_count
        await rerank_chunks("NH1 分块", chunks, top_n=1)

    assert calls_after_three == 3
    assert post.await_count == 3  # 冷却期内跳过外部调用
    assert health["state"] == "cooldown"
    assert health["cooldown_reason"] == "transient"
    assert health["consecutive_failures"] == 3


@pytest.mark.asyncio
async def test_success_updates_health_snapshot():
    """成功调用后健康快照回到 ok，记录成功时间且无冷却。"""
    c1 = _make_chunk("第一个分块", "c1")
    c2 = _make_chunk("第二个分块", "c2")
    response = MagicMock()
    response.json.return_value = {
        "results": [
            {"index": 1, "relevance_score": 0.9},
            {"index": 0, "relevance_score": 0.1},
        ]
    }
    with ExitStack() as stack:
        for settings_patch in _settings_patches():
            stack.enter_context(settings_patch)
        post = AsyncMock(return_value=response)
        _mock_client(stack, post)

        status: dict = {}
        out = await rerank_chunks("查询", [c1, c2], top_n=2, status=status)
        health = get_rerank_health()

    assert out == [c2, c1]
    assert status == {}  # 成功时不动状态字典
    assert health["state"] == "ok"
    assert health["consecutive_failures"] == 0
    assert health["total_successes"] == 1
    assert health["last_success_at"] is not None
    assert health["last_error"] is None
    assert health["cooldown_until"] is None
    assert health["cooldown_remaining_s"] == 0


# ---------------------------------------------------------------------------
# 本地兜底重排：仅技术 token 查询生效，纯自然语言保持原序
# ---------------------------------------------------------------------------


def test_local_lexical_rerank_promotes_technical_token_chunk():
    """含 NH1 的分块被提前；结果长度受 top_n 限制，条目对象不变。"""
    other1 = _make_chunk("普通分块一", "c1")
    target = _make_chunk("NH1 电池的循环寿命测试", "c2")
    other2 = _make_chunk("普通分块二", "c3")

    out = _local_lexical_rerank("NH1 电池循环寿命", [other1, target, other2], top_n=2)

    assert out == [target, other1]
    assert out[0] is target  # 不复制、不修改条目对象
    assert len(out) <= 2


def test_local_lexical_rerank_weights_title_hits():
    """标题命中权重高于正文命中。"""
    title_hit = _make_chunk("正文没有型号", "c1")
    title_hit.chunk_metadata = {"doc_title": "YOLOv8 改进方法"}
    content_hit = _make_chunk("正文提到 YOLOv8 的实验结果", "c2")
    content_hit.chunk_metadata = {"doc_title": "其他文献"}

    out = _local_lexical_rerank("YOLOv8 的改进", [content_hit, title_hit], top_n=2)

    assert out == [title_hit, content_hit]


def test_local_lexical_rerank_keeps_natural_language_order():
    """纯自然语言（中文）查询不含技术 token，保持原顺序。"""
    c1 = _make_chunk("第一个分块", "c1")
    c2 = _make_chunk("第二个分块", "c2")
    c3 = _make_chunk("第三个分块", "c3")

    out = _local_lexical_rerank("深度学习的原理是什么", [c1, c2, c3], top_n=2)

    assert out == [c1, c2]


def test_local_lexical_rerank_clamps_and_never_raises():
    """top_n 越界/异常输入也安全，返回长度不超过候选数。"""
    c1 = _make_chunk("NH1 内容", "c1")

    assert _local_lexical_rerank("NH1", [c1], top_n=99) == [c1]
    assert _local_lexical_rerank("NH1", [], top_n=5) == []
    assert _local_lexical_rerank("NH1", [c1], top_n=0) == [c1]


@pytest.mark.asyncio
async def test_external_rerank_disabled_skips_http_and_uses_local():
    """精排总开关关闭时不发外部请求，仍可按本地开关做词面兜底。"""
    plain = _make_chunk("普通分块", "c1")
    target = _make_chunk("NH1 电池分块", "c2")
    with ExitStack() as stack:
        for settings_patch in _settings_patches(rag_rerank_enabled=False):
            stack.enter_context(settings_patch)
        post = AsyncMock()
        _mock_client(stack, post)

        out = await rerank_chunks("NH1 电池", [plain, target], top_n=1)

    assert post.await_count == 0
    assert out == [target]


@pytest.mark.asyncio
async def test_local_fallback_disabled_keeps_original_order_on_failure():
    """本地兜底开关关闭时，外部失败直接返回原顺序前 top_n 条。"""
    plain = _make_chunk("普通分块", "c1")
    target = _make_chunk("NH1 电池分块", "c2")
    with ExitStack() as stack:
        for settings_patch in _settings_patches(rag_local_rerank_enabled=False):
            stack.enter_context(settings_patch)
        post = AsyncMock(side_effect=httpx.TimeoutException("timeout"))
        _mock_client(stack, post)

        status: dict = {}
        out = await rerank_chunks("NH1 电池", [plain, target], top_n=1, status=status)

    assert out == [plain]
    assert status["rerank_degraded"] is True
