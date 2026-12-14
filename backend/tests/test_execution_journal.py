import asyncio
import json
from datetime import timedelta
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError, OperationalError

from backend.db import SessionLocal
from backend.execution_journal import ExecutionEvent, ExecutionRecord, chat_execution_id
from backend.models import AgentRun, utcnow
from backend.project_planning import agents
from backend.tests.planning_helpers import create, headers
from backend.tests.test_api import role_client
from backend.tests.test_chat import new_chat, send, upload
from backend.tests.test_project_planning import approve, start


async def history(client, identifier, **params):
    response = await client.get(f"/api/executions/{identifier}/events", params=params)
    assert response.status_code == 200, response.text
    return response.json()["data"]


async def test_chat_failure_is_durable_and_retry_preserves_attempts(client, monkeypatch):
    from backend import chat_tools
    original = chat_tools.call_tool

    async def broken(*args):
        raise HTTPException(503, "provider-secret-canary")
    monkeypatch.setattr(chat_tools, "call_tool", broken)
    chat = await upload(client, await new_chat(client))
    request = str(uuid4())
    failed = await send(client, chat, request_id=request, stream=True)
    assert "event: error" in failed.text
    identifier = chat_execution_id(chat["id"], request)
    first = await history(client, identifier)
    assert first["status"] == "failed"
    assert any(e["role"] == "planner" and e["status"] == "completed" for e in first["events"])
    assert any(e["role"] == "search_authorized_context" and e["status"] == "failed" for e in first["events"])
    assert "provider-secret-canary" not in json.dumps(first)
    assert (await send(client, chat, "另一个问题", request_id=request)).status_code == 409
    monkeypatch.setattr(chat_tools, "call_tool", original)
    response = await send(client, chat, request_id=request)
    assert response.status_code == 200, response.text
    assert response.json()["data"]["messages"][0]["execution_id"] == identifier
    final = await history(client, identifier)
    assert final["status"] == "completed"
    assert {e["attempt"] for e in final["events"] if e["kind"] == "step"} == {1, 2}
    assert final["events"][:len(first["events"])] == first["events"]
    assert [e["sequence"] for e in final["events"]] == list(range(1, len(final["events"]) + 1))


async def test_answer_completion_event_rolls_back_with_failed_save(client, monkeypatch):
    from backend import chat_routes
    chat = await upload(client, await new_chat(client))
    request = str(uuid4())

    async def conflicting(*args, **kwargs):
        raise HTTPException(409, "对话版本冲突")
    monkeypatch.setattr(chat_routes, "save", conflicting)
    response = await send(client, chat, request_id=request, stream=True)
    assert "event: error" in response.text
    result = await history(client, chat_execution_id(chat["id"], request))
    assert result["status"] == "failed"
    assert not any(e["status"] == "completed" and (e["role"] == "answer" or e["kind"] == "execution") for e in result["events"])


async def test_incremental_history_sse_cursor_privacy_and_delete(client):
    project = await create(client)
    chat = await upload(client, await new_chat(client, project["id"]))
    response = await send(client, chat)
    assert response.status_code == 200, response.text
    identifier = response.json()["data"]["messages"][0]["execution_id"]
    first = await history(client, identifier, limit=2)
    assert first["has_more"] and len(first["events"]) == 2
    second = await history(client, identifier, after=first["cursor"])
    assert all(e["sequence"] > first["cursor"] for e in second["events"])
    stream = await client.get(f"/api/executions/{identifier}/stream", headers={"Last-Event-ID": str(first["cursor"])})
    received = [json.loads(line[6:]) for line in stream.text.splitlines() if line.startswith('data: {"id"')]
    assert received == second["events"]
    other = await role_client(client, project["id"], "viewer", "timeline-viewer@example.com")
    try:
        assert (await other.get(f"/api/executions/{identifier}/events")).status_code == 404
        assert (await other.get(f"/api/executions/{identifier}/stream")).status_code == 404
    finally:
        await other.aclose()
    assert (await client.delete(f"/api/chat/conversations/{chat['id']}")).status_code == 200
    async with SessionLocal() as session:
        assert await session.get(ExecutionRecord, identifier) is None
        assert not list(await session.scalars(select(ExecutionEvent).where(ExecutionEvent.execution_id == identifier)))


async def test_expired_chat_is_interrupted_and_old_attempt_is_fenced(client):
    from backend.chat_models import ChatConversation
    from backend.chat_progress import ChatProgress
    from backend.execution_journal import begin_chat, emit
    chat = await new_chat(client)
    async with SessionLocal() as session:
        row = await session.get(ChatConversation, chat["id"])
        identifier, attempt = await begin_chat(session, row, str(uuid4()), "问题")
        await emit(session, identifier, kind="step", status="running", title="生成回答")
        record = await session.get(ExecutionRecord, identifier)
        record.lease_until = utcnow() - timedelta(seconds=1)
        await session.commit()
    response = await client.get(f"/api/chat/conversations/{chat['id']}/executions")
    assert response.json()["data"][0]["status"] == "interrupted"
    result = await history(client, identifier)
    assert result["events"][-2]["status"] == "interrupted"
    async with SessionLocal() as session:
        with pytest.raises(HTTPException):
            await ChatProgress(session, identifier, attempt).check()


async def paused_planning(client, monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()
    original = agents.invoke

    async def paused(role, source, mode):
        if role == "business":
            entered.set()
            await release.wait()
        return await original(role, source, mode)
    monkeypatch.setattr(agents, "invoke", paused)
    project = await create(client)
    request = asyncio.create_task(client.post(f"/api/projects/{project['id']}/planning-runs", headers=headers(),
        json={"expected_project_version": project["version"]}))
    await asyncio.wait_for(entered.wait(), 10)
    async with SessionLocal() as session:
        run = await session.scalar(select(AgentRun).where(AgentRun.project_id == project["id"]))
        identifier = run.id
    return identifier, request, release


async def test_parallel_results_are_visible_before_all_roles_finish(client, monkeypatch):
    identifier, request, release = await paused_planning(client, monkeypatch)
    try:
        async def wait_completed():
            while True:
                result = await history(client, identifier)
                if any(e["role"] == "resources" and e["status"] == "completed" for e in result["events"]):
                    return result
                await asyncio.sleep(.03)
        result = await asyncio.wait_for(wait_completed(), 10)
        assert not request.done()
        business = [e for e in result["events"] if e["role"] == "business"]
        assert business[-1]["status"] == "running"
        resources = next(e for e in result["events"] if e["role"] == "resources" and e["status"] == "completed")
        assert resources["detail"]["duration_ms"] >= 0 and resources["detail"]["snapshot_id"]
    finally:
        release.set()
        response = await asyncio.wait_for(request, 15)
        assert response.status_code == 200, response.text


async def test_cancel_fences_late_model_results(client, monkeypatch):
    identifier, request, release = await paused_planning(client, monkeypatch)
    try:
        response = await client.post(f"/api/runs/{identifier}/cancel", headers=headers())
        assert response.status_code == 200, response.text
    finally:
        release.set()
        await asyncio.wait_for(request, 15)
    result = await history(client, identifier)
    assert result["status"] == "cancelled"
    business = [e for e in result["events"] if e["role"] == "business"]
    assert business[-1]["status"] == "cancelled"
    assert not any(e["status"] == "completed" for e in business)


async def test_validation_failure_is_not_success_and_retry_keeps_valid_results(client, monkeypatch):
    from backend.project_planning.schemas import Analysis
    from backend.tests.test_project_planning import post
    original, calls = agents.invoke, []
    invalid = True

    async def invoke(role, source, mode):
        calls.append(role)
        if role == "business" and invalid:
            return Analysis(summary="引用无效", findings=[{"text": "错误依据", "basis": "source", "evidence_ids": ["not-authorized"]}])
        return await original(role, source, mode)
    monkeypatch.setattr(agents, "invoke", invoke)
    run = await start(client, await create(client))
    assert run["status"] == "blocked"
    before = await history(client, run["id"])
    assert not any(e["role"] == "business" and e["status"] == "completed" for e in before["events"])
    invalid = False
    assert (await post(client, run, "retry")).status_code == 200
    after = await history(client, run["id"])
    assert len([e for e in after["events"] if e["role"] == "business" and e["status"] == "running"]) == 2
    assert calls.count("resources") == 1


async def test_delivery_and_public_events_do_not_expose_private_model_journals(client):
    from backend.run_snapshots import append
    project = await create(client)
    run = await approve(client, project, await start(client, project))
    async with SessionLocal() as session:
        await append(session, await session.get(AgentRun, run["id"]), "model_request", {"payload": "PRIVATE-CANARY"})
        await session.commit()
    result = await history(client, run["id"])
    assert result["status"] == "succeeded" and "PRIVATE-CANARY" not in json.dumps(result)
    delivery = next(e for e in result["events"] if e["kind"] == "planning_delivery")
    assert "实际成果验收由项目人员负责" in delivery["detail"]["summary"]
    async with SessionLocal() as session:
        with pytest.raises(IntegrityError):
            await session.execute(text("UPDATE execution_events SET title='changed' WHERE execution_id=:id"), {"id": run["id"]})


async def test_journal_failure_stops_before_tool_execution(client, monkeypatch):
    from backend import chat_tools, execution_journal
    chat = await new_chat(client)
    calls = []

    async def unavailable(*args, **kwargs):
        raise OperationalError("journal write", {}, Exception("secret-canary"))

    async def tool(*args, **kwargs):
        calls.append(True)
        return []

    monkeypatch.setattr(execution_journal, "emit", unavailable)
    monkeypatch.setattr(chat_tools, "call_tool", tool)
    response = await send(client, chat, stream=True)
    assert response.status_code == 503 and "执行记录暂时无法保存" in response.text
    assert not calls and "secret-canary" not in response.text


async def test_closing_chat_stream_keeps_interrupted_execution(client, monkeypatch):
    from backend import chat_pipeline
    from backend.chat_models import ChatConversation
    from backend.chat_progress import ChatProgress
    from backend.chat_stream import generate
    from backend.execution_journal import begin_chat, emit

    async def reply(*args):
        yield "step", {"summary": "正在执行"}
        await asyncio.Event().wait()

    monkeypatch.setattr(chat_pipeline, "reply", reply)
    chat = await new_chat(client)
    async with SessionLocal() as session:
        identifier, attempt = await begin_chat(session, await session.get(ChatConversation, chat["id"]), str(uuid4()), "测试中断")
        await emit(session, identifier, kind="step", status="running", title="未完成步骤")
        await session.commit()
        stream = generate(session, None, None, None, {}, "", ChatProgress(session, identifier, attempt))
        assert "event: step" in await anext(stream)
        await stream.aclose()
    result = await history(client, identifier)
    assert result["status"] == "interrupted" and result["events"][-2]["status"] == "interrupted"
