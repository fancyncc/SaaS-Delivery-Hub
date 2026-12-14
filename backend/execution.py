"""Transactional API-to-worker handoff. No broker call happens in API transactions."""
from fastapi import BackgroundTasks
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import get_settings
from backend.models import AgentRun, WorkflowOutbox

_local_events: set[str] = set()


async def advance_run(session: AsyncSession, run: AgentRun, *, one_node: bool = False) -> AgentRun:
    from fastapi import HTTPException
    if run.workflow_kind != "planning_v1":
        raise HTTPException(409, "不支持的规划流程类型")
    from backend.project_planning.service import advance
    return await advance(session, run, one_node=one_node)


async def dispatch(session: AsyncSession, run: AgentRun, *, background: BackgroundTasks | None = None) -> AgentRun:
    if get_settings().execution_mode == "inline" and background is None:
        return await advance_run(session, run)
    existing = await session.scalar(select(WorkflowOutbox).where(WorkflowOutbox.run_id == run.id, WorkflowOutbox.run_version == run.version))
    if not existing:
        from backend.observability import trace_carrier
        existing = WorkflowOutbox(run_id=run.id, tenant_id=run.tenant_id, actor_id=run.started_by,
                                  run_version=run.version, trace_context=trace_carrier())
        session.add(existing)
    await session.flush()
    if get_settings().execution_mode == "inline" and background is not None:
        background.add_task(process_local_event, existing.id)
    return run


async def process_local_event(event_id: str) -> None:
    # A startup recovery task and a new HTTP background task may discover the
    # same job. SQLite has no FOR UPDATE; deduplicate within the local process.
    if event_id in _local_events:
        return
    _local_events.add(event_id)
    try:
        await _process_local_event(event_id)
    finally:
        _local_events.discard(event_id)


async def _process_local_event(event_id: str) -> None:
    """Use committed per-node transactions even without a Celery worker."""
    import asyncio
    from datetime import UTC, datetime

    from backend.db import SessionLocal
    from backend.worker import process_event

    for _ in range(3):
        await process_event(event_id)
        async with SessionLocal() as session:
            event = await session.get(WorkflowOutbox, event_id)
            if not event or event.processed:
                return
            wait = max(0.0, (event.next_attempt_at.replace(tzinfo=UTC) - datetime.now(UTC)).total_seconds())
        await asyncio.sleep(min(wait, 10))


async def recover_local_events() -> None:
    """Recover durable local jobs left by a previous application shutdown."""
    from backend.db import SessionLocal

    async with SessionLocal() as session:
        ids = list(await session.scalars(select(WorkflowOutbox.id).where(WorkflowOutbox.processed.is_(False))))
    for event_id in ids:
        await process_local_event(event_id)
