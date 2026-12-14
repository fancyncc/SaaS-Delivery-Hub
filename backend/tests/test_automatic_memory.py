import json
import time
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from backend import automatic_memory as memory
from backend.automatic_memory_models import (
    AutomaticMemoryTask,
    LearnedMemory,
    LearnedMemoryRevision,
)
from backend.chat_models import ChatConversation, MemoryItem
from backend.config import get_settings
from backend.db import SessionLocal
from backend.entity_memory_models import MemoryAssertionSource
from backend.memory_items import effective_memory
from backend.tests.test_api import project, role_client
from backend.tests.test_chat import new_chat, send


@pytest.fixture(autouse=True)
def automatic(monkeypatch):
    monkeypatch.setattr(get_settings(), "chat_automatic_memory_enabled", True)
    monkeypatch.setattr(get_settings(), "chat_context_mode", "off")


def facts(messages):
    m = messages[-1]
    return memory.Extraction(
        knowledge=[memory.Knowledge(category="procedural", key="deploy.preflight",
            source_message_id=m["id"], quote="我们的发布经验是先备份数据库，再做迁移演练。")],
        entities=[memory.EntityFact(entity_type="user", field="preference.detail", value="concise",
            source_message_id=m["id"], quote="我平时喜欢简洁回答。")])


async def drain(identifier):
    async with SessionLocal() as session:
        return await memory.maintain_one(session, identifier)


async def user_and_row(session, identifier):
    row = await session.get(ChatConversation, identifier)
    user = SimpleNamespace(user_id=row.user_id, tenant_id=row.tenant_id,
        company_role_code="company_admin", session_context="customer")
    return user, row


async def test_natural_statements_generate_two_distinct_stores_and_recall_across_chats(client, monkeypatch):
    seen = []
    async def extractor(messages, previous, repository):
        seen.extend(messages)
        return facts(messages)
    monkeypatch.setattr(memory, "extract", extractor)
    chat = await new_chat(client)
    result = await send(client, chat, "我平时喜欢简洁回答。我们的发布经验是先备份数据库，再做迁移演练。")
    assert result.status_code == 200, result.text
    assert await drain(chat["id"])
    assert not await drain(chat["id"])
    other = await new_chat(client)
    async with SessionLocal() as session:
        learned = list(await session.scalars(select(LearnedMemory)))
        entities = list(await session.scalars(select(MemoryItem)))
        assert len(learned) == len(entities) == 1
        assert learned[0].category == "procedural"
        assert entities[0].source["entity_memory"]["field"] == "preference.detail"
        source = await session.scalar(select(MemoryAssertionSource))
        assert source.reference["confirmation"] == "user_statement_extracted"
        assert source.reference["evidence_class"] == "user_reported"
        user, row = await user_and_row(session, other["id"])
        effective = json.loads(await effective_memory(session, user, row, "", question="发布时迁移演练的经验"))
        assert {r.get("memory_type", "entity") for r in effective} == {"entity", "long_term"}
        assert all(r["authority"] == "user_reported" for r in effective)
    answer = await send(client, other, "你记得我们的发布经验吗？")
    assert answer.status_code == 200, answer.text
    assert "迁移演练" in answer.json()["data"]["messages"][-1]["answer"]
    assert all(set(m) == {"id", "text", "turn"} for m in seen)


async def test_source_validation_hypotheses_secrets_and_assistant_claims_never_learn(client, monkeypatch):
    observed = []
    async def extractor(messages, previous, repository):
        observed.extend(messages)
        return memory.Extraction(knowledge=[memory.Knowledge(category="episodic", key="fake",
            source_message_id=messages[0]["id"], quote="上次我们已经成功部署了生产服务。")])
    monkeypatch.setattr(memory, "extract", extractor)
    chat = await new_chat(client)
    await send(client, chat, "假设上次我们已经成功部署了生产服务。")
    assert await drain(chat["id"])
    async with SessionLocal() as session:
        assert await session.scalar(select(func.count()).select_from(LearnedMemory)) == 0
    assert memory.safe_messages([{"id": "secret", "text": "password=extremelysecret123", "turn": 1}]) == []
    assert not memory.grounded(memory.Knowledge(category="semantic", key="x", quote="模型编造的内容。",
        source_message_id="assistant"), observed)


async def test_dedup_conflict_correction_forgetting_keep_immutable_history(client, monkeypatch):
    outputs = []
    async def extractor(messages, previous, repository):
        m = messages[-1]
        old = previous["knowledge"][0]["id"] if previous["knowledge"] else None
        item = memory.Knowledge(category="procedural", key="release.method", source_message_id=m["id"],
            quote=m["text"], replaces=old if "更正" in m["text"] or "忘记" in m["text"] else None,
            operation="forget" if "忘记" in m["text"] else "remember")
        outputs.append(item)
        return memory.Extraction(knowledge=[item])
    monkeypatch.setattr(memory, "extract", extractor)
    chat = await new_chat(client)
    for text in ("我们的发布方法是先备份再迁移。", "我们的发布方法是先备份再迁移。",
        "我们的发布方法是直接迁移。", "更正我们的发布方法，改为先备份再演练。", "忘记我们的发布方法。"):
        chat = (await send(client, chat, text)).json()["data"]
        assert await drain(chat["id"])
    async with SessionLocal() as session:
        row = await session.scalar(select(LearnedMemory))
        assert row.version == 3 and row.status == "revoked"
        revisions = list(await session.scalars(select(LearnedMemoryRevision).order_by(LearnedMemoryRevision.version)))
        assert len(revisions) == 3
        assert "先备份再迁移" in revisions[0].payload["content"]
        assert "先备份再演练" in revisions[1].payload["content"]
        user, conversation = await user_and_row(session, chat["id"])
        assert await memory.recall(session, user, conversation, "发布方法") == []


async def test_failure_retries_without_affecting_chat_or_short_term(client, monkeypatch):
    async def fail(*args):
        raise RuntimeError("private model response must not be logged")
    monkeypatch.setattr(memory, "extract", fail)
    chat = await new_chat(client)
    response = await send(client, chat, "我平时喜欢简洁回答。")
    assert response.status_code == 200
    assert not await drain(chat["id"])
    async with SessionLocal() as session:
        task = await session.get(AutomaticMemoryTask, chat["id"])
        assert task.status == "pending" and task.attempts == 1 and task.next_attempt > time.time()
        assert task.error_code == "automatic_memory_failed"
        task.next_attempt = 0
        await session.commit()
    async def recover(messages, previous, repository):
        return facts(messages)
    monkeypatch.setattr(memory, "extract", recover)
    assert await drain(chat["id"])
    async with SessionLocal() as session:
        assert (await session.get(AutomaticMemoryTask, chat["id"])).status == "done"


async def test_private_project_scope_user_isolation_and_expiration(client, monkeypatch):
    p = await project(client)
    async def extractor(messages, previous, repository):
        return facts(messages)
    monkeypatch.setattr(memory, "extract", extractor)
    chat = await new_chat(client, p["id"])
    await send(client, chat, "我平时喜欢简洁回答。我们的发布经验是先备份数据库，再做迁移演练。")
    assert await drain(chat["id"])
    workspace = await new_chat(client)
    async with SessionLocal() as session:
        user, row = await user_and_row(session, workspace["id"])
        assert await memory.recall(session, user, row, "发布经验") == []
    reader = await role_client(client, p["id"], "viewer", "automatic-reader@example.com")
    try:
        other = await new_chat(reader, p["id"])
        async with SessionLocal() as session:
            user, row = await user_and_row(session, other["id"])
            assert await memory.recall(session, user, row, "发布经验") == []
            learned = await session.scalar(select(LearnedMemory))
            learned.expires_at = time.time() - 1
            await session.commit()
            user, row = await user_and_row(session, chat["id"])
            assert await memory.recall(session, user, row, "发布经验") == []
    finally:
        await reader.aclose()


async def test_entity_correction_targets_only_exact_subject_and_field(client, monkeypatch):
    async def extractor(messages, previous, repository):
        m = messages[-1]
        name = "林顾问" if "林顾问" in m["text"] else "陈顾问"
        value = "实施顾问" if "实施顾问" in m["text"] else "架构师"
        return memory.Extraction(entities=[memory.EntityFact(entity_type="contact", name=name, field="contact.name",
            value=name, source_message_id=m["id"], quote=m["text"]),
            memory.EntityFact(entity_type="contact", name=name, field="contact.role", value=value,
                source_message_id=m["id"], quote=m["text"])])
    monkeypatch.setattr(memory, "extract", extractor)
    chat = await new_chat(client)
    for text in ("林顾问是实施顾问。", "陈顾问是实施顾问。", "更正林顾问的职务，改为架构师。"):
        chat = (await send(client, chat, text)).json()["data"]
        assert await drain(chat["id"])
    async with SessionLocal() as session:
        rows = list(await session.scalars(select(MemoryItem)))
        roles = {r.source["entity_memory"]["name"]: r.source["entity_memory"]["value"]
            for r in rows if r.source["entity_memory"]["field"] == "contact.role"}
        assert roles == {"林顾问": "架构师", "陈顾问": "实施顾问"}


async def test_model_contract_gets_only_originals_and_returns_no_synthetic_deterministic_memory(monkeypatch):
    assert await memory.extract([{"id": "1", "text": "我喜欢中文。", "turn": 1}], {}, None) == memory.Extraction()
    monkeypatch.setattr(get_settings(), "model_mode", "real")
    async def structured(task, source, schema):
        assert schema is memory.Extraction
        assert "semantic" in task and "episodic" in task and "procedural" in task
        assert "assistant" not in source and "documents" not in source
        return schema()
    monkeypatch.setattr("backend.intelligence.structured", structured)
    assert await memory.extract([{"id": "1", "text": "我喜欢中文。", "turn": 1}],
        {"knowledge": [], "entities": []}, None) == memory.Extraction()


def test_model_short_field_normalizes_only_to_a_registered_field_for_the_same_entity():
    from pydantic import ValidationError
    item = memory.EntityFact(entity_type="contact", name="林顾问", field="role", value="实施顾问",
        source_message_id="1", quote="林顾问担任实施顾问。")
    assert item.field == "contact.role"
    assert "contact.role" in memory.EntityFact.model_json_schema()["properties"]["field"]["enum"]
    with pytest.raises(ValidationError):
        memory.EntityFact(entity_type="contact", name="林顾问", field="business_status", value="done",
            source_message_id="1", quote="林顾问担任实施顾问。")


async def test_unrelated_procedure_or_job_title_cannot_become_contact_communication(client, monkeypatch):
    async def extractor(messages, previous, repository):
        m = messages[-1]
        value = "先用邮件确认议题" if "邮件" in m["text"] else "实施顾问" if "担任" in m["text"] else "先备份数据库"
        return memory.Extraction(entities=[memory.EntityFact(entity_type="contact", name="林顾问",
            field="contact.communication", value=value, source_message_id=m["id"], quote=m["text"])])
    monkeypatch.setattr(memory, "extract", extractor)
    chat = await new_chat(client)
    for text in ("我们的发布方法是先备份数据库。林顾问担任实施顾问。", "林顾问担任实施顾问。"):
        chat = (await send(client, chat, text)).json()["data"]
        assert await drain(chat["id"])
    async with SessionLocal() as session:
        rows = list(await session.scalars(select(MemoryItem)))
        assert [r.source["entity_memory"]["field"] for r in rows] == ["contact.name"]
    chat = (await send(client, chat, "林顾问喜欢先用邮件确认议题。")).json()["data"]
    assert await drain(chat["id"])
    async with SessionLocal() as session:
        rows = list(await session.scalars(select(MemoryItem)))
        assert {r.source["entity_memory"]["field"] for r in rows} == {"contact.name", "contact.communication"}


async def test_deleting_source_conversation_removes_jobs_but_preserves_learned_knowledge(client, monkeypatch):
    async def extractor(messages, previous, repository):
        return facts(messages)
    monkeypatch.setattr(memory, "extract", extractor)
    chat = await new_chat(client)
    await send(client, chat, "我平时喜欢简洁回答。我们的发布经验是先备份数据库，再做迁移演练。")
    assert await drain(chat["id"])
    assert (await client.delete(f"/api/chat/conversations/{chat['id']}")).status_code == 200
    async with SessionLocal() as session:
        assert await session.get(AutomaticMemoryTask, chat["id"]) is None
        assert await session.scalar(select(func.count()).select_from(LearnedMemory)) == 1


async def test_changed_source_and_revoked_actor_cannot_publish_model_output(client, monkeypatch):
    from backend.models import User
    chat = await new_chat(client)
    await send(client, chat, "我平时喜欢简洁回答。我们的发布经验是先备份数据库，再做迁移演练。")
    async def extractor(messages, previous, repository):
        async with SessionLocal() as session:
            row = await session.get(ChatConversation, chat["id"])
            row.messages = [dict(row.messages[0], question="更正：之前内容是举例，不应记忆。")]
            await session.commit()
        return facts(messages)
    monkeypatch.setattr(memory, "extract", extractor)
    assert not await drain(chat["id"])
    async with SessionLocal() as session:
        assert await session.scalar(select(func.count()).select_from(LearnedMemory)) == 0
        task = await session.get(AutomaticMemoryTask, chat["id"])
        assert task.status == "pending"
        user = await session.get(User, task.user_id)
        user.status = "disabled"
        await session.commit()
    assert not await drain(chat["id"])
    async with SessionLocal() as session:
        task = await session.get(AutomaticMemoryTask, chat["id"])
        assert task.status == "failed" and task.error_code == "actor_unavailable"


async def test_automatic_relationship_resolves_new_objects_without_model_invented_ids(client, monkeypatch):
    async def extractor(messages, previous, repository):
        m = messages[-1]
        def fact(kind, name, field, value):
            return memory.EntityFact(entity_type=kind, name=name, field=field, value=value,
                source_message_id=m["id"], quote=m["text"])
        return memory.Extraction(entities=[
            fact("contact", "林顾问", "contact.organization", memory.EntityReference(type="organization", name="镜湖组织")),
            fact("organization", "镜湖组织", "organization.name", "镜湖组织")])
    monkeypatch.setattr(memory, "extract", extractor)
    chat = await new_chat(client)
    await send(client, chat, "林顾问属于镜湖组织。")
    assert await drain(chat["id"])
    async with SessionLocal() as session:
        rows = list(await session.scalars(select(MemoryItem)))
        assert len(rows) == 3
        relation = next(r for r in rows if r.source["entity_memory"]["field"] == "contact.organization")
        organization = next(r for r in rows if r.source["entity_memory"]["field"] == "organization.name")
        assert relation.source["entity_memory"]["value"]["id"] == organization.source["entity_memory"]["reference_id"]
    other = await new_chat(client)
    result = await send(client, other, "林顾问属于哪个组织？")
    assert "镜湖组织" in result.json()["data"]["messages"][-1]["answer"]


def test_migration_round_trip_preserves_prior_memory_and_rejects_revision_updates(tmp_path):
    import importlib.util

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import create_engine, inspect, text
    from sqlalchemy.exc import IntegrityError

    from backend.models import Base, Tenant, User, uid

    spec = importlib.util.spec_from_file_location("automatic_migration", "backend/migrations/versions/0051_automatic_memory.py")
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = create_engine("sqlite:///" + str(tmp_path / "automatic-migration.db"))
    Base.metadata.create_all(engine, tables=[t for t in Base.metadata.sorted_tables if t.name not in migration.TABLES])
    with engine.begin() as connection:
        tenant, user, item = uid(), uid(), uid()
        connection.execute(Tenant.__table__.insert().values(id=tenant, name="probe", slug="probe"))
        connection.execute(User.__table__.insert().values(id=user, display_name="probe", password_hash="unused"))
        connection.execute(MemoryItem.__table__.insert().values(id=item, tenant_id=tenant, user_id=user,
            scope="workspace", scope_id=tenant, category="preference", key="preference.language",
            content="中文", source={}, status="active", version=1))
        migration.op = Operations(MigrationContext.configure(connection))
        migration.upgrade()
        assert set(migration.TABLES) <= set(inspect(connection).get_table_names())
        learned_id = uid()
        connection.execute(LearnedMemory.__table__.insert().values(id=learned_id, tenant_id=tenant, user_id=user,
            scope_id=tenant, category="procedural", key="method", content="backup first", source={},
            status="active", version=1, recorded_at=time.time()))
        connection.execute(LearnedMemoryRevision.__table__.insert().values(id=uid(), tenant_id=tenant,
            user_id=user, memory_id=learned_id, version=1, payload={}))
        with pytest.raises(IntegrityError, match="immutable"):
            connection.execute(text("UPDATE learned_memory_revisions SET version=2"))
        migration.downgrade()
        assert connection.execute(select(MemoryItem.content).where(MemoryItem.id == item)).scalar_one() == "中文"
        migration.upgrade()
    engine.dispose()
