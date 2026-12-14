"""Disposable PostgreSQL acceptance: durable checkpoints, leases and private RLS.

Run migrations first. CHUNK_TEST_DATABASE_URL must name a dedicated database
starting with codex_chunk_test_. External vector/model/search I/O is simulated.
"""

import asyncio
import os
from types import SimpleNamespace
from uuid import uuid4

from sqlalchemy import func, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


async def scenario(url):
    from fastapi import HTTPException

    from backend import (  # noqa: F401 -- register transaction-local RLS restoration
        db,
        retrieval_models,
        source_chunk_builder,
        source_search,
        vector_store,
    )
    from backend.chat_models import ChatConversation
    from backend.chunk_build_models import BuildChunk, ChunkIdentity, IndexBuild, ParseSnapshot
    from backend.config import get_settings
    from backend.models import KnowledgeDocument, Tenant, TenantMembership, User
    from backend.retrieval_sources import index_source, sync_conversation, sync_knowledge
    from backend.retrieval_sources_models import RetrievalSource

    owner_engine = create_async_engine(url)
    owner_factory = async_sessionmaker(owner_engine, expire_on_commit=False)
    role, password = "codex_chunk_test_role_" + uuid4().hex[:12], uuid4().hex
    app_engine = None
    storage, calls, parsing = {}, [], []
    settings = get_settings()

    class Vectors:
        def get(self, name, ids, **kwargs):
            return [storage[key] for key in ids if key in storage]

        def upsert(self, name, data):
            storage.update({row["pk"]: row.copy() for row in data})
            return {"upsert_count": len(data)}

    async def run(operation, dimensions, **kwargs):
        return operation(Vectors(), "test")

    async def counts(values):
        return [len(value) for value in values]

    async def publish(*args):
        pass

    async def planner(source):
        parsing.append(source.id)
        nodes = [dict(id=f"node-{i}", kind="paragraph", text=f"rule: {i}", heading="A",
            location={}, parent=None, source_spans=[], relations=[]) for i in range(3)]
        return [(n["heading"], n["text"], n) for n in nodes], nodes, SimpleNamespace(
            parser_version="md:test", warnings=[], parse_status="structured")

    vector_store._run = run
    retrieval_models.token_counts = counts
    source_search.publish = publish
    source_chunk_builder.build_source_chunks = planner
    settings.rag_mode = "real"
    try:
        async with owner_factory() as session:
            tenants = [Tenant(name="Chunk A", slug="chunk-a"), Tenant(name="Chunk B", slug="chunk-b")]
            users = [User(display_name=f"Chunk user {i}", password_hash="not-a-login-hash") for i in range(3)]
            session.add_all([*tenants, *users])
            await session.flush()
            session.add_all([TenantMembership(tenant_id=tenant.id, user_id=user.id,
                role="tenant_admin", company_role_code="company_admin") for tenant, user in (
                    (tenants[0], users[0]), (tenants[0], users[1]), (tenants[1], users[2]))])
            document = KnowledgeDocument(tenant_id=tenants[0].id, title="Checkpoint", version=1,
                module="test", source="rules.md", license="internal", body="rule: checkpoint evidence")
            session.add(document)
            await session.flush()
            source = await sync_knowledge(session, document)
            source_id, tenant_id, user_id = source.id, tenants[0].id, users[0].id
            chat = ChatConversation(tenant_id=tenant_id, user_id=user_id, documents=[{
                "id": "private-chunk-test", "name": "private.txt", "text": "rule: private"}])
            session.add(chat)
            await session.flush()
            await sync_conversation(session, chat)
            private = await session.scalar(select(RetrievalSource).where(RetrievalSource.conversation_id == chat.id))
            private_id = private.id
            await session.execute(text(f"CREATE ROLE {role} LOGIN PASSWORD '{password}'"))
            await session.execute(text(f"GRANT USAGE ON SCHEMA public TO {role}"))
            await session.execute(text(f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {role}"))
            await session.commit()
        app_engine = create_async_engine(make_url(url).set(username=role, password=password))
        factory = async_sessionmaker(app_engine, expire_on_commit=False)

        def scoped(session, tenant, user):
            session.info["rls_context"] = {"app.current_tenant_id": tenant, "app.current_user_id": user,
                "app.current_company_role": "company_admin"}

        async def embed(values):
            if len(calls) == 1:
                raise RuntimeError("simulated model interruption")
            calls.extend(values)
            return [[1.0] + [0.0] * (settings.embedding_dimensions - 1)]
        retrieval_models.embeddings = embed
        async with factory() as session:
            scoped(session, tenant_id, user_id)
            source = await session.get(RetrievalSource, source_id)
            try:
                await index_source(session, source)
            except RuntimeError:
                pass
            else:
                raise AssertionError("Expected model interruption")
        async with factory() as session:
            scoped(session, tenant_id, user_id)
            assert await session.scalar(select(func.count()).select_from(BuildChunk).where(BuildChunk.status == "completed")) == 1
            partial = await session.get(RetrievalSource, source_id)
            assert partial.latest_version == partial.text_version == "1" and not partial.vector_version
            assert partial.text_build_id and not partial.active_build_id
            await session.execute(update(BuildChunk).values(next_attempt_at=0))
            await session.commit()
            async def resume(values):
                async with factory() as other:
                    scoped(other, tenant_id, user_id)
                    duplicate = await other.get(RetrievalSource, source_id)
                    try:
                        await index_source(other, duplicate)
                    except HTTPException as exc:
                        assert exc.detail["code"] == "INDEX_BUILD_BUSY"
                    else:
                        raise AssertionError("Concurrent worker acquired a live lease")
                calls.extend(values)
                return [[1.0] + [0.0] * (settings.embedding_dimensions - 1)]
            retrieval_models.embeddings = resume
            source = await session.get(RetrievalSource, source_id)
            await index_source(session, source)
            assert source.active_build_id and source.phase == "ready"
            assert source.latest_version == source.text_version == source.vector_version == "1"
            assert len(calls) == 3 and len(parsing) == 1 and len(storage) == 3
        async def direct(values):
            return [[1.0] + [0.0] * (settings.embedding_dimensions - 1)]
        retrieval_models.embeddings = direct
        async with factory() as session:
            scoped(session, tenant_id, user_id)
            private = await session.get(RetrievalSource, private_id)
            await index_source(session, private)
        async with factory() as session:
            scoped(session, tenant_id, users[1].id)
            for cls in (IndexBuild, ParseSnapshot):
                assert await session.scalar(select(func.count()).select_from(cls).where(cls.source_id == private_id)) == 0
            assert await session.scalar(select(func.count()).select_from(ChunkIdentity).where(
                ChunkIdentity.source_id == "private-chunk-test")) == 0
            assert await session.scalar(select(func.count()).select_from(BuildChunk)) == 3
        async with factory() as session:
            scoped(session, tenants[1].id, users[2].id)
            for cls in (IndexBuild, ParseSnapshot, ChunkIdentity, BuildChunk):
                assert await session.scalar(select(func.count()).select_from(cls)) == 0
        print("PostgreSQL text/vector version split, checkpoint resume, duplicate lease and private/tenant RLS: passed")
    finally:
        if app_engine:
            await app_engine.dispose()
        async with owner_engine.begin() as connection:
            await connection.execute(text(f"DROP OWNED BY {role}"))
            await connection.execute(text(f"DROP ROLE IF EXISTS {role}"))
        await owner_engine.dispose()


if __name__ == "__main__":
    url = os.environ.get("CHUNK_TEST_DATABASE_URL", "")
    if not url or not (make_url(url).database or "").startswith("codex_chunk_test_"):
        raise SystemExit("CHUNK_TEST_DATABASE_URL must name a disposable codex_chunk_test_ database")
    os.environ["DATABASE_URL"] = url
    os.environ["SAAS_ENV_FILE"] = "/nonexistent/chunk-test.env"
    os.environ["RETRIEVAL_MODEL_PROFILE"] = ""
    asyncio.run(scenario(url))
