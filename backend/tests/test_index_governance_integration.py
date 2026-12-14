"""Frozen canaries exercise real indexing/recall paths without external models."""
import json

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select

from backend.config import get_settings
from backend.db import SessionLocal
from backend.knowledge_index import index_document, index_state, register
from backend.knowledge_index_models import DocumentNode, RetrievalUnit
from backend.models import KnowledgeDocument, Tenant
from backend.retrieval_source_policy import PolicyDenied
from backend.retrieval_sources import index_source, policy_current, process_sources, sync_knowledge
from backend.retrieval_sources_models import RetrievalChunk


async def document(session, body, *, title="策略验收", indexed=False):
    tenant = await session.scalar(select(Tenant).where(Tenant.slug == "legacy-demo"))
    row = KnowledgeDocument(tenant_id=tenant.id, title=title, body=body, version=1,
        module="test", source="fixture.json" if indexed else "fixture.md", license="internal",
        index_status="indexed_pending" if indexed else "pending")
    session.add(row)
    await session.flush()
    return row


async def counts(texts):
    assert all("CANARY" not in t for t in texts), "ungoverned text reached tokenizer"
    return [max(1, len(t) // 4) for t in texts]


async def test_source_admission_redaction_replay_and_revocation():
    from backend.retrieval_sources import register as register_source
    from backend.retrieval_sources import status
    async with SessionLocal() as session:
        row = await document(session, "api_key=CANARY-KEY\n限额为 30 分钟，管理员除外。")
        with pytest.raises(PolicyDenied):
            await register_source(session, tenant_id=row.tenant_id, kind="new_type", origin_id="unknown", title="x", body="secret")
        source = await sync_knowledge(session, row)
        await index_source(session, source)
        assert policy_current(source) and source.phase == "ready"
        assert "CANARY" not in source.body and "CANARY" in row.body
        chunks = list(await session.scalars(select(RetrievalChunk)))
        assert chunks and all("CANARY" not in c.body + c.lexemes for c in chunks)
        source.index_policy = {}
        assert status(source)["index_status"] == "policy_stale"
        await process_sources(session, row.tenant_id)
        assert policy_current(source) and source.generation == 2
        row.body = "-----BEGIN RSA PRIVATE KEY-----\nCANARY"
        await sync_knowledge(session, row)
        assert source.phase == "blocked" and row.active and "CANARY" in row.body
        assert not await session.scalar(select(RetrievalChunk.id).limit(1))
        assert await process_sources(session, row.tenant_id) == 0


async def test_structured_credentials_are_removed_before_models_and_expansion(monkeypatch):
    calls = []
    monkeypatch.setattr("backend.knowledge_index.model_counts", counts)
    monkeypatch.setattr(get_settings(), "rag_mode", "real")
    async def embeddings(texts):
        assert all("CANARY" not in t for t in texts)
        calls.extend(texts)
        return [[1.0] + [0.0] * 1023 for _ in texts]
    async def publish(source, units):
        assert all("CANARY" not in u.text + u.lexemes + str(u.location) for u in units)
    monkeypatch.setattr("backend.knowledge_index.embeddings", embeddings)
    monkeypatch.setattr("backend.knowledge_search.publish", publish)
    raw = '{"PLAN-007":{"api_key":"CANARY-KEY","fields":{"limit":30,"enabled":false}}}'
    async with SessionLocal() as session:
        row = await document(session, raw, indexed=True)
        source = await register(session, row, filename="policy.json")
        await index_document(session, source)
        assert calls and source.phase == "ready" and source.index_policy["redactions"]
        nodes = list(await session.scalars(select(DocumentNode)))
        assert "CANARY" not in json.dumps([n.structure for n in nodes])
        assert source.raw == raw.encode() and "CANARY" in row.body
        assert any("30" in t for t in calls) and any("false" in t for t in calls)


async def test_sensitive_table_blocks_without_business_deactivation(monkeypatch):
    async def forbidden(*args, **kwargs):
        pytest.fail("blocked data reached a model")
    monkeypatch.setattr("backend.knowledge_index.model_counts", forbidden)
    monkeypatch.setattr("backend.knowledge_index.embeddings", forbidden)
    async with SessionLocal() as session:
        row = await document(session, "姓名,工资\n张三,5000", indexed=True)
        source = await register(session, row, filename="personnel.csv")
        await index_document(session, source)
        assert source.phase == "review_required" and row.active
        assert source.index_policy["reason"] == "SENSITIVE_PERSONNEL_RECORDS"
        assert await session.scalar(select(func.count()).select_from(RetrievalUnit)) == 0


async def test_old_receipts_fail_closed_and_status_explains_why(monkeypatch):
    from backend.knowledge_retrieval import run
    monkeypatch.setattr("backend.knowledge_index.model_counts", counts)
    async with SessionLocal() as session:
        row = await document(session, "限额为30分钟。", indexed=True)
        source = await register(session, row)
        await index_document(session, source)
        source.index_policy = {}
        assert index_state(source) == "policy_stale"
        result = await run(session, row.tenant_id, "限额多少", [], 600, {"relevance_mode": "rules"})
        assert result["unavailable_reason"] == "policy_stale" and not result["retrieval_executed"]


async def test_object_identifiers_filter_metadata_but_do_not_create_sql_rankings(monkeypatch):
    from backend import knowledge_retrieval as pipeline
    monkeypatch.setattr("backend.knowledge_index.model_counts", counts)
    calls = []
    async def search(*args, **kwargs):
        calls.append("bm25")
        return []
    async def forbidden(*args, **kwargs):
        pytest.fail("text-only source called semantic service")
    monkeypatch.setattr(pipeline, "embeddings", forbidden)
    monkeypatch.setattr("backend.knowledge_search.search", search)
    async with SessionLocal() as session:
        row = await document(session, '{"PLAN-007":{"fields":{"limit":30,"enabled":false}}}', indexed=True)
        source = await register(session, row, filename="policy.json")
        await index_document(session, source)
        docs = {source.id: (source, row)}
        hits, routes = await pipeline.recall(session, row.tenant_id, "编号 PLAN-007 的字段有哪些？", docs)
        assert not hits and routes == {"bm25": 0, "vector": 0} and calls == ["bm25"]
        missing, routes = await pipeline.recall(session, row.tenant_id, "编号 PLAN-999 的字段有哪些？", docs)
        assert not missing and routes["identifier_missing"] == 1 and calls == ["bm25"]
        assert not (await pipeline.recall(session, row.tenant_id, "PLAN-007", {}))[0]


async def test_inventory_is_read_only_then_schedules_idempotently(monkeypatch):
    from scripts.govern_retrieval_indexes import inventory
    monkeypatch.setattr("backend.knowledge_index.model_counts", counts)
    async with SessionLocal() as session:
        row = await document(session, "限额30分钟。", indexed=True)
        source = await register(session, row)
        await index_document(session, source)
        source.index_policy = {}
        identifier, tenant = source.id, row.tenant_id
        await session.commit()
    preview = await inventory(tenant, batch_size=1, max_items=1)
    assert preview["owners"]["structured"]["stale"] == 1
    async with SessionLocal() as session:
        assert (await session.get(type(source), identifier)).phase == "ready"
    changed = await inventory(tenant, apply=True, batch_size=1, max_items=1)
    assert changed["owners"]["structured"]["scheduled"] == 1
    again = await inventory(tenant, apply=True)
    assert not again["owners"]["structured"].get("scheduled")
    async with SessionLocal() as session:
        assert await session.scalar(select(func.count()).select_from(RetrievalUnit)) == 0
        assert await session.scalar(select(KnowledgeDocument.active).where(KnowledgeDocument.id == row.id))


async def test_query_governance_precedes_remote_calls():
    from backend.index_content_policy import prepare_query
    assert "CANARY" not in prepare_query("Authorization: Bearer CANARY\n限额是多少？")
    with pytest.raises(HTTPException) as error:
        prepare_query("-----BEGIN PRIVATE KEY-----\nCANARY")
    assert error.value.detail["code"] == "QUERY_CONTENT_BLOCKED"


async def test_private_history_embeds_only_governed_user_text_and_filters_blocked_neighbors(client, monkeypatch):
    from backend.chat_history import index_history, persist, recall_history
    from backend.chat_models import ChatConversation, ChatMessage
    from backend.tests.test_chat import new_chat
    monkeypatch.setattr(get_settings(), "chat_history_enabled", True)
    chat = await new_chat(client)
    messages = [{"id": f"u{i}", "request_id": f"request-{i}",
        "question": f"限额 {i} 分钟 api_key=CANARY-KEY", "answer": "ASSISTANT-CANARY", "citations": []} for i in range(12)]
    messages[1]["question"] = "-----BEGIN PRIVATE KEY-----\nCANARY"
    sent = []
    async def vectors(texts, **kwargs):
        assert all("CANARY" not in t for t in texts)
        sent.extend(texts)
        return [[1.0] * 1024 for _ in texts]
    monkeypatch.setattr("backend.retrieval_models.embeddings", vectors)
    monkeypatch.setattr(get_settings(), "rag_mode", "real")
    async with SessionLocal() as session:
        row = await session.get(ChatConversation, chat["id"])
        row.messages = messages
        await persist(session, row, messages)
        await session.commit()
        assert await index_history(session, row)
        assert await index_history(session, row)
        indexed = list(await session.scalars(select(ChatMessage).order_by(ChatMessage.turn)))
        assert sent and all(m.embedding is None for m in indexed if m.role == "assistant")
        blocked = next(m for m in indexed if m.turn == 2 and m.role == "user")
        assert blocked.index_policy["state"] == "blocked" and blocked.embedding is None
        allowed = next(m for m in indexed if m.turn == 1 and m.role == "user")
        assert allowed.index_policy["owner_id"] == row.user_id
        assert allowed.index_policy["conversation_id"] == row.id and "CANARY" in allowed.content
        recalled = await recall_history(session, row, "限额", limit=4)
        assert recalled and "CANARY" not in json.dumps(recalled)
        assert all(h["turn"] != 2 for h in recalled)


async def test_changed_original_invalidates_receipts_and_rebuilds_from_original(monkeypatch):
    from backend.knowledge_index import process
    from backend.knowledge_retrieval import run
    monkeypatch.setattr("backend.knowledge_index.model_counts", counts)
    async with SessionLocal() as session:
        row = await document(session, "限额 30 分钟。", indexed=False)
        source = await register(session, row)
        await index_document(session, source)
        row.body = "限额 45 分钟。 api_key=CANARY-NEW"
        await session.flush()
        assert not row.index_policy
        result = await run(session, row.tenant_id, "限额多少", [], 600, {"relevance_mode": "rules"})
        assert not result["chunks"] and result["unavailable_reason"] == "policy_stale"
        await process(session, row.tenant_id)
        assert source.phase == "ready" and "CANARY" in source.raw.decode()
        units = list(await session.scalars(select(RetrievalUnit)))
        assert units and "45" in units[0].text and all("CANARY" not in u.text for u in units)
