"""Original downloads inherit current business permissions, including private chat."""

import asyncio
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from starlette.background import BackgroundTask
from starlette.responses import FileResponse

from backend.access import accessible_project_or_404
from backend.audit import audit_event
from backend.chat_models import ChatConversation
from backend.db import get_session
from backend.file_models import FileRecord, FileVersion
from backend.file_storage import storage
from backend.knowledge_index_models import IndexedDocument
from backend.knowledge_routes import visible_documents
from backend.models import KnowledgeDocument
from backend.security import current_principal

router = APIRouter(prefix="/api/files", tags=["files"])


async def authorize(session, file_id, version_id, user):
    record = await session.scalar(select(FileRecord).where(
        FileRecord.id == str(file_id),
        FileRecord.status == "available"))
    if not record or user.session_context != "customer":
        raise HTTPException(404, "文件不存在或无权访问")
    if record.scope_kind == "conversation":
        chat = await session.scalar(select(ChatConversation).where(
            ChatConversation.id == record.conversation_id, ChatConversation.tenant_id == user.tenant_id,
            ChatConversation.user_id == user.user_id))
        if not chat or not any(d["id"] == record.origin_id for d in chat.documents):
            raise HTTPException(404, "文件不存在或无权访问")
        if chat.project_id:
            await accessible_project_or_404(session, chat.project_id, user)
    target = str(version_id) if version_id else record.current_version_id
    value = await session.scalar(select(FileVersion).where(FileVersion.id == target,
        FileVersion.file_id == record.id, FileVersion.tenant_id == record.tenant_id,
        FileVersion.status == "available"))
    if not value:
        raise HTTPException(404, "文件版本不存在")
    if record.scope_kind == "knowledge":
        document = await session.scalar(select(KnowledgeDocument.id).join(
            IndexedDocument, IndexedDocument.origin_id == KnowledgeDocument.id).where(
            IndexedDocument.file_version_id == value.id, visible_documents(user)))
        if document is None:
            raise HTTPException(404, "文件不存在或无权访问")
    elif record.scope_kind != "conversation":
        raise HTTPException(404, "文件不存在或无权访问")
    return value


@router.get("/{file_id}/versions")
async def versions(file_id: UUID, user=Depends(current_principal), session=Depends(get_session)):
    values = list(await session.scalars(select(FileVersion).where(
        FileVersion.file_id == str(file_id),
        FileVersion.status == "available").order_by(FileVersion.version.desc())))
    result = []
    for value in values:
        try:
            await authorize(session, file_id, value.id, user)
        except HTTPException as exc:
            if exc.status_code == 404:
                continue
            raise
        result.append({"id": value.id, "file_id": value.file_id, "version": value.version,
            "original_name": value.original_name, "file_size": value.file_size,
            "created_at": value.created_at,
            "download_url": f"/api/files/{value.file_id}/versions/{value.id}/download"})
    if not result:
        raise HTTPException(404, "文件不存在或无权访问")
    return {"data": result}


@router.get("/{file_id}/download")
@router.get("/{file_id}/versions/{version_id}/download")
async def download(file_id: UUID, request: Request, version_id: UUID | None = None,
                   user=Depends(current_principal), session=Depends(get_session)):
    from backend.config import get_settings

    value = await authorize(session, file_id, version_id, user)
    if value.storage_backend != "local" or value.storage_id != get_settings().document_storage_id:
        raise HTTPException(503, {"code": "FILE_REFERENCE_UNAVAILABLE"})
    handle = await asyncio.to_thread(storage().open_verified, value.storage_key, value.checksum, value.file_size)
    try:
        session.add(audit_event(request, user, "file.downloaded", value.id, {"file_id": value.file_id}))
        await session.commit()
    except BaseException:
        handle.close()
        raise

    def chunks():
        try:
            while block := handle.read(1024 * 1024):
                yield block
        finally:
            handle.close()

    # Reuse Starlette's safe Content-Disposition encoding; never expose storage paths.
    disposition = FileResponse("unused", filename=value.original_name).headers["content-disposition"]
    return StreamingResponse(chunks(), media_type="application/octet-stream", background=BackgroundTask(handle.close), headers={
        "Content-Disposition": disposition, "Content-Length": str(value.file_size),
        "X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store"})
