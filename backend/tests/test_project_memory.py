"""Behavioral acceptance for shared memory, authorization and frozen planning inputs."""
import asyncio
import json
import time
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine, inspect, select

from backend.chat_models import ChatConversation
from backend.config import get_settings
from backend.db import SessionLocal
from backend.intelligence import request_payload
from backend.main import app
from backend.models import (
    AgentRun,
    KnowledgeDocument,
    Project,
    ProjectCollaboration,
    Tenant,
    TenantMembership,
    User,
)
from backend.project_memory import (
    capture_memory,
    chat_evidence,
    planning_memory,
    validate_chat_evidence,
)
from backend.project_memory_models import (
    MemoryRecallEvent,
    ProjectMemoryCandidate,
    ProjectMemoryItem,
    ProjectMemoryRevision,
)
from backend.project_planning.schemas import Routing
from backend.retrieval_sources import authorized_sources, current, index_source, retrieve
from backend.retrieval_sources_models import RetrievalSource
from backend.run_snapshots import RunSnapshot, inputs
from backend.security import hash_password
from backend.tests.planning_helpers import create, headers
from backend.tests.test_api import role_client
from backend.tests.test_chat import new_chat, send
from backend.tests.test_project_planning import post, start


@pytest.fixture(autouse=True)
def memory_enabled(monkeypatch):
    monkeypatch.setattr(get_settings(), "project_memory_enabled", True)
    monkeypatch.setattr(get_settings(), "model_mode", "deterministic")
    monkeypatch.setattr(get_settings(), "rag_mode", "mock")


def proposal(**extra):
    return {"key": "implementation.phase1.scope", "title": "首期实施范围", "kind": "constraint",
        "content": "首期只覆盖采购与库存，不包含财务模块。", **extra}


async def submit(client, project, **extra):
    response = await client.post(f"/api/projects/{project['id']}/memory-candidates", headers=headers(), json=proposal(**extra))
    assert response.status_code == 200, response.text
    return response.json()["data"]


async def publish(client, reviewer, project, **extra):
    candidate = await submit(client, project, **extra)
    response = await reviewer.post(f"/api/projects/{project['id']}/memory-candidates/{candidate['id']}/approve", headers=headers(),
        json={"expected_version": candidate["version"], "expected_item_version": candidate["expected_item_version"]})
    assert response.status_code == 200, response.text
    return response.json()["data"]["memory_item_id"]


async def test_confirmation_is_independent_idempotent_and_candidates_do_not_affect_chat(client):
    project = await create(client)
    reviewer = await role_client(client, project["id"], "approver", "memory-approver@example.com")
    viewer = await role_client(client, project["id"], "viewer", "memory-viewer@example.com")
    try:
        candidate = await submit(client, project)
        assert (await client.get(f"/api/projects/{project['id']}/memory-items")).json()["data"]["items"] == []
        assert (await viewer.get(f"/api/projects/{project['id']}/memory-candidates")).json()["data"] == []
        assert (await viewer.post(f"/api/projects/{project['id']}/memory-candidates", headers=headers(), json=proposal())).status_code == 403
        url = f"/api/projects/{project['id']}/memory-candidates/{candidate['id']}/approve"
        body = {"expected_version": 1, "expected_item_version": 0}
        assert (await client.post(url, headers=headers(), json=body)).status_code == 403
        token = headers()
        result = await reviewer.post(url, headers=token, json=body)
        assert result.status_code == 200, result.text
        assert (await reviewer.post(url, headers=token, json=body)).json() == result.json()
        assert (await reviewer.post(url, headers=token, json={**body, "comment": "different"})).status_code == 409
        assert (await reviewer.post(url, headers=headers(), json=body)).status_code == 409
        rows = (await viewer.get(f"/api/projects/{project['id']}/memory-items")).json()["data"]["items"]
        assert rows[0]["content"] == proposal()["content"] and rows[0]["version"] == 1
        async with SessionLocal() as session:
            assert len(list(await session.scalars(select(ProjectMemoryRevision)))) == 1
            source = await session.scalar(select(RetrievalSource).where(RetrievalSource.kind == "project_memory"))
            assert source.phase == "pending" and source.active
    finally:
        await reviewer.aclose()
        await viewer.aclose()


async def test_cross_conversation_recall_revocation_and_late_model_result(client):
    project = await create(client)
    reviewer = await role_client(client, project["id"], "approver", "memory-approver@example.com")
    try:
        identifier = await publish(client, reviewer, project)
        chat = await new_chat(client, project["id"])
        response = await send(client, chat, "首期实施范围是什么？")
        assert response.status_code == 200, response.text
        saved = response.json()["data"]
        assert saved["messages"][-1]["memory_usage"][0]["id"] == identifier
        assert any(c["kind"] == "project_memory" for c in saved["messages"][-1]["citations"])
        async with SessionLocal() as session:
            row = await session.get(ChatConversation, chat["id"])
            user = SimpleNamespace(user_id=row.user_id, tenant_id=row.tenant_id, session_context="customer", company_role_code="company_admin")
            selected = await chat_evidence(session, row, user, "完全不相关的字词")
            assert selected and selected[0]["required"]
            source = await session.scalar(select(RetrievalSource).where(RetrievalSource.origin_id == identifier))
            await index_source(session, source)
            await session.commit()
        revoked = await reviewer.post(f"/api/projects/{project['id']}/memory-items/{identifier}/revoke", headers=headers(),
            json={"expected_version": 1, "reason": "项目范围调整，等待新确认"})
        assert revoked.status_code == 200, revoked.text
        async with SessionLocal() as session:
            row = await session.get(ChatConversation, chat["id"])
            assert await chat_evidence(session, row, user, "采购") == []
            with pytest.raises(HTTPException) as error:
                await validate_chat_evidence(session, row, user, selected)
            assert error.value.status_code == 409
            source = await session.scalar(select(RetrievalSource).where(RetrievalSource.origin_id == identifier))
            assert not await current(session, source)
            assert not await authorized_sources(session, user.tenant_id, project_ids=[project["id"]])
        usage = (await client.get(f"/api/projects/{project['id']}/memory-usage")).json()["data"]
        assert len(usage) == 1 and usage[0]["selected"][0]["id"] == identifier
        assert (await reviewer.get(f"/api/projects/{project['id']}/memory-usage")).json()["data"] == []
        assert (await client.delete(f"/api/chat/conversations/{chat['id']}")).status_code == 200
        async with SessionLocal() as session:
            assert list(await session.scalars(select(MemoryRecallEvent))) == []
            assert await session.get(ProjectMemoryItem, identifier)
    finally:
        await reviewer.aclose()


async def test_revisions_require_current_base_and_preserve_history(client):
    project = await create(client)
    reviewer = await role_client(client, project["id"], "approver", "memory-approver@example.com")
    try:
        identifier = await publish(client, reviewer, project)
        body = {**proposal(content="首期改为采购模块，库存留待二期。"), "expected_version": 1}
        url = f"/api/projects/{project['id']}/memory-items/{identifier}"
        result = await client.patch(url, headers=headers(), json=body)
        assert result.status_code == 200, result.text
        candidate = result.json()["data"]
        # Publishing is separate from proposing a revision.
        assert (await client.get(f"/api/projects/{project['id']}/memory-items")).json()["data"]["items"][0]["version"] == 1
        approved = await reviewer.post(f"/api/projects/{project['id']}/memory-candidates/{candidate['id']}/approve", headers=headers(),
            json={"expected_version": 1, "expected_item_version": 1})
        assert approved.status_code == 200, approved.text
        assert (await client.patch(url, headers=headers(), json=body)).status_code == 409
        history = (await client.get(url + "/revisions")).json()["data"]
        assert [r["version"] for r in history] == [2, 1]
        assert history[1]["payload"]["content"] == proposal()["content"]
        assert history[0]["payload"]["content"] == body["content"]
        duplicate = await submit(client, project)
        assert duplicate["status"] == "accepted"  # suppressed, not re-proposed each turn
    finally:
        await reviewer.aclose()


async def test_expiry_recheck_and_document_source_invalidation(client):
    project = await create(client)
    reviewer = await role_client(client, project["id"], "approver", "memory-approver@example.com")
    try:
        async with SessionLocal() as session:
            owner = (await client.get("/api/auth/me")).json()["data"]["tenant_id"]
            document = KnowledgeDocument(tenant_id=owner, project_id=project["id"], title="范围说明", version=1,
                module="scope", source="user", license="private", body="采购与库存为首期范围。", active=True)
            session.add(document)
            await session.commit()
            document_id = document.id
        candidate = await submit(client, project, source={"kind": "document", "id": document_id, "version": 1, "quote": "采购与库存"})
        async with SessionLocal() as session:
            document = await session.get(KnowledgeDocument, document_id)
            document.body = "来源已变更"
            await session.commit()
        assert (await reviewer.post(f"/api/projects/{project['id']}/memory-candidates/{candidate['id']}/approve", headers=headers(),
            json={"expected_version": 1})).status_code == 409
        identifier = await publish(client, reviewer, project, key="resource.window", review_at=time.time()+86400)
        async with SessionLocal() as session:
            item = await session.get(ProjectMemoryItem, identifier)
            item.review_at = time.time() - 1
            await session.commit()
            project_row = SimpleNamespace(id=project["id"])
            assert (await capture_memory(session, project_row))["items"] == []
        visible = (await client.get(f"/api/projects/{project['id']}/memory-items")).json()["data"]["items"]
        assert visible[0]["effective"] is False
    finally:
        await reviewer.aclose()


async def test_frozen_plan_manifest_detects_additions_and_prevents_confirmation(client):
    project = await create(client)
    reviewer = await role_client(client, project["id"], "approver", "memory-approver@example.com")
    try:
        identifier = await publish(client, reviewer, project)
        run = await start(client, project)
        async with SessionLocal() as session:
            original = await session.scalar(select(RunSnapshot).where(RunSnapshot.run_id == run["id"], RunSnapshot.kind == "input"))
            assert original.payload["project_memory"]["manifest"][0]["id"] == identifier
            token = planning_memory.set({**original.payload["project_memory"], "evidence_id": original.id})
            try:
                _, payload = request_payload("制定计划", {"input_id": original.id}, Routing)
                assert "首期只覆盖采购与库存" in payload["input"]
                assert json.loads(payload["input"])["project_memory"]["evidence_id"] == original.id
            finally:
                planning_memory.reset(token)
        await publish(client, reviewer, project, key="implementation.newconstraint", content="必须先通过试点再推广。")
        response = await post(client, run, "submit")
        assert response.status_code == 409 and "共享知识" in response.text
        async with SessionLocal() as session:
            row = await session.get(AgentRun, run["id"])
            with pytest.raises(HTTPException):
                await inputs(session, row)
    finally:
        await reviewer.aclose()


async def test_private_excerpt_requires_ownership_and_stays_detached_after_delete(client):
    project = await create(client)
    reviewer = await role_client(client, project["id"], "approver", "memory-approver@example.com")
    try:
        chat = await new_chat(client, project["id"])
        saved = (await send(client, chat, "确定首期只覆盖采购模块。其他私人讨论不得公开。")).json()["data"]
        from backend.conversation_state import message_id
        message = saved["messages"][0]
        source = {"kind": "conversation", "id": chat["id"], "message_id": message_id(message, 0), "quote": "确定首期只覆盖采购模块。"}
        bad = await reviewer.post(f"/api/projects/{project['id']}/memory-candidates", headers=headers(), json=proposal(source=source))
        assert bad.status_code == 403  # approver has no proposal permission
        candidate = await submit(client, project, source=source)
        assert chat["id"] not in json.dumps(candidate) and "其他私人讨论" not in json.dumps(candidate, ensure_ascii=False)
        assert (await client.delete(f"/api/chat/conversations/{chat['id']}")).status_code == 200
        result = await reviewer.post(f"/api/projects/{project['id']}/memory-candidates/{candidate['id']}/approve", headers=headers(), json={"expected_version": 1})
        assert result.status_code == 200, result.text
    finally:
        await reviewer.aclose()


async def collaborating_admin(project_id):
    async with SessionLocal() as session:
        tenant = Tenant(name="协作公司", slug="memory-collaborator")
        user = User(email="collab-memory@example.com", display_name="协作管理员", account_type="customer", password_hash=hash_password("Collaborator123"))
        session.add_all([tenant, user])
        await session.flush()
        session.add_all([TenantMembership(tenant_id=tenant.id, user_id=user.id, role="tenant_admin", company_role_code="company_admin"),
            ProjectCollaboration(project_id=project_id, owner_tenant_id=(await session.get(Project, project_id)).tenant_id,
                tenant_id=tenant.id, status="active", invited_by=user.id)])
        await session.commit()
    other = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    response = await other.post("/api/auth/login", json={"email": "collab-memory@example.com", "password": "Collaborator123"})
    assert response.status_code == 200, response.text
    other.headers["X-CSRF-Token"] = other.cookies.get("saas_csrf")
    return other, tenant.id


async def test_company_audience_does_not_leak_to_collaborator_or_plan(client):
    project = await create(client)
    reviewer = await role_client(client, project["id"], "approver", "memory-approver@example.com")
    other, tenant_id = await collaborating_admin(project["id"])
    try:
        public = await publish(client, reviewer, project)
        private = await publish(client, reviewer, project, key="internal.cost", content="公司内部成本为 8000 元。", audience="company")
        rows = (await other.get(f"/api/projects/{project['id']}/memory-items")).json()["data"]["items"]
        assert [r["id"] for r in rows] == [public]
        assert (await other.get(f"/api/projects/{project['id']}/memory-items/{private}/revisions")).status_code == 404
        async with SessionLocal() as session:
            assert [r["id"] for r in (await capture_memory(session, SimpleNamespace(id=project["id"])))["items"]] == [public]
            sources = await authorized_sources(session, tenant_id, project_ids=[project["id"]])
            assert private not in [s.origin_id for s in sources]
            collaboration = await session.scalar(select(ProjectCollaboration).where(ProjectCollaboration.tenant_id == tenant_id))
            collaboration.status = "revoked"
            await session.commit()
        assert (await other.get(f"/api/projects/{project['id']}/memory-items")).status_code == 404
    finally:
        await reviewer.aclose()
        await other.aclose()


async def test_rejected_candidate_suppression_expired_candidates_and_disabled_feature(client, monkeypatch):
    project = await create(client)
    candidate = await submit(client, project)
    url = f"/api/projects/{project['id']}/memory-candidates/{candidate['id']}"
    result = await client.post(url + "/reject", headers=headers(), json={"expected_version": 1})
    assert result.status_code == 200
    assert (await submit(client, project))["status"] == "rejected"
    candidate = await submit(client, project, key="new.item")
    async with SessionLocal() as session:
        row = await session.get(ProjectMemoryCandidate, candidate["id"])
        row.expires_at = time.time() - 1
        await session.commit()
    assert (await client.post(f"/api/projects/{project['id']}/memory-candidates/{candidate['id']}/reject", headers=headers(), json={"expected_version": 1})).status_code == 409
    monkeypatch.setattr(get_settings(), "project_memory_enabled", False)
    assert (await client.get(f"/api/projects/{project['id']}/memory-items")).status_code == 404


async def test_hybrid_source_metadata_and_stale_index_filter(client):
    project = await create(client)
    reviewer = await role_client(client, project["id"], "approver", "memory-approver@example.com")
    try:
        identifier = await publish(client, reviewer, project, kind="method")
        tenant_id = (await client.get("/api/auth/me")).json()["data"]["tenant_id"]
        user_id = (await client.get("/api/auth/me")).json()["data"]["id"]
        async with SessionLocal() as session:
            source = await session.scalar(select(RetrievalSource).where(RetrievalSource.origin_id == identifier))
            await index_source(session, source)
            await session.commit()
            hits = await retrieve(session, tenant_id, "采购库存", project_ids=[project["id"]], user_id=user_id, include_knowledge=False)
            assert hits and hits[0]["memory_id"] == identifier and hits[0]["kind"] == "project_memory"
            row = await session.get(ProjectMemoryItem, identifier)
            row.status = "revoked"
            await session.commit()  # deliberately bypass the index update hook
            assert await retrieve(session, tenant_id, "采购库存", project_ids=[project["id"]], user_id=user_id, include_knowledge=False) == []
    finally:
        await reviewer.aclose()


def test_memory_migration_roundtrip_and_schema_match(tmp_path):
    from backend.tests.test_planning_only_migration import migrate
    path = tmp_path / "project-memory.db"
    migrate(path, "0038_planning_guard")
    migrate(path, "0039_project_memory")
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    schema = inspect(engine)
    for model in (ProjectMemoryItem, ProjectMemoryCandidate, ProjectMemoryRevision, MemoryRecallEvent):
        assert set(model.__table__.columns.keys()) == {c["name"] for c in schema.get_columns(model.__tablename__)}
    engine.dispose()
    migrate(path, "0038_planning_guard", "downgrade")
    migrate(path, "0039_project_memory")


async def test_private_draft_opt_in_share_confirmation_and_source_deletion(client, monkeypatch):
    from backend.chat_models import MemoryPreference
    from backend.conversation_state import user_messages
    from backend.project_memory import extract_private_drafts
    from backend.worker import actor_context
    for flag in ("chat_memory_items_enabled", "chat_memory_candidates_enabled"):
        monkeypatch.setattr(get_settings(), flag, True)
    project = await create(client)
    reviewer = await role_client(client, project["id"], "approver", "memory-approver@example.com")
    try:
        chat = await new_chat(client, project["id"])
        assert (await send(client, chat, "首期实施必须先经过试点。可能下月上线？")).status_code == 200
        async with SessionLocal() as session:
            row = await session.get(ChatConversation, chat["id"])
            user = await actor_context(session, SimpleNamespace(actor_id=row.user_id, tenant_id=row.tenant_id))
            await extract_private_drafts(session, row, user_messages(row.messages), user)
            assert list(await session.scalars(select(ProjectMemoryCandidate))) == []
            session.add(MemoryPreference(tenant_id=row.tenant_id, user_id=row.user_id, auto_extract=False, auto_project_extract=True))
            await session.flush()
            await extract_private_drafts(session, row, user_messages(row.messages), user)
            await extract_private_drafts(session, row, user_messages(row.messages), user)
            await session.commit()
        drafts = (await client.get(f"/api/projects/{project['id']}/memory-candidates")).json()["data"]
        assert len(drafts) == 1 and drafts[0]["status"] == "draft"
        assert (await reviewer.get(f"/api/projects/{project['id']}/memory-candidates")).json()["data"] == []
        assert (await client.get(f"/api/projects/{project['id']}/memory-items")).json()["data"]["items"] == []
        result = await client.post(f"/api/projects/{project['id']}/memory-drafts/{drafts[0]['id']}/submit", headers=headers(), json={"expected_version": 1})
        assert result.status_code == 200, result.text
        assert "conversation_id" not in json.dumps(result.json())
        shared = (await reviewer.get(f"/api/projects/{project['id']}/memory-candidates")).json()["data"]
        assert shared[0]["status"] == "pending"
        result = await reviewer.post(f"/api/projects/{project['id']}/memory-candidates/{drafts[0]['id']}/approve", headers=headers(), json={"expected_version": 2})
        assert result.status_code == 200, result.text
        async with SessionLocal() as session:
            row = await session.get(ChatConversation, chat["id"])
            more = [{"id": "new-source", "text": "二期实施不得绕过验收。", "turn": 2}]
            await extract_private_drafts(session, row, more, user)
            await session.commit()
        assert (await client.delete(f"/api/chat/conversations/{chat['id']}")).status_code == 200
        remaining = (await client.get(f"/api/projects/{project['id']}/memory-candidates")).json()["data"]
        assert len(remaining) == 1 and remaining[0]["status"] == "accepted"
    finally:
        await reviewer.aclose()


async def test_concurrent_revisions_only_publish_one_current_version(client):
    project = await create(client)
    reviewer = await role_client(client, project["id"], "approver", "memory-approver@example.com")
    try:
        identifier = await publish(client, reviewer, project)
        candidates = []
        for content in ("首期只覆盖采购。", "首期只覆盖库存。"):
            result = await client.patch(f"/api/projects/{project['id']}/memory-items/{identifier}", headers=headers(),
                json={**proposal(content=content), "expected_version": 1})
            assert result.status_code == 200, result.text
            candidates.append(result.json()["data"])
        results = await asyncio.gather(*(reviewer.post(f"/api/projects/{project['id']}/memory-candidates/{c['id']}/approve",
            headers=headers(), json={"expected_version": 1, "expected_item_version": 1}) for c in candidates))
        assert sorted(r.status_code for r in results) == [200, 409]
        history = (await client.get(f"/api/projects/{project['id']}/memory-items/{identifier}/revisions")).json()["data"]
        assert [r["version"] for r in history] == [2, 1]
    finally:
        await reviewer.aclose()


async def test_search_outage_uses_confirmed_knowledge_and_runtime_query_uses_live_state(client, monkeypatch):
    from backend import chat as chat_module
    from backend import retrieval_sources
    project = await create(client)
    reviewer = await role_client(client, project["id"], "approver", "memory-approver@example.com")
    try:
        await publish(client, reviewer, project)
        chat = await new_chat(client, project["id"])
        async def unavailable(*args, **kwargs):
            raise HTTPException(503, "search unavailable")
        monkeypatch.setattr(get_settings(), "rag_mode", "real")
        monkeypatch.setattr(retrieval_sources, "retrieve", unavailable)
        monkeypatch.setattr(chat_module, "retrieve", unavailable)
        async with SessionLocal() as session:
            from backend.worker import actor_context
            row = await session.get(ChatConversation, chat["id"])
            user = await actor_context(session, SimpleNamespace(actor_id=row.user_id, tenant_id=row.tenant_id))
            sources = await chat_module.evidence(session, row, user, "首期采购范围")
            assert any(s.get("retrieval_degraded") and s["kind"] == "project_memory" for s in sources)
            sources = await chat_module.evidence(session, row, user, "当前项目的状态是什么？")
            assert sources and all(s["kind"] == "runtime" for s in sources)
    finally:
        await reviewer.aclose()
