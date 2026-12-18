"""Pure data protocols and state types for Runtime v2."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal, Protocol
from uuid import uuid4


class RunStatus(StrEnum):
    """Lifecycle status of an agent run."""

    RUNNING = "RUNNING"
    PAUSED = "PAUSED"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELED = "CANCELED"


HookAction = Literal["continue", "reject", "pause", "stop", "retry"]


@dataclass(slots=True)
class HookDecision:
    """Decision returned by a runtime hook at a lifecycle point."""

    action: HookAction = "continue"
    reason: str | None = None
    payload: dict[str, Any] | None = None
    user_notice: str | None = None
    model_notice: str | None = None
    disable_tools: tuple[str, ...] = ()
    force_answer: bool = False

    @classmethod
    def allow(
        cls,
        *,
        user_notice: str | None = None,
        model_notice: str | None = None,
        force_answer: bool = False,
        disable_tools: Sequence[str] = (),
        payload: dict[str, Any] | None = None,
    ) -> HookDecision:
        return cls(
            action="continue",
            user_notice=user_notice,
            model_notice=model_notice,
            force_answer=force_answer,
            disable_tools=tuple(disable_tools),
            payload=payload,
        )

    @classmethod
    def reject(
        cls,
        reason: str,
        *,
        user_notice: str | None = None,
        model_notice: str | None = None,
        disable_tools: Sequence[str] = (),
        payload: dict[str, Any] | None = None,
    ) -> HookDecision:
        return cls(
            action="reject",
            reason=reason,
            user_notice=user_notice,
            model_notice=model_notice,
            disable_tools=tuple(disable_tools),
            payload=payload,
        )

    @classmethod
    def pause(
        cls,
        payload: dict[str, Any] | None = None,
        *,
        reason: str | None = None,
        user_notice: str | None = None,
    ) -> HookDecision:
        return cls(
            action="pause",
            reason=reason,
            payload=dict(payload) if payload is not None else {},
            user_notice=user_notice,
        )

    @classmethod
    def stop(
        cls,
        reason: str,
        *,
        user_notice: str | None = None,
        model_notice: str | None = None,
    ) -> HookDecision:
        return cls(
            action="stop",
            reason=reason,
            user_notice=user_notice,
            model_notice=model_notice,
        )

    @classmethod
    def retry(
        cls,
        *,
        reason: str | None = None,
        model_notice: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> HookDecision:
        return cls(
            action="retry",
            reason=reason,
            model_notice=model_notice,
            payload=payload,
        )


@dataclass(slots=True)
class ToolCallItem:
    """Normalized representation of a pending or executed tool call."""

    call_id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)
    raw_arguments: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "call_id": self.call_id,
            "name": self.name,
            "arguments": dict(self.arguments),
            "raw_arguments": self.raw_arguments,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ToolCallItem:
        raw_args = data.get("arguments")
        if isinstance(raw_args, Mapping):
            parsed = dict(raw_args)
            raw_str = data.get("raw_arguments")
        elif isinstance(raw_args, str):
            raw_str = raw_args
            try:
                loaded = json.loads(raw_args)
                parsed = loaded if isinstance(loaded, dict) else {}
            except json.JSONDecodeError:
                parsed = {}
        else:
            parsed = {}
            raw_str = data.get("raw_arguments")
        return cls(
            call_id=str(data.get("call_id") or data.get("id") or uuid4().hex),
            name=str(data.get("name") or ""),
            arguments=parsed,
            raw_arguments=str(raw_str) if raw_str is not None else None,
        )

    def to_openai_tool_call(self) -> dict[str, Any]:
        args_str = (
            self.raw_arguments
            if self.raw_arguments is not None
            else json.dumps(self.arguments, ensure_ascii=False)
        )
        return {
            "id": self.call_id,
            "type": "function",
            "function": {"name": self.name, "arguments": args_str},
        }


@dataclass(slots=True)
class ToolResultItem:
    """Normalized result returned by a tool executor."""

    call_id: str
    name: str
    ok: bool = True
    content: str = ""
    payload: Any = None
    result_count: int | None = None
    error: str | None = None

    def to_message(self) -> dict[str, Any]:
        return {
            "role": "tool",
            "tool_call_id": self.call_id,
            "name": self.name,
            "content": self.content,
        }


@dataclass(slots=True)
class LLMResponse:
    """Normalized response returned by an LLM caller."""

    content: str = ""
    tool_calls: list[ToolCallItem] = field(default_factory=list)
    usage: dict[str, Any] = field(default_factory=dict)
    reasoning_content: str | None = None
    raw: dict[str, Any] | None = None

    def to_assistant_message(self) -> dict[str, Any]:
        msg: dict[str, Any] = {"role": "assistant", "content": self.content}
        if self.tool_calls:
            msg["tool_calls"] = [tc.to_openai_tool_call() for tc in self.tool_calls]
        if self.reasoning_content:
            msg["reasoning_content"] = self.reasoning_content
        return msg


@dataclass(slots=True)
class RuntimeEvent:
    """Structured event emitted during runtime execution."""

    type: str
    data: dict[str, Any] = field(default_factory=dict)
    run_id: str = ""
    step_seq: int = 0
    round_index: int = 0


def _default_usage_totals() -> dict[str, Any]:
    return {
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "cached_tokens": 0,
        "cost_usd": 0.0,
    }


@dataclass(slots=True)
class RunState:
    """Serializable runtime state persisted across checkpoints."""

    run_id: str = field(default_factory=lambda: uuid4().hex)
    user_id: str = ""
    conversation_id: str | None = None
    mode_key: str = "agent"
    scenario_id: str | None = None
    manifest_hash: str | None = None
    status: RunStatus = RunStatus.RUNNING
    round_index: int = 0
    step_seq: int = 0
    last_msg_seq: int = 0
    messages: list[dict[str, Any]] = field(default_factory=list)
    pending_tool_calls: list[ToolCallItem] = field(default_factory=list)
    hook_state: dict[str, dict[str, Any]] = field(default_factory=dict)
    usage_totals: dict[str, Any] = field(default_factory=_default_usage_totals)
    elapsed_s: float = 0.0
    pause_payload: dict[str, Any] | None = None
    final_answer: str = ""
    stopped_reason: str = ""
    force_answer: bool = False
    parent_run_id: str | None = None
    forked_from_seq: int | None = None

    def ensure_hook_bucket(self, name: str) -> dict[str, Any]:
        bucket = self.hook_state.get(name)
        if not isinstance(bucket, dict):
            bucket = {}
            self.hook_state[name] = bucket
        return bucket

    def add_usage(self, usage: Mapping[str, Any] | None) -> None:
        if not usage:
            return
        self.usage_totals["prompt_tokens"] = int(
            self.usage_totals.get("prompt_tokens", 0)
        ) + int(usage.get("prompt_tokens") or 0)
        self.usage_totals["completion_tokens"] = int(
            self.usage_totals.get("completion_tokens", 0)
        ) + int(usage.get("completion_tokens") or 0)
        self.usage_totals["cached_tokens"] = int(
            self.usage_totals.get("cached_tokens", 0)
        ) + int(usage.get("cached_tokens") or 0)
        self.usage_totals["cost_usd"] = float(
            self.usage_totals.get("cost_usd", 0.0)
        ) + float(usage.get("cost_usd") or 0.0)

    def total_tokens(self) -> int:
        return int(self.usage_totals.get("prompt_tokens", 0)) + int(
            self.usage_totals.get("completion_tokens", 0)
        )


def _utcnow() -> datetime:
    return datetime.now(UTC)


@dataclass(slots=True)
class RunRecord:
    """Persistent run header record (mirrors agent_runs)."""

    id: str
    user_id: str
    conversation_id: str | None = None
    mode_key: str = "agent"
    scenario_id: str | None = None
    manifest_hash: str | None = None
    status: RunStatus = RunStatus.RUNNING
    latest_seq: int = 0
    parent_run_id: str | None = None
    forked_from_seq: int | None = None
    created_at: datetime = field(default_factory=_utcnow)
    updated_at: datetime = field(default_factory=_utcnow)


@dataclass(slots=True)
class MessageRecord:
    """Append-only message record (mirrors agent_run_messages)."""

    id: str
    run_id: str
    seq: int
    role: str
    payload: dict[str, Any]
    created_at: datetime = field(default_factory=_utcnow)


@dataclass(slots=True)
class CheckpointRecord:
    """Bookmark-based checkpoint record (mirrors agent_checkpoints)."""

    id: str
    run_id: str
    step_seq: int
    status: RunStatus
    round_index: int
    last_msg_seq: int
    pending_tool_calls: list[dict[str, Any]] = field(default_factory=list)
    hook_state: dict[str, dict[str, Any]] = field(default_factory=dict)
    usage_totals: dict[str, Any] = field(default_factory=_default_usage_totals)
    elapsed_s: float = 0.0
    pause_payload: dict[str, Any] | None = None
    final_answer: str = ""
    stopped_reason: str = ""
    force_answer: bool = False
    created_at: datetime = field(default_factory=_utcnow)


@dataclass(frozen=True, slots=True)
class ScenarioPack:
    """Declarative scenario configuration adapted for the runtime."""

    key: str
    label: str
    subtitle: str = ""
    manifest_hash: str = ""
    visible: bool = True
    aliases: tuple[str, ...] = ()
    system_prompt: str = ""
    tools: tuple[str, ...] = ()
    core_tools: tuple[str, ...] = ()
    post_guards: tuple[str, ...] = ()
    skill_domain: str | None = None
    skills: tuple[dict[str, Any], ...] = ()
    hooks_config: dict[str, Any] = field(default_factory=dict)
    max_rounds: int | None = None
    budget_s: float | None = None
    token_budget: int | None = None
    reasoning_effort: str | None = None


class LLMCaller(Protocol):
    """Protocol for invoking the language model for one round."""

    async def __call__(
        self, messages: list[dict[str, Any]], tools_enabled: bool
    ) -> LLMResponse: ...


class ToolExecutor(Protocol):
    """Protocol for executing a single tool call."""

    async def __call__(self, call: ToolCallItem) -> ToolResultItem: ...


EventSink = Callable[[RuntimeEvent], Awaitable[None] | None]
