"""SQL authority, revision isolation and the actual Milvus wire adapter."""
import json
import os
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import inspect, select

from backend import vector_store
from backend.chat_models import ChatMessage
from backend.config import get_settings
from backend.db import SessionLocal, engine
from backend.knowledge_index_models import RetrievalUnit
from backend.knowledge_models import KnowledgePiece
from backend.models import CleanupOutbox, KnowledgeDocument, Tenant
from backend.retrieval_sources_models import RetrievalChunk
from backend.vector_store import _run as real_milvus_run


def row(identifier, tenant="tenant", vector=None):
    return SimpleNamespace(id=identifier, tenant_id=tenant, body="企业知识🙂" * 2000,
        embedding=vector or [1.0] + [0.0] * 511, vector_revision="", ordinal=0,
        heading="说明", structure={"large": "中" * 20000}, embedding_fingerprint="model-a")


async def test_only_current_sql_references_participate_before_ann_limit(milvus_transport):
    source = SimpleNamespace(id="doc", tenant_id="tenant")
    jobs = SimpleNamespace(add=lambda value: None)
    mine, private, stale = row("chunk"), row("private", "other"), row("chunk")
    for item in (mine, private, stale):
        await vector_store.publish(jobs, "unit", SimpleNamespace(id=source.id, tenant_id=item.tenant_id), [item], dimensions=512)
    refs = [(mine.tenant_id, mine.id, mine.vector_revision)]
    assert await vector_store.search("unit", refs, mine.embedding, limit=1) == [("chunk", 1.0)]
    assert await vector_store.search("unit", [], mine.embedding) == []
    assert await vector_store.search("source", refs, mine.embedding) == []
    assert vector_store.reference("unit", mine) != vector_store.reference("unit", stale)
    entry = milvus_transport.collections[vector_store.collection(512)][vector_store.reference("unit", mine)]
    assert len(entry["content"].encode()) <= 8192
    assert json.loads(entry["metadata_json"])["metadata_truncated"] is True
    assert entry["chunk_id"] == mine.id and entry["source_id"] == source.id


async def test_scoped_batches_merge_global_top_k(milvus_transport):
    source = SimpleNamespace(id="doc", tenant_id="tenant")
    jobs = SimpleNamespace(add=lambda value: None)
    rows = [row(str(i), vector=[0.5, 1.0] + [0.0] * 510) for i in range(300)]
    rows[-1].embedding = [1.0] + [0.0] * 511
    await vector_store.publish(jobs, "source", source, rows, dimensions=512)
    found = await vector_store.search("source", [(r.tenant_id, r.id, r.vector_revision) for r in rows],
        [1.0] + [0.0] * 511, limit=1, minimum=.9)
    assert found == [("299", 1.0)]


async def test_vectors_are_not_sql_columns():
    for model in (KnowledgePiece, RetrievalUnit, RetrievalChunk, ChatMessage, KnowledgeDocument):
        assert "embedding" not in model.__table__.c
    async with engine.connect() as connection:
        columns = await connection.run_sync(lambda c: inspect(c).get_columns("retrieval_units"))
    assert "embedding" not in {c["name"] for c in columns}


async def test_delayed_cleanup_preserves_current_publication_and_cleans_rolled_back_vectors(milvus_transport):
    async with SessionLocal() as session:
        tenant = await session.scalar(select(Tenant).where(Tenant.slug == "legacy-demo"))
        document = KnowledgeDocument(tenant_id=tenant.id, title="Policy", version=1, module="test",
            source="fixture", license="internal", body="业务原文")
        session.add(document)
        await session.flush()
        chunk = KnowledgePiece(tenant_id=tenant.id, document_id=document.id, ordinal=0,
            heading="", body=document.body, lexemes="原文", index_version="milvus")
        session.add(chunk)
        await session.flush()
        chunk.embedding = [1.0] + [0.0] * 511
        await vector_store.publish(session, "knowledge", document, [chunk], dimensions=512)
        old_key = vector_store.reference("knowledge", chunk)
        await session.commit()
        await vector_store.publish(session, "knowledge", document, [chunk], dimensions=512)
        live_key = vector_store.reference("knowledge", chunk)
        await session.commit()
        orphan = row(chunk.id, tenant.id)
        await vector_store.publish(session, "knowledge", document, [orphan], dimensions=512)
        orphan_key = vector_store.reference("knowledge", orphan)
        tenant_id, document_id = tenant.id, document.id
        await session.rollback()
        await vector_store.cleanup(session, tenant_id, "knowledge", document_id)
        stored = milvus_transport.collections[vector_store.collection(512)]
        assert live_key in stored and old_key not in stored and orphan_key not in stored
        assert await session.scalar(select(KnowledgeDocument.body).where(KnowledgeDocument.id == document_id)) == "业务原文"


async def test_invalid_dimensions_fail_before_publication(milvus_transport):
    with pytest.raises(ValueError, match="embedding"):
        await vector_store.publish(SimpleNamespace(add=lambda value: None), "unit",
            SimpleNamespace(id="doc", tenant_id="tenant"), [row("bad", vector=[1.0, 2.0])], dimensions=512)
    assert not milvus_transport.collections


async def test_outbox_retries_vector_failure_without_marking_done(monkeypatch):
    from backend.cleanup import drain_cleanup

    async def unavailable(*args, **kwargs):
        raise HTTPException(503, {"code": "VECTOR_STORE_UNAVAILABLE"})

    monkeypatch.setattr(vector_store, "cleanup", unavailable)
    async with SessionLocal() as session:
        tenant = await session.scalar(select(Tenant).where(Tenant.slug == "legacy-demo"))
        vector_store.enqueue_cleanup(session, tenant.id, "unit", "retired")
        await session.commit()
        await drain_cleanup(session, tenant.id)
        job = await session.scalar(select(CleanupOutbox))
        assert job.status == "pending" and job.attempts == 1 and job.next_attempt > 0


async def test_delayed_cleanup_targets_original_collection_prefix(monkeypatch, milvus_transport):
    original = get_settings().milvus_collection_prefix
    jobs = SimpleNamespace(add=lambda value: None)
    source = SimpleNamespace(id="retired", tenant_id="tenant")
    await vector_store.publish(jobs, "unit", source, [row("old")], dimensions=512)
    monkeypatch.setattr(get_settings(), "milvus_collection_prefix", "replacement")
    await vector_store.publish(jobs, "unit", source, [row("new")], dimensions=512)
    async with SessionLocal() as session:
        await vector_store.cleanup(session, "tenant", "unit", source.id, prefix=original)
    assert not milvus_transport.collections[vector_store.collection(512, original)]
    assert milvus_transport.collections[vector_store.collection(512)]


async def test_project_cleanup_requires_physical_purge_and_covers_private_orphans(milvus_transport):
    from backend.models import Project

    jobs = SimpleNamespace(add=lambda value: None)
    async with SessionLocal() as session:
        tenant = await session.scalar(select(Tenant).where(Tenant.slug == "legacy-demo"))
        project = Project(tenant_id=tenant.id, name="Purge test", customer_name="Customer")
        session.add(project)
        await session.flush()
        source = SimpleNamespace(id="private-orphan", tenant_id=tenant.id)
        await vector_store.publish(jobs, "history", source, [row("private", tenant.id)], dimensions=512,
            project_id=project.id, owner_id="private-owner", conversation_id="removed-chat")
        with pytest.raises(ValueError, match="physically purged"):
            await vector_store.cleanup(session, tenant.id, "project", project.id)
        project_id = project.id
        await session.delete(project)
        await session.flush()
        await vector_store.cleanup(session, tenant.id, "project", project_id)
        assert not milvus_transport.collections[vector_store.collection(512)]


@pytest.mark.skipif(not os.environ.get("MILVUS_TEST_URI"), reason="Requires disposable Milvus 2.6.x")
async def test_real_milvus_schema_upsert_search_reuse_and_delete(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "milvus_uri", os.environ["MILVUS_TEST_URI"])
    monkeypatch.setattr(s, "milvus_collection_prefix", "saas_test_" + uuid4().hex)
    monkeypatch.setattr(vector_store, "_run", real_milvus_run)
    jobs = SimpleNamespace(add=lambda value: None)
    source = SimpleNamespace(id="doc", tenant_id="tenant")
    item = row("chunk")
    try:
        await vector_store.publish(jobs, "unit", SimpleNamespace(id=source.id, tenant_id=item.tenant_id), [item], dimensions=512)
        matches = await vector_store.search("unit", [(item.tenant_id, item.id, item.vector_revision)], item.embedding)
        assert matches[0][0] == item.id and matches[0][1] > .99
        expected = item.embedding
        item.embedding = None
        await vector_store.hydrate("unit", [item], dimensions=512)
        assert item.embedding == expected
        assert await vector_store.search("unit", [("unrelated", item.id, item.vector_revision)], expected) == []
        await vector_store._run(lambda client, name: client.delete(name, ids=[vector_store.reference("unit", item)]), 512)
        assert await vector_store.search("unit", [(item.tenant_id, item.id, item.vector_revision)], expected) == []
    finally:
        await vector_store._run(lambda client, name: client.drop_collection(name), 512, ensure=False)
