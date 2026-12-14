from sqlalchemy import create_engine, inspect, select

from backend.db import SessionLocal
from backend.retrieval_sources import authorized_sources, index_source, retrieve
from backend.retrieval_sources_models import RetrievalChunk, RetrievalSource
from backend.tests.test_planning_only_migration import migrate


def test_parser_and_source_migrations_roundtrip_preserve_business_originals(tmp_path):
    path = tmp_path / 'classified.db'
    migrate(path, '0041_chunk_context')
    migrate(path, '0044_source_chunk_private_scope')
    engine = create_engine(f'sqlite:///{path.as_posix()}')
    schema = inspect(engine)
    assert 'parser_profile' in {c['name'] for c in schema.get_columns('retrieval_documents')}
    assert {'raw', 'filename', 'nodes', 'parser_options', 'parser_profile', 'parse_status'} <= {c['name'] for c in schema.get_columns('retrieval_sources')}
    assert 'structure' in {c['name'] for c in schema.get_columns('retrieval_source_chunks')}
    engine.dispose()
    migrate(path, '0041_chunk_context', 'downgrade')
    engine = create_engine(f'sqlite:///{path.as_posix()}')
    assert 'raw' not in {c['name'] for c in inspect(engine).get_columns('retrieval_sources')}
    assert 'knowledge_documents' in inspect(engine).get_table_names()
    engine.dispose()
    migrate(path, '0044_source_chunk_private_scope')


async def test_attachment_raw_structure_dependency_acl_and_removal(client, monkeypatch):
    from backend.config import get_settings
    monkeypatch.setattr(get_settings(), "document_storage_backend", "database")
    conversation = (await client.post('/api/chat/conversations', json={})).json()['data']
    raw = b'class Service:\n    def refresh(self):\n        return "unique-refresh-17"\n'
    response = await client.post(f"/api/chat/conversations/{conversation['id']}/documents?expected_version={conversation['version']}",
        files={'file': ('service.py', raw, 'text/plain')})
    assert response.status_code == 200, response.text
    payload = response.json()['data']
    assert payload['documents'][0]['parse_status'] == 'structured'
    async with SessionLocal() as session:
        source = await session.scalar(select(RetrievalSource).where(RetrievalSource.conversation_id == conversation['id']))
        assert source.raw == raw and source.filename == 'service.py'
        await index_source(session, source)
        assert source.nodes and source.parser_profile.startswith('py:')
        chunks = list(await session.scalars(select(RetrievalChunk).where(RetrievalChunk.source_id == source.id)))
        assert all(c.structure.get('source_spans') for c in chunks)
        scope = dict(user_id=source.owner_id, conversation_id=source.conversation_id)
        assert await authorized_sources(session, source.tenant_id, **{**scope, 'user_id': 'other'}) == []
        assert await authorized_sources(session, source.tenant_id, **{**scope, 'conversation_id': 'other'}) == []
        assert await authorized_sources(session, 'other-tenant', **scope) == []
        hits = await retrieve(session, source.tenant_id, 'unique-refresh-17', **scope)
        assert hits and 'def refresh' in hits[0]['text'] and 'class Service' in hits[0]['text']
        assert len(hits[0]['source_chunk_ids']) == 3
        # Changing raw bytes cannot keep serving the previous authorized index.
        source.raw = b'different'
        assert await authorized_sources(session, source.tenant_id, **scope) == []
        source.raw = raw
        await session.commit()
    doc_id = payload['documents'][0]['id']
    response = await client.delete(f"/api/chat/conversations/{conversation['id']}/documents/{doc_id}?expected_version={payload['version']}")
    assert response.status_code == 200, response.text
    async with SessionLocal() as session:
        source = await session.scalar(select(RetrievalSource).where(RetrievalSource.conversation_id == conversation['id']))
        assert source.phase == 'inactive' and source.raw is None and source.nodes == []
        assert not list(await session.scalars(select(RetrievalChunk).where(RetrievalChunk.source_id == source.id)))


async def test_legacy_attachment_cannot_claim_original_format_locations():
    from types import SimpleNamespace

    from backend.source_chunk_builder import build_source_chunks

    source = SimpleNamespace(raw=None, filename='old.pdf', body='id: legacy-17\n\nlimit: 17',
        title='old.pdf', kind='conversation', nodes=[], parser_options={})
    chunks, _, parsed = await build_source_chunks(source)
    assert parsed.parse_status == 'legacy_extracted' and parsed.warnings
    assert all(s['basis'] == 'legacy_extracted' for _, _, n in chunks for s in n['source_spans'])
    assert not any('page' in n['location'] for _, _, n in chunks)


async def test_upload_api_persists_composite_parser_options(client):
    from backend.knowledge_index_models import IndexedDocument

    response = await client.post('/api/knowledge/files',
        data={'title': '复合实体测试', 'version': '1', 'module': 'test', 'license': '内部测试授权',
              'csv_header': 'true', 'csv_entity_keys': '["company","id"]'},
        files={'file': ('entities.csv', b'company,id,value\na,1,17\n', 'text/csv')})
    assert response.status_code == 200, response.text
    async with SessionLocal() as session:
        source = await session.scalar(select(IndexedDocument).where(IndexedDocument.origin_id == response.json()['data']['id']))
        assert source.options['csv_entity_keys'] == ['company', 'id']
