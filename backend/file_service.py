"""File metadata, scoped replay, verified reads and retryable physical cleanup."""

from __future__ import annotations

import asyncio
import hashlib
import json
import mimetypes
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import select

from backend.config import get_settings
from backend.file_models import FileRecord, FileVersion
from backend.file_storage import storage
from backend.models import uid


def request_hash(raw, metadata):
    return hashlib.sha256(json.dumps([hashlib.sha256(raw).hexdigest(), metadata],
        ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()


async def replay(session, tenant_id, user_id, key, signature):
    if key is None:
        return None
    if not key.strip() or len(key) > 128:
        raise HTTPException(422, "Idempotency-Key å¿…é¡»ä¸º 1â€“128 ä¸ªå­—ç¬¦")
    version = await session.scalar(select(FileVersion).where(
        FileVersion.tenant_id == tenant_id, FileVersion.uploaded_by == user_id,
        FileVersion.idempotency_key == key))
    if version and (version.request_hash != signature or version.status != "available"):
        raise HTTPException(409, {"code": "UPLOAD_IDEMPOTENCY_CONFLICT"})
    return version


async def save_original(session, *, tenant_id, user_id, origin_id, scope_kind, filename, raw,
                        project_id=None, conversation_id=None, file_id=None, version=1,
                        idempotency_key=None, signature=""):
    if get_settings().document_storage_backend != "local":
        return None
    quota = get_settings().document_storage_tenant_max_bytes
    if quota:
        from sqlalchemy import func, text

        if session.bind.dialect.name == "postgresql":
            used = await session.scalar(text("SELECT public.file_storage_used_bytes(:tenant)"), {"tenant": tenant_id})
        else:
            used = await session.scalar(select(func.coalesce(func.sum(FileVersion.file_size), 0)).where(
                FileVersion.tenant_id == tenant_id, FileVersion.status != "deleted"))
        if used + len(raw) > quota:
            raise HTTPException(413, {"code": "FILE_QUOTA_EXCEEDED"})
    file_id = file_id or uid()
    record = await session.scalar(select(FileRecord).where(
        FileRecord.id == file_id, FileRecord.tenant_id == tenant_id).with_for_update())
    if record is None:
        record = FileRecord(id=file_id, tenant_id=tenant_id, owner_id=user_id,
            scope_kind=scope_kind, project_id=project_id, conversation_id=conversation_id,
            origin_id=origin_id, display_name=filename)
        session.add(record)
        await session.flush()
    elif (record.scope_kind, record.project_id, record.conversation_id) != (scope_kind, project_id, conversation_id):
        raise HTTPException(409, {"code": "FILE_SCOPE_CHANGED"})
    identifier = uid()
    backend = storage()
    key = backend.key(tenant_id, file_id, identifier)
    checksum = await asyncio.to_thread(backend.publish, key, raw)
    value = FileVersion(id=identifier, tenant_id=tenant_id, file_id=file_id, version=version,
        original_name=filename, storage_id=backend.identity, storage_key=key, checksum=checksum,
        file_size=len(raw), mime_type=mimetypes.guess_type(filename)[0] or "application/octet-stream",
        uploaded_by=user_id, idempotency_key=idempotency_key, request_hash=signature)
    session.add(value)
    await session.flush()
    current = await session.get(FileVersion, record.current_version_id) if record.current_version_id else None
    if not current or current.version < version:
        record.current_version_id = value.id
    return value


async def version_for(session, source):
    value = await session.scalar(select(FileVersion).where(
        FileVersion.id == source.file_version_id, FileVersion.tenant_id == source.tenant_id,
        FileVersion.status == "available"))
    if value is None or value.storage_backend != "local" or value.storage_id != get_settings().document_storage_id:
        raise HTTPException(503, {"code": "FILE_REFERENCE_UNAVAILABLE"})
    return value


async def read_original(session, source):
    if not getattr(source, "file_version_id", None):
        return source.raw
    value = await version_for(session, source)
    return await asyncio.to_thread(storage().read, value.storage_key, value.checksum, value.file_size)


async def retire_original(session, source):
    if not getattr(source, "file_version_id", None):
        return
    # Detach immediately; the gated collector owns every physical/status transition.
    # Available immutable versions remain part of backup until collection commits.
    source.file_version_id = None


async def cleanup_files(session, tenant_id, *, gated=True):
    """No filesystem deletion until every authoritative source reference is absent."""
    from backend.knowledge_index_models import IndexedDocument
    from backend.retrieval_sources_models import RetrievalSource

    if get_settings().document_storage_backend != "local":
        return 0
    # Commit source retirement before acquiring the filesystem gate: consistent
    # lock order prevents a migration holding the gate from waiting on our SQL locks.
    await session.commit()
    backend = storage()
    from contextlib import nullcontext

    import anyio

    gate = backend.gate() if gated else nullcontext()
    await anyio.to_thread.run_sync(gate.__enter__)
    try:
        count = 0
        threshold = datetime.now(UTC) - timedelta(hours=24)
        values = list(await session.scalars(select(FileVersion).where(
            FileVersion.tenant_id == tenant_id, FileVersion.created_at < threshold,
            FileVersion.status.in_(["available", "delete_pending"])).limit(100).with_for_update(skip_locked=True)))
        for value in values:
            referenced = False
            for model in (IndexedDocument, RetrievalSource):
                if await session.scalar(select(model.id).where(model.file_version_id == value.id).limit(1)):
                    referenced = True
            if referenced:
                continue
            await asyncio.to_thread(backend.delete, value.storage_key)
            value.status = "deleted"
            count += 1
        await session.commit()
        return count
    finally:
        with anyio.CancelScope(shield=True):
            await anyio.to_thread.run_sync(gate.__exit__, None, None, None)
