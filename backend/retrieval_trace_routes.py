"""Authenticated history, export, candidate lookup, replay and comparison."""
import asyncio
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from backend.db import get_session
from backend.resource_limits import retrieval_budget
from backend.retrieval_trace import compare_traces, replay_trace
from backend.retrieval_trace_store import authorize_trace, directory, read_artifact, traced_request
from backend.security import Principal, current_principal

router = APIRouter(prefix="/traces", tags=["retrieval-trace"])


async def load(session, user, identifier):
    data = await asyncio.to_thread(read_artifact, user, identifier)
    await authorize_trace(session, user, data)
    return data


@router.get("")
async def history(user: Principal = Depends(current_principal), session: AsyncSession = Depends(get_session)):
    root = directory(user.tenant_id, user.user_id)
    paths = await asyncio.to_thread(lambda: sorted(root.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)[:100])
    records = []
    from fastapi import HTTPException
    for path in paths:
        try:
            identifier = UUID(path.name.split(".")[0])
            data = await load(session, user, identifier)
        except (HTTPException, ValueError):
            continue
        records.append({k: data[k] for k in ("trace_id", "created_at", "status", "complete", "question", "storage")})
    return {"data": records}


@router.get("/{identifier}")
async def detail(identifier: UUID, user: Principal = Depends(current_principal), session: AsyncSession = Depends(get_session)):
    return {"data": await load(session, user, identifier)}


@router.get("/{identifier}/candidates")
async def lookup(identifier: UUID, chunk_id: str = Query(min_length=1, max_length=200),
                 user: Principal = Depends(current_principal), session: AsyncSession = Depends(get_session)):
    data = await load(session, user, identifier)
    matches = [r for r in data["candidates"].values() if r["chunk_id"] == chunk_id]
    return {"data": {"matches": matches, "complete": data["complete"],
        "conclusion": "observed" if matches else "not_observed_in_recorded_results",
        "note": "未出现不等于未入库；需结合当时的授权范围、索引状态和标注证据检查。"}}


@router.post("/{identifier}/replay")
async def replay(identifier: UUID, user: Principal = Depends(current_principal), session: AsyncSession = Depends(get_session)):
    data = await load(session, user, identifier)
    return {"data": await asyncio.to_thread(replay_trace, data)}


@router.get("/{identifier}/compare/{other}")
async def compare(identifier: UUID, other: UUID, user: Principal = Depends(current_principal), session: AsyncSession = Depends(get_session)):
    left = await load(session, user, identifier)
    right = await load(session, user, other)
    return {"data": await asyncio.to_thread(compare_traces, left, right)}


@router.post("/{identifier}/rerun", dependencies=[Depends(retrieval_budget)])
async def rerun(identifier: UUID, user: Principal = Depends(current_principal), session: AsyncSession = Depends(get_session)):
    from fastapi import HTTPException

    from backend.knowledge_retrieval import inspect
    data = await load(session, user, identifier)
    if data["scope"].get("entrypoint") != "knowledge_inspect":
        raise HTTPException(422, "对话轨迹请通过原对话重新提问；此入口只重跑知识查验")
    async with traced_request(user, data["question"], scope=data["scope"]) as recorder:
        if recorder:
            recorder.metadata(parent_trace_id=str(identifier), rerun_mode="current_indexes_and_models")
        result = await inspect(session, user.tenant_id, data["question"], data["scope"].get("project_ids", []),
            data["scope"].get("evidence_budget", 1200))
    if recorder:
        await authorize_trace(session, user, recorder.data)
    return {"data": {"result": result, "trace": recorder.summary() if recorder else None}}
