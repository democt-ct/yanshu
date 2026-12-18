"""Stateless hook base class and priority-ordered lifecycle chain."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from app.services.runtime.types import (
    HookDecision,
    LLMResponse,
    RunState,
    ToolCallItem,
    ToolResultItem,
)


@dataclass(slots=True)
class RuntimeHook:
    """Stateless lifecycle hook; all mutable state must live in RunState.hook_state."""

    name: str
    priority: int = 50

    async def before_llm(self, state: RunState) -> HookDecision:
        return HookDecision.allow()

    async def after_llm(self, state: RunState, response: LLMResponse) -> HookDecision:
        return HookDecision.allow()

    async def before_tool(self, state: RunState, call: ToolCallItem) -> HookDecision:
        return HookDecision.allow()

    async def after_tool(
        self, state: RunState, call: ToolCallItem, result: ToolResultItem
    ) -> HookDecision:
        return HookDecision.allow()

    async def before_finish(self, state: RunState, answer: str) -> HookDecision:
        return HookDecision.allow()


def _merge_continue_fields(
    target: HookDecision,
    incoming: HookDecision,
    user_notices: list[str],
    model_notices: list[str],
    disabled: list[str],
) -> None:
    if incoming.reason:
        target.reason = incoming.reason
    if incoming.user_notice:
        user_notices.append(incoming.user_notice)
    if incoming.model_notice:
        model_notices.append(incoming.model_notice)
    if incoming.disable_tools:
        disabled.extend(incoming.disable_tools)
    if incoming.force_answer:
        target.force_answer = True
    if incoming.payload:
        merged_payload = dict(target.payload or {})
        merged_payload.update(incoming.payload)
        target.payload = merged_payload


def _finalize_merged(
    decision: HookDecision,
    user_notices: list[str],
    model_notices: list[str],
    disabled: list[str],
) -> HookDecision:
    if user_notices and not decision.user_notice:
        decision.user_notice = "\n".join(user_notices)
    if model_notices and not decision.model_notice:
        decision.model_notice = "\n".join(model_notices)
    if disabled:
        merged_disabled = list(dict.fromkeys([*disabled, *decision.disable_tools]))
        decision.disable_tools = tuple(merged_disabled)
    return decision


class HookChain:
    """Executes runtime hooks in ascending priority order with short-circuiting."""

    def __init__(self, hooks: Iterable[RuntimeHook] = ()) -> None:
        indexed = list(enumerate(hooks))
        indexed.sort(key=lambda pair: (pair[1].priority, pair[0]))
        self._hooks: tuple[RuntimeHook, ...] = tuple(h for _, h in indexed)

    @property
    def hooks(self) -> tuple[RuntimeHook, ...]:
        return self._hooks

    async def run_before_llm(self, state: RunState) -> HookDecision:
        agg = HookDecision.allow()
        user_notices: list[str] = []
        model_notices: list[str] = []
        disabled: list[str] = []
        for hook in self._hooks:
            dec = await hook.before_llm(state)
            if dec.action in {"stop", "pause"}:
                return _finalize_merged(dec, user_notices, model_notices, disabled)
            _merge_continue_fields(agg, dec, user_notices, model_notices, disabled)
        return _finalize_merged(agg, user_notices, model_notices, disabled)

    async def run_after_llm(self, state: RunState, response: LLMResponse) -> HookDecision:
        agg = HookDecision.allow()
        user_notices: list[str] = []
        model_notices: list[str] = []
        disabled: list[str] = []
        for hook in self._hooks:
            dec = await hook.after_llm(state, response)
            if dec.action in {"stop", "pause"}:
                return _finalize_merged(dec, user_notices, model_notices, disabled)
            _merge_continue_fields(agg, dec, user_notices, model_notices, disabled)
        return _finalize_merged(agg, user_notices, model_notices, disabled)

    async def run_before_tool(self, state: RunState, call: ToolCallItem) -> HookDecision:
        user_notices: list[str] = []
        model_notices: list[str] = []
        disabled: list[str] = []
        agg = HookDecision.allow()
        for hook in self._hooks:
            dec = await hook.before_tool(state, call)
            if dec.action != "continue":
                return _finalize_merged(dec, user_notices, model_notices, disabled)
            _merge_continue_fields(agg, dec, user_notices, model_notices, disabled)
        return _finalize_merged(agg, user_notices, model_notices, disabled)

    async def run_after_tool(
        self, state: RunState, call: ToolCallItem, result: ToolResultItem
    ) -> HookDecision:
        agg = HookDecision.allow()
        user_notices: list[str] = []
        model_notices: list[str] = []
        disabled: list[str] = []
        for hook in self._hooks:
            dec = await hook.after_tool(state, call, result)
            if dec.payload and "content" in dec.payload:
                result.content = str(dec.payload["content"])
                agg.payload = dict(dec.payload)
            if dec.action in {"stop", "pause"}:
                return _finalize_merged(dec, user_notices, model_notices, disabled)
            _merge_continue_fields(agg, dec, user_notices, model_notices, disabled)
        return _finalize_merged(agg, user_notices, model_notices, disabled)

    async def run_before_finish(self, state: RunState, answer: str) -> HookDecision:
        current_answer = answer
        agg = HookDecision.allow()
        user_notices: list[str] = []
        model_notices: list[str] = []
        disabled: list[str] = []
        for hook in self._hooks:
            dec = await hook.before_finish(state, current_answer)
            if dec.payload and "answer" in dec.payload:
                current_answer = str(dec.payload["answer"])
                agg.payload = {"answer": current_answer}
            if dec.action in {"retry", "pause", "stop"}:
                return _finalize_merged(dec, user_notices, model_notices, disabled)
            _merge_continue_fields(agg, dec, user_notices, model_notices, disabled)
        return _finalize_merged(agg, user_notices, model_notices, disabled)
