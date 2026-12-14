"""Project indexes contain business prose and change only with semantic input."""
import time

from sqlalchemy import select

from backend.config import get_settings
from backend.db import SessionLocal
from backend.knowledge import index_identity
from backend.models import Project, ProjectDocument
from backend.project_data import SEMANTIC_VERSION
from backend.retrieval_sources import current, index_source, process_sources, register, sync_project
from backend.retrieval_sources_models import RetrievalChunk, RetrievalSource
from backend.tests.test_api import project, project_body


async def test_live_field_edits_do_not_reindex_but_business_changes_do(client, monkeypatch):
    # Keep model identity fixed while exercising the real-mode registration hook;
    # changing the embedding deployment itself must still trigger a rebuild.
    monkeypatch.setattr("backend.retrieval_sources.index_identity", lambda: "test-model-identity")
    p = await project(client)
    original = project_body()
    async with SessionLocal() as session:
        row = await session.get(Project, p["id"])
        material = await session.scalar(select(ProjectDocument).where(ProjectDocument.project_id == row.id))
        material.content = {**material.content, "notes": "上线前至少试运行 3 天，不含法定假日。",
            "unclassified": "UNCLASSIFIED-SECRET"}
        source = await sync_project(session, row)
        await index_source(session, source)
        identifier, generation, fingerprint = source.id, source.generation, source.digest
        chunk_ids = list(await session.scalars(select(RetrievalChunk.id).where(RetrievalChunk.source_id == source.id)))
        assert source.body.count(original["requirements_text"]) == 1
        assert "试运行 3 天，不含法定假日" in source.body
        assert original["migration_scope"] in source.body
        assert original["acceptance_criteria"] in source.body
        for value in (original["contact_email"], original["customer_contact"], original["target_go_live_date"], "UNCLASSIFIED-SECRET"):
            assert value not in source.body
        await session.commit()
    # Exercise the actual edit hook in real-RAG mode: no inference is needed.
    monkeypatch.setattr(get_settings(), "rag_mode", "real")
    response = await client.patch(f"/api/projects/{p['id']}", json={**original,
        "expected_version": p["version"], "target_go_live_date": "2027-03-01",
        "customer_contact": "新联系人", "contact_email": "new@example.invalid",
        "employee_count": 120, "departments": ["新部门"], "notes": "上线前至少试运行 3 天，不含法定假日。"})
    assert response.status_code == 200, response.text
    monkeypatch.setattr(get_settings(), "rag_mode", "mock")
    async with SessionLocal() as session:
        source = await session.get(RetrievalSource, identifier)
        assert (source.generation, source.digest, source.phase) == (generation, fingerprint, "ready")
        assert await current(session, source)
        assert await process_sources(session, source.tenant_id) == 0
        assert list(await session.scalars(select(RetrievalChunk.id).where(RetrievalChunk.source_id == identifier))) == chunk_ids
        row = await session.get(Project, p["id"])
        row.requirements_text += " 接口每分钟最多 60 次，不允许跳过校验。"
        await sync_project(session, row)
        assert source.generation == generation + 1 and source.phase == "pending"
        assert await process_sources(session, source.tenant_id) == 1
        assert source.phase == "ready" and "最多 60 次，不允许跳过校验" in source.body


async def test_worker_replaces_legacy_project_index_once_and_removes_old_chunks(client):
    p = await project(client)
    async with SessionLocal() as session:
        row = await session.get(Project, p["id"])
        old_body = row.requirements_text + '\n{"contact_email":"LEGACY-EMAIL-CANARY","target_go_live_date":"2000-01-01"}'
        source = await register(session, tenant_id=row.tenant_id, kind="project", origin_id=row.id,
            project_id=row.id, title=row.name + " · 需求与实施材料", body=old_body)
        source.phase, source.index_identity, source.indexed_generation = "ready", index_identity(), source.generation
        session.add(RetrievalChunk(id="legacy-project-chunk", tenant_id=row.tenant_id, source_id=source.id,
            generation=source.generation, ordinal=0, citation_id=row.id + ":0", body=old_body, lexemes="legacy"))
        await session.flush()
        assert not await current(session, source)  # Old policy is never served.
        assert await process_sources(session, row.tenant_id) == 1
        assert source.phase == "ready" and source.version == SEMANTIC_VERSION
        assert source.generation == source.indexed_generation == 2
        assert await current(session, source)
        chunks = list(await session.scalars(select(RetrievalChunk).where(RetrievalChunk.source_id == source.id)))
        assert chunks and all("LEGACY-EMAIL-CANARY" not in chunk.body for chunk in chunks)
        assert await session.get(RetrievalChunk, "legacy-project-chunk") is None
        assert await process_sources(session, row.tenant_id) == 0
        assert source.generation == 2


async def test_failed_legacy_source_is_upgraded_without_an_explicit_backfill(client):
    p = await project(client)
    async with SessionLocal() as session:
        row = await session.get(Project, p["id"])
        source = await register(session, tenant_id=row.tenant_id, kind="project", origin_id=row.id,
            project_id=row.id, title="旧来源", body="LEGACY-PRIVATE-CONTACT")
        source.phase, source.attempts = "failed", 3
        source.next_attempt = time.time() + 3600
        assert await process_sources(session, row.tenant_id) == 1
        assert source.phase == "ready" and source.version == SEMANTIC_VERSION
        assert "LEGACY-PRIVATE-CONTACT" not in source.body
        assert await current(session, source)
