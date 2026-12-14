import importlib.util
import json
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.exc import IntegrityError

from backend.chat_models import ChatConversation, MemoryItem
from backend.config import get_settings
from backend.db import SessionLocal
from backend.entity_memory_fields import legacy_value
from backend.entity_memory_models import MemoryAssertion, MemoryAssertionRevision, MemoryEntity
from backend.memory_items import effective_memory
from backend.models import Base, Project, ProjectTask, Tenant, User
from backend.tests.test_api import project, role_client
from backend.tests.test_chat import new_chat, send
from backend.tests.test_conversation_context import drain

ROOT = "/api/chat/entity-memory"


@pytest.fixture(autouse=True)
def features(monkeypatch):
    for name in ("chat_history_enabled", "chat_memory_items_enabled", "chat_memory_candidates_enabled"):
        monkeypatch.setattr(get_settings(), name, True)
    monkeypatch.setattr(get_settings(), "chat_context_mode", "on")


async def save(client, field="preference.language", value="zh-CN", **kwargs):
    return await client.post(ROOT + "/assertions", json={"field": field, "value": value, **kwargs})


async def test_typed_scopes_compatibility_versions_history_and_forgetting(client):
    chat = await new_chat(client)
    workspace = (await save(client)).json()["data"]
    local = (await save(client, value="en", scope="conversation", scope_id=chat["id"])).json()["data"]
    response = await client.get(ROOT, params={"conversation_id": chat["id"]})
    data = response.json()["data"]
    assert next(a for a in data["assertions"] if a["id"] == local["id"])["effective"]
    assert not next(a for a in data["assertions"] if a["id"] == workspace["id"])["effective"]
    async with SessionLocal() as session:
        row = await session.get(ChatConversation, chat["id"])
        user = SimpleNamespace(user_id=row.user_id, tenant_id=row.tenant_id)
        memo = json.loads(await effective_memory(session, user, row, ""))
        assert len(memo) == 1 and memo[0]["content"]["value"] == "en"
        assert memo[0]["content"]["entity"]["id"] == row.user_id
    assert (await save(client, value="en")).status_code == 409
    edited = await client.patch(f"/api/chat/memory-items/{workspace['memory_item_id']}",
        json={"content": "请用英文回答", "expected_version": 1})
    assert edited.status_code == 200, edited.text
    history = (await client.get(f"{ROOT}/assertions/{workspace['id']}/revisions")).json()["data"]
    assert [r["value"] for r in history] == ["en", "zh-CN"]
    assert history[-1]["source"]["quote"] == "zh-CN"
    assert (await client.delete(f"{ROOT}/assertions/{local['id']}?expected_version=2")).status_code == 409
    assert (await client.delete(f"{ROOT}/assertions/{local['id']}?expected_version=1")).status_code == 200
    current = (await client.get(ROOT, params={"conversation_id": chat["id"]})).json()["data"]["assertions"]
    assert next(a for a in current if a["id"] == workspace["id"])["effective"]
    assert next(a for a in current if a["id"] == local["id"])["status"] == "revoked"
    result = await send(client, chat, "你记得我的回答语言偏好吗？")
    assert result.status_code == 200, result.text
    assert "英文" in result.json()["data"]["messages"][-1]["answer"]


async def test_unknown_text_and_uncertain_preference_remain_lossless(client):
    for key, content in (("preference.language", "中文或英文都可以，如果是论文就用英文"),
        ("my.original.notes", "客户说：不要在周五上线。")):
        result = await client.post("/api/chat/memory-items", json={"key": key, "content": content})
        assert result.status_code == 200
    assert (await client.get(ROOT)).json()["data"]["assertions"] == []
    originals = (await client.get("/api/chat/memory-items")).json()["data"]
    assert len(originals) == 2 and all(not r["structured"] for r in originals)
    assert legacy_value("preference.language", "不要用英文，改用中文") is None


async def test_candidate_acceptance_projects_once_and_retains_quote(client):
    await client.put("/api/chat/memory-preferences", json={"expected_version": 0, "auto_extract": True})
    chat = (await send(client, await new_chat(client), "以后请用中文回答")).json()["data"]
    await drain(chat["id"])
    candidate = (await client.get("/api/chat/memory-candidates")).json()["data"][0]
    assert candidate["structured"]["value"] == "zh-CN"
    assert (await client.get(ROOT)).json()["data"]["assertions"] == []
    accepted = await client.post(f"/api/chat/memory-candidates/{candidate['id']}/accept",
        json={"expected_version": candidate["version"]})
    assert accepted.status_code == 200, accepted.text
    assertions = (await client.get(ROOT)).json()["data"]["assertions"]
    assert len(assertions) == 1 and assertions[0]["value"] == "zh-CN"
    assert assertions[0]["sources"][0]["quote"] == "以后请用中文回答"


async def test_types_authority_and_expiry(client):
    assert (await save(client, value="fr")).status_code == 422
    assert (await save(client, "project.status", "completed")).status_code == 422
    assert (await save(client, "task.status", "done", entity_type="user")).status_code == 422
    assert (await save(client, "background.role", "实施顾问", scope="user")).status_code == 422
    assert (await save(client, expires_at=time.time() - 1)).status_code == 422
    assertion = (await save(client, expires_at=time.time() + 20)).json()["data"]
    async with SessionLocal() as session:
        item = await session.get(MemoryItem, assertion["memory_item_id"])
        item.expires_at, item.version = time.time() - 1, 2
        from backend.entity_memory import sync_item
        await sync_item(session, item)
        await session.commit()
    assert not (await client.get(ROOT)).json()["data"]["assertions"][0]["effective"]


async def test_repository_revoke_filters_legacy_and_typed_paths(client, monkeypatch):
    p = await project(client)
    chat = await new_chat(client, p["id"])
    me = (await client.get("/api/auth/me")).json()["data"]
    monkeypatch.setattr(get_settings(), "chat_repositories", [{"id": "repo", "name": "本项目仓库",
        "root": ".", "user_ids": [me["id"]], "tenant_ids": [me["tenant_id"]], "project_ids": [p["id"]]}])
    response = await save(client, "repository.build_command", "npm run build", entity_type="repository",
        reference_id="repo", scope="project", scope_id=p["id"])
    assert response.status_code == 200, response.text
    assertion = response.json()["data"]
    async with SessionLocal() as session:
        row = await session.get(ChatConversation, chat["id"])
        user = SimpleNamespace(user_id=row.user_id, tenant_id=row.tenant_id,
            company_role_code="company_admin", session_context="customer")
        assert "npm run build" in await effective_memory(session, user, row, "")
        monkeypatch.setattr(get_settings(), "chat_repositories", [])
        assert "npm run build" not in await effective_memory(session, user, row, "")
    assert (await client.get(ROOT)).json()["data"]["assertions"] == []
    assert (await client.get("/api/chat/memory-items")).json()["data"] == []
    assert (await client.get(f"{ROOT}/assertions/{assertion['id']}/revisions")).status_code == 404


async def test_live_business_reads_reflect_changes_and_private_isolation(client):
    p = await project(client)
    chat = await new_chat(client, p["id"])
    private = (await save(client)).json()["data"]
    reader = await role_client(client, p["id"], "viewer", "entity-reader@example.com")
    try:
        assert (await reader.get(ROOT)).json()["data"]["assertions"] == []
        assert (await reader.get(f"{ROOT}/assertions/{private['id']}/revisions")).status_code == 404
        assert (await reader.get(ROOT, params={"conversation_id": chat["id"]})).status_code == 404
        async with SessionLocal() as session:
            business = await session.get(Project, p["id"])
            business.lifecycle_status, business.version = "in_progress", business.version + 1
            await session.commit()
        data = (await reader.get(ROOT, params={"project_id": p["id"]})).json()["data"]
        assert data["live_entities"][0]["attributes"]["project.status"] == "in_progress"
        assert data["live_entities"][1]["complete"]
        assert (await reader.get(ROOT, params={"project_id": str(uuid4())})).status_code == 404
    finally:
        await reader.aclose()


async def test_local_task_scope_edit_and_atomic_promotion(client):
    p = await project(client)
    chat, other = await new_chat(client, p["id"]), await new_chat(client, p["id"])
    title = (await save(client, "task.title", "确认迁移范围", entity_type="local_task",
        scope="conversation", scope_id=chat["id"])).json()["data"]
    reference = title["entity"]["id"]
    assert (await save(client, "task.status", "todo", entity_type="local_task", reference_id=reference,
        scope="conversation", scope_id=other["id"])).status_code == 404
    status = (await save(client, "task.status", "todo", entity_type="local_task", reference_id=reference,
        scope="conversation", scope_id=chat["id"])).json()["data"]
    assert (await save(client, "task.due_date", "tomorrow", entity_type="local_task", reference_id=reference,
        scope="conversation", scope_id=chat["id"])).status_code == 422
    path = ROOT + f"/tasks/{reference}/promote"
    body = {"project_id": p["id"], "conversation_id": chat["id"], "expected_versions": {title["id"]: 1}}
    assert (await client.post(path, json=body)).status_code == 409
    body["expected_versions"][status["id"]] = 1
    result = await client.post(path, json=body)
    assert result.status_code == 200, result.text
    assert result.json()["data"]["status"] == "todo"
    assert (await client.post(path, json=body)).status_code == 409
    async with SessionLocal() as session:
        assert await session.scalar(select(func.count()).select_from(ProjectTask).where(ProjectTask.project_id == p["id"])) == 1
        assert all(a.status == "revoked" for a in await session.scalars(select(MemoryAssertion).where(
            MemoryAssertion.entity_id == (select(MemoryEntity.id).where(MemoryEntity.reference_id == reference)).scalar_subquery())))


async def test_conversation_deletion_cleans_projections_and_keeps_workspace(client):
    chat = await new_chat(client)
    global_item = (await save(client)).json()["data"]
    await save(client, "task.title", "删除会话时清理这个任务", entity_type="local_task",
        scope="conversation", scope_id=chat["id"])
    await save(client, value="en", scope="conversation", scope_id=chat["id"])
    response = await client.delete(f"/api/chat/conversations/{chat['id']}")
    assert response.status_code == 200, response.text
    async with SessionLocal() as session:
        assert list(await session.scalars(select(MemoryAssertion.id))) == [global_item["id"]]
        assert await session.scalar(select(func.count()).select_from(MemoryEntity)) == 1
        assert await session.scalar(select(func.count()).select_from(MemoryAssertionRevision)) == 1


async def test_context_selects_local_task_fields_only_when_needed(client):
    chat = await new_chat(client)
    await save(client, "task.title", "只在任务问题中携带", entity_type="local_task",
        scope="conversation", scope_id=chat["id"])
    async with SessionLocal() as session:
        row = await session.get(ChatConversation, chat["id"])
        user = SimpleNamespace(user_id=row.user_id, tenant_id=row.tenant_id)
        assert json.loads(await effective_memory(session, user, row, "", question="你好")) == []
        assert "只在任务问题中携带" in await effective_memory(session, user, row, "", question="下一步有哪些任务")


def test_migration_preserves_legacy_and_immutable_revisions(tmp_path):
    module_spec = importlib.util.spec_from_file_location("entity_migration", "backend/migrations/versions/0050_entity_memory.py")
    migration = importlib.util.module_from_spec(module_spec)
    module_spec.loader.exec_module(migration)
    engine = create_engine("sqlite:///" + str(tmp_path / "entity-migration.db"))
    Base.metadata.create_all(engine, tables=[t for t in Base.metadata.sorted_tables if t.name not in migration.TABLES])
    with engine.begin() as connection:
        tenant, user = str(uuid4()), str(uuid4())
        connection.execute(Tenant.__table__.insert().values(id=tenant, name="测试", slug="test"))
        connection.execute(User.__table__.insert().values(id=user, display_name="测试", password_hash="unused"))
        identifier = str(uuid4())
        connection.execute(MemoryItem.__table__.insert().values(id=identifier, user_id=user, tenant_id=tenant,
            scope="workspace", scope_id=tenant, category="preference", key="preference.language",
            content="请用中文回答", source={"kind": "user_confirmed"}, status="active", version=3))
        migration.op = Operations(MigrationContext.configure(connection))
        migration.upgrade()
        assert connection.execute(text("SELECT value FROM memory_assertions")).scalar_one() == '"zh-CN"'
        assert connection.execute(text("SELECT content FROM chat_memory_items")).scalar_one() == "请用中文回答"
        with pytest.raises(IntegrityError, match="immutable"):
            connection.execute(text("UPDATE memory_assertion_revisions SET version=4"))
        migration.downgrade()
        assert connection.execute(text("SELECT version FROM chat_memory_items WHERE id=:id"), {"id": identifier}).scalar_one() == 3
        migration.upgrade()
        assert connection.execute(text("SELECT count(*) FROM memory_assertions")).scalar_one() == 1
    engine.dispose()
