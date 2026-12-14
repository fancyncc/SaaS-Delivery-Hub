"""Authorized incremental execution history and resumable server events."""
import asyncio
import json
from datetime import UTC
from uuid import UUID

import anyio
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import select

from backend.db import get_session
from backend.execution_journal import ExecutionEvent, ExecutionRecord, page
from backend.models import utcnow
from backend.security import current_principal

router = APIRouter(prefix="/api", tags=["execution timeline"])


async def authorize(session, identifier, user):
    row = await session.get(ExecutionRecord, str(identifier))
    if not row:
        raise HTTPException(404, "执行记录不存在")
    if row.run_id:
        from backend.project_planning.routes import context
        await context(session, row.run_id, user)
    else:
        from backend.chat_routes import owned
        await owned(session, row.conversation_id, user, hydrate_history=False)
    return row


@router.get("/executions/{execution_id}/events")
async def events(execution_id: UUID, after: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=200),
                 user=Depends(current_principal), session=Depends(get_session)):
    await authorize(session, execution_id, user)
    return {"data": await page(session, str(execution_id), after, limit)}


@router.get("/runs/{run_id}/execution-events")
async def run_history(run_id: UUID, after: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=200),
                      user=Depends(current_principal), session=Depends(get_session)):
    from backend.project_planning.routes import context
    await context(session, run_id, user)
    return {"data": await page(session, str(run_id), after, limit)}


@router.get("/chat/conversations/{conversation_id}/executions")
async def chat_history(conversation_id: UUID, user=Depends(current_principal), session=Depends(get_session)):
    from backend.chat_routes import owned
    await owned(session, str(conversation_id), user, hydrate_history=False)
    rows = list(await session.scalars(select(ExecutionRecord).where(
        ExecutionRecord.conversation_id == str(conversation_id), ExecutionRecord.user_id == user.user_id)
        .order_by(ExecutionRecord.created_at.desc()).limit(50)))
    from backend.execution_journal import close_chat
    for row in rows:
        if row.status == "running" and row.lease_until and row.lease_until.replace(tzinfo=UTC) <= utcnow():
            await close_chat(session, row.id, row.attempt, "interrupted", summary="执行已超时或进程中断，完整回答未保存，可重新提交问题")
    await session.commit()
    requests = list(await session.scalars(select(ExecutionEvent).where(ExecutionEvent.execution_id.in_([r.id for r in rows]),
        ExecutionEvent.kind == "request").order_by(ExecutionEvent.sequence)))
    questions = {event.execution_id: event.detail.get("question", "") for event in requests}
    return {"data": [{"id": r.id, "request_id": r.request_id, "status": r.status, "question": questions.get(r.id, ""),
        "attempt": r.attempt, "created_at": r.created_at.isoformat()} for r in rows]}


@router.get("/executions/{execution_id}/stream")
async def stream(execution_id: UUID, request: Request, after: int = Query(0, ge=0),
                 user=Depends(current_principal), session=Depends(get_session)):
    await authorize(session, execution_id, user)
    raw_cursor = request.headers.get("last-event-id", "")
    if raw_cursor:
        try:
            after = max(after, int(raw_cursor))
        except ValueError:
            raise HTTPException(422, "无效事件游标") from None
    await session.commit()

    async def generate():
        from backend.db import SessionLocal
        cursor = after
        for tick in range(120):
            if await request.is_disconnected():
                return
            try:
                with anyio.CancelScope(shield=True):
                    async with SessionLocal() as reader:
                        viewer = await current_principal(request, reader)
                        await authorize(reader, execution_id, viewer)
                        result = await page(reader, str(execution_id), cursor)
                        await reader.commit()
            except HTTPException:
                yield 'event: revoked\ndata: {"message":"执行记录访问权限已失效"}\n\n'
                return
            for item in result["events"]:
                cursor = item["sequence"]
                yield f'id: {cursor}\nevent: execution\ndata: {json.dumps(item, ensure_ascii=False)}\n\n'
            if result["has_more"]:
                continue
            if tick % 15 == 0:
                yield ': heartbeat\n\n'
            if result["status"] in {"completed", "succeeded", "failed", "cancelled", "interrupted"}:
                yield 'event: settled\ndata: {}\n\n'
                return
            await asyncio.sleep(1)
    return StreamingResponse(generate(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
