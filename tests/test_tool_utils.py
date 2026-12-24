"""Runtime tool_utils unit tests: chat_complete retry matrix and tool payload truncation."""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.runtime.tool_utils import (
    TOOL_MESSAGE_MAX_CHARS,
    AgentLLMError,
    _tool_message_content,
    chat_complete,
)


def _llm_message(content="", calls=None):
    message = {"role": "assistant", "content": content}
    if calls:
        message["tool_calls"] = calls
    return message


def _http_response(status_code=200, message=None):
    response = MagicMock()
    response.status_code = status_code
    if message is not None:
        response.json.return_value = {"choices": [{"message": message}]}
    return response


def _fake_settings():
    return MagicMock(
        llm_api_key="test-" + "key",
        llm_base_url="http://llm.test/v1",
        llm_model="test-model",
    )


def _mock_client(responses):
    client = MagicMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    client.post = AsyncMock(side_effect=responses)
    return client


@pytest.mark.asyncio
async def test_chat_complete_parses_message():
    client = _mock_client([_http_response(message=_llm_message("你好"))])
    with (
        patch("app.services.runtime.tool_utils.httpx.AsyncClient", return_value=client),
        patch("app.services.runtime.tool_utils.get_settings", return_value=_fake_settings()),
    ):
        msg = await chat_complete([{"role": "user", "content": "hi"}])
    assert msg["content"] == "你好"
    assert "tool_calls" not in msg


@pytest.mark.asyncio
async def test_chat_complete_retries_once_on_429(monkeypatch):
    monkeypatch.setattr("app.services.runtime.tool_utils.LLM_RETRY_BACKOFF_S", 0)
    client = _mock_client(
        [_http_response(status_code=429), _http_response(message=_llm_message("ok"))]
    )
    with (
        patch("app.services.runtime.tool_utils.httpx.AsyncClient", return_value=client),
        patch("app.services.runtime.tool_utils.get_settings", return_value=_fake_settings()),
    ):
        msg = await chat_complete([{"role": "user", "content": "hi"}])
    assert msg["content"] == "ok"
    assert client.post.await_count == 2


@pytest.mark.asyncio
async def test_chat_complete_gives_up_after_retry(monkeypatch):
    monkeypatch.setattr("app.services.runtime.tool_utils.LLM_RETRY_BACKOFF_S", 0)
    client = _mock_client(
        [_http_response(status_code=500), _http_response(status_code=500)]
    )
    with (
        patch("app.services.runtime.tool_utils.httpx.AsyncClient", return_value=client),
        patch("app.services.runtime.tool_utils.get_settings", return_value=_fake_settings()),
        pytest.raises(AgentLLMError),
    ):
        await chat_complete([{"role": "user", "content": "hi"}])


@pytest.mark.asyncio
async def test_chat_complete_rejects_empty_response():
    client = _mock_client([_http_response(message=_llm_message(""))])
    with (
        patch("app.services.runtime.tool_utils.httpx.AsyncClient", return_value=client),
        patch("app.services.runtime.tool_utils.get_settings", return_value=_fake_settings()),
        pytest.raises(AgentLLMError),
    ):
        await chat_complete([{"role": "user", "content": "hi"}])


@pytest.mark.asyncio
async def test_chat_complete_no_retry_on_4xx(monkeypatch):
    monkeypatch.setattr("app.services.runtime.tool_utils.LLM_RETRY_BACKOFF_S", 0)
    client = _mock_client([_http_response(status_code=401)])
    with (
        patch("app.services.runtime.tool_utils.httpx.AsyncClient", return_value=client),
        patch("app.services.runtime.tool_utils.get_settings", return_value=_fake_settings()),
        pytest.raises(AgentLLMError),
    ):
        await chat_complete([{"role": "user", "content": "hi"}])
    assert client.post.await_count == 1


def test_tool_message_small_payload_passes_through():
    text = _tool_message_content({"papers": [{"title": "T"}]})
    assert '"title"' in text
    assert "truncated" not in text


def test_tool_message_oversized_payload_degrades_with_notice():
    big = {"full_text": "A" * (TOOL_MESSAGE_MAX_CHARS * 2) + "TAIL_MARK"}
    text = _tool_message_content(big)

    assert len(text) <= TOOL_MESSAGE_MAX_CHARS
    parsed = json.loads(text)
    assert parsed["truncated"] is True
    assert parsed["original_chars"] > TOOL_MESSAGE_MAX_CHARS
    assert "截断" in parsed["notice"]
    assert parsed["head"].startswith('{"full_text"')
    assert "TAIL_MARK" in parsed["tail"]
