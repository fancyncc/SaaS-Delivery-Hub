"""Short, independently committed chat progress transactions."""
import logging
from time import monotonic

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from backend.execution_journal import ExecutionRecord, emit


async def stop_progress(session, progress, status, summary, failure=None):
    from backend.execution_journal import close_chat
    try:
        await session.rollback()
        await close_chat(session, progress.identifier, progress.attempt, status, summary=summary, failure=failure)
        await session.commit()
        return True
    except SQLAlchemyError as exc:
        await session.rollback()
        logging.getLogger(__name__).error("Execution journal unavailable execution_id=%s error=%s",
            progress.identifier, type(exc).__name__)
        return False


class ChatProgress:
    def __init__(self, session, identifier, attempt):
        self.session = session
        self.identifier, self.attempt = identifier, attempt

    async def check(self):
        row = await self.session.scalar(select(ExecutionRecord).where(
            ExecutionRecord.id == self.identifier).with_for_update().execution_options(populate_existing=True))
        if not row or row.attempt != self.attempt or row.status != "running":
            raise HTTPException(409, "本轮执行状态已变化，请刷新后查看记录")
        return row

    async def event(self, *, title, status, role="", step_id=None, detail=None, kind="step"):
        # Revalidate ownership and project scope on every durable boundary.
        from backend.chat_mcp import authorized_conversation
        row = await self.check()
        user = self.session.info["progress_user"]
        await authorized_conversation(self.session, row.conversation_id, user)
        item = await emit(self.session, self.identifier, kind=kind, status=status, title=title,
            role=role, step_id=step_id, attempt=self.attempt, detail=detail)
        await self.session.commit()
        return item.step_id


async def tracked_tool(session, user, name, arguments, schema, progress=None):
    from backend.chat_tools import call_tool
    started = monotonic()
    names = {"search_authorized_context": "查询授权资料与实时状态", "check_project_brief": "检查项目资料",
        "search_official_docs": "搜索官方资料", "read_official_page": "读取官方资料"}
    title = names.get(name, "执行授权只读工具")
    step_id = await progress.event(title=title, status="running", role=name,
        detail={"summary": "正在查询并核对当前授权范围内的信息"}) if progress else None
    try:
        result = await call_tool(session, user, name, arguments, schema)
    except Exception as exc:
        from backend.agent_errors import failure
        info = failure(exc)
        if progress:
            await session.rollback()
            await progress.event(title=title, status="failed", role=name, step_id=step_id,
                detail={"summary": info["reason"], "error_code": info["code"], "retryable": info["retryable"],
                    "next_step": info["next_step"],
                    "duration_ms": round((monotonic() - started) * 1000, 3)})
        raise
    if progress:
        sources = result if isinstance(result, list) else result.get("sources", [])
        unavailable = isinstance(result, dict) and result.get("result", {}).get("status") == "unavailable"
        await progress.event(title=title, status="failed" if unavailable else "completed", role=name, step_id=step_id,
            detail={"summary": "资料服务不可用，核验未完成" if unavailable else f"已返回 {len(sources)} 条授权来源",
                "source_count": len(sources), "sources": [{"id": s.get("id"), "title": s.get("title", "资料")} for s in sources],
                "duration_ms": round((monotonic() - started) * 1000, 3), "retryable": unavailable})
    return result
