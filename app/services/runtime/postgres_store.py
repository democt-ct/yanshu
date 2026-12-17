"""PostgreSQL 三表持久化 CheckpointStore 实现（agent_runs / agent_run_messages / agent_checkpoints）。"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Sequence
from contextlib import AbstractAsyncContextManager
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import AsyncSessionLocal
from app.models.agent_runtime import AgentCheckpoint, AgentRun, AgentRunMessage
from app.services.runtime.store import CheckpointStore, _json_clone
from app.services.runtime.types import (
    CheckpointRecord,
    MessageRecord,
    RunRecord,
    RunState,
    RunStatus,
    ToolCallItem,
)

SessionFactory = Callable[[], AbstractAsyncContextManager[AsyncSession]]


def _as_uuid(value: str, *, field: str) -> uuid.UUID:
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError, AttributeError) as exc:
        raise ValueError(f"Invalid UUID for {field}: {value!r}") from exc


def _as_optional_uuid(value: str | None, *, field: str) -> uuid.UUID | None:
    if value is None or str(value).strip() == "":
        return None
    return _as_uuid(value, field=field)


def _to_run_record(row: AgentRun) -> RunRecord:
    return RunRecord(
        id=str(row.id),
        user_id=str(row.user_id),
        conversation_id=str(row.conversation_id) if row.conversation_id else None,
        mode_key=row.mode_key,
        scenario_id=row.scenario_id,
        manifest_hash=row.manifest_hash,
        status=RunStatus(row.status),
        latest_seq=int(row.latest_seq),
        parent_run_id=str(row.parent_run_id) if row.parent_run_id else None,
        forked_from_seq=row.forked_from_seq,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _to_message_record(row: AgentRunMessage) -> MessageRecord:
    return MessageRecord(
        id=str(row.id),
        run_id=str(row.run_id),
        seq=int(row.seq),
        role=row.role,
        payload=_json_clone(row.payload, field_name="messages"),
        created_at=row.created_at,
    )


def _to_checkpoint_record(row: AgentCheckpoint) -> CheckpointRecord:
    return CheckpointRecord(
        id=str(row.id),
        run_id=str(row.run_id),
        step_seq=int(row.step_seq),
        status=RunStatus(row.status),
        round_index=int(row.round_index),
        last_msg_seq=int(row.last_msg_seq),
        pending_tool_calls=_json_clone(row.pending_tool_calls, field_name="pending_tool_calls"),
        hook_state=_json_clone(row.hook_state, field_name="hook_state"),
        usage_totals=_json_clone(row.usage_totals, field_name="usage_totals"),
        elapsed_s=float(row.elapsed_s),
        pause_payload=(
            _json_clone(row.pause_payload, field_name="pause_payload")
            if row.pause_payload is not None
            else None
        ),
        final_answer=row.final_answer or "",
        stopped_reason=row.stopped_reason or "",
        force_answer=bool(row.force_answer),
        created_at=row.created_at,
    )


class PostgresCheckpointStore(CheckpointStore):
    """基于 PostgreSQL 三表的 Append-Only 书签快照存储。"""

    def __init__(self, session_factory: SessionFactory | None = None) -> None:
        self._session_factory: SessionFactory = session_factory or AsyncSessionLocal

    async def create_run(self, state: RunState) -> RunRecord:
        run_uuid = _as_uuid(state.run_id, field="run_id")
        user_uuid = _as_uuid(state.user_id, field="user_id")
        conv_uuid = _as_optional_uuid(state.conversation_id, field="conversation_id")
        parent_uuid = _as_optional_uuid(state.parent_run_id, field="parent_run_id")

        async with self._session_factory() as db:
            existing = (
                await db.execute(select(AgentRun).where(AgentRun.id == run_uuid))
            ).scalar_one_or_none()
            if existing is not None:
                return _to_run_record(existing)

            now = datetime.now(UTC)
            row = AgentRun(
                id=run_uuid,
                user_id=user_uuid,
                conversation_id=conv_uuid,
                mode_key=state.mode_key,
                scenario_id=state.scenario_id,
                manifest_hash=state.manifest_hash,
                status=str(RunStatus(state.status)),
                latest_seq=int(state.step_seq),
                parent_run_id=parent_uuid,
                forked_from_seq=state.forked_from_seq,
                created_at=now,
                updated_at=now,
            )
            db.add(row)
            await db.commit()
            await db.refresh(row)
            return _to_run_record(row)

    async def get_run(self, run_id: str) -> RunRecord | None:
        run_uuid = _as_uuid(run_id, field="run_id")
        async with self._session_factory() as db:
            row = (
                await db.execute(select(AgentRun).where(AgentRun.id == run_uuid))
            ).scalar_one_or_none()
            return _to_run_record(row) if row is not None else None

    async def append_messages(
        self, run_id: str, messages: Sequence[dict[str, Any]]
    ) -> list[MessageRecord]:
        if not messages:
            return []
        run_uuid = _as_uuid(run_id, field="run_id")

        async with self._session_factory() as db:
            run_row = (
                await db.execute(select(AgentRun).where(AgentRun.id == run_uuid))
            ).scalar_one_or_none()
            if run_row is None:
                raise KeyError(f"Unknown run_id: {run_id}")

            max_seq = (
                await db.execute(
                    select(func.coalesce(func.max(AgentRunMessage.seq), 0)).where(
                        AgentRunMessage.run_id == run_uuid
                    )
                )
            ).scalar_one()

            now = datetime.now(UTC)
            rows: list[AgentRunMessage] = []
            for offset, msg in enumerate(messages, start=1):
                cloned = _json_clone(dict(msg), field_name="messages")
                row = AgentRunMessage(
                    id=uuid.uuid4(),
                    run_id=run_uuid,
                    seq=int(max_seq) + offset,
                    role=str(cloned.get("role") or "user"),
                    payload=cloned,
                    created_at=now,
                )
                db.add(row)
                rows.append(row)

            await db.commit()
            return [_to_message_record(r) for r in rows]

    async def save_checkpoint(self, state: RunState) -> CheckpointRecord:
        run_uuid = _as_uuid(state.run_id, field="run_id")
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

        async with self._session_factory() as db:
            run_row = (
                await db.execute(select(AgentRun).where(AgentRun.id == run_uuid))
            ).scalar_one_or_none()
            if run_row is None:
                user_uuid = _as_uuid(state.user_id, field="user_id")
                conv_uuid = _as_optional_uuid(state.conversation_id, field="conversation_id")
                parent_uuid = _as_optional_uuid(state.parent_run_id, field="parent_run_id")
                now_init = datetime.now(UTC)
                run_row = AgentRun(
                    id=run_uuid,
                    user_id=user_uuid,
                    conversation_id=conv_uuid,
                    mode_key=state.mode_key,
                    scenario_id=state.scenario_id,
                    manifest_hash=state.manifest_hash,
                    status=str(RunStatus(state.status)),
                    latest_seq=0,
                    parent_run_id=parent_uuid,
                    forked_from_seq=state.forked_from_seq,
                    created_at=now_init,
                    updated_at=now_init,
                )
                db.add(run_row)
                await db.flush()

            msg_count = (
                await db.execute(
                    select(func.coalesce(func.max(AgentRunMessage.seq), 0)).where(
                        AgentRunMessage.run_id == run_uuid
                    )
                )
            ).scalar_one()
            if state.last_msg_seq > int(msg_count):
                raise ValueError(
                    f"last_msg_seq ({state.last_msg_seq}) exceeds persisted message count ({msg_count})"
                )

            max_step = (
                await db.execute(
                    select(func.coalesce(func.max(AgentCheckpoint.step_seq), 0)).where(
                        AgentCheckpoint.run_id == run_uuid
                    )
                )
            ).scalar_one()
            next_step = int(max_step) + 1
            now = datetime.now(UTC)
            status_val = str(RunStatus(state.status))

            cp_row = AgentCheckpoint(
                id=uuid.uuid4(),
                run_id=run_uuid,
                step_seq=next_step,
                status=status_val,
                round_index=int(state.round_index),
                last_msg_seq=int(state.last_msg_seq),
                pending_tool_calls=pending,
                hook_state=hook_state,
                usage_totals=usage_totals,
                elapsed_s=float(state.elapsed_s),
                pause_payload=pause_payload,
                final_answer=state.final_answer or "",
                stopped_reason=state.stopped_reason or "",
                force_answer=bool(state.force_answer),
                created_at=now,
            )
            db.add(cp_row)
            run_row.latest_seq = next_step
            run_row.status = status_val
            run_row.updated_at = now
            await db.commit()
            await db.refresh(cp_row)

            state.step_seq = next_step
            return _to_checkpoint_record(cp_row)

    async def load_run(
        self, run_id: str, *, step_seq: int | None = None
    ) -> RunState:
        run_uuid = _as_uuid(run_id, field="run_id")

        async with self._session_factory() as db:
            run_row = (
                await db.execute(select(AgentRun).where(AgentRun.id == run_uuid))
            ).scalar_one_or_none()
            if run_row is None:
                raise KeyError(f"Unknown run_id: {run_id}")

            cp_stmt = select(AgentCheckpoint).where(AgentCheckpoint.run_id == run_uuid)
            if step_seq is None:
                cp_stmt = cp_stmt.order_by(AgentCheckpoint.step_seq.desc()).limit(1)
            else:
                cp_stmt = cp_stmt.where(AgentCheckpoint.step_seq == step_seq)

            cp_row = (await db.execute(cp_stmt)).scalar_one_or_none()
            if cp_row is None:
                if step_seq is None:
                    raise KeyError(f"No checkpoints saved for run_id: {run_id}")
                raise KeyError(f"Checkpoint step_seq={step_seq} not found for run_id={run_id}")

            msg_rows = (
                await db.execute(
                    select(AgentRunMessage)
                    .where(
                        AgentRunMessage.run_id == run_uuid,
                        AgentRunMessage.seq <= cp_row.last_msg_seq,
                    )
                    .order_by(AgentRunMessage.seq.asc())
                )
            ).scalars().all()

            msgs = [_json_clone(m.payload, field_name="messages") for m in msg_rows]
            pending = [
                ToolCallItem.from_dict(item)
                for item in _json_clone(
                    cp_row.pending_tool_calls, field_name="pending_tool_calls"
                )
            ]
            return RunState(
                run_id=str(run_row.id),
                user_id=str(run_row.user_id),
                conversation_id=str(run_row.conversation_id) if run_row.conversation_id else None,
                mode_key=run_row.mode_key,
                scenario_id=run_row.scenario_id,
                manifest_hash=run_row.manifest_hash,
                status=RunStatus(cp_row.status),
                round_index=int(cp_row.round_index),
                step_seq=int(cp_row.step_seq),
                last_msg_seq=int(cp_row.last_msg_seq),
                messages=msgs,
                pending_tool_calls=pending,
                hook_state=_json_clone(cp_row.hook_state, field_name="hook_state"),
                usage_totals=_json_clone(cp_row.usage_totals, field_name="usage_totals"),
                elapsed_s=float(cp_row.elapsed_s),
                pause_payload=(
                    _json_clone(cp_row.pause_payload, field_name="pause_payload")
                    if cp_row.pause_payload is not None
                    else None
                ),
                final_answer=cp_row.final_answer or "",
                stopped_reason=cp_row.stopped_reason or "",
                force_answer=bool(cp_row.force_answer),
                parent_run_id=str(run_row.parent_run_id) if run_row.parent_run_id else None,
                forked_from_seq=run_row.forked_from_seq,
            )

    async def list_checkpoints(self, run_id: str) -> list[CheckpointRecord]:
        run_uuid = _as_uuid(run_id, field="run_id")
        async with self._session_factory() as db:
            rows = (
                await db.execute(
                    select(AgentCheckpoint)
                    .where(AgentCheckpoint.run_id == run_uuid)
                    .order_by(AgentCheckpoint.step_seq.asc())
                )
            ).scalars().all()
            return [_to_checkpoint_record(r) for r in rows]

    async def list_messages(
        self, run_id: str, *, max_seq: int | None = None
    ) -> list[MessageRecord]:
        run_uuid = _as_uuid(run_id, field="run_id")
        async with self._session_factory() as db:
            stmt = select(AgentRunMessage).where(AgentRunMessage.run_id == run_uuid)
            if max_seq is not None:
                stmt = stmt.where(AgentRunMessage.seq <= max_seq)
            stmt = stmt.order_by(AgentRunMessage.seq.asc())
            rows = (await db.execute(stmt)).scalars().all()
            return [_to_message_record(r) for r in rows]

    async def fork_run(
        self,
        source_run_id: str,
        from_step_seq: int,
        *,
        new_run_id: str | None = None,
        override_prompt: str | None = None,
    ) -> RunState:
        source_state = await self.load_run(source_run_id, step_seq=from_step_seq)
        forked_uuid = _as_uuid(new_run_id, field="new_run_id") if new_run_id else uuid.uuid4()
        forked_id = str(forked_uuid)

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
            parent_run_id=str(_as_uuid(source_run_id, field="source_run_id")),
            forked_from_seq=from_step_seq,
        )
        await self.create_run(forked_state)
        if messages:
            recs = await self.append_messages(forked_id, messages)
            forked_state.last_msg_seq = recs[-1].seq
        await self.save_checkpoint(forked_state)
        return forked_state
