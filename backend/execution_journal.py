"""Durable public execution facts. Private model journals remain in RunSnapshot."""
from __future__ import annotations

import hashlib
import json
import logging
from datetime import UTC, datetime, timedelta
from uuid import NAMESPACE_URL, uuid5

from fastapi import HTTPException
from sqlalchemy import (
    JSON,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    event,
    select,
    update,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, Session, mapped_column

from backend.models import Base, uid, utcnow

TERMINAL = {"completed", "failed", "interrupted", "cancelled"}
logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)
if not logger.handlers:
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(message)s"))
    logger.addHandler(handler)
logger.propagate = False


@event.listens_for(Session, "after_commit")
def log_committed_events(session):
    lock = session.info.pop("planning_write_lock", None)
    if lock is not None:
        lock.release()
    for item in session.info.pop("execution_log", []):
        logger.info(json.dumps(item, ensure_ascii=False))


@event.listens_for(Session, "after_rollback")
def discard_uncommitted_events(session):
    lock = session.info.pop("planning_write_lock", None)
    if lock is not None:
        lock.release()
    session.info.pop("execution_log", None)



class ExecutionRecord(Base):
    __tablename__ = "execution_records"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("customer_tenants.id"), index=True)
    project_id: Mapped[str | None] = mapped_column(ForeignKey("implementation_projects.id"), nullable=True, index=True)
    run_id: Mapped[str | None] = mapped_column(ForeignKey("agent_runs.id"), nullable=True, unique=True)
    conversation_id: Mapped[str | None] = mapped_column(ForeignKey("chat_conversations.id", ondelete="CASCADE"), nullable=True, index=True)
    user_id: Mapped[str | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    request_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    trace_id: Mapped[str] = mapped_column(String(64), default="")
    status: Mapped[str] = mapped_column(String(32), default="pending")
    sequence: Mapped[int] = mapped_column(Integer, default=0)
    attempt: Mapped[int] = mapped_column(Integer, default=0)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ExecutionEvent(Base):
    __tablename__ = "execution_events"
    __table_args__ = (UniqueConstraint("execution_id", "sequence"),
        Index("ix_execution_event_step", "execution_id", "step_id", "sequence"))
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    execution_id: Mapped[str] = mapped_column(ForeignKey("execution_records.id", ondelete="CASCADE"), index=True)
    sequence: Mapped[int] = mapped_column(Integer)
    step_id: Mapped[str] = mapped_column(String(36))
    parent_step_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    attempt: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(48))
    status: Mapped[str] = mapped_column(String(32))
    role: Mapped[str] = mapped_column(String(80), default="")
    title: Mapped[str] = mapped_column(String(200))
    detail: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


@event.listens_for(ExecutionEvent, "before_update")
def immutable_event(mapper, connection, target):
    raise ValueError("Execution events are immutable")


@event.listens_for(ExecutionEvent.__table__, "after_create")
def event_update_guard(table, connection, **kwargs):
    if connection.dialect.name == "sqlite":
        connection.exec_driver_sql("CREATE TRIGGER IF NOT EXISTS execution_events_no_update BEFORE UPDATE ON execution_events BEGIN SELECT RAISE(ABORT, 'immutable execution event'); END")


def chat_execution_id(conversation_id: str, request_id: str) -> str:
    return str(uuid5(NAMESPACE_URL, f"execution/{conversation_id}/{request_id}"))


async def ensure_run(session, run):
    row = await session.get(ExecutionRecord, run.id)
    if row is None:
        row = ExecutionRecord(id=run.id, tenant_id=run.tenant_id, project_id=run.project_id,
            run_id=run.id, trace_id=run.trace_id, status=run.status)
        session.add(row)
        await session.flush()
    return row


async def emit(session: AsyncSession, execution_id: str, *, kind: str, status: str,
               title: str, role: str = "", step_id: str | None = None,
               parent_step_id: str | None = None, detail: dict | None = None,
               attempt: int | None = None) -> ExecutionEvent:
    # Counter allocation and insertion share the caller's transaction. No MAX+1
    # race and no broker dependency; a rollback also rolls back the sequence.
    sequence = await session.scalar(update(ExecutionRecord).where(ExecutionRecord.id == execution_id)
        .values(sequence=ExecutionRecord.sequence + 1).returning(ExecutionRecord.sequence))
    if sequence is None:
        raise RuntimeError("execution_journal_missing")
    record = await session.get(ExecutionRecord, execution_id)
    assert record is not None
    row = ExecutionEvent(execution_id=execution_id, sequence=sequence, step_id=step_id or uid(),
        parent_step_id=parent_step_id, attempt=attempt if attempt is not None else record.attempt,
        kind=kind, status=status, role=role, title=title, detail=detail or {})
    session.add(row)
    await session.flush()
    session.info.setdefault("execution_log", []).append({"event": "execution", "execution_id": execution_id,
        "event_id": row.id, "sequence": sequence, "trace_id": record.trace_id, "role": role,
        "request_id": record.request_id, "run_id": record.run_id,
        "kind": kind, "status": status, "attempt": row.attempt, "step_id": row.step_id,
        "created_at": row.created_at.isoformat()})
    return row


def public_event(row):
    return {"id": row.id, "sequence": row.sequence, "execution_id": row.execution_id,
        "step_id": row.step_id, "parent_step_id": row.parent_step_id, "attempt": row.attempt,
        "kind": row.kind, "status": row.status, "role": row.role, "title": row.title,
        "detail": row.detail, "created_at": row.created_at.isoformat()}


async def page(session, identifier, after=0, limit=100):
    rows = list(await session.scalars(select(ExecutionEvent).where(
        ExecutionEvent.execution_id == identifier, ExecutionEvent.sequence > after)
        .order_by(ExecutionEvent.sequence).limit(limit + 1)))
    visible = rows[:limit]
    record = await session.get(ExecutionRecord, identifier)
    return {"execution_id": identifier, "status": record.status if record else "legacy",
        "trace_id": record.trace_id if record else "", "events": [public_event(r) for r in visible],
        "cursor": visible[-1].sequence if visible else after, "has_more": len(rows) > limit,
        "legacy": record is None}


async def interrupt_open(session, identifier, *, reason="执行中断，请检查后重试", status="interrupted"):
    rows = list(await session.scalars(select(ExecutionEvent).where(
        ExecutionEvent.execution_id == identifier).order_by(ExecutionEvent.sequence)))
    latest = {row.step_id: row for row in rows if row.kind == "step"}
    for row in latest.values():
        if row.status in {"running", "validating"}:
            await emit(session, identifier, kind="step", status=status, title=row.title,
                step_id=row.step_id, role=row.role, attempt=row.attempt,
                detail={"summary": reason, "error_code": "execution_interrupted", "retryable": True})


async def begin_chat(session, conversation, request_id, question, trace_id=""):
    from backend.chat_models import ChatConversation
    from backend.config import get_settings
    # Serialize admission without holding a conversation lock over network I/O.
    await session.execute(update(ChatConversation).where(ChatConversation.id == conversation.id)
        .values(version=ChatConversation.version))
    identifier = chat_execution_id(conversation.id, request_id)
    row = await session.scalar(select(ExecutionRecord).where(ExecutionRecord.id == identifier).with_for_update())
    fingerprint = hashlib.sha256(question.encode()).hexdigest()
    if row:
        first = await session.scalar(select(ExecutionEvent).where(ExecutionEvent.execution_id == identifier,
            ExecutionEvent.kind == "request").order_by(ExecutionEvent.sequence).limit(1))
        if first and first.detail.get("question_hash") != fingerprint:
            raise HTTPException(409, "请求标识已用于另一个问题")
        if row.status == "running":
            if row.lease_until and row.lease_until.replace(tzinfo=UTC) > utcnow():
                raise HTTPException(409, "该问题正在处理中，可查看执行进度")
            await interrupt_open(session, identifier)
        if row.status == "completed":
            raise HTTPException(409, "该问题已完成，请刷新对话")
    else:
        row = ExecutionRecord(id=identifier, tenant_id=conversation.tenant_id,
            project_id=conversation.project_id, conversation_id=conversation.id,
            user_id=conversation.user_id, request_id=request_id, trace_id=trace_id)
        session.add(row)
        await session.flush()
    row.attempt += 1
    row.status = "running"
    row.lease_until = utcnow() + timedelta(seconds=max(300, get_settings().model_timeout * 12 + 60))
    await emit(session, identifier, kind="request", status="completed", title="已接收问题",
        detail={"summary": "正在规划本轮资料查询与回答", "question_hash": fingerprint, "question": question})
    await session.commit()
    return row.id, row.attempt


async def close_chat(session, identifier, attempt, status, *, summary, failure=None):
    record = await session.scalar(select(ExecutionRecord).where(ExecutionRecord.id == identifier).with_for_update())
    if not record or record.attempt != attempt or record.status != "running":
        return
    await interrupt_open(session, identifier, reason=summary, status=status)
    record.status, record.lease_until = status, None
    await emit(session, identifier, kind="execution", status=status, title="本轮回答已停止",
        detail={"summary": summary, "retryable": status in {"failed", "interrupted"},
            **({"error_code": failure["code"], "next_step": failure["next_step"], "retryable": failure["retryable"]} if failure else {})})


async def sync_run(session, run):
    record = await ensure_run(session, run)
    if record.status != run.status:
        record.status = run.status
        labels = {"running": "正在编制计划", "preparing_materials": "等待资料补充或计划审阅",
            "waiting_approval": "等待人工确认", "succeeded": "计划已确认并交付",
            "blocked": "计划编制已阻塞", "failed": "计划编制失败", "cancelled": "本轮编制已取消"}
        if run.status in {"cancelled", "failed"}:
            await interrupt_open(session, run.id, reason=labels[run.status], status=run.status)
        planning = run.state.get("planning", {})
        title = labels.get(run.status, run.status)
        summary = run.state.get("blocking_reason", "") or ""
        if run.status == "preparing_materials":
            if planning.get("phase") == "confirm":
                title, summary = "质量复核通过，等待审阅提交", "请审阅计划、风险和假设后提交人工确认；修改后需重新复核"
            elif planning.get("awaiting_resume"):
                title, summary = "资料已补齐，等待手动继续", "请在资料与分析页点击继续执行 Agent"
            else:
                title, summary = "等待补充资料", "请在资料与分析页查看具体问题；已完成分析保留"
        elif run.status == "waiting_approval":
            summary = "等待具备权限的成员确认当前方案版本"
        elif run.status == "succeeded":
            summary = "计划已交付，可下载实施计划；具体实施与实际成果验收由项目人员负责"
        await emit(session, run.id, kind="execution", status=run.status,
            title=title, detail={"summary": summary, "phase": run.current_node,
                "revision": planning.get("revision"), "view": "analysis" if planning.get("questions") else
                    "versions" if run.status == "succeeded" else "plan" if planning.get("phase") == "confirm" else "overview"})


async def snapshot_event(session, run, snapshot):
    """Only allowlisted business fields enter the public journal."""
    value, kind = snapshot.payload, snapshot.kind
    labels = {"planning_materials": "已完成项目资料分批分析", "planning_setup": "已确定本轮输入与编制方式", "planning_answers": "已保存补充信息",
        "planning_continue": "用户已继续执行 Agent", "planning_plan": "已保存实施计划草案",
        "planning_review": "已完成独立质量复核", "planning_confirmation": "已保存人工确认意见",
        "planning_feedback": "已收到计划修改要求", "planning_revision_intent": "实施计划 Agent 已理解修改意见",
        "planning_delivery": "已交付实施计划",
        "planning_blocked": "本轮编制已暂停"}
    if kind not in labels:
        return
    await ensure_run(session, run)
    detail = {"snapshot_id": snapshot.id, "revision": value.get("revision"),
        "summary": "", "view": "overview"}
    if kind == "planning_materials":
        detail.update(summary=(f"已分析来自 {len(value['document_ids'])} 份项目资料的当前批次内容，并关联原文。" if value["document_ids"] else "已分析本批专业分析或候选方案内容，原始方案与分析记录均保留。"), view="analysis")
    elif kind == "planning_review":
        result = value["result"]
        detail.update(summary=result["reason"], verdict=result["verdict"], view="review")
    elif kind == "planning_blocked":
        detail["summary"] = value["reason"]
    elif kind == "planning_plan":
        detail.update(summary=value["plan"]["title"], view="plan")
    elif kind == "planning_confirmation":
        detail.update(summary=value["decision"], view="review")
    elif kind == "planning_revision_intent":
        detail.update(summary=value["summary"], view="review")
    elif kind == "planning_delivery":
        detail.update(summary="具体实施与实际成果验收由项目人员负责", view="versions")
    elif kind == "planning_answers":
        detail.update(summary="补充信息已保存，等待手动继续执行", view="analysis")
    await emit(session, run.id, kind=kind, status="completed", title=labels[kind], detail=detail)
