"""Live answers must come from scoped SQL, independently of document retrieval."""
import json
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from backend.config import get_settings
from backend.db import SessionLocal
from backend.models import Project, ProjectDocument, ProjectTask
from backend.tests.test_api import project, project_body, role_client
from backend.tests.test_chat import new_chat, send


def live(response):
    assert response.status_code == 200, response.text
    chat = response.json()["data"]
    message = chat["messages"][-1]
    source = next(c for c in message["citations"] if c["kind"] == "runtime")
    return chat, json.loads(source["text"]), message


async def seed_tasks(client, p, *, count=1):
    me = (await client.get("/api/auth/me")).json()["data"]
    async with SessionLocal() as session:
        tasks = [ProjectTask(project_id=p["id"], tenant_id=me["tenant_id"],
            title="数据迁移" if index == 0 else f"迁移任务 {index}",
            assignee_id=me["id"], created_by=me["id"], due_date="2000-01-01") for index in range(count)]
        session.add_all(tasks)
        await session.commit()
        return tasks, me


async def test_live_fields_work_with_real_rag_offline_and_follow_updates(client, monkeypatch):
    from backend import chat, retrieval_sources

    p = await project(client)
    tasks, me = await seed_tasks(client, p)
    conversation = await new_chat(client, p["id"])
    # Fail loudly if either retrieval branch runs. Real-RAG mode must not force
    # embeddings, OpenSearch or a generator just to answer an exact field query.
    monkeypatch.setattr(get_settings(), "rag_mode", "real")
    monkeypatch.setattr(get_settings(), "model_mode", "deterministic")
    broken = AsyncMock(side_effect=AssertionError("RAG must not run"))
    monkeypatch.setattr(chat, "retrieve", broken)
    monkeypatch.setattr(retrieval_sources, "retrieve", broken)
    conversation, snapshot, message = live(await send(client, conversation, "这个项目谁负责？"))
    assert snapshot["projects"][0]["owner"]["id"] == me["id"]
    assert me["display_name"] in message["answer"]
    conversation, snapshot, message = live(await send(client, conversation, "上线日期是哪天？"))
    assert snapshot["projects"][0]["brief"]["target_go_live_date"] == project_body()["target_go_live_date"]
    assert project_body()["target_go_live_date"] in message["answer"]
    conversation, snapshot, message = live(await send(client, conversation, "数据迁移任务由谁负责？"))
    assert snapshot["tasks"]["count"] == 1
    assert snapshot["tasks"]["items"][0]["assignee_id"] == me["id"]
    assert "数据迁移" in message["answer"] and "2000-01-01" in message["answer"]
    changed = await client.put(f"/api/projects/{p['id']}/tasks/{tasks[0].id}", json={
        "expected_version": tasks[0].version, "title": "数据迁移", "due_date": "2099-01-01", "assignee_id": None})
    assert changed.status_code == 200, changed.text
    conversation, snapshot, message = live(await send(client, conversation, "数据迁移任务截止日期是哪天？"))
    assert snapshot["tasks"]["items"][0]["due_date"] == "2099-01-01"
    assert "2099-01-01" in message["answer"] and "未分配" in message["answer"]
    broken.assert_not_called()


async def test_counts_are_not_limited_by_task_pages_and_follow_status_changes(client):
    p = await project(client)
    tasks, _ = await seed_tasks(client, p, count=27)
    async with SessionLocal() as session:
        done = await session.get(ProjectTask, tasks[-1].id)
        done.status = "done"
        future = await session.get(ProjectTask, tasks[-2].id)
        future.due_date = "2099-01-01"
        await session.commit()
    conversation, snapshot, message = live(await send(client, await new_chat(client, p["id"]), "逾期任务有几项，请列出详情？"))
    assert snapshot["tasks"]["count"] == snapshot["tasks"]["overdue_count"] == 25
    assert len(snapshot["tasks"]["items"]) == 20 and snapshot["tasks"]["truncated"]
    assert "25 项" in message["answer"] and "前20项" in message["answer"]
    async with SessionLocal() as session:
        task = await session.get(ProjectTask, tasks[0].id)
        task.status = "done"
        await session.commit()
    _, snapshot, _ = live(await send(client, conversation, "逾期任务有几项？"))
    assert snapshot["tasks"]["count"] == 24
    assert snapshot["tasks"]["items"] == [] and not snapshot["tasks"]["truncated"]


async def test_task_queries_respect_project_membership_and_unknown_codes(client):
    visible, hidden = await project(client), await project(client)
    await seed_tasks(client, visible, count=2)
    await seed_tasks(client, hidden, count=3)
    viewer = await role_client(client, visible["id"], "viewer", "live-viewer@example.com")
    try:
        conversation, snapshot, _ = live(await send(viewer, await new_chat(viewer), "当前逾期任务有几项，请列出详情？"))
        assert snapshot["tasks"]["count"] == 2
        assert {task["project_id"] for task in snapshot["tasks"]["items"]} == {visible["id"]}
        conversation, snapshot, _ = live(await send(viewer, conversation, "我的逾期任务有几项？"))
        assert snapshot["tasks"]["count"] == 0
        _, snapshot, _ = live(await send(viewer, conversation, "XL-99999 当前逾期任务有几项？"))
        assert snapshot["matched_projects"] == snapshot["tasks"]["count"] == 0
    finally:
        await viewer.aclose()


async def test_exact_project_count_and_named_old_project_before_detail_limit(client):
    me = (await client.get("/api/auth/me")).json()["data"]
    async with SessionLocal() as session:
        session.add_all([Project(tenant_id=me["tenant_id"], name=f"LIVE-{i}｜项目", customer_name="客户",
            created_by=me["id"], owner_user_id=me["id"]) for i in range(60)])
        await session.commit()
    conversation, snapshot, message = live(await send(client, await new_chat(client), "我有多少个项目？"))
    assert snapshot["matched_projects"] == 60 and len(snapshot["projects"]) == 6
    assert "60 个项目" in message["answer"]
    conversation, snapshot, _ = live(await send(client, conversation, "LIVE-0 项目谁负责？"))
    assert snapshot["matched_projects"] == 1
    assert snapshot["projects"][0]["project"] == "LIVE-0｜项目"
    _, snapshot, _ = live(await send(client, conversation, "LIVE-10项目谁负责？"))
    assert snapshot["matched_projects"] == 1
    assert snapshot["projects"][0]["project"] == "LIVE-10｜项目"


async def test_live_date_changes_are_read_without_semantic_index(client):
    p = await project(client)
    conversation, _, _ = live(await send(client, await new_chat(client, p["id"]), "上线日期是哪天？"))
    async with SessionLocal() as session:
        doc = await session.scalar(select(ProjectDocument).where(ProjectDocument.project_id == p["id"]))
        doc.content = {**doc.content, "target_go_live_date": "2027-02-01"}
        await session.commit()
    _, snapshot, message = live(await send(client, conversation, "上线日期是哪天？"))
    assert snapshot["projects"][0]["brief"]["target_go_live_date"] == "2027-02-01"
    assert "2027-02-01" in message["answer"]


async def test_mixed_question_still_retrieves_business_evidence(client, monkeypatch):
    from backend import chat

    p = await project(client)
    retrieval = AsyncMock(return_value=[{"id": "rule", "title": "逾期规范", "text": "逾期需要负责人确认。"}])
    monkeypatch.setattr(chat, "retrieve", retrieval)
    response = await send(client, await new_chat(client, p["id"]), "当前项目状态是什么，规范要求如何处理逾期任务？")
    assert response.status_code == 200, response.text
    retrieval.assert_awaited_once()
    assert any(source["id"] == "rule" for source in response.json()["data"]["messages"][-1]["citations"])


@pytest.mark.parametrize("query,direct", [
    ("这个项目谁负责？", True), ("上线日期是哪天？", True), ("逾期任务有几项？", True),
    ("公司管理员和项目经理的权限角色有什么区别", False),
    ("为什么这个项目现在延期，方案建议是什么？", False),
    ("如何修改任务负责人？", False), ("迁移范围和验收标准是什么？", False),
    ("它当前状态是什么？", False),
    ("当前任务风险有哪些？", False), ("数据迁移任务是什么？", False),
])
def test_route_keeps_documentary_and_ambiguous_questions(query, direct):
    from backend.chat_runtime_query import runtime_query
    assert runtime_query(query).direct is direct


async def test_native_planner_and_private_embedding_are_not_needed_for_live_queries(monkeypatch):
    from types import SimpleNamespace

    from backend import chat_history, chat_tools, retrieval_models

    monkeypatch.setattr(get_settings(), "rag_mode", "real")
    monkeypatch.setattr(get_settings(), "model_mode", "real")
    monkeypatch.setattr(get_settings(), "chat_history_enabled", True)
    monkeypatch.setattr(get_settings(), "model_api_style", "chat_completions")
    tool = AsyncMock(return_value=[{"kind": "runtime", "id": "live", "text": "live"}])
    monkeypatch.setattr(chat_tools, "call_tool", tool)
    row = SimpleNamespace(id="fixed", version=1, messages=[{"question": f"历史问题 {i}"} for i in range(12)])
    result = [item async for item in chat_tools.tool_context(None, row, None, "逾期任务有几项？", {})]
    assert result[0]["route"] == "runtime"
    tool.assert_awaited_once()
    embedding = AsyncMock(side_effect=AssertionError("private embeddings must not run"))
    monkeypatch.setattr(retrieval_models, "embeddings", embedding)
    await chat_history.recall_history(None, row, "逾期任务有几项？")
    embedding.assert_not_called()
