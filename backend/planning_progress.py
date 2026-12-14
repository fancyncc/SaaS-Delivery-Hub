"""Persist provider receipts and budget checkpoints before/after each request."""
import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from weakref import WeakValueDictionary

import anyio
from sqlalchemy import update
from sqlalchemy.ext.asyncio import async_sessionmaker

from backend.execution_journal import emit
from backend.models import AgentRun

_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()


def journal_lock(identifier):
    lock = _locks.get(identifier)
    if lock is None:
        lock = asyncio.Lock()
        _locks[identifier] = lock
    return lock


@asynccontextmanager
async def serialized_writer(factory, identifier):
    async with journal_lock(identifier):
        with anyio.CancelScope(shield=True):
            async with factory() as session:
                yield session


def receipt_writer(session, run, state, role, step):
    factory = async_sessionmaker(session.bind, expire_on_commit=False)
    scope = deepcopy(session.info.get("rls_context", {}))

    async def write(kind, payload):
        from backend.project_planning import checks
        from backend.project_planning.service import actor
        from backend.run_snapshots import append

        async with serialized_writer(factory, run.id) as writer:
            writer.info["rls_context"] = scope
            # Also serializes snapshot sequences on SQLite, whose FOR UPDATE is
            # ignored. The transaction ends before any provider network wait.
            await writer.execute(update(AgentRun).where(AgentRun.id == run.id).values(version=AgentRun.version))
            current = await writer.get(AgentRun, run.id)
            if not current or current.status != "running" or current.version != run.version:
                from fastapi import HTTPException
                raise HTTPException(409, "执行版本已变化，本次模型结果不再用于当前计划")
            await actor(writer, current)
            await checks.sources(writer, current)
            from backend.project_planning import governance
            if kind == "model_request":
                await governance.reserve_model(writer, current, payload["request_id"], payload["reserved_tokens"])
            elif kind == "model_attempt_finished":
                await governance.settle_model(writer, current, payload["request_id"], payload.get("usage"),
                    seconds=payload.get("seconds", 0), failed=payload.get("failed", False))
            snapshot = await append(writer, current, kind, {**payload, "planning_role": role})
            current.state = {**current.state, "agent": state.agent.model_dump(mode="json")}
            if kind in {"model_request", "model_response"}:
                detail = {"summary": "已提交模型请求" if kind == "model_request" else "已收到模型输出，仍需业务校验",
                    "provider_attempt": payload["attempt"]}
                if kind == "model_response":
                    usage = payload.get("usage") or {}
                    public_usage = {key: count for key, count in usage.items() if key in {
                        "input_tokens", "output_tokens", "prompt_tokens", "completion_tokens", "total_tokens"}
                        and isinstance(count, int) and not isinstance(count, bool)} if isinstance(usage, dict) else {}
                    detail.update(usage=public_usage, provider_model=payload.get("provider_model"))
                await emit(writer, run.id, kind="model_attempt", status="running", title="模型调用记录",
                    role=role, parent_step_id=step["step_id"], attempt=step["attempt"], detail=detail)
            await writer.commit()
            return snapshot.id
    return write
