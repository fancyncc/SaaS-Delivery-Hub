import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from backend.chat_models import ChatConversation
from backend.config import get_settings
from backend.db import SessionLocal
from backend.memory_items import effective_memory
from backend.tests.test_api import project, role_client
from backend.tests.test_chat import new_chat, send
from backend.tests.test_entity_memory import ROOT, save


@pytest.fixture(autouse=True)
def features(monkeypatch):
    for name in ("chat_history_enabled", "chat_memory_items_enabled", "chat_memory_candidates_enabled"):
        monkeypatch.setattr(get_settings(), name, True)
    monkeypatch.setattr(get_settings(), "chat_context_mode", "on")


async def record(client, kind, name, **kwargs):
    result = await save(client, kind + ".name", name, entity_type=kind, **kwargs)
    assert result.status_code == 200, result.text
    return result.json()["data"]


async def attribute(client, owner, field, value, **kwargs):
    return await save(client, field, value, entity_type=owner["entity"]["type"],
        reference_id=owner["entity"]["id"], **kwargs)


async def test_contacts_relations_rename_sources_and_direct_recall(client):
    org = await record(client, "organization", "远山设计")
    person = await record(client, "contact", "王经理")
    assert (await attribute(client, person, "contact.communication", "先发邮件，再约电话")).status_code == 200
    result = await attribute(client, person, "contact.organization", {"type": "organization", "id": org["entity"]["id"]})
    assert result.status_code == 200, result.text
    edge = result.json()["data"]
    assert edge["display_value"] == "远山设计" and edge["reference_available"]
    renamed = await attribute(client, org, "organization.name", "远山数字", expected_version=1)
    assert renamed.status_code == 200, renamed.text
    data = (await client.get(ROOT)).json()["data"]
    current = next(a for a in data["assertions"] if a["id"] == edge["id"])
    assert current["display_value"] == "远山数字"
    assert current["sources"][0]["reference_label"] == "远山设计"
    chat = await new_chat(client)
    result = await send(client, chat, "王经理的沟通偏好是什么？")
    assert result.status_code == 200, result.text
    chat = result.json()["data"]
    assert chat["messages"][-1]["mode"] == "memory"
    assert "先发邮件，再约电话" in chat["messages"][-1]["answer"]
    result = await send(client, chat, "王经理属于哪个组织？")
    message = result.json()["data"]["messages"][-1]
    assert message["mode"] == "memory" and "远山数字" in message["answer"]
    assert "远山设计" not in message["answer"]


async def test_reference_target_owner_scope_and_schema_checks(client):
    p = await project(client)
    project_org = await record(client, "organization", "项目内部组织", scope="project", scope_id=p["id"])
    person = await record(client, "contact", "范围联系人")
    link = {"type": "organization", "id": project_org["entity"]["id"]}
    assert (await attribute(client, person, "contact.organization", link)).status_code == 404
    chat = await new_chat(client, p["id"])
    valid = await attribute(client, person, "contact.organization", link, scope="conversation", scope_id=chat["id"])
    assert valid.status_code == 200, valid.text
    reader = await role_client(client, p["id"], "viewer", "links-reader@example.com")
    try:
        other = await record(reader, "contact", "另一位联系人")
        assert (await attribute(reader, other, "contact.organization", link, scope="project", scope_id=p["id"])).status_code == 404
    finally:
        await reader.aclose()
    assert (await attribute(client, person, "contact.organization", {"type": "user", "id": str(uuid4())})).status_code == 422
    assert (await attribute(client, person, "contact.organization", {**link, "name": "伪造名称"})).status_code == 422
    assert (await attribute(client, person, "contact.email", "not-an-email")).status_code == 422
    assert (await save(client, "contact.name", "跨空间测试", entity_type="contact", scope="user")).status_code == 422


async def test_revoked_target_never_falls_back_to_raw_memory(client):
    org = await record(client, "organization", "将撤销的组织")
    person = await record(client, "contact", "目标联系人")
    edge = (await attribute(client, person, "contact.organization", {"type": "organization", "id": org["entity"]["id"]})).json()["data"]
    assert (await client.delete(f"{ROOT}/assertions/{org['id']}?expected_version=1")).status_code == 200
    data = (await client.get(ROOT)).json()["data"]
    current = next(a for a in data["assertions"] if a["id"] == edge["id"])
    assert not current["reference_available"] and not current["effective"]
    chat = await new_chat(client)
    async with SessionLocal() as session:
        row = await session.get(ChatConversation, chat["id"])
        user = SimpleNamespace(user_id=row.user_id, tenant_id=row.tenant_id)
        text = await effective_memory(session, user, row, "", question="目标联系人属于哪个组织")
        assert "contact.organization" not in text and "将撤销的组织" not in text
    result = await send(client, chat, "目标联系人属于哪个组织？")
    assert result.json()["data"]["messages"][-1]["mode"] == "blocked"
    assert (await client.delete(f"{ROOT}/assertions/{edge['id']}?expected_version=1")).status_code == 200


async def test_same_names_require_clarification_and_namespaces_do_not_collide(client):
    common = str(uuid4())
    contact = await record(client, "contact", "同名对象", reference_id=common)
    org = await record(client, "organization", "同名组织", reference_id=common)
    assert contact["memory_item_id"] != org["memory_item_id"]
    await record(client, "contact", "同名对象")
    chat = await new_chat(client)
    result = await send(client, chat, "同名对象的沟通偏好是什么？")
    assert result.json()["data"]["messages"][-1]["mode"] == "clarification"


async def test_unrelated_queries_skip_contacts_and_scoped_names_override(client):
    p = await project(client)
    person = await record(client, "contact", "空间名称")
    assert (await attribute(client, person, "contact.role", "技术顾问")).status_code == 200
    assert (await attribute(client, person, "contact.name", "项目名称", scope="project", scope_id=p["id"])).status_code == 200
    chat = await new_chat(client, p["id"])
    async with SessionLocal() as session:
        row = await session.get(ChatConversation, chat["id"])
        user = SimpleNamespace(user_id=row.user_id, tenant_id=row.tenant_id,
            company_role_code="company_admin", session_context="customer")
        assert json.loads(await effective_memory(session, user, row, "", question="你好")) == []
        memo = json.loads(await effective_memory(session, user, row, "", question="项目名称的职务是什么"))
        assert memo and all(m["content"]["entity"]["name"] == "项目名称" for m in memo)


async def test_legacy_edit_revalidates_reference_in_same_transaction(client):
    first = await record(client, "organization", "原组织")
    person = await record(client, "contact", "修改关联测试")
    edge = (await attribute(client, person, "contact.organization", {"type": "organization", "id": first["entity"]["id"]})).json()["data"]
    result = await client.patch(f"/api/chat/memory-items/{edge['memory_item_id']}", json={
        "expected_version": 1, "content": json.dumps({"type": "organization", "id": str(uuid4())})})
    assert result.status_code == 404
    history = (await client.get(f"{ROOT}/assertions/{edge['id']}/revisions")).json()["data"]
    assert len(history) == 1 and history[0]["version"] == 1
    second = await record(client, "organization", "更新后的组织")
    result = await client.patch(f"/api/chat/memory-items/{edge['memory_item_id']}", json={
        "expected_version": 1, "content": json.dumps({"type": "organization", "id": second["entity"]["id"]})})
    assert result.status_code == 200 and result.json()["data"]["structured"]
    current = next(a for a in (await client.get(ROOT)).json()["data"]["assertions"] if a["id"] == edge["id"])
    assert current["display_value"] == "更新后的组织" and current["version"] == 2


async def test_project_revocation_redacts_cached_relation_labels(client):
    from sqlalchemy import select

    from backend.models import ProjectMembership
    p = await project(client)
    reader = await role_client(client, p["id"], "viewer", "relation-revoke@example.com")
    try:
        person = await record(reader, "contact", "个人项目联系人")
        edge = (await attribute(reader, person, "contact.project", {"type": "project", "id": p["id"]})).json()["data"]
        me = (await reader.get("/api/auth/me")).json()["data"]
        async with SessionLocal() as session:
            membership = await session.scalar(select(ProjectMembership).where(
                ProjectMembership.project_id == p["id"], ProjectMembership.user_id == me["id"]))
            membership.status = "revoked"
            await session.commit()
        data = (await reader.get(ROOT)).json()["data"]
        current = next(a for a in data["assertions"] if a["id"] == edge["id"])
        assert not current["effective"] and not current["reference_available"]
        assert "reference_label" not in current["sources"][0]
        history = (await reader.get(f"{ROOT}/assertions/{edge['id']}/revisions")).json()["data"]
        assert "reference_label" not in history[0]["source"]
    finally:
        await reader.aclose()


async def test_personal_field_gap_does_not_fall_back_to_project_knowledge(client, monkeypatch):
    p = await project(client)
    await record(client, "contact", "缺字段联系人")

    async def forbidden(*args, **kwargs):
        raise AssertionError("Personal gaps must not query shared knowledge")
    monkeypatch.setattr("backend.project_memory.chat_evidence", forbidden)
    result = await send(client, await new_chat(client, p["id"]), "缺字段联系人的沟通偏好是什么？")
    assert result.status_code == 200, result.text
    assert result.json()["data"]["messages"][-1]["mode"] == "blocked"


async def test_project_conversation_does_not_recall_foreign_project_relation(client):
    first, second = await project(client), await project(client)
    person = await record(client, "contact", "项目边界联系人")
    assert (await attribute(client, person, "contact.project", {"type": "project", "id": second["id"]})).status_code == 200
    chat = await new_chat(client, first["id"])
    result = await send(client, chat, "项目边界联系人关联哪个项目？")
    assert result.json()["data"]["messages"][-1]["mode"] == "blocked"


async def test_explicit_names_do_not_match_shorter_names_or_unknown_contacts(client):
    from backend.entity_memory_recall import coverage
    assert coverage("如何添加个人联系人？", []) is None
    assert coverage("什么是沟通偏好？", []) is None
    short = await record(client, "contact", "林")
    full = await record(client, "contact", "林顾问")
    await attribute(client, short, "contact.communication", "短姓名独立记录")
    await attribute(client, full, "contact.communication", "完整姓名对应记录")
    chat = await new_chat(client)
    result = await send(client, chat, "林顾问的沟通偏好是什么？")
    chat = result.json()["data"]
    assert "完整姓名对应记录" in chat["messages"][-1]["answer"]
    assert "短姓名独立记录" not in chat["messages"][-1]["answer"]
    async with SessionLocal() as session:
        row = await session.get(ChatConversation, chat["id"])
        user = SimpleNamespace(user_id=row.user_id, tenant_id=row.tenant_id)
        memo = await effective_memory(session, user, row, "", question="根据林顾问的沟通偏好写一封邮件")
        assert "完整姓名对应记录" in memo and "短姓名独立记录" not in memo
    result = await send(client, chat, "不存在的陈顾问的沟通偏好是什么？")
    assert result.json()["data"]["messages"][-1]["mode"] == "blocked"
