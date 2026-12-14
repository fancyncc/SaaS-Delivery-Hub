"""Index retirement removes copies transactionally and tolerates search failures."""

import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import func, select, text

from backend.chat_models import ChatConversation
from backend.cleanup import drain_cleanup, purge_expired_projects
from backend.config import get_settings
from backend.db import SessionLocal
from backend.knowledge_index import index_document, process, register
from backend.knowledge_index_models import DocumentNode, IndexedDocument, RetrievalUnit
from backend.knowledge_models import KnowledgePiece
from backend.models import CleanupOutbox, KnowledgeDocument, Project, Tenant, User
from backend.retrieval_sources import (
    index_source,
    process_sources,
    retire_source,
    sync_conversation,
)
from backend.retrieval_sources import (
    register as register_source,
)
from backend.retrieval_sources_models import RetrievalChunk, RetrievalSource
from backend.tests.test_api import project
from scripts.reconcile_retrieval_indexes import reconcile


@pytest.fixture
def search_service(monkeypatch):
    entries, requests = {}, []
    failure = {}

    def handler(request):
        payload = json.loads(request.content) if request.content and "_bulk" not in request.url.path else None
        requests.append((request.url.path, payload))
        if request.method == "PUT":
            return httpx.Response(200, json={})
        if request.url.path.endswith("/_delete_by_query"):
            if failure:
                return httpx.Response(200, json=dict(failure))
            query = payload["query"]
            def matches(value, clause):
                if "term" in clause:
                    return all(value.get(field) == expected for field, expected in clause["term"].items())
                if "terms" in clause:
                    return all(value.get(field) in expected for field, expected in clause["terms"].items())
                if "exists" in clause:
                    return clause["exists"]["field"] in value
                if "range" in clause:
                    return all(value.get(field, -1) > bounds["gt"] for field, bounds in clause["range"].items())
                if "bool" in clause:
                    boolean = clause["bool"]
                    return (all(matches(value, item) for item in boolean.get("filter", []))
                        and not any(matches(value, item) for item in boolean.get("must_not", []))
                        and (not boolean.get("should") or sum(matches(value, item) for item in boolean["should"]) >= boolean.get("minimum_should_match", 1)))
                raise AssertionError(f"Unsupported cleanup query: {clause}")
            for key, value in list(entries.items()):
                if matches(value, query):
                    del entries[key]
            return httpx.Response(200, json={"failures": [], "version_conflicts": 0, "timed_out": False})
        if request.url.path == "/_bulk":
            lines = request.content.decode().splitlines()
            acknowledgements = []
            for offset in range(0, len(lines), 2):
                identifier = json.loads(lines[offset])["index"]["_id"]
                entries[identifier] = json.loads(lines[offset + 1])
                acknowledgements.append({"index": {"_id": identifier, "status": 201}})
            return httpx.Response(200, json={"errors": False, "items": acknowledgements})
        raise AssertionError(request.url)

    @asynccontextmanager
    async def client():
        async with httpx.AsyncClient(base_url="http://search.test", transport=httpx.MockTransport(handler)) as http:
            yield http

    for module in ("lexical_index", "knowledge_search", "source_search"):
        monkeypatch.setattr(f"backend.{module}.client", client)
    monkeypatch.setattr(get_settings(), "opensearch_url", "http://search.test")
    return SimpleNamespace(entries=entries, requests=requests, failure=failure)


async def document(session, monkeypatch, *, active=True):
    async def counts(texts):
        return [len(text) for text in texts]

    monkeypatch.setattr("backend.knowledge_index.model_counts", counts)
    tenant = await session.scalar(select(Tenant).where(Tenant.slug == "legacy-demo"))
    item = KnowledgeDocument(tenant_id=tenant.id, title="生命周期资料", version=1, module="test",
                             source="notes.md", license="internal", body="保留的业务原件。", index_status="indexed_pending")
    session.add(item)
    await session.flush()
    source = await register(session, item)
    await index_document(session, source)
    item.active = active
    return item, source


async def historical_source(session, **values):
    """Simulate rows written before mandatory private ownership was introduced."""
    from backend.retrieval_sources import digest
    source = RetrievalSource(**values, digest=digest(values["title"], values["body"]))
    session.add(source)
    await session.flush()
    return source


async def test_publication_preserves_previous_build_until_sql_cleanup(search_service):
    from backend.knowledge_search import publish

    source = SimpleNamespace(id="doc", tenant_id="tenant")
    search_service.entries.update({"old": {"document_id": "doc", "lexemes": "old secret"},
                                   "unrelated": {"document_id": "other", "lexemes": "keep"}})
    await publish(source, [SimpleNamespace(id="new", lexemes="new policy", location={"build_id": "candidate"})])
    assert set(search_service.entries) == {"old", "candidate:new", "unrelated"}
    await publish(source, [])
    assert set(search_service.entries) == {"old", "candidate:new", "unrelated"}


@pytest.mark.parametrize("failure", [{"failures": [{}]}, {"timed_out": True}, {"version_conflicts": 1}])
async def test_partial_search_cleanup_retains_retryable_tombstone(search_service, failure):
    from backend.cleanup import enqueue_index_cleanup

    search_service.failure.update(failure)
    search_service.entries.update({"old": {"document_id": "doc"}, "other": {"document_id": "other"}})
    async with SessionLocal() as session:
        tenant = await session.scalar(select(Tenant).where(Tenant.slug == "legacy-demo"))
        enqueue_index_cleanup(session, tenant.id, index_ids=["doc"])
        await session.commit()
        jobs = list(await session.scalars(select(CleanupOutbox).where(CleanupOutbox.status == "pending")))
        assert await drain_cleanup(session, tenant.id) == len(jobs)
        job = await session.scalar(select(CleanupOutbox).where(CleanupOutbox.status == "pending"))
        assert job.status == "pending" and job.attempts == 1 and job.next_attempt > 0
        assert set(search_service.entries) == {"old", "other"}
        search_service.failure.clear()
        job.next_attempt = 0
        await session.commit()
        assert await drain_cleanup(session, tenant.id) == 1
        assert job.status == "done" and set(search_service.entries) == {"other"}
    assert not any(path == "/_bulk" for path, _ in search_service.requests)


async def test_deactivate_removes_all_derived_data_but_keeps_original(client, monkeypatch, search_service):
    async with SessionLocal() as session:
        item, source = await document(session, monkeypatch)
        source_id, document_id, raw = source.id, item.id, source.raw
        legacy = await register_source(session, tenant_id=item.tenant_id, kind="knowledge", origin_id=item.id,
                                       title=item.title, body="legacy copy")
        session.add(KnowledgePiece(tenant_id=item.tenant_id, document_id=item.id, ordinal=0,
                                  body="legacy copy", lexemes="legacy", index_version="old"))
        session.add(RetrievalChunk(tenant_id=item.tenant_id, source_id=legacy.id, generation=1, ordinal=0,
                                  citation_id="legacy", body="legacy copy", lexemes="legacy"))
        search_service.entries.update({"unit": {"document_id": source_id}, "piece": {"document_id": document_id},
                                       "source": {"source_id": legacy.id, "generation": 1},
                                       "other": {"document_id": "another-tenant-document"}})
        await session.commit()
    response = await client.post(f"/api/knowledge/{document_id}/deactivate")
    assert response.status_code == 200, response.text
    async with SessionLocal() as session:
        item = await session.get(KnowledgeDocument, document_id)
        source = await session.get(IndexedDocument, source_id)
        assert not item.active and item.body == "保留的业务原件。"
        assert source.phase == "inactive" and source.raw == raw
        for model in (RetrievalUnit, DocumentNode, KnowledgePiece, RetrievalChunk):
            assert await session.scalar(select(func.count()).select_from(model)) == 0
        legacy = await session.get(RetrievalSource, legacy.id)
        assert legacy.body == legacy.title == "" and legacy.phase == "inactive"
        jobs = list(await session.scalars(select(CleanupOutbox).where(CleanupOutbox.status == "pending")))
        assert any(job.payload.get("index_ids") == [source_id] for job in jobs)
        assert await drain_cleanup(session, item.tenant_id) == len(jobs)
    assert set(search_service.entries) == {"other"}


async def test_attachment_removal_scrubs_copy_before_search_recovers(monkeypatch, search_service):
    async with SessionLocal() as session:
        tenant = await session.scalar(select(Tenant).where(Tenant.slug == "legacy-demo"))
        user = await session.scalar(select(User).where(User.email == "company-admin@example.com"))
        attachment = {"id": "attachment", "name": "private.txt", "text": "private canary"}
        conversation = ChatConversation(tenant_id=tenant.id, user_id=user.id, documents=[attachment])
        session.add(conversation)
        await session.flush()
        await sync_conversation(session, conversation)
        source = await session.scalar(select(RetrievalSource).where(RetrievalSource.origin_id == attachment["id"]))
        await index_source(session, source)
        source_id, generation = source.id, source.generation
        search_service.entries["old"] = {"source_id": source.id, "generation": generation}
        conversation.documents = []
        await sync_conversation(session, conversation)
        assert source.body == source.title == "" and source.phase == "inactive"
        assert await session.scalar(select(func.count()).select_from(RetrievalChunk)) == 0
        await session.commit()
        search_service.failure["timed_out"] = True
        jobs = list(await session.scalars(select(CleanupOutbox).where(CleanupOutbox.status == "pending")))
        assert await drain_cleanup(session, tenant.id) == len(jobs)
        job = await session.scalar(select(CleanupOutbox).where(CleanupOutbox.status == "pending"))
        assert job.status == "pending" and job.attempts == 1
        # Re-uploading the same attachment ID must survive a delayed old cleanup.
        source = await register_source(session, tenant_id=tenant.id, kind="conversation", origin_id=attachment["id"],
                                       title="private.txt", body="replacement", owner_id=user.id, conversation_id=conversation.id)
        assert source.id == source_id and source.generation > generation
        search_service.entries["replacement"] = {"source_id": source.id, "generation": source.generation}
        job.next_attempt = 0
        await session.commit()
        search_service.failure.clear()
        assert await drain_cleanup(session, tenant.id) == 1
    assert set(search_service.entries) == {"replacement"}


async def test_retirement_and_cleanup_job_roll_back_together(search_service):
    async with SessionLocal() as session:
        tenant = await session.scalar(select(Tenant).where(Tenant.slug == "legacy-demo"))
        source = await historical_source(session, tenant_id=tenant.id, kind="conversation", origin_id="rollback",
                                       title="private.txt", body="original")
        await session.commit()
        await retire_source(session, source)
        await session.rollback()
        await session.refresh(source)
        assert source.active and source.body == "original"
        assert await session.scalar(select(func.count()).select_from(CleanupOutbox)) == 0


async def test_offline_retirement_keeps_search_job_until_configuration_returns(monkeypatch, search_service):
    async with SessionLocal() as session:
        tenant = await session.scalar(select(Tenant).where(Tenant.slug == "legacy-demo"))
        source = await historical_source(session, tenant_id=tenant.id, kind="conversation", origin_id="offline-delete",
                                       title="private.txt", body="old real copy")
        source.index_identity = "real:previous-model"
        source.phase = "ready"
        search_service.entries["old-real"] = {"source_id": source.id, "generation": source.generation}
        monkeypatch.setattr(get_settings(), "opensearch_url", "")
        await retire_source(session, source)
        await session.commit()
        assert await drain_cleanup(session, tenant.id) == 1
        job = await session.scalar(select(CleanupOutbox))
        assert job.status == "pending" and source.body == ""
        monkeypatch.setattr(get_settings(), "opensearch_url", "http://search.test")
        job.next_attempt = 0
        await session.commit()
        assert await drain_cleanup(session, tenant.id) == 1 and job.status == "done"
    assert not search_service.entries


@pytest.mark.parametrize("mode", ["mock", "real"])
@pytest.mark.parametrize("target", ["attachment", "conversation"])
async def test_chat_deletion_scrubs_preexisting_real_index_in_every_mode(client, monkeypatch, search_service, mode, target):
    async with SessionLocal() as session:
        tenant = await session.scalar(select(Tenant).where(Tenant.slug == "legacy-demo"))
        user = await session.scalar(select(User).where(User.email == "company-admin@example.com"))
        attachment = {"id": str(uuid4()), "name": "private.txt", "text": "private copy"}
        conversation = ChatConversation(tenant_id=tenant.id, user_id=user.id, documents=[attachment])
        session.add(conversation)
        await session.flush()
        await sync_conversation(session, conversation)
        source = await session.scalar(select(RetrievalSource).where(RetrievalSource.origin_id == attachment["id"]))
        await index_source(session, source)
        source_id, conversation_id, version = source.id, conversation.id, conversation.version
        await session.commit()
    monkeypatch.setattr(get_settings(), "rag_mode", mode)
    path = f"/api/chat/conversations/{conversation_id}"
    if target == "attachment":
        path += f"/documents/{attachment['id']}?expected_version={version}"
    response = await client.delete(path)
    assert response.status_code == 200, response.text
    async with SessionLocal() as session:
        source = await session.get(RetrievalSource, source_id)
        assert source.phase == "inactive" and source.body == source.title == ""
        assert await session.scalar(select(func.count()).select_from(RetrievalChunk)) == 0
        jobs = list(await session.scalars(select(CleanupOutbox)))
        retirements = [job for job in jobs if job.payload.get("source_ids") == [source_id]]
        assert len(retirements) == 1
        assert all(job.tenant_id == source.tenant_id for job in jobs)
    assert not search_service.requests


@pytest.mark.parametrize("phase", ["inactive", "failed"])
async def test_worker_scrubs_historical_inactive_documents_and_sources(monkeypatch, search_service, phase):
    async with SessionLocal() as session:
        item, source = await document(session, monkeypatch, active=False)
        legacy = await historical_source(session, tenant_id=item.tenant_id, kind="conversation", origin_id="legacy",
                                       title="old-private.txt", body="legacy secret")
        legacy.active, legacy.phase, legacy.attempts, legacy.next_attempt = False, phase, 3, float("inf")
        await process(session, item.tenant_id)
        await process_sources(session, item.tenant_id)
        assert source.phase == "inactive" and not list(await session.scalars(select(RetrievalUnit)))
        assert legacy.body == legacy.title == "" and legacy.attempts == 0


async def test_reconciliation_preview_is_read_only_and_repair_uses_existing_units(monkeypatch, search_service):
    async with SessionLocal() as session:
        item, source = await document(session, monkeypatch)
        tenant_id, source_id, raw = item.tenant_id, source.id, source.raw
        units = list(await session.scalars(select(RetrievalUnit)))
        from backend.build_search import physical_id
        source_ids = {physical_id(unit.location.get("build_id", ""), unit.id) for unit in units}
        search_service.entries["obsolete"] = {"document_id": source_id, "tenant_id": tenant_id}
        await session.commit()
    preview = await reconcile(tenant_id, batch_size=1)
    assert preview["ready_documents"] == 1 and not preview["apply"]
    assert not search_service.requests and "obsolete" in search_service.entries

    async def no_models(*args, **kwargs):
        raise AssertionError("Reconciliation must reuse SQL units without a model call")

    monkeypatch.setattr("backend.knowledge_index.embeddings", no_models)
    monkeypatch.setattr("backend.knowledge_index.model_counts", no_models)
    applied = await reconcile(tenant_id, apply=True, batch_size=1)
    assert applied["ready_documents"] == 1 and applied["apply"]
    assert set(search_service.entries) == source_ids
    async with SessionLocal() as session:
        assert (await session.get(IndexedDocument, source_id)).raw == raw


async def test_cleanup_worker_honors_tenant_scope_with_indexing_disabled(monkeypatch, search_service):
    from backend.worker import index_knowledge

    monkeypatch.setattr(get_settings(), "retrieval_indexing_enabled", False)
    async with SessionLocal() as session:
        tenant = await session.scalar(select(Tenant).where(Tenant.slug == "legacy-demo"))
        other = Tenant(name="Other", slug="other-cleanup")
        session.add(other)
        await session.flush()
        from backend.cleanup import enqueue_index_cleanup

        enqueue_index_cleanup(session, tenant.id, index_ids=["allowed"])
        enqueue_index_cleanup(session, other.id, index_ids=["other"])
        await session.commit()
        search_service.entries.update({"allowed": {"document_id": "allowed"}, "other": {"document_id": "other"}})
        tenant_id, other_id = tenant.id, other.id
    await index_knowledge(tenant_id)
    async with SessionLocal() as session:
        remaining = list(await session.scalars(select(CleanupOutbox).where(CleanupOutbox.status == "pending")))
        assert len(remaining) == 1 and remaining[0].tenant_id == other_id
    assert set(search_service.entries) == {"other"}


async def test_project_purge_still_discovers_unmodeled_legacy_descendants(client):
    owner = await project(client)
    async with SessionLocal() as session:
        await session.execute(text("PRAGMA foreign_keys=ON"))
        await session.execute(text("CREATE TABLE legacy_cleanup_parent (id TEXT PRIMARY KEY, project_id TEXT REFERENCES implementation_projects(id))"))
        await session.execute(text("CREATE TABLE legacy_cleanup_child (id TEXT PRIMARY KEY, parent_id TEXT REFERENCES legacy_cleanup_parent(id))"))
        try:
            item = await session.get(Project, owner["id"])
            item.deleted_at = datetime.now(UTC) - timedelta(days=31)
            await session.execute(text("INSERT INTO legacy_cleanup_parent VALUES ('parent', :project)"), {"project": item.id})
            await session.execute(text("INSERT INTO legacy_cleanup_child VALUES ('child', 'parent')"))
            await session.commit()
            assert await purge_expired_projects(session, item.tenant_id) == 1
            assert await session.scalar(text("SELECT count(*) FROM legacy_cleanup_child")) == 0
            assert await session.scalar(text("SELECT count(*) FROM legacy_cleanup_parent")) == 0
        finally:
            await session.rollback()
            await session.execute(text("DROP TABLE legacy_cleanup_child"))
            await session.execute(text("DROP TABLE legacy_cleanup_parent"))
            await session.execute(text("PRAGMA foreign_keys=OFF"))
            await session.commit()
