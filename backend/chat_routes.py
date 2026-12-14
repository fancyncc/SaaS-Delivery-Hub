from __future__ import annotations

import asyncio
import hashlib
from uuid import UUID

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import delete, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.access import accessible_project_or_404, require_project_permission
from backend.chat import (
    MAX_FILE_BYTES,
    retrieval_summary,
)
from backend.chat_models import ChatContextSnapshot, ChatContextTask, ChatConversation, ChatMemory
from backend.config import get_settings
from backend.db import get_session
from backend.file_storage import file_write_guard
from backend.models import uid
from backend.platform_knowledge import profile
from backend.rate_limit import enforce_rate_limit
from backend.resource_limits import retrieval_budget, upload_budget
from backend.security import Principal, current_principal

router = APIRouter(prefix="/api/chat", tags=["chat"])


async def customer(user: Principal = Depends(current_principal)) -> Principal:
    if user.account_type != "customer" or not user.tenant_id:
        raise HTTPException(403, "请使用客户空间访问 AI 助手")
    return user


async def owned(session, identifier, user, *, hydrate_history=True, runtime_history=False, history_limit=None):
    row = await session.scalar(select(ChatConversation).where(ChatConversation.id == str(identifier), ChatConversation.tenant_id == user.tenant_id, ChatConversation.user_id == user.user_id))
    if row is None:
        raise HTTPException(404, "对话不存在")
    if row.project_id:
        project = await accessible_project_or_404(session, row.project_id, user)
        await require_project_permission(session, project, user, "project.view")
    from backend.chat_history import hydrate
    return await hydrate(session, row, runtime=runtime_history, limit=history_limit) if hydrate_history else row


def detail(row):
    paginated = getattr(row, "_history_normalized", False)
    start = max(0, len(row.messages) - 50) if paginated else 0
    offset = getattr(row, "_history_offset", 0)
    return {"id": row.id, "title": row.title, "project_id": row.project_id, "repository_id": (row.tool_state or {}).get("repository_id"), "version": row.version, "archived": row.archived, "pinned": row.pinned, "unread": row.unread,
            "messages": [dict(m, answer=retrieval_summary(m['question'], m['citations'])) if m.get('mode') == 'retrieval' else m for m in row.messages[start:]],
            "next_before": offset + start + 1 if offset + start else None,
            "message_count": getattr(row, "_history_total", len(row.messages)) if paginated else len(row.messages),
            "documents": [{"id": d["id"], "name": d["name"], "characters": len(d["text"]),
                "file_id": d.get("file_id"), "file_version_id": d.get("file_version_id"),
                "download_url": f"/api/files/{d['file_id']}/versions/{d['file_version_id']}/download" if d.get("file_version_id") else None,
                "warnings": d.get('warnings', []), 'parse_status': d.get('parse_status', 'legacy_extracted')} for d in row.documents]}


async def save(session, row, expected_version, **values):
    from backend.context_maintenance import enqueue
    from backend.conversation_state import message_id
    if "messages" in values:
        values["messages"] = [dict(m, id=message_id(m, i)) for i, m in enumerate(values["messages"])]
    stored_messages = values.get("messages")
    normalized = get_settings().chat_history_enabled or getattr(row, "_history_normalized", False)
    db_values = {k: v for k, v in values.items() if k != "messages" or not normalized}
    result = await session.execute(update(ChatConversation).where(ChatConversation.id == row.id, ChatConversation.version == expected_version).values(**db_values, version=expected_version + 1))
    if result.rowcount != 1:
        raise HTTPException(409, "对话已在其他窗口更新，请刷新后重试")
    if normalized and stored_messages is not None:
        from backend.chat_history import append_turn, persist
        if getattr(row, "_history_light", False):
            from backend.conversation_state import source_digest
            if len(stored_messages) != row._history_total + 1 or source_digest(stored_messages[:-1]) != row._runtime_source_digest:
                raise ValueError("history_append_prefix_mismatch")
            await append_turn(session, row, stored_messages[-1])
        else:
            await persist(session, row, stored_messages)
    if "documents" in values:
        from backend.retrieval_sources import sync_conversation
        await sync_conversation(session, row, documents=values["documents"], index_new=get_settings().rag_mode == "real")
    if "messages" in values or "documents" in values:
        await enqueue(session, row, expected_version + 1)
    if "messages" in values:
        from backend.automatic_memory import enqueue as enqueue_learning
        await enqueue_learning(session, row, expected_version + 1)
    await session.commit()
    await session.refresh(row)
    from backend.chat_history import hydrate
    await hydrate(session, row, limit=50)
    return {"data": detail(row)}


class ConversationCreate(BaseModel):
    project_id: UUID | None = None
    repository_id: str | None = Field(default=None, max_length=80)


class ConversationUpdate(BaseModel):
    expected_version: int = Field(ge=1)
    title: str | None = Field(default=None, min_length=1, max_length=120)
    archived: bool | None = None
    pinned: bool | None = None
    unread: bool | None = None


def require_unarchived(row):
    if row.archived:
        raise HTTPException(409, "对话已归档，请先恢复再继续提问或修改附件")


class MessageCreate(BaseModel):
    question: str = Field(min_length=1, max_length=4000)
    expected_version: int = Field(ge=1)
    request_id: UUID
    use_memory: bool = True
    stream: bool = False


class MemoryUpdate(BaseModel):
    content: str = Field(max_length=4000)
    expected_version: int = Field(ge=0)


@router.get("/conversations")
async def conversations(user: Principal = Depends(customer), session: AsyncSession = Depends(get_session), q: str = Query(default="", max_length=200), archived: bool = False):
    rows = (await session.scalars(select(ChatConversation).where(ChatConversation.tenant_id == user.tenant_id, ChatConversation.user_id == user.user_id, ChatConversation.archived == archived))).all()
    visible = []
    for row in rows:
        try:
            await owned(session, row.id, user, history_limit=None if q.strip() else 1)
            matches = [m for m in row.messages if q.strip().casefold() in (m['question'] + ' ' + m['answer']).casefold()] if q.strip() else []
            if q.strip() and q.strip().casefold() not in row.title.casefold() and not matches:
                continue
            last = row.messages[-1] if row.messages else {}
            preview = matches[-1]['question'] if q.strip() and matches else last.get('question', '')
            visible.append({"id": row.id, "title": row.title, "project_id": row.project_id, "archived": row.archived, "pinned": row.pinned, "unread": row.unread, "version": row.version,
                            "message_count": getattr(row, "_history_total", len(row.messages)), "preview": preview[:160], "updated_at": last.get('created_at')})
        except HTTPException as exc:
            if exc.status_code not in {403, 404}:
                raise
    visible.sort(key=lambda item: item['updated_at'] or '', reverse=True)
    return {"data": {"conversations": visible, "mode": "llm" if get_settings().model_mode == "real" else "retrieval", "assistant": profile(), "features": {"memory_items": get_settings().chat_memory_items_enabled, "memory_candidates": get_settings().chat_memory_candidates_enabled}}}


@router.get("/assistant")
async def assistant_description(user: Principal = Depends(customer)):
    return {"data": profile()}


@router.post("/conversations")
async def create(payload: ConversationCreate, user: Principal = Depends(customer), session: AsyncSession = Depends(get_session)):
    if payload.project_id:
        project = await accessible_project_or_404(session, str(payload.project_id), user)
        await require_project_permission(session, project, user, "project.view")
    if payload.repository_id:
        from backend.chat_repositories import grants
        if payload.repository_id not in grants(user, str(payload.project_id) if payload.project_id else None):
            raise HTTPException(403, "仓库未授权或不属于当前项目")
    row = ChatConversation(tenant_id=user.tenant_id, user_id=user.user_id, project_id=str(payload.project_id) if payload.project_id else None,
        tool_state={"repository_id": payload.repository_id} if payload.repository_id else {})
    session.add(row)
    await session.commit()
    return {"data": detail(row)}


@router.get("/repositories")
async def repositories(project_id: UUID | None = None, user: Principal = Depends(customer), session: AsyncSession = Depends(get_session)):
    if project_id:
        project = await accessible_project_or_404(session, str(project_id), user)
        await require_project_permission(session, project, user, "project.view")
    from backend.chat_repositories import grants
    return {"data": [{"id": value.id, "name": value.name} for value in grants(user, str(project_id) if project_id else None).values()]}


@router.get("/memory")
async def memory(user: Principal = Depends(customer), session: AsyncSession = Depends(get_session)):
    row = await session.scalar(select(ChatMemory).where(ChatMemory.tenant_id == user.tenant_id, ChatMemory.user_id == user.user_id))
    return {"data": {"content": row.content if row else "", "version": row.version if row else 0}}


@router.put("/memory")
async def update_memory(payload: MemoryUpdate, user: Principal = Depends(customer), session: AsyncSession = Depends(get_session)):
    row = await session.scalar(select(ChatMemory).where(ChatMemory.tenant_id == user.tenant_id, ChatMemory.user_id == user.user_id))
    if row:
        result = await session.execute(update(ChatMemory).where(ChatMemory.id == row.id, ChatMemory.version == payload.expected_version).values(content=payload.content.strip(), version=row.version + 1).returning(ChatMemory.id))
        if result.scalar_one_or_none() is None:
            raise HTTPException(409, "记忆已更新，请刷新后重试")
    else:
        if payload.expected_version != 0:
            raise HTTPException(409, "记忆版本不一致")
        session.add(ChatMemory(tenant_id=user.tenant_id, user_id=user.user_id, content=payload.content.strip()))
    from backend.memory_items import sync_legacy
    await session.flush()
    current = await memory(user, session)
    await sync_legacy(session, user, current["data"]["content"], current["data"]["version"])
    await session.commit()
    return await memory(user, session)


@router.get("/conversations/{identifier}")
async def get_conversation(identifier: UUID, user: Principal = Depends(customer), session: AsyncSession = Depends(get_session)):
    from backend.chat_history import page
    from backend.chat_models import ChatHistoryMigration
    row = await owned(session, identifier, user, hydrate_history=False)
    result = detail(row)
    marker = await session.get(ChatHistoryMigration, row.id)
    if get_settings().chat_history_enabled or (marker and marker.activated):
        result.update(await page(session, row))
    return {"data": result}


@router.patch("/conversations/{identifier}")
async def update_conversation(identifier: UUID, payload: ConversationUpdate, user: Principal = Depends(customer), session: AsyncSession = Depends(get_session)):
    row = await owned(session, identifier, user, hydrate_history=False)
    changes: dict[str, str | bool] = {}
    if payload.title is not None:
        title = payload.title.strip()
        if not title:
            raise HTTPException(422, "对话名称不能为空")
        changes['title'] = title
    if payload.archived is not None:
        changes['archived'] = payload.archived
    for key in ('pinned', 'unread'):
        if getattr(payload, key) is not None:
            changes[key] = getattr(payload, key)
    if not changes:
        raise HTTPException(422, "请提供名称或归档状态")
    return await save(session, row, payload.expected_version, **changes)


@router.delete("/conversations/{identifier}")
async def delete_conversation(identifier: UUID, user: Principal = Depends(customer), session: AsyncSession = Depends(get_session)):
    # Deletion remains possible after losing project access; only ownership is needed.
    row = await session.scalar(select(ChatConversation).where(ChatConversation.id == str(identifier), ChatConversation.tenant_id == user.tenant_id, ChatConversation.user_id == user.user_id))
    if row is None:
        raise HTTPException(404, "对话不存在")
    from backend.retrieval_sources import sync_conversation
    await sync_conversation(session, row, documents=[])
    from backend.chat_models import ChatHistoryMigration, ChatMessage, MemoryCandidate, MemoryItem
    from backend.project_memory import discard_conversation_drafts
    from backend.project_memory_models import MemoryRecallEvent
    await discard_conversation_drafts(session, row.id, user.user_id)
    await session.execute(delete(MemoryRecallEvent).where(MemoryRecallEvent.conversation_id == row.id,
        MemoryRecallEvent.user_id == user.user_id))
    from backend.entity_memory import delete_conversation_memory
    await delete_conversation_memory(session, row, user)
    await session.execute(delete(MemoryItem).where(MemoryItem.user_id == user.user_id, MemoryItem.scope == "conversation", MemoryItem.scope_id == row.id))
    if get_settings().chat_history_enabled or await session.scalar(select(ChatMessage.id).where(
        ChatMessage.conversation_id == row.id, ChatMessage.vector_revision != "").limit(1)):
        from backend.vector_store import enqueue_cleanup
        enqueue_cleanup(session, row.tenant_id, "history", row.id, owner_id=row.user_id)
    from backend.automatic_memory_models import AutomaticMemoryTask
    for model in (AutomaticMemoryTask, MemoryCandidate, ChatMessage, ChatHistoryMigration, ChatContextTask, ChatContextSnapshot):
        await session.execute(delete(model).where(model.conversation_id == row.id))
    from backend.execution_journal import ExecutionEvent, ExecutionRecord
    executions = select(ExecutionRecord.id).where(ExecutionRecord.conversation_id == row.id)
    await session.execute(delete(ExecutionEvent).where(ExecutionEvent.execution_id.in_(executions)))
    await session.execute(delete(ExecutionRecord).where(ExecutionRecord.conversation_id == row.id))
    await session.delete(row)
    await session.commit()
    return {"data": {"deleted": True}}


@router.post("/conversations/{identifier}/documents", dependencies=[Depends(upload_budget), Depends(file_write_guard)])
async def upload(identifier: UUID, request: Request, file: UploadFile, expected_version: int,
                 csv_header: bool | None = Form(None), csv_entity_keys: str | None = Form(None, max_length=1000),
                 xlsx_header_row: int | None = Form(None, ge=0, le=10000),
                 user: Principal = Depends(customer), session: AsyncSession = Depends(get_session)):
    row = await owned(session, identifier, user, hydrate_history=False)
    require_unarchived(row)
    raw = await file.read(MAX_FILE_BYTES + 1)
    name = (file.filename or "document.txt").replace("\\", "/").split("/")[-1][:160]
    from backend.document_options import validate_options
    from backend.document_parse_process import parse_isolated
    from backend.retrieval_sources import register
    if len(raw) > MAX_FILE_BYTES:
        raise HTTPException(413, "文件不能超过 2 MiB")
    options = validate_options(dict(csv_header=csv_header, csv_entity_keys=csv_entity_keys, xlsx_header_row=xlsx_header_row))
    from backend.document_formats import validate_binary
    from backend.document_parser import Parsed, validate_filename
    validate_binary(validate_filename(name), raw)
    if not raw:
        raise HTTPException(422, "文件为空")
    from backend.file_service import replay, request_hash, save_original
    from backend.models import Tenant
    try:
        parsed = await asyncio.to_thread(parse_isolated, name, raw, **options)
    except HTTPException as exc:
        if exc.status_code != 422 or get_settings().document_storage_backend != "local":
            raise
        parsed = Parsed(format="", parse_status="failed", warnings=["原文件已保存，解析失败；可以下载原件或重新上传"])
    # Match context maintenance's lock order. Holding the tenant quota lock while
    # waiting on a conversation can deadlock its snapshot's tenant FK check.
    locked = await session.scalar(select(ChatConversation.id).where(ChatConversation.id == row.id,
        ChatConversation.user_id == user.user_id, ChatConversation.tenant_id == user.tenant_id).with_for_update())
    if locked is None:
        raise HTTPException(404, "对话不存在")
    await session.execute(select(Tenant.id).where(Tenant.id == user.tenant_id).with_for_update())
    await session.refresh(row, attribute_names=["documents", "version", "archived"])
    require_unarchived(row)
    signature = request_hash(raw, dict(kind="conversation", conversation_id=row.id, filename=name, options=options))
    upload_key = request.headers.get("Idempotency-Key")
    existing = await replay(session, user.tenant_id, user.user_id, upload_key, signature)
    if existing:
        if not any(d.get("file_version_id") == existing.id for d in row.documents):
            raise HTTPException(409, "原附件已移除")
        return {"data": detail(row)}
    if len(row.documents) >= 10:
        raise HTTPException(422, "每个对话最多上传 10 份文档")
    if row.version != expected_version:
        raise HTTPException(409, "对话已在其他窗口更新，请刷新后重试")
    text = '\n\n'.join((node.context+'\n' if node.context else '')+node.text for node in parsed.nodes if node.text)
    attachment_id = uid()
    source = await register(session, tenant_id=row.tenant_id, kind='conversation', origin_id=attachment_id,
        title=name, body=text, conversation_id=row.id, project_id=row.project_id, owner_id=row.user_id)
    original = await save_original(session, tenant_id=user.tenant_id, user_id=user.user_id,
        origin_id=attachment_id, scope_kind="conversation", filename=name, raw=raw,
        project_id=row.project_id, conversation_id=row.id, idempotency_key=upload_key, signature=signature)
    source.raw, source.filename, source.parser_options = (None if original else raw), name, options
    source.file_version_id = original.id if original else None
    if parsed.parse_status == "failed":
        source.phase, source.error_code = "failed", "PARSE_FAILED"
    return await save(session, row, expected_version, documents=[*row.documents, {
        "id": attachment_id, "name": name, "text": text,
        "file_id": original.file_id if original else None, "file_version_id": original.id if original else None, 'warnings': parsed.warnings,
        'parse_status': parsed.parse_status, 'raw_sha256': hashlib.sha256(raw).hexdigest()}])


@router.delete("/conversations/{identifier}/documents/{document_id}", dependencies=[Depends(file_write_guard)])
async def delete_document(identifier: UUID, document_id: UUID, expected_version: int, user: Principal = Depends(customer), session: AsyncSession = Depends(get_session)):
    row = await owned(session, identifier, user, hydrate_history=False)
    require_unarchived(row)
    documents = [d for d in row.documents if d["id"] != str(document_id)]
    if len(documents) == len(row.documents):
        raise HTTPException(404, "文档不存在")
    return await save(session, row, expected_version, documents=documents)


@router.post("/conversations/{identifier}/messages", dependencies=[Depends(retrieval_budget)])
async def send(identifier: UUID, payload: MessageCreate, request: Request, user: Principal = Depends(customer), session: AsyncSession = Depends(get_session)):
    row = await owned(session, identifier, user, runtime_history=True)
    for message in row.messages:
        if message["request_id"] == str(payload.request_id):
            if message["question"] != payload.question.strip():
                raise HTTPException(409, "请求标识已用于另一个问题")
            from backend.chat_history import hydrate
            await hydrate(session, row, limit=50)
            if payload.stream:
                from backend.chat_stream import event
                return StreamingResponse(iter([event("done", {"data": detail(row)})]), media_type="text/event-stream")
            return {"data": detail(row)}
    if row.version != payload.expected_version:
        raise HTTPException(409, "对话已更新，请刷新后重试")
    require_unarchived(row)
    turn_limit = 2000 if get_settings().chat_history_enabled or getattr(row, "_history_normalized", False) else 200
    if len(row.messages) >= turn_limit:
        raise HTTPException(422, f"当前对话已达到 {turn_limit} 轮，请新建对话；长期记忆会保留")
    question = payload.question.strip()
    if not question:
        raise HTTPException(422, "请输入问题")
    await enforce_rate_limit(f"chat:{user.tenant_id}:{user.user_id}", 20, 60)
    from backend.context_maintenance import bootstrap_context
    await bootstrap_context(session, row, payload.expected_version)
    memo = await memory(user, session)
    from backend.memory_items import effective_memory
    memo["data"]["content"] = await effective_memory(session, user, row, memo["data"]["content"], question=question)
    from backend.chat_progress import ChatProgress
    from backend.execution_journal import begin_chat
    try:
        identifier, attempt = await begin_chat(session, row, str(payload.request_id), question, request.state.trace_id)
    except SQLAlchemyError:
        await session.rollback()
        raise HTTPException(503, "执行记录暂时无法保存，已停止本次处理，请稍后重试") from None
    progress = ChatProgress(session, identifier, attempt)
    session.info["progress_user"] = user
    if payload.stream:
        from backend.chat_stream import generate
        return StreamingResponse(generate(session, row, user, payload, request.app.openapi(),
            memo["data"]["content"] if payload.use_memory else "", progress), media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
    try:
        from backend.chat_pipeline import reply
        async for kind, data in reply(session, row, user, payload, request.app.openapi(),
                memo["data"]["content"] if payload.use_memory else "", progress):
            if kind == "done":
                return data
    except Exception as exc:
        await session.rollback()
        from backend.agent_errors import failure
        from backend.chat_progress import stop_progress
        info = failure(exc)
        recorded = await stop_progress(session, progress, "failed", info["reason"], failure=info)
        if not recorded or isinstance(exc, SQLAlchemyError):
            raise HTTPException(503, "执行记录服务异常，已停止本次处理，请稍后核对进度") from None
        raise HTTPException(exc.status_code if isinstance(exc, HTTPException) else 503, info) from None


@router.get("/conversations/{identifier}/context")
async def get_context(identifier: UUID, user: Principal = Depends(customer), session: AsyncSession = Depends(get_session)):
    from backend.chat_context import context_status
    row = await owned(session, identifier, user, runtime_history=True)
    return {"data": await context_status(session, row)}


class ContextRetry(BaseModel):
    expected_version: int = Field(ge=1)


@router.post("/conversations/{identifier}/context/retry")
async def retry_context(identifier: UUID, payload: ContextRetry, user: Principal = Depends(customer), session: AsyncSession = Depends(get_session)):
    from backend.chat_context import context_status
    from backend.chat_models import ChatHistoryMigration
    from backend.context_maintenance import enqueue
    row = await owned(session, identifier, user, runtime_history=True)
    require_unarchived(row)
    if row.version != payload.expected_version:
        raise HTTPException(409, "对话已更新，请刷新后重试")
    await enforce_rate_limit(f"context-retry:{user.tenant_id}:{user.user_id}", 5, 60)
    await enqueue(session, row, row.version, force=True)
    await session.execute(update(ChatHistoryMigration).where(ChatHistoryMigration.conversation_id == row.id,
        ChatHistoryMigration.tenant_id == user.tenant_id, ChatHistoryMigration.index_status != "running")
        .values(index_status="pending", index_attempts=0, index_next_attempt=0))
    await session.commit()
    return {"data": await context_status(session, row)}


@router.get("/conversations/{identifier}/messages")
async def message_page(identifier: UUID, before: int | None = Query(default=None, ge=1), limit: int = Query(default=50, ge=1, le=100),
    user: Principal = Depends(customer), session: AsyncSession = Depends(get_session)):
    from backend.chat_history import page
    row = await owned(session, identifier, user, hydrate_history=False)
    return {"data": await page(session, row, before, limit)}
