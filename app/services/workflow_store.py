"""工作流执行状态的读写层。

每次读写都开一个短会话：执行器与 SSE 轮询是两条独立连接，短事务能保证
页面几乎实时看到节点状态，也避免长事务占住连接池。
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import select, update

from app.database import AsyncSessionLocal
from app.models.workflow import WorkflowRun, WorkflowStep


def _now() -> datetime:
    return datetime.now(UTC)


class WorkflowStore:
    """workflow_runs / workflow_steps 的最小读写接口。"""

    def __init__(self, session_factory=AsyncSessionLocal) -> None:
        self._session_factory = session_factory

    async def create_run(
        self,
        *,
        user_id: UUID,
        workflow_key: str,
        input_data: dict[str, Any],
        node_ids: list[str],
    ) -> UUID:
        """创建 run 并按定义预建全部 pending 节点，返回 run id。"""
        async with self._session_factory() as db:
            run = WorkflowRun(
                user_id=user_id,
                workflow_key=workflow_key,
                status="pending",
                input_data=input_data or {},
                context={"nodes": {}},
            )
            db.add(run)
            await db.flush()
            for node_id in node_ids:
                db.add(WorkflowStep(run_id=run.id, node_id=node_id, status="pending"))
            await db.commit()
            return run.id

    async def get_run(self, run_id: UUID) -> WorkflowRun | None:
        async with self._session_factory() as db:
            return await db.get(WorkflowRun, run_id)

    async def list_runs(self, user_id: UUID, limit: int = 20) -> list[WorkflowRun]:
        async with self._session_factory() as db:
            result = await db.execute(
                select(WorkflowRun)
                .where(WorkflowRun.user_id == user_id)
                .order_by(WorkflowRun.created_at.desc())
                .limit(limit)
            )
            return list(result.scalars().all())

    async def get_steps(self, run_id: UUID) -> list[WorkflowStep]:
        async with self._session_factory() as db:
            result = await db.execute(
                select(WorkflowStep)
                .where(WorkflowStep.run_id == run_id)
                .order_by(WorkflowStep.created_at.asc())
            )
            return list(result.scalars().all())

    async def update_run(self, run_id: UUID, **fields: Any) -> None:
        if not fields:
            return
        async with self._session_factory() as db:
            await db.execute(
                update(WorkflowRun).where(WorkflowRun.id == run_id).values(**fields)
            )
            await db.commit()

    async def update_step(self, run_id: UUID, node_id: str, **fields: Any) -> None:
        if not fields:
            return
        async with self._session_factory() as db:
            await db.execute(
                update(WorkflowStep)
                .where(WorkflowStep.run_id == run_id, WorkflowStep.node_id == node_id)
                .values(**fields)
            )
            await db.commit()

    async def mark_step_running(self, run_id: UUID, node_id: str, attempt: int) -> None:
        await self.update_step(
            run_id,
            node_id,
            status="running",
            attempts=attempt,
            error=None,
            started_at=_now(),
            finished_at=None,
        )

    async def mark_step_ok(self, run_id: UUID, node_id: str, output: dict[str, Any]) -> None:
        await self.update_step(
            run_id, node_id, status="ok", output=output, error=None, finished_at=_now()
        )

    async def mark_step_failed(self, run_id: UUID, node_id: str, error: str) -> None:
        await self.update_step(
            run_id, node_id, status="failed", error=error, finished_at=_now()
        )

    async def prepare_resume(self, run_id: UUID) -> None:
        """把非 ok 节点重置为 pending，run 回到 pending，等待重新执行。"""
        async with self._session_factory() as db:
            await db.execute(
                update(WorkflowStep)
                .where(WorkflowStep.run_id == run_id, WorkflowStep.status != "ok")
                .values(
                    status="pending",
                    error=None,
                    started_at=None,
                    finished_at=None,
                )
            )
            await db.execute(
                update(WorkflowRun)
                .where(WorkflowRun.id == run_id)
                .values(status="pending", error=None, finished_at=None)
            )
            await db.commit()
