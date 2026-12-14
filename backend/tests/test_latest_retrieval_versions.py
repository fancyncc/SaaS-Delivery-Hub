"""Both branches use PostgreSQL's latest version, including partial readiness."""

import time

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from backend import knowledge_retrieval as pipeline
from backend.config import get_settings
from backend.db import SessionLocal
from backend.knowledge_index import index_document, register
from backend.knowledge_index_models import IndexedDocument, RetrievalUnit
from backend.models import KnowledgeDocument, Tenant
from backend.retrieval_versions import assert_evidence_current, text_current, vectors_current


def models(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "rag_mode", "real")
    monkeypatch.setattr(settings, "retrieval_model_profile", "")
    monkeypatch.setattr(settings, "retrieval_text_wait_seconds", 0)
    async def counts(values):
        return [len(value) for value in values]
    async def embed(values):
        return [[1.0] + [0.0] * (settings.embedding_dimensions - 1) for _ in values]
    async def publish(*args):
        pass
    monkeypatch.setattr("backend.knowledge_index.model_counts", counts)
    monkeypatch.setattr("backend.knowledge_index.embeddings", embed)
    monkeypatch.setattr("backend.knowledge_search.publish", publish)
    monkeypatch.setattr(pipeline, "token_counts", counts)
    return settings


async def document(session, title="Token Policy", version=1, body="Token 有效期为 15 分钟。"):
    tenant = await session.scalar(select(Tenant).where(Tenant.slug == "legacy-demo"))
    doc = KnowledgeDocument(tenant_id=tenant.id, title=title, version=version, body=body,
        module="test", source="policy.md", license="internal")
    session.add(doc)
    await session.flush()
    return doc, await register(session, doc)


async def forbidden(*args, **kwargs):
    pytest.fail("A stale/unready vector branch reached a model or vector search")


async def test_latest_text_remains_retrievable_after_embedding_failure(monkeypatch):
    models(monkeypatch)
    async with SessionLocal() as session:
        old, old_source = await document(session, version=2, body="Token 有效期为 30 分钟。")
        await index_document(session, old_source)
        old_build = old_source.active_build_id
        latest, source = await document(session, version=3, body="Token 有效期为 60 分钟。")
        async def failure(values):
            raise RuntimeError("embedding unavailable")
        monkeypatch.setattr("backend.knowledge_index.embeddings", failure)
        with pytest.raises(RuntimeError):
            await index_document(session, source)
        await session.refresh(latest)
        await session.refresh(old_source)
        assert source.latest_version == source.text_version == "3"
        assert not source.vector_version and source.text_build_id != old_build
        assert text_current(source) and not vectors_current(source)
        assert pipeline.governed_document(source, latest)
        rows = list(await session.scalars(select(RetrievalUnit).where(RetrievalUnit.document_id == source.id)))
        assert rows and all(not row.vector_revision for row in rows)
        async def lexical(tenant, ids, query, **kwargs):
            assert ids == [source.id]
            assert kwargs["build_ids"] == {source.id: source.text_build_id}
            return [(rows[0].id, 2.0)]
        monkeypatch.setattr("backend.knowledge_search.search", lexical)
        monkeypatch.setattr(pipeline, "embeddings", forbidden)
        monkeypatch.setattr("backend.vector_store.search", forbidden)
        hits, routes = await pipeline.recall(session, latest.tenant_id, "Token 的有效时间", {source.id: (source, latest)})
        assert hits and all(h["version"] == 3 and "60" in h["text"] for h in hits)
        assert routes["vector"] == 0 and routes["bm25"] == 1
        assert old_source.latest_version == "3"  # SQL upload authority updates the whole lineage.


@pytest.mark.parametrize("text_version,vector_version", [("2", "2"), ("2", "1"), ("1", "2")])
async def test_equal_or_different_stale_branches_never_establish_freshness(monkeypatch, text_version, vector_version):
    models(monkeypatch)
    async with SessionLocal() as session:
        doc, source = await document(session, version=3)
        await index_document(session, source)
        source.text_version, source.vector_version = text_version, vector_version
        await session.commit()
        monkeypatch.setattr("backend.knowledge_search.search", forbidden)
        monkeypatch.setattr(pipeline, "embeddings", forbidden)
        hits, routes = await pipeline.recall(session, doc.tenant_id, "Token 有效时间", {source.id: (source, doc)})
        assert hits == [] and routes == {"bm25": 0, "vector": 0}


async def test_mixed_sources_filter_each_documents_own_publication(monkeypatch):
    settings = models(monkeypatch)
    async with SessionLocal() as session:
        complete_doc, complete = await document(session, title="Complete", version=7, body="授权规则：有效期 70 分钟。")
        await index_document(session, complete)
        latest_doc, latest = await document(session, title="Pending vectors", version=3, body="授权规则：有效期 60 分钟。")
        async def failure(values):
            raise RuntimeError("embedding unavailable")
        monkeypatch.setattr("backend.knowledge_index.embeddings", failure)
        with pytest.raises(RuntimeError):
            await index_document(session, latest)
        await session.refresh(complete)
        await session.refresh(complete_doc)
        await session.refresh(latest_doc)
        rows = list(await session.scalars(select(RetrievalUnit)))
        complete_rows = [row for row in rows if row.document_id == complete.id]
        async def lexical(tenant, ids, query, **kwargs):
            assert kwargs["build_ids"] == {complete.id: complete.text_build_id, latest.id: latest.text_build_id}
            return [(row.id, 1.0) for row in rows]
        async def query_embedding(values, **kwargs):
            return [[1.0] + [0.0] * (settings.embedding_dimensions - 1)]
        checked = []
        async def vectors(namespace, references, vector, **kwargs):
            assert {identifier for _, identifier, _ in references} == {row.id for row in complete_rows}
            checked.append(True)
            return [(row.id, 1.0) for row in complete_rows]
        monkeypatch.setattr("backend.knowledge_search.search", lexical)
        monkeypatch.setattr(pipeline, "embeddings", query_embedding)
        monkeypatch.setattr("backend.vector_store.search", vectors)
        hits, _ = await pipeline.recall(session, complete_doc.tenant_id, "授权规则有效时间", {
            complete.id: (complete, complete_doc), latest.id: (latest, latest_doc)})
        assert checked and {hit["version"] for hit in hits} == {3, 7}


async def test_new_upload_between_retrieval_and_generation_rejects_old_evidence(monkeypatch):
    models(monkeypatch)
    async with SessionLocal() as session:
        doc, source = await document(session, version=3)
        await index_document(session, source)
        evidence = [{"kind": "customer_document", "document_id": doc.id, "version": 3,
                     "build_id": source.text_build_id}]
        await assert_evidence_current(session, evidence)
        await document(session, version=4, body="Token 有效期已变更为 90 分钟。")
        await session.commit()
        with pytest.raises(HTTPException) as failure:
            await assert_evidence_current(session, evidence)
        assert failure.value.detail["code"] == "EVIDENCE_VERSION_CHANGED"
        assert source.latest_version == "4" and not text_current(source)


async def test_latest_text_unready_wait_is_bounded_and_calls_no_models(monkeypatch):
    settings = models(monkeypatch)
    monkeypatch.setattr(settings, "retrieval_indexing_enabled", True)
    monkeypatch.setattr(settings, "retrieval_text_wait_seconds", 0.05)
    monkeypatch.setattr(pipeline, "embeddings", forbidden)
    async with SessionLocal() as session:
        doc, _ = await document(session, version=3)
        await session.commit()
        started = time.monotonic()
        result = await pipeline.run(session, doc.tenant_id, "Token 有效时间", [], 600, {"relevance_mode": "rules"})
        assert time.monotonic() - started < 1
        assert result["status"] == "index_unavailable" and result["unavailable_reason"] == "index_pending"
        assert result["chunks"] == []


async def test_upload_api_persists_latest_before_parsing(client):
    raw = b"Token expiry: 60 minutes."
    response = await client.post("/api/knowledge/files", data={"title": "最新版本状态测试", "version": "3",
        "module": "test", "license": "internal"}, files={"file": ("policy.md", raw, "text/markdown")})
    assert response.status_code == 200, response.text
    async with SessionLocal() as session:
        source = await session.scalar(select(IndexedDocument).where(IndexedDocument.origin_id == response.json()["data"]["id"]))
        assert source.latest_version == "3" and source.text_version == source.vector_version == ""


async def test_unified_source_uses_latest_bm25_when_vectors_fail(monkeypatch):
    from types import SimpleNamespace

    from backend.retrieval_sources import index_source, retrieve, sync_knowledge
    from backend.retrieval_sources_models import RetrievalChunk

    models(monkeypatch)
    async def counts(values):
        return [len(value) for value in values]
    async def publish(*args):
        pass
    async def failure(values):
        raise RuntimeError("embedding unavailable")
    async def rank(query, hits, **kwargs):
        return hits
    monkeypatch.setattr("backend.retrieval_models.token_counts", counts)
    monkeypatch.setattr("backend.retrieval_models.embeddings", failure)
    monkeypatch.setattr("backend.source_search.publish", publish)
    monkeypatch.setattr("backend.retrieval_models.rank", rank)
    async with SessionLocal() as session:
        doc, _ = await document(session, version=3, body="Token 有效期为 60 分钟。")
        source = await sync_knowledge(session, doc)
        with pytest.raises(RuntimeError):
            await index_source(session, source)
        await session.refresh(doc)
        rows = list(await session.scalars(select(RetrievalChunk)))
        async def lexical(tenant, ids, query, **kwargs):
            assert kwargs["build_ids"] == {source.id: source.text_build_id}
            return [row.id for row in rows]
        monkeypatch.setattr("backend.source_search.search", lexical)
        monkeypatch.setattr("backend.retrieval_models.embeddings", forbidden)
        class PostgreSQLTransport:
            bind = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))
            def __getattr__(self, name):
                return getattr(session, name)
        hits = await retrieve(PostgreSQLTransport(), doc.tenant_id, "Token有效时间", knowledge_only=True)
        assert hits and all("60" in hit["text"] and hit["version"] == "3" for hit in hits)
        assert source.text_version == source.latest_version == "3" and not source.vector_version
