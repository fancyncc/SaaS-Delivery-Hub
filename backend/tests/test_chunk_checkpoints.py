"""Crash/retry acceptance tests for permanent identities and SQL checkpoints."""

from types import SimpleNamespace
from uuid import UUID

import pytest
from sqlalchemy import func, select, update

from backend.chunk_build_models import BuildChunk, ChunkIdentity, IndexBuild, ParseSnapshot
from backend.chunk_matching import match_chunks
from backend.config import get_settings
from backend.db import SessionLocal
from backend.models import KnowledgeDocument, Tenant
from backend.retrieval_sources import index_source, sync_knowledge
from backend.retrieval_sources_models import RetrievalChunk, RetrievalSource


def item(text, heading="A", identifier=None, node=None):
    return {"body": text, "heading": heading, "payload": {"kind": "paragraph", "node_id": node},
            **({"id": identifier} if identifier else {})}


def test_matching_separates_identity_position_content_and_path():
    old = [item("first", identifier="a"), item("middle", identifier="b"), item("last", identifier="c")]
    new = [item("inserted"), item("last", heading="Renamed"), item("first"), item("middle")]
    ids = match_chunks(new, old)
    assert ids[1:] == ["c", "a", "b"]
    assert UUID(ids[0]).version == 4
    assert match_chunks([item("first"), item("edited"), item("last")], old) == ["a", "b", "c"]
    duplicates = match_chunks([item("same"), item("same"), item("same")],
        [item("same", identifier="a"), item("same", identifier="b")])
    assert duplicates[:2] == ["a", "b"] and len(set(duplicates)) == 3
    # A split/merge cannot inherit one permanent ID for multiple occurrences.
    split = match_chunks([item("middle first half"), item("middle second half")], [old[1]])
    assert "b" not in split and len(set(split)) == 2


async def setup_source(session):
    tenant = await session.scalar(select(Tenant).where(Tenant.slug == "legacy-demo"))
    document = KnowledgeDocument(tenant_id=tenant.id, title="Checkpoint", version=1, module="test",
        source="rules.md", license="internal", body="rule: persisted evidence")
    session.add(document)
    await session.flush()
    return document, await sync_knowledge(session, document)


def model(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "rag_mode", "real")
    async def counts(values):
        return [len(v) for v in values]
    async def publish(*args):
        pass
    monkeypatch.setattr("backend.retrieval_models.token_counts", counts)
    monkeypatch.setattr("backend.source_search.publish", publish)
    return settings


def fake_planner(monkeypatch, size):
    calls = []
    async def plan(source):
        calls.append(source.id)
        nodes = [dict(id=f"node-{i}", kind="paragraph", text=f"rule: checkpoint {i}",
            heading="A", location={}, parent=None, source_spans=[], relations=[]) for i in range(size)]
        return [(n["heading"], n["text"], n) for n in nodes], nodes, SimpleNamespace(
            parser_version="md:checkpoint", warnings=[], parse_status="structured")
    monkeypatch.setattr("backend.source_chunk_builder.build_source_chunks", plan)
    return calls


async def test_chunk_61_failure_survives_new_session_and_resumes_only_40(monkeypatch, milvus_transport):
    settings = model(monkeypatch)
    parses = fake_planner(monkeypatch, 100)
    embedded = []
    async def embed(texts):
        if len(embedded) == 60:
            raise RuntimeError("provider failure must not be persisted")
        embedded.extend(texts)
        return [[1.0] + [0.0] * (settings.embedding_dimensions - 1) for _ in texts]
    monkeypatch.setattr("backend.retrieval_models.embeddings", embed)
    async with SessionLocal() as session:
        _, source = await setup_source(session)
        source_id = source.id
        with pytest.raises(RuntimeError):
            await index_source(session, source)
    async with SessionLocal() as session:
        source = await session.get(RetrievalSource, source_id)
        build_id = source.desired_build_id
        chunks = list(await session.scalars(select(BuildChunk).where(BuildChunk.build_id == build_id)
            .order_by(BuildChunk.ordinal)))
        ids = [c.chunk_id for c in chunks]
        assert len(chunks) == 100
        assert [c.status for c in chunks[:60]] == ["completed"] * 60
        assert chunks[60].status == "retry_wait"
        assert all(c.status == "pending" for c in chunks[61:])
        assert not source.active_build_id
        assert source.text_version == source.latest_version and not source.vector_version
        assert source.text_build_id == build_id
        assert await session.scalar(select(func.count()).select_from(RetrievalChunk)) == 100
        await session.execute(update(BuildChunk).where(BuildChunk.build_id == build_id).values(next_attempt_at=0))
        await session.commit()
        async def resume(texts):
            embedded.extend(texts)
            return [[1.0] + [0.0] * (settings.embedding_dimensions - 1) for _ in texts]
        monkeypatch.setattr("backend.retrieval_models.embeddings", resume)
        await index_source(session, source)
        assert source.active_build_id == build_id and source.phase == "ready"
        published = list(await session.scalars(select(RetrievalChunk).order_by(RetrievalChunk.ordinal)))
        assert [r.id for r in published] == ids
        assert len(embedded) == 100 and len(parses) == 1
        assert await session.scalar(select(func.count()).select_from(ParseSnapshot)) == 1
        assert await session.scalar(select(func.count()).select_from(ChunkIdentity)) == 100
        assert len(next(iter(milvus_transport.collections.values()))) == 100
        await index_source(session, source)
        assert len(embedded) == 100 and len(parses) == 1


async def test_vector_ack_loss_and_search_failure_do_not_reembed(monkeypatch, milvus_transport):
    from backend import vector_store
    settings = model(monkeypatch)
    parses = fake_planner(monkeypatch, 2)
    embedded = []
    async def embed(texts):
        embedded.extend(texts)
        return [[1.0] + [0.0] * (settings.embedding_dimensions - 1) for _ in texts]
    monkeypatch.setattr("backend.retrieval_models.embeddings", embed)
    real_publish = vector_store.publish
    interrupted = [True]
    async def lose_ack(*args, **kwargs):
        await real_publish(*args, **kwargs)
        if interrupted[0]:
            interrupted[0] = False
            raise RuntimeError("Milvus succeeded, SQL has no acknowledgement")
    monkeypatch.setattr(vector_store, "publish", lose_ack)
    async with SessionLocal() as session:
        _, source = await setup_source(session)
        with pytest.raises(RuntimeError):
            await index_source(session, source)
        await session.execute(update(BuildChunk).values(next_attempt_at=0))
        await session.commit()
        async def search_failed(*args):
            raise RuntimeError("search unavailable")
        monkeypatch.setattr("backend.source_search.publish", search_failed)
        with pytest.raises(RuntimeError):
            await index_source(session, source)
        assert len(embedded) == 1  # search publication fails before the remaining embedding
        assert source.text_version == source.latest_version
        assert not source.active_build_id
        async def search_ok(*args):
            pass
        monkeypatch.setattr("backend.source_search.publish", search_ok)
        await index_source(session, source)
        assert len(embedded) == 2 and len(parses) == 1
        assert len(next(iter(milvus_transport.collections.values()))) == 2
        assert await session.scalar(select(IndexBuild.status)) == "ready"


@pytest.mark.parametrize("namespace", ["source", "unit"])
async def test_new_business_document_version_inherits_chunk_identity(monkeypatch, namespace):
    from backend.knowledge_index import index_document, register
    from backend.knowledge_index_models import RetrievalUnit

    settings = model(monkeypatch)
    monkeypatch.setattr(settings, "retrieval_model_profile", "")
    calls = []
    async def embed(texts):
        calls.extend(texts)
        return [[1.0] + [0.0] * (settings.embedding_dimensions - 1) for _ in texts]
    async def counts(texts):
        return [len(text) for text in texts]
    async def publish(*args):
        pass
    monkeypatch.setattr("backend.retrieval_models.embeddings", embed)
    monkeypatch.setattr("backend.knowledge_index.embeddings", embed)
    monkeypatch.setattr("backend.knowledge_index.model_counts", counts)
    monkeypatch.setattr("backend.knowledge_search.publish", publish)
    async with SessionLocal() as session:
        document, source = await setup_source(session)
        document.body = "# A\n\nlimit: 17\n\nowner: Tom"
        if namespace == "unit":
            source = await register(session, document)
            index, cls = index_document, RetrievalUnit
        else:
            source = await sync_knowledge(session, document)
            index, cls = index_source, RetrievalChunk
        await index(session, source)
        original = list(await session.scalars(select(cls).order_by(cls.ordinal)))
        old_ids = [r.id for r in original]
        old_build = source.active_build_id
        newer = KnowledgeDocument(tenant_id=document.tenant_id, title=document.title, version=2,
            module="test", source="renamed.md", license="internal",
            body="# Renamed\n\nstatus: active\n\nlimit: 17\n\nowner: Tom")
        session.add(newer)
        await session.flush()
        new_source = await register(session, newer) if namespace == "unit" else await sync_knowledge(session, newer)
        assert new_source.id != source.id and new_source.lineage_id == source.lineage_id
        await index(session, new_source)
        rows = list(await session.scalars(select(cls).order_by(cls.ordinal)))
        assert len(rows) == 3 and [r.id for r in rows[1:]] == old_ids
        assert source.phase == "superseded" and not source.active_build_id
        # Renaming the heading changes the actual embedding input for both old chunks.
        assert len(calls) == 5
        historical = list(await session.scalars(select(BuildChunk).where(BuildChunk.build_id == old_build)
            .order_by(BuildChunk.ordinal)))
        assert [r.chunk_id for r in historical] == old_ids
        assert [r.heading for r in historical] == ["A", "A"]


async def test_second_worker_cannot_claim_live_build(monkeypatch):
    from fastapi import HTTPException

    settings = model(monkeypatch)
    fake_planner(monkeypatch, 1)
    attempts = []
    async def embed(texts):
        async with SessionLocal() as other:
            source = await other.scalar(select(RetrievalSource))
            with pytest.raises(HTTPException) as failure:
                await index_source(other, source)
            attempts.append(failure.value.detail["code"])
        return [[1.0] + [0.0] * (settings.embedding_dimensions - 1)]
    monkeypatch.setattr("backend.retrieval_models.embeddings", embed)
    async with SessionLocal() as session:
        _, source = await setup_source(session)
        await index_source(session, source)
        assert attempts == ["INDEX_BUILD_BUSY"]


async def test_expired_worker_cannot_acknowledge_new_workers_chunk(monkeypatch):
    import time

    from fastapi import HTTPException

    settings = model(monkeypatch)
    fake_planner(monkeypatch, 1)
    async def embed(texts):
        async with SessionLocal() as other:
            await other.execute(update(IndexBuild).values(lease_token="new-worker", lease_expires_at=time.time() + 60))
            await other.execute(update(BuildChunk).values(lease_token="new-worker", lease_expires_at=time.time() + 60))
            await other.commit()
        return [[1.0] + [0.0] * (settings.embedding_dimensions - 1)]
    monkeypatch.setattr("backend.retrieval_models.embeddings", embed)
    async with SessionLocal() as session:
        _, source = await setup_source(session)
        with pytest.raises(HTTPException) as failure:
            await index_source(session, source)
        assert failure.value.detail["code"] == "INDEX_BUILD_LEASE_LOST"
        chunk = await session.scalar(select(BuildChunk))
        build = await session.scalar(select(IndexBuild))
        assert chunk.status == "processing" and chunk.lease_token == "new-worker"
        assert build.lease_token == "new-worker" and not source.active_build_id


async def test_cleanup_protects_incomplete_build_vectors(monkeypatch, milvus_transport):
    from backend.vector_store import cleanup

    settings = model(monkeypatch)
    fake_planner(monkeypatch, 2)
    calls = []
    async def embed(texts):
        if calls:
            raise RuntimeError("second chunk failed")
        calls.extend(texts)
        return [[1.0] + [0.0] * (settings.embedding_dimensions - 1)]
    monkeypatch.setattr("backend.retrieval_models.embeddings", embed)
    async with SessionLocal() as session:
        _, source = await setup_source(session)
        with pytest.raises(RuntimeError):
            await index_source(session, source)
        await cleanup(session, source.tenant_id, "source", source.id)
        assert len(next(iter(milvus_transport.collections.values()))) == 1
        from backend.retrieval_sources import retire_source
        await retire_source(session, source)
        await session.commit()
        await cleanup(session, source.tenant_id, "source", source.id)
        assert not next(iter(milvus_transport.collections.values()))
        assert await session.scalar(select(func.count()).select_from(ParseSnapshot)) == 0


async def test_scheduler_recovers_expired_worker_without_a_failed_source(monkeypatch):
    import time

    from backend.retrieval_sources import process_sources

    settings = model(monkeypatch)
    parses = fake_planner(monkeypatch, 2)
    calls = []
    async def embed(texts):
        if calls:
            raise RuntimeError("interrupt after the first checkpoint")
        calls.extend(texts)
        return [[1.0] + [0.0] * (settings.embedding_dimensions - 1)]
    monkeypatch.setattr("backend.retrieval_models.embeddings", embed)
    async with SessionLocal() as session:
        _, source = await setup_source(session)
        with pytest.raises(RuntimeError):
            await index_source(session, source)
        source.phase = "indexing"
        await session.execute(update(IndexBuild).values(status="embedding", lease_token="dead", lease_expires_at=time.time() - 1))
        await session.execute(update(BuildChunk).where(BuildChunk.status != "completed").values(
            status="processing", lease_token="dead", lease_expires_at=time.time() - 1, next_attempt_at=0))
        await session.commit()
        async def resume(texts):
            calls.extend(texts)
            return [[1.0] + [0.0] * (settings.embedding_dimensions - 1)]
        monkeypatch.setattr("backend.retrieval_models.embeddings", resume)
        assert await process_sources(session, source.tenant_id, limit=1) == 1
        assert source.phase == "ready" and len(calls) == 2 and len(parses) == 1


async def test_retry_and_rebuild_api_preserve_completed_identity(client, monkeypatch):
    from backend.knowledge_index import index_document, register
    from backend.knowledge_index_models import IndexedDocument, RetrievalUnit

    async def counts(texts):
        return [len(text) for text in texts]
    monkeypatch.setattr("backend.knowledge_index.model_counts", counts)
    response = await client.post("/api/knowledge", json=dict(title="重建保留身份测试", version=1,
        module="test", source="internal.md", license="internal",
        body="limit: 17\n\nowner: 管理员负责记录和核验所有变更。"))
    assert response.status_code == 200
    identifier = response.json()["data"]["id"]
    async with SessionLocal() as session:
        document = await session.get(KnowledgeDocument, identifier)
        source = await register(session, document)
        await index_document(session, source)
        build_id = source.active_build_id
        ids = list(await session.scalars(select(RetrievalUnit.id).order_by(RetrievalUnit.ordinal)))
    response = await client.post(f"/api/knowledge/{identifier}/reindex?mode=retry")
    assert response.status_code == 200, response.text
    async with SessionLocal() as session:
        source = await session.scalar(select(IndexedDocument).where(IndexedDocument.origin_id == identifier))
        await index_document(session, source)
        assert source.active_build_id == build_id
    response = await client.post(f"/api/knowledge/{identifier}/reindex?mode=rebuild")
    assert response.status_code == 200, response.text
    async with SessionLocal() as session:
        source = await session.scalar(select(IndexedDocument).where(IndexedDocument.origin_id == identifier))
        assert source.build_generation == 1
        await index_document(session, source)
        assert source.active_build_id != build_id
        assert list(await session.scalars(select(RetrievalUnit.id).order_by(RetrievalUnit.ordinal))) == ids


async def test_switch_to_real_mode_builds_vectors_without_reparsing(monkeypatch):
    from backend.knowledge_index import index_document, register
    from backend.knowledge_index_models import RetrievalUnit

    settings = get_settings()
    async def counts(values):
        return [len(value) for value in values]
    monkeypatch.setattr("backend.knowledge_index.model_counts", counts)
    async with SessionLocal() as session:
        document, _ = await setup_source(session)
        source = await register(session, document)
        await index_document(session, source)
        before = source.active_build_id
        ids = list(await session.scalars(select(RetrievalUnit.id)))
        monkeypatch.setattr(settings, "rag_mode", "real")
        def forbidden(*args, **kwargs):
            pytest.fail("A model-only change reparsed the saved document")
        async def embed(values):
            return [[1.0] + [0.0] * (settings.embedding_dimensions - 1) for _ in values]
        async def publish(*args):
            pass
        monkeypatch.setattr("backend.knowledge_index.parse", forbidden)
        monkeypatch.setattr("backend.knowledge_index.embeddings", embed)
        monkeypatch.setattr("backend.knowledge_search.publish", publish)
        await index_document(session, source)
        rows = list(await session.scalars(select(RetrievalUnit)))
        assert source.active_build_id != before
        assert [row.id for row in rows] == ids and all(row.vector_revision for row in rows)
