"""Disposable PostgreSQL + Milvus + OpenSearch policy acceptance. No real models."""
import asyncio
import os
import subprocess
import sys
from uuid import uuid4

from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.config import get_settings


async def scenario(url):
    from backend import knowledge_index, knowledge_retrieval
    from backend.chat_history import embedding_identity, semantic_turns
    from backend.chat_models import ChatConversation, ChatMessage
    from backend.cleanup import drain_cleanup, enqueue_index_cleanup
    from backend.knowledge_index_models import IndexedDocument, RetrievalUnit
    from backend.knowledge_search import index, publish
    from backend.lexical_index import client
    from backend.models import KnowledgeDocument, Tenant, TenantMembership, User
    from backend.retrieval_source_policy import (
        HISTORY,
        POLICY_VERSION,
        SourceScope,
        fingerprint,
        receipt,
    )
    from backend.retrieval_sources_models import RetrievalChunk, RetrievalSource
    from backend.vector_store import publish as publish_vectors

    owner = create_async_engine(url)
    factory = async_sessionmaker(owner, expire_on_commit=False)
    role = "policy_test_" + uuid4().hex[:10]
    app = None
    async def counts(texts):
        assert all("CANARY" not in value for value in texts)
        return [max(1, len(value) // 4) for value in texts]
    knowledge_index.model_counts = counts
    try:
        async with owner.begin() as connection:
            await connection.execute(text(f"CREATE ROLE {role} LOGIN PASSWORD 'disposable-policy-role-only'"))
            await connection.execute(text(f"GRANT USAGE ON SCHEMA public TO {role}"))
            await connection.execute(text(f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {role}"))
        async with factory() as session:
            tenants = [Tenant(name="Policy A", slug="policy-a"), Tenant(name="Policy B", slug="policy-b")]
            users = [User(display_name="Policy user A", password_hash="not-a-login-hash"),
                User(display_name="Policy user B", password_hash="not-a-login-hash")]
            session.add_all([*tenants, *users])
            await session.flush()
            session.add_all([TenantMembership(tenant_id=t.id, user_id=u.id, role="tenant_admin", company_role_code="company_admin")
                for t, u in zip(tenants, users, strict=True)])
            documents, sources, units = [], [], []
            for i, tenant in enumerate(tenants):
                document = KnowledgeDocument(tenant_id=tenant.id, title="限额资料", version=1, module="test",
                    source="fixture.md", license="internal", body=f"限额为 {30 + i} 分钟，管理员除外。 api_key=CANARY-KEY")
                session.add(document)
                await session.flush()
                source = await knowledge_index.register(session, document)
                await knowledge_index.index_document(session, source)
                current_units = list(await session.scalars(select(RetrievalUnit).where(RetrievalUnit.document_id == source.id)))
                for unit in current_units:
                    unit.embedding = [1.0] * 512
                await publish_vectors(session, "unit", source, current_units, dimensions=512,
                    title=document.title, source_id=document.id, index_version=knowledge_index.identity())
                documents.append(document)
                sources.append(source)
                units.append(current_units[0])
            chats = [ChatConversation(tenant_id=tenants[0].id, user_id=u.id, documents=[]) for u in users]
            session.add_all(chats)
            await session.flush()
            for chat in chats:
                body = "限额 30 分钟。"
                message = ChatMessage(id=str(uuid4()), tenant_id=chat.tenant_id, user_id=chat.user_id,
                    conversation_id=chat.id, turn=1, role="user", content=body, metadata_json={},
                    embedding=[1.0] * 512, embedding_identity=embedding_identity(), index_text=body,
                    index_policy=receipt("chat_user_message", HISTORY,
                        SourceScope(chat.tenant_id, None, chat.user_id, chat.id), fingerprint(body), fingerprint(body)))
                session.add(message)
                await session.flush()
                await publish_vectors(session, "history", chat, [message], dimensions=512,
                    owner_id=chat.user_id, conversation_id=chat.id, source_type="chat_user_message",
                    index_version=embedding_identity())
            private_sources = []
            private_chunks = []
            for chat in chats:
                private = RetrievalSource(tenant_id=chat.tenant_id, owner_id=chat.user_id,
                    conversation_id=chat.id, kind='conversation', origin_id=str(uuid4()),
                    title='Private test attachment', body='private evidence', digest='0' * 64,
                    raw=b'private original')
                session.add(private)
                await session.flush()
                private_chunk = RetrievalChunk(source_id=private.id, tenant_id=private.tenant_id,
                    generation=1, ordinal=0, citation_id=str(uuid4()), body='private evidence', lexemes='private')
                session.add(private_chunk)
                await session.flush()
                private_sources.append(private)
                private_chunks.append(private_chunk)
            await session.commit()
            tenant_id, user_id = tenants[0].id, users[0].id
            source_ids, unit_ids = [s.id for s in sources], [u.id for u in units]
            # Exercise the actual OpenSearch mapping and content publication.
            await publish(sources[0], [units[0]])
            async with client() as http:
                response = await http.post(f"/{index()}/_doc/obsolete?refresh=wait_for", json={
                    "tenant_id": tenant_id, "document_id": source_ids[0], "lexemes": "obsolete"})
                response.raise_for_status()
            enqueue_index_cleanup(session, tenant_id, index_ids=[source_ids[0]], preserve_policy=POLICY_VERSION)
            await session.commit()
            assert await drain_cleanup(session, tenant_id, limit=100) >= 1
            async with client() as http:
                response = await http.get(f"/{index()}/_search", params={"q": "*"})
                response.raise_for_status()
                hits = response.json()["hits"]["hits"]
                assert [h["_id"] for h in hits] == [unit_ids[0]]
                assert hits[0]["_source"]["policy_stamp"] == fingerprint(POLICY_VERSION)
                assert "CANARY" not in str(hits)
        app = create_async_engine(make_url(url).set(username=role, password="disposable-policy-role-only"))
        app_factory = async_sessionmaker(app, expire_on_commit=False)
        async with app_factory() as session:
            for key, value in {"app.current_tenant_id": tenant_id, "app.current_user_id": user_id,
                "app.current_company_role": "company_admin", "app.is_platform_admin": "false", "app.platform_roles": ""}.items():
                await session.execute(text("SELECT set_config(:key,:value,true)"), {"key": key, "value": value})
            rows = (await session.execute(knowledge_retrieval.visible_documents(tenant_id, []))).all()
            assert len(rows) == 1 and knowledge_retrieval.governed_document(*rows[0])
            scoped = {s.id: (s, d) for s, d in rows}
            async def search(*args, **kwargs):
                # Even a compromised search response cannot expand the SQL authority.
                return [(unit_ids[1], 99), (unit_ids[0], 1)]
            async def vectors(*args, **kwargs):
                return [[1.0] * 512]
            from backend import knowledge_search
            knowledge_search.search = search
            knowledge_retrieval.embeddings = vectors
            hits, _ = await knowledge_retrieval.recall(session, tenant_id, "限额是什么", scoped)
            assert hits and all(h["document_id"] == source_ids[0] for h in hits)
            assert await semantic_turns(session, chats[0], [1.0] * 512, embedding_identity(), 8, 10) == [0]
            assert await session.scalar(select(ChatMessage.id).where(ChatMessage.conversation_id == chats[1].id)) is None
            assert await session.scalar(select(RetrievalSource.raw).where(RetrievalSource.id == private_sources[0].id)) == b'private original'
            assert await session.scalar(select(RetrievalSource.id).where(RetrievalSource.id == private_sources[1].id)) is None
            assert await session.scalar(select(RetrievalChunk.id).where(RetrievalChunk.id == private_chunks[0].id)) == private_chunks[0].id
            assert await session.scalar(select(RetrievalChunk.id).where(RetrievalChunk.id == private_chunks[1].id)) is None
            source = await session.get(IndexedDocument, source_ids[0])
            source.index_policy = {}
            await session.flush()
            assert not (await session.execute(knowledge_retrieval.visible_documents(tenant_id, []))).all()
            await session.rollback()
        from scripts.govern_retrieval_indexes import inventory
        preview = await inventory(tenant_id, batch_size=1, max_items=10)
        assert preview["owners"]["structured"]["stale"] == 0 and not preview["apply"]
        print("PASS: PostgreSQL migrations, RLS, Milvus authorization, private history, policy receipts, OpenSearch governed publication and delayed cleanup")
    finally:
        if app:
            await app.dispose()
        async with owner.begin() as connection:
            await connection.execute(text(f"DROP OWNED BY {role}"))
            await connection.execute(text(f"DROP ROLE IF EXISTS {role}"))
        from backend.vector_store import _run
        for dimensions in (512, 1024):
            await _run(lambda client, name: client.drop_collection(name) if client.has_collection(name) else None,
                       dimensions, ensure=False)
        await owner.dispose()
        async with client() as http:
            # The index name is generated below and guarded before deletion.
            assert get_settings().opensearch_index.startswith("policy-test-")
            for suffix in ("", "-v3", "-sources"):
                response = await http.delete("/" + get_settings().opensearch_index + suffix)
                if response.status_code != 404:
                    response.raise_for_status()


def main():
    url = os.environ["SAAS_INDEX_POLICY_TEST_PG_URL"]
    assert (make_url(url).database or "").startswith("index_policy_test_"), "Disposable database required"
    os.environ.update(DATABASE_URL=url, MIGRATION_DATABASE_URL="", SAAS_ENV_FILE="/tmp/no-policy-env", RAG_MODE="mock")
    get_settings.cache_clear()
    settings = get_settings()
    settings.embedding_dimensions = 512
    settings.retrieval_model_profile = ""
    settings.milvus_collection_prefix = "policy_test_" + uuid4().hex[:12]
    settings.opensearch_index = "policy-test-" + uuid4().hex[:12]
    migrated = subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"],
        capture_output=True, text=True, encoding="utf-8", timeout=120)
    assert migrated.returncode == 0, migrated.stderr[-6000:]
    asyncio.run(scenario(url))
    refused = subprocess.run([sys.executable, "-m", "alembic", "downgrade", "0045_qwen3_vectors"],
        capture_output=True, text=True, encoding="utf-8", timeout=120)
    assert refused.returncode != 0 and "forward-only" in refused.stderr
    async def verify_originals():
        engine = create_async_engine(url)
        try:
            async with engine.connect() as connection:
                originals = list(await connection.scalars(text("SELECT body FROM knowledge_documents")))
                assert len(originals) == 2 and all("CANARY-KEY" in body for body in originals)
                assert await connection.scalar(text("SELECT COUNT(*) FROM retrieval_documents WHERE index_policy->>'state'='allowed'")) == 2
        finally:
            await engine.dispose()
    asyncio.run(verify_originals())
    print("PASS: Milvus migration preserved originals and refused a lossy downgrade")


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    main()
