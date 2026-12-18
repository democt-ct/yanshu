"""Checkpoint store abstraction and append-only in-memory implementation."""

from __future__ import annotations

import json
from abc import ABC, abstractmethod
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from app.services.runtime.types import (
    CheckpointRecord,
    MessageRecord,
    RunRecord,
    RunState,
    RunStatus,
    ToolCallItem,
)


def _json_clone(value: Any, *, field_name: str) -> Any:
    """Round-trip through JSON to guarantee serializability and deep isolation."""
    try:
        dumped = json.dumps(value, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise TypeError(
            f"Runtime state field '{field_name}' must be strictly JSON-serializable: {exc}"
        ) from exc
    return json.loads(dumped)


class CheckpointStore(ABC):
    """Abstract persistence interface for three-table bookmark checkpoints."""

    @abstractmethod
    async def create_run(self, state: RunState) -> RunRecord: ...

    @abstractmethod
    async def get_run(self, run_id: str) -> RunRecord | None: ...

    @abstractmethod
    async def append_messages(
        self, run_id: str, messages: Sequence[dict[str, Any]]
    ) -> list[MessageRecord]: ...

    @abstractmethod
    async def save_checkpoint(self, state: RunState) -> CheckpointRecord: ...

    @abstractmethod
    async def load_run(
        self, run_id: str, *, step_seq: int | None = None
    ) -> RunState: ...

    @abstractmethod
    async def list_checkpoints(self, run_id: str) -> list[CheckpointRecord]: ...

    @abstractmethod
    async def list_messages(
        self, run_id: str, *, max_seq: int | None = None
    ) -> list[MessageRecord]: ...

    @abstractmethod
    async def fork_run(
        self,
        source_run_id: str,
        from_step_seq: int,
        *,
        new_run_id: str | None = None,
        override_prompt: str | None = None,
    ) -> RunState: ...


class InMemoryCheckpointStore(CheckpointStore):
    """Append-only three-table checkpoint store backed by in-memory dicts."""

    def __init__(self) -> None:
        self._runs: dict[str, RunRecord] = {}
        self._messages: dict[str, list[MessageRecord]] = {}
        self._checkpoints: dict[str, list[CheckpointRecord]] = {}

    async def create_run(self, state: RunState) -> RunRecord:
        existing = self._runs.get(state.run_id)
        if existing is not None:
            return existing
        record = RunRecord(
            id=state.run_id,
            user_id=state.user_id,
            conversation_id=state.conversation_id,
            mode_key=state.mode_key,
            scenario_id=state.scenario_id,
            manifest_hash=state.manifest_hash,
            status=RunStatus(state.status),
            latest_seq=state.step_seq,
            parent_run_id=state.parent_run_id,
            forked_from_seq=state.forked_from_seq,
        )
        self._runs[state.run_id] = record
        self._messages[state.run_id] = []
        self._checkpoints[state.run_id] = []
        return record

    async def get_run(self, run_id: str) -> RunRecord | None:
        return self._runs.get(run_id)

    async def append_messages(
        self, run_id: str, messages: Sequence[dict[str, Any]]
    ) -> list[MessageRecord]:
        if run_id not in self._runs:
            raise KeyError(f"Unknown run_id: {run_id}")
        bucket = self._messages[run_id]
        created: list[MessageRecord] = []
        for msg in messages:
            cloned_payload = _json_clone(dict(msg), field_name="messages")
            seq = len(bucket) + 1
            rec = MessageRecord(
                id=uuid4().hex,
                run_id=run_id,
                seq=seq,
                role=str(cloned_payload.get("role") or "user"),
                payload=cloned_payload,
            )
            bucket.append(rec)
            created.append(rec)
        return created

    async def save_checkpoint(self, state: RunState) -> CheckpointRecord:
        run_rec = self._runs.get(state.run_id)
        if run_rec is None:
            run_rec = await self.create_run(state)

        msg_count = len(self._messages[state.run_id])
        if state.last_msg_seq > msg_count:
            raise ValueError(
                f"last_msg_seq ({state.last_msg_seq}) exceeds persisted message count ({msg_count})"
            )

        next_step = len(self._checkpoints[state.run_id]) + 1
        state.step_seq = next_step
        pending = _json_clone(
            [tc.to_dict() for tc in state.pending_tool_calls],
            field_name="pending_tool_calls",
        )
        hook_state = _json_clone(state.hook_state, field_name="hook_state")
        usage_totals = _json_clone(state.usage_totals, field_name="usage_totals")
        pause_payload = (
            _json_clone(state.pause_payload, field_name="pause_payload")
            if state.pause_payload is not None
            else None
        )

        cp = CheckpointRecord(
            id=uuid4().hex,
            run_id=state.run_id,
            step_seq=next_step,
            status=RunStatus(state.status),
            round_index=state.round_index,
            last_msg_seq=state.last_msg_seq,
            pending_tool_calls=pending,
            hook_state=hook_state,
            usage_totals=usage_totals,
            elapsed_s=float(state.elapsed_s),
            pause_payload=pause_payload,
            final_answer=state.final_answer,
            stopped_reason=state.stopped_reason,
            force_answer=bool(state.force_answer),
        )
        self._checkpoints[state.run_id].append(cp)
        run_rec.latest_seq = next_step
        run_rec.status = cp.status
        run_rec.updated_at = datetime.now(UTC)
        return cp

    async def load_run(
        self, run_id: str, *, step_seq: int | None = None
    ) -> RunState:
        run_rec = self._runs.get(run_id)
        if run_rec is None:
            raise KeyError(f"Unknown run_id: {run_id}")
        cps = self._checkpoints.get(run_id, [])
        if not cps:
            raise KeyError(f"No checkpoints saved for run_id: {run_id}")
        if step_seq is None:
            cp = cps[-1]
        else:
            matches = [item for item in cps if item.step_seq == step_seq]
            if not matches:
                raise KeyError(f"Checkpoint step_seq={step_seq} not found for run_id={run_id}")
            cp = matches[0]

        msgs = [
            _json_clone(m.payload, field_name="messages")
            for m in self._messages.get(run_id, [])
            if m.seq <= cp.last_msg_seq
        ]
        pending = [
            ToolCallItem.from_dict(item)
            for item in _json_clone(cp.pending_tool_calls, field_name="pending_tool_calls")
        ]
        return RunState(
            run_id=run_rec.id,
            user_id=run_rec.user_id,
            conversation_id=run_rec.conversation_id,
            mode_key=run_rec.mode_key,
            scenario_id=run_rec.scenario_id,
            manifest_hash=run_rec.manifest_hash,
            status=RunStatus(cp.status),
            round_index=cp.round_index,
            step_seq=cp.step_seq,
            last_msg_seq=cp.last_msg_seq,
            messages=msgs,
            pending_tool_calls=pending,
            hook_state=_json_clone(cp.hook_state, field_name="hook_state"),
            usage_totals=_json_clone(cp.usage_totals, field_name="usage_totals"),
            elapsed_s=float(cp.elapsed_s),
            pause_payload=(
                _json_clone(cp.pause_payload, field_name="pause_payload")
                if cp.pause_payload is not None
                else None
            ),
            final_answer=cp.final_answer,
            stopped_reason=cp.stopped_reason,
            force_answer=cp.force_answer,
            parent_run_id=run_rec.parent_run_id,
            forked_from_seq=run_rec.forked_from_seq,
        )

    async def list_checkpoints(self, run_id: str) -> list[CheckpointRecord]:
        return list(self._checkpoints.get(run_id, []))

    async def list_messages(
        self, run_id: str, *, max_seq: int | None = None
    ) -> list[MessageRecord]:
        msgs = self._messages.get(run_id, [])
        if max_seq is None:
            return list(msgs)
        return [m for m in msgs if m.seq <= max_seq]

    async def fork_run(
        self,
        source_run_id: str,
        from_step_seq: int,
        *,
        new_run_id: str | None = None,
        override_prompt: str | None = None,
    ) -> RunState:
        source_state = await self.load_run(source_run_id, step_seq=from_step_seq)
        forked_id = new_run_id or uuid4().hex
        messages = list(source_state.messages)
        if override_prompt is not None:
            replaced = False
            for idx in range(len(messages) - 1, -1, -1):
                if messages[idx].get("role") == "user":
                    messages[idx] = {**messages[idx], "content": override_prompt}
                    replaced = True
                    break
            if not replaced:
                messages.append({"role": "user", "content": override_prompt})

        forked_state = RunState(
            run_id=forked_id,
            user_id=source_state.user_id,
            conversation_id=source_state.conversation_id,
            mode_key=source_state.mode_key,
            scenario_id=source_state.scenario_id,
            manifest_hash=source_state.manifest_hash,
            status=RunStatus.RUNNING,
            round_index=source_state.round_index,
            step_seq=0,
            last_msg_seq=0,
            messages=messages,
            pending_tool_calls=list(source_state.pending_tool_calls),
            hook_state=_json_clone(source_state.hook_state, field_name="hook_state"),
            usage_totals=_json_clone(source_state.usage_totals, field_name="usage_totals"),
            elapsed_s=float(source_state.elapsed_s),
            pause_payload=None,
            final_answer="",
            stopped_reason="",
            force_answer=source_state.force_answer,
            parent_run_id=source_run_id,
            forked_from_seq=from_step_seq,
        )
        await self.create_run(forked_state)
        if messages:
            recs = await self.append_messages(forked_id, messages)
            forked_state.last_msg_seq = recs[-1].seq
        await self.save_checkpoint(forked_state)
        return forked_state
