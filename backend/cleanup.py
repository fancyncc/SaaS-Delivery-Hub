from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import column, delete, inspect, or_, select, table, update
from sqlalchemy.ext.asyncio import AsyncSession

from backend.chat_models import ChatConversation, MemoryItem
from backend.config import get_settings
from backend.knowledge_index_models import DocumentNode, IndexedDocument, RetrievalUnit
from backend.models import (
    AgentRun,
    CleanupOutbox,
    KnowledgeDocument,
    Project,
    ProjectArtifact,
)
from backend.retrieval_sources_models import RetrievalChunk, RetrievalSource


def enqueue_index_cleanup(session, tenant_id, *, knowledge_ids=(), index_ids=(), source_ids=(), source_generation=None, search_required=False, preserve_policy=None, vector_owner_id=None):
    """Commit a search tombstone together with removal of SQL-derived data."""
    settings = get_settings()
    if not search_required and settings.rag_mode != "real" and not settings.opensearch_url:
        return
    payload = {"search_index": settings.opensearch_index, "knowledge_ids": list(knowledge_ids),
               "index_ids": list(index_ids), "source_ids": list(source_ids), "requires_search": True}
    if source_generation is not None:
        payload["source_generation"] = source_generation
    if preserve_policy:
        payload["preserve_policy"] = preserve_policy
    payload["vectors"] = [[namespace, identifier] for namespace, identifiers in
        (("knowledge", knowledge_ids), ("unit", index_ids), ("source", source_ids)) for identifier in identifiers]
    payload["milvus_collection_prefix"] = settings.milvus_collection_prefix
    payload["milvus_database"] = settings.milvus_database
    payload["vector_owner_id"] = vector_owner_id or session.info.get("rls_context", {}).get("app.current_user_id", "")
    session.add(CleanupOutbox(tenant_id=tenant_id, payload=payload))


def cleanup_tables(connection):
    """Read only keys, including historical tables absent from current models."""
    inspector = inspect(connection)
    tables = []
    for name, _ in inspector.get_sorted_table_and_fkc_names():
        if name is None or "id" not in inspector.get_pk_constraint(name)["constrained_columns"]:
            continue
        foreign_keys = inspector.get_foreign_keys(name)
        columns = {"id", *(key for fk in foreign_keys for key in fk["constrained_columns"])}
        tables.append((table(name, *(column(key) for key in sorted(columns))), foreign_keys))
    return tables


async def purge_project_data(session: AsyncSession, project: Project) -> None:
    deleted = project.deleted_at
    if deleted and deleted.tzinfo is None:
        deleted = deleted.replace(tzinfo=UTC)
    if not deleted or deleted > datetime.now(UTC) - timedelta(days=30):
        raise HTTPException(409, "项目需在回收站保留满 30 天后才能物理清理")
    conversation_ids = list(await session.scalars(select(ChatConversation.id).where(ChatConversation.project_id == project.id)))
    await session.execute(delete(MemoryItem).where(
        ((MemoryItem.scope == "project") & (MemoryItem.scope_id == project.id)) |
        ((MemoryItem.scope == "conversation") & MemoryItem.scope_id.in_(conversation_ids))))
    docs = list(await session.scalars(select(KnowledgeDocument.id).where(KnowledgeDocument.project_id == project.id)))
    index_ids = list(await session.scalars(select(IndexedDocument.id).where(IndexedDocument.origin_id.in_(docs))))
    sources = list(await session.scalars(select(RetrievalSource.id).where(or_(
        RetrievalSource.project_id == project.id, RetrievalSource.conversation_id.in_(conversation_ids),
        (RetrievalSource.kind == "knowledge") & RetrievalSource.origin_id.in_(docs)))))
    from backend.storage import key
    object_keys = [key(item) for item in await session.scalars(select(ProjectArtifact).where(ProjectArtifact.project_id == project.id))]
    # This durable tombstone commits with SQL deletion. External failures can be retried.
    session.add(CleanupOutbox(tenant_id=project.tenant_id, payload={
        "index_ids": index_ids, "knowledge_ids": docs, "source_ids": sources,
        "object_keys": object_keys, "storage_backend": get_settings().storage_backend,
        "object_prefix": f"{project.tenant_id}/{project.id}/",
        "bucket": get_settings().s3_bucket, "search_index": get_settings().opensearch_index}))
    from backend.vector_store import enqueue_cleanup
    enqueue_cleanup(session, project.tenant_id, "project", project.id)
    for namespace, identifiers in (("knowledge", docs), ("unit", index_ids), ("source", sources), ("history", conversation_ids)):
        for identifier in identifiers:
            enqueue_cleanup(session, project.tenant_id, namespace, identifier)
    from backend.chunk_builds import discard_source
    for namespace, identifiers in (("unit", index_ids), ("source", sources)):
        for identifier in identifiers:
            await discard_source(session, namespace, identifier, project.tenant_id)
    await session.execute(delete(RetrievalChunk).where(RetrievalChunk.source_id.in_(sources)))
    await session.execute(delete(RetrievalSource).where(RetrievalSource.id.in_(sources)))
    await session.execute(delete(RetrievalUnit).where(RetrievalUnit.document_id.in_(index_ids)))
    await session.execute(delete(DocumentNode).where(DocumentNode.document_id.in_(index_ids)))
    await session.execute(delete(IndexedDocument).where(IndexedDocument.id.in_(index_ids)))
    await session.execute(update(AgentRun).where(AgentRun.project_id == project.id).values(retry_of_run_id=None))
    # Collect descendants BEFORE deleting anything, including indirect FK children.
    owned = {Project.__tablename__: {project.id}}
    connection = await session.connection()
    tables = await connection.run_sync(cleanup_tables)
    for child, foreign_keys in tables:
        if child.name == Project.__tablename__:
            continue
        conditions = [child.c[key].in_(owned[fk["referred_table"]]) for fk in foreign_keys
                      if owned.get(fk["referred_table"])
                      for key, target in zip(fk["constrained_columns"], fk["referred_columns"], strict=True) if target == "id"]
        if conditions:
            owned[child.name] = set(await session.scalars(select(child.c.id).where(or_(*conditions))))
    for child, _ in reversed(tables):
        if child.name != Project.__tablename__ and owned.get(child.name):
            await session.execute(delete(child).where(child.c.id.in_(owned[child.name])))
    await session.delete(project)


async def purge_expired_projects(session: AsyncSession, tenant_id: str | None = None) -> int:
    cutoff = datetime.now(UTC) - timedelta(days=30)
    query = select(Project).where(Project.deleted_at.is_not(None), Project.deleted_at <= cutoff)
    if tenant_id:
        query = query.where(Project.tenant_id == tenant_id)
    projects = list(await session.scalars(query.order_by(Project.deleted_at, Project.id).limit(10).with_for_update(skip_locked=True)))
    for project in projects:
        await purge_project_data(session, project)
    await session.commit()
    return len(projects)


async def drain_cleanup(session: AsyncSession, tenant_id=None, limit=4) -> int:
    pending = select(CleanupOutbox).where(CleanupOutbox.status == "pending", CleanupOutbox.next_attempt <= time.time())
    if tenant_id:
        pending = pending.where(CleanupOutbox.tenant_id == tenant_id)
    rows = list(await session.scalars(pending.order_by(CleanupOutbox.next_attempt, CleanupOutbox.id)
        .limit(limit).with_for_update(skip_locked=True)))
    for row in rows:
        try:
            async with asyncio.timeout(40):
                payload = row.payload
                if "vector_namespace" in payload:
                    from backend.vector_store import cleanup
                    await cleanup(session, row.tenant_id, payload["vector_namespace"], payload["vector_document"],
                                  prefix=payload.get("milvus_collection_prefix"), owner_id=payload.get("vector_owner_id"), database=payload.get("milvus_database"))
                    if payload.get("build_search"):
                        from backend.build_search import cleanup as cleanup_build_search
                        await cleanup_build_search(session, row.tenant_id, payload["vector_namespace"],
                            payload["vector_document"], payload["search_index"])
                    if payload.get("reconcile_until", 0) > time.time():
                        row.next_attempt = time.time() + 60
                        row.error = ""
                        continue
                    row.status, row.error = "done", ""
                    continue
                for namespace, identifier in payload.get("vectors", []):
                    from backend.vector_store import cleanup
                    await cleanup(session, row.tenant_id, namespace, identifier,
                                  prefix=payload.get("milvus_collection_prefix"), owner_id=payload.get("vector_owner_id"), database=payload.get("milvus_database"))
                if get_settings().opensearch_url:
                    from backend.lexical_index import client, delete_entries
                    async with client() as http:
                        base = payload["search_index"]
                        for index, field, values in ((base, "document_id", payload["knowledge_ids"]),
                            (base + "-v3", "document_id", payload["index_ids"]),
                            (base + "-sources", "source_id", payload["source_ids"])):
                            if not values:
                                continue
                            query: dict = {"terms": {field: values}}
                            if field == "source_id" and "source_generation" in payload:
                                # A delayed retirement must not erase a reactivated
                                # source's newer generation. Include pre-generation entries.
                                query = {"bool": {"filter": [query], "must_not": [
                                    {"range": {"generation": {"gt": payload["source_generation"]}}}]}}
                            elif payload.get("preserve_policy"):
                                from backend.retrieval_source_policy import fingerprint
                                query = {"bool": {"filter": [query], "must_not": [
                                    {"term": {"policy_stamp": fingerprint(payload["preserve_policy"])}}]}}
                            await delete_entries(http, index, query)
                elif (get_settings().rag_mode == "real" or payload.get("requires_search")) and any(
                    payload[k] for k in ("index_ids", "knowledge_ids", "source_ids")
                ):
                    raise RuntimeError("Search cleanup configuration missing")
                if payload.get("storage_backend") == "s3":
                    from backend.storage import client as storage_client
                    prefix = payload.get("object_prefix")
                    if prefix:
                        # A prefix tombstone exists only after the 30-day project
                        # retention gate. Bound each pass and retain the job until empty.
                        batch = await asyncio.to_thread(storage_client().list_objects_v2,
                            Bucket=payload["bucket"], Prefix=prefix, MaxKeys=100)
                        for item in batch.get("Contents", []):
                            if item["Key"].startswith(prefix):
                                await asyncio.to_thread(storage_client().delete_object, Bucket=payload["bucket"], Key=item["Key"])
                        if batch.get("IsTruncated"):
                            raise RuntimeError("More retained project objects remain")
                    for object_key in payload["object_keys"]:
                        await asyncio.to_thread(storage_client().delete_object, Bucket=payload["bucket"], Key=object_key)
                row.status, row.error = "done", ""
        except Exception as exc:
            row.attempts += 1
            row.error = type(exc).__name__
            row.next_attempt = time.time() + min(86400, 30 * 2 ** min(row.attempts, 12))
    await session.commit()
    return len(rows)
