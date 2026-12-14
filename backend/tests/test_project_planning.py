import asyncio
import json
from collections import Counter
from copy import deepcopy

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import func, select

from backend.config import get_settings
from backend.db import SessionLocal
from backend.models import (
    AgentRun,
    Approval,
    KnowledgeDocument,
    Project,
    ProjectArtifact,
    ProjectTask,
    WorkflowOutbox,
)
from backend.project_planning import agents
from backend.project_planning.schemas import Issue, Plan, Question, Review
from backend.run_snapshots import RunSnapshot
from backend.tests.planning_helpers import create, headers
from backend.tests.test_api import project_body, role_client


async def start(client, project, **extra):
    response = await client.post(f"/api/projects/{project['id']}/planning-runs", headers=headers(),
        json={"expected_project_version": project["version"], **extra})
    assert response.status_code == 200, response.text
    identifier = response.json()["data"]["id"]
    return (await client.get(f"/api/planning-runs/{identifier}")).json()["data"]


async def post(client, run, operation, **extra):
    return await client.post(f"/api/planning-runs/{run['id']}/{operation}", headers=headers(),
        json={"expected_version": run["version"], **extra})


async def approve(client, project, run):
    response = await post(client, run, "submit")
    assert response.status_code == 200, response.text
    run = response.json()["data"]
    reviewer = await role_client(client, project["id"], "approver", "planning-approver@example.com")
    try:
        response = await post(reviewer, run, "confirm", decision="approved", comment="计划范围和假设已核对", approval_version=run["approval"]["version"])
        assert response.status_code == 200, response.text
        return (await client.get(f"/api/planning-runs/{run['id']}")).json()["data"]
    finally:
        await reviewer.aclose()


async def assert_no_implementation(session, project_id):
    from backend.models import Base
    assert not {"agent_actions", "saas_workspaces", "saas_members", "tool_executions", "import_jobs"} & set(Base.metadata.tables)
    assert await session.scalar(select(func.count()).select_from(ProjectTask)) == 0
    assert (await session.get(Project, project_id)).lifecycle_status == "in_progress"


async def test_seven_roles_deliver_plan_without_implementing_or_completing_project(client, monkeypatch):
    project = await create(client, "为客服系统制定实施计划，配置任务状态和提醒，并对接 CRM 接口、迁移历史数据，需要人员排期和验收标准。")
    run = await start(client, project)
    assert run["phase"] == "confirm" and run["planning_only"] and len(run["roles"]) == 7
    assert {r["id"] for r in run["roles"] if r["status"] == "completed"} == set(agents.AGENTS)
    assert not {"execute", "acceptance", "submit_result"} & set(run["allowed_actions"])
    assert run["review"]["verdict"] == "pass" and run["plan"]["tasks"][0]["owner_role"] == "项目负责人"
    assert all("tool" not in task for task in run["plan"]["tasks"])
    async with SessionLocal() as session:
        await assert_no_implementation(session, project["id"])
    run = await approve(client, project, run)
    assert run["status"] == "succeeded" and run["phase"] == "deliver" and run["artifact_id"]
    assert "revise" in run["allowed_actions"]
    content = await client.get(f"/api/artifacts/{run['artifact_id']}")
    assert content.status_code == 200 and "均为待人员实施" in content.text
    async with SessionLocal() as session:
        await assert_no_implementation(session, project["id"])
        rows = list(await session.scalars(select(Approval).where(Approval.run_id == run["id"])))
        assert len(rows) == 1 and rows[0].kind == "plan" and rows[0].payload["planning_only"]
    assert (await client.get(f"/api/projects/{project['id']}")).json()["data"]["can_start"] is True


async def test_role_routing_skips_unnecessary_specialists_and_parallelizes_selected_roles(client, monkeypatch):
    active, peak = 0, 0
    original = agents.invoke

    async def observed(role, source, mode):
        nonlocal active, peak
        if role in {"business", "resources"}:
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(.01)
            result = await original(role, source, mode)
            active -= 1
            return result
        return await original(role, source, mode)
    monkeypatch.setattr(agents, "invoke", observed)
    response = await client.post("/api/projects", headers=headers(), json={**project_body(), "name": "销售线下培训",
        "requirements_text": "组织销售团队开展线下业务培训，制定培训内容、人员分工、场地安排、时间计划和培训评估标准。",
        "acceptance_criteria": "培训内容及评估方法完整明确。", "migration_scope": "无需迁移"})
    project = response.json()["data"]
    run = await start(client, project)
    assert peak == 2
    assert {r["id"] for r in run["roles"] if r["status"] == "skipped"} == {"product", "data"}
    assert run["phase"] == "confirm"


async def test_questions_resume_only_affected_professional_and_preserve_answers(client, monkeypatch):
    original, calls = agents.invoke, Counter()

    async def questioned(role, source, mode):
        calls[role] += 1
        result = await original(role, source, mode)
        if role == "business" and "business_owner" not in source["answers"]:
            result.questions = [Question(id="business_owner", role="business", text="谁负责审核业务流程？", impact="决定计划中的责任分工。")]
        return result
    monkeypatch.setattr(agents, "invoke", questioned)
    project = await create(client)
    run = await start(client, project)
    assert run["questions"] and "answer" in run["allowed_actions"]
    resource_calls = calls["resources"]
    response = await post(client, run, "answers", answers={"business_owner": "不知道"})
    assert response.status_code == 200
    run = response.json()["data"]
    assert run["questions"] and calls["business"] == 1
    response = await post(client, run, "answers", answers={"business_owner": "客服主管负责业务流程审核。"})
    assert response.status_code == 200, response.text
    run = response.json()["data"]
    assert run["status"] == "preparing_materials" and run["awaiting_resume"] and not run["questions"]
    assert calls["business"] == 1 and calls["resources"] == resource_calls
    response = await post(client, run, "continue")
    assert response.status_code == 200, response.text
    run = (await client.get(f"/api/planning-runs/{run['id']}")).json()["data"]
    assert run["phase"] == "confirm"
    assert calls["business"] == 2 and calls["resources"] == resource_calls
    async with SessionLocal() as session:
        assert await session.scalar(select(RunSnapshot.id).where(RunSnapshot.run_id == run["id"], RunSnapshot.kind == "planning_answers"))
        await assert_no_implementation(session, project["id"])


async def test_independent_review_sends_defect_back_to_planner(client, monkeypatch):
    original, calls = agents.invoke, Counter()

    async def revision(role, source, mode):
        calls[role] += 1
        if role == "reviewer" and calls[role] == 1:
            return Review(verdict="revise", reason="需要补充验收标准的核对方法。", issues=[Issue(target="planner", detail="为每项任务补充可核对的验收说明。")])
        return await original(role, source, mode)
    monkeypatch.setattr(agents, "invoke", revision)
    run = await start(client, await create(client))
    assert run["phase"] == "confirm" and run["repair_count"] == 1
    assert calls["planner"] == calls["reviewer"] == 2
    assert calls["business"] == 1


async def test_review_reinvestigates_target_role_and_limit_does_not_reset(client, monkeypatch):
    original, calls = agents.invoke, Counter()

    async def failed(role, source, mode):
        calls[role] += 1
        if role == "reviewer":
            return Review(verdict="revise", reason="产品适配证据仍然不足。", issues=[Issue(target="product", detail="重新核实产品版本与需求适配的依据。")])
        return await original(role, source, mode)
    monkeypatch.setattr(agents, "invoke", failed)
    monkeypatch.setattr(get_settings(), "planning_max_repairs", 1)
    run = await start(client, await create(client))
    assert run["status"] == "blocked" and run["repair_count"] == 1
    assert calls["product"] == 2 and calls["business"] == 1
    response = await post(client, run, "retry")
    assert response.status_code == 200 and response.json()["data"]["status"] == "blocked"
    assert response.json()["data"]["repair_count"] == 1


async def test_plan_schema_rejects_cycles_and_execution_tool_fields(client):
    run = await start(client, await create(client))
    plan = deepcopy(run["plan"])
    plan["tasks"][0]["depends_on"] = [plan["tasks"][-1]["id"]]
    with pytest.raises(ValueError, match="循环"):
        Plan.model_validate(plan)
    plan = deepcopy(run["plan"])
    plan["tasks"][0]["tool"] = "apply_configuration"
    response = await client.put(f"/api/planning-runs/{run['id']}/plan", headers=headers(), json={"expected_version": run["version"], "plan": plan})
    assert response.status_code == 422


async def test_edit_requires_new_review_and_stale_versions_are_rejected(client, monkeypatch):
    original, count = agents.invoke, 0

    async def reviewed(role, source, mode):
        nonlocal count
        if role == "reviewer":
            count += 1
        return await original(role, source, mode)
    monkeypatch.setattr(agents, "invoke", reviewed)
    run = await start(client, await create(client))
    old_hash = run["plan_hash"]
    run["plan"]["title"] = "经负责人修改的具体实施计划"
    response = await client.put(f"/api/planning-runs/{run['id']}/plan", headers=headers(), json={"expected_version": run["version"], "plan": run["plan"]})
    assert response.status_code == 200, response.text
    edited = response.json()["data"]
    assert edited["revision"] == 2 and edited["plan_hash"] != old_hash and count == 2
    assert (await post(client, run, "submit")).status_code == 409
    assert (await post(client, edited, "submit")).status_code == 200


async def test_confirmation_is_separate_binds_review_and_replay_does_not_duplicate_delivery(client):
    project = await create(client)
    run = await start(client, project)
    run = (await post(client, run, "submit")).json()["data"]
    assert (await post(client, run, "confirm", decision="approved", approval_version=run["approval"]["version"])).status_code == 403
    approver = await role_client(client, project["id"], "approver", "plan-confirm@example.com")
    try:
        todo = (await approver.get("/api/tasks")).json()["data"]
        assert any(item["run_id"] == run["id"] and "confirm" in item["actions"] and item["workflow_kind"] == "planning_v1" for item in todo)
        plan = (await approver.get(f"/api/projects/{project['id']}/plan")).json()["data"]
        assert plan["title"] == run["plan"]["title"]
        key = headers("confirm-same-command")
        payload = {"expected_version": run["version"], "decision": "approved", "approval_version": run["approval"]["version"]}
        one = await approver.post(f"/api/planning-runs/{run['id']}/confirm", headers=key, json=payload)
        two = await approver.post(f"/api/planning-runs/{run['id']}/confirm", headers=key, json=payload)
        assert one.status_code == two.status_code == 200 and one.json() == two.json()
        async with SessionLocal() as session:
            assert await session.scalar(select(func.count()).select_from(ProjectArtifact).where(ProjectArtifact.run_id == run["id"])) == 1
    finally:
        await approver.aclose()


async def test_feedback_revision_keeps_original_confirmed_plan_and_no_business_completion(client):
    project = await create(client)
    old = await approve(client, project, await start(client, project))
    original = await client.get(f"/api/artifacts/{old['artifact_id']}")
    project = (await client.get(f"/api/projects/{project['id']}")).json()["data"]
    new = await start(client, project, previous_run_id=old["id"], feedback="项目人员反馈：审核责任人改为客服主管，请调整责任分工与排期。")
    assert new["id"] != old["id"] and new["previous_run_id"] == old["id"] and new["revision"] > old["revision"]
    assert not new["approval"] and not new["artifact_id"]
    assert (await client.get(f"/api/artifacts/{old['artifact_id']}")).text == original.text
    async with SessionLocal() as session:
        assert (await session.get(AgentRun, old["id"])).status == "succeeded"
        await assert_no_implementation(session, project["id"])


async def test_changed_source_blocks_views_approval_and_derived_artifact(client):
    project = await create(client)
    async with SessionLocal() as session:
        tenant_id = (await session.get(Project, project["id"])).tenant_id
        doc = KnowledgeDocument(tenant_id=tenant_id, project_id=project["id"], title="项目业务约束", version=1,
            module="业务", source="客户资料", license="项目授权", body="审核责任人由客服主管担任，权限配置由项目人员核实。", active=True)
        session.add(doc)
        await session.commit()
        identifier = doc.id
    run = await approve(client, project, await start(client, project, source_ids=[identifier]))
    async with SessionLocal() as session:
        (await session.get(KnowledgeDocument, identifier)).active = False
        await session.commit()
    assert (await client.get(f"/api/planning-runs/{run['id']}")).status_code == 409
    assert (await client.get(f"/api/runs/{run['id']}")).status_code == 409
    assert (await client.get(f"/api/artifacts/{run['artifact_id']}")).status_code == 409
    assert (await client.get(f"/api/projects/{project['id']}/delivery")).status_code == 404
    from backend.artifacts import artifact_visible
    async with SessionLocal() as session:
        assert not await artifact_visible(session, await session.get(ProjectArtifact, run["artifact_id"]))


async def test_failed_parallel_role_resumes_without_rerunning_successful_roles(client, monkeypatch):
    original, calls = agents.invoke, Counter()

    async def transient(role, source, mode):
        calls[role] += 1
        if role == "resources" and calls[role] == 1:
            raise HTTPException(503, "测试模型服务暂时不可用")
        return await original(role, source, mode)
    monkeypatch.setattr(agents, "invoke", transient)
    run = await start(client, await create(client))
    assert run["status"] == "blocked" and calls["business"] == 1
    response = await post(client, run, "retry")
    assert response.status_code == 200 and response.json()["data"]["phase"] == "confirm", response.text
    assert calls["business"] == 1 and calls["resources"] == 2


async def test_worker_checkpoint_replay_preserves_role_records(client, monkeypatch):
    from contextvars import ContextVar

    from sqlalchemy.ext.asyncio import AsyncSession

    from backend import worker
    from backend.worker import process_event
    checking = ContextVar("checking_worker_scope", default=False)
    original_actor, original_get = worker.actor_context, AsyncSession.get

    async def authorized_actor(session, event):
        principal = await original_actor(session, event)
        session.info["verified_planning_actor"] = True
        return principal

    async def scoped_get(session, entity, *args, **kwargs):
        if checking.get() and entity is AgentRun:
            assert session.info.get("verified_planning_actor"), "Protected Run reads require actor/RLS context first"
        return await original_get(session, entity, *args, **kwargs)

    monkeypatch.setattr(worker, "actor_context", authorized_actor)
    monkeypatch.setattr(AsyncSession, "get", scoped_get)
    monkeypatch.setattr(get_settings(), "execution_mode", "worker")
    project = await create(client)
    run = await start(client, project)
    assert run["status"] == "pending"
    async with SessionLocal() as session:
        event = await session.scalar(select(WorkflowOutbox).where(WorkflowOutbox.run_id == run["id"]))
        identifier = event.id
    token = checking.set(True)
    try:
        await process_event(identifier, raise_errors=True)
    finally:
        checking.reset(token)
    run = (await client.get(f"/api/planning-runs/{run['id']}")).json()["data"]
    assert run["phase"] == "confirm", run
    count = len(run["history"])
    await process_event(identifier, raise_errors=True)
    assert len((await client.get(f"/api/planning-runs/{run['id']}")).json()["data"]["history"]) == count
    async with SessionLocal() as session:
        await assert_no_implementation(session, project["id"])


async def test_implementation_endpoints_are_removed_and_cannot_execute_planning(client):
    project = await create(client)
    assert (await client.post(f"/api/projects/{project['id']}/simple-runs", headers=headers(), json={"expected_project_version": project["version"]})).status_code in {404, 405}
    assert (await client.post(f"/api/projects/{project['id']}/runs", headers=headers())).status_code in {404, 405}
    run = await start(client, project)
    response = await client.patch(f"/api/runs/{run['id']}/configuration", headers=headers(), json={"expected_version": run["version"], "departments": ["客服"], "statuses": ["待办", "完成"], "templates": ["默认模板"], "custom_fields": [], "due_date_notifications": True})
    assert response.status_code in {404, 405}, response.text
    async with SessionLocal() as session:
        await assert_no_implementation(session, project["id"])


async def test_real_mode_uses_seven_distinct_agent_prompts_and_serial_audit_fanin(client, monkeypatch):
    from backend.run_snapshots import record
    calls = []

    async def fake_structured(prompt, source, schema):
        role = next(role for role, spec in agents.AGENTS.items() if prompt.startswith(f"你是独立的{spec.name} Agent"))
        calls.append((role, schema))
        await asyncio.sleep(.001)
        await record("model", {"role": role, "schema": schema.__name__, "test_stub": True})
        return agents.demo(role, source)
    monkeypatch.setattr(agents, "structured", fake_structured)
    monkeypatch.setattr(get_settings(), "model_mode", "real")
    project = await create(client, "为客服系统制定实施方案，分析业务配置、CRM接口及历史数据迁移，安排人员分工和项目排期并定义验收标准。")
    run = await start(client, project)
    assert run["mode"] == "real" and run["phase"] == "confirm"
    assert {role for role, _ in calls} == set(agents.AGENTS)
    assert len({schema for _, schema in calls}) == 4
    async with SessionLocal() as session:
        model_records = list(await session.scalars(select(RunSnapshot).where(RunSnapshot.run_id == run["id"], RunSnapshot.kind == "model")))
        assert len(model_records) == 7 and len({row.sequence for row in model_records}) == 7
        await assert_no_implementation(session, project["id"])


async def test_independent_review_clarification_returns_to_responsible_analysis(client, monkeypatch):
    original, calls = agents.invoke, Counter()

    async def clarification(role, source, mode):
        calls[role] += 1
        if role == "reviewer" and "resources_window" not in source["answers"]:
            return Review(verdict="clarify", reason="需要确认人员可用时间才能给出排期。",
                issues=[Issue(target="resources", detail="请确认业务负责人每周可投入的时间。")],
                questions=[Question(id="resources_window", role="resources", text="业务负责人每周可投入几天？", impact="影响候选排期的可行性。")])
        return await original(role, source, mode)
    monkeypatch.setattr(agents, "invoke", clarification)
    run = await start(client, await create(client))
    assert run["phase"] == "analyze" and run["questions"]
    response = await post(client, run, "answers", answers={"resources_window": "业务负责人每周可投入两天。"})
    assert response.status_code == 200 and response.json()["data"]["awaiting_resume"], response.text
    response = await post(client, response.json()["data"], "continue")
    assert response.status_code == 200, response.text
    assert (await client.get(f"/api/planning-runs/{run['id']}")).json()["data"]["phase"] == "confirm"
    assert calls["resources"] == 2 and calls["business"] == 1


async def test_model_pass_cannot_bypass_missing_requirement_coverage(client, monkeypatch):
    original, candidates = agents.invoke, 0

    async def missing_requirement(role, source, mode):
        nonlocal candidates
        result = await original(role, source, mode)
        if role == "planner":
            candidates += 1
            if candidates == 1:
                for task in result.tasks:
                    task.requirement_ids = [source["requirement_items"][0]["id"]]
                result.tasks[0].owner_role = "实施 Agent"
        return result
    monkeypatch.setattr(agents, "invoke", missing_requirement)
    run = await start(client, await create(client))
    assert run["phase"] == "confirm" and run["repair_count"] == 1 and candidates == 2


async def test_viewer_cannot_mutate_plan_or_start_legacy_tools(client):
    project = await create(client)
    run = await start(client, project)
    viewer = await role_client(client, project["id"], "viewer", "planning-viewer@example.com")
    try:
        assert (await viewer.get(f"/api/planning-runs/{run['id']}")).status_code == 200
        assert (await post(viewer, run, "submit")).status_code == 403
        assert (await viewer.put(f"/api/planning-runs/{run['id']}/plan", headers=headers(), json={"expected_version": run["version"], "plan": run["plan"]})).status_code == 403
        from backend.main import app
        paths = app.openapi()["paths"]
        assert "/api/projects/{project_id}/runs" not in paths
        assert "/api/runs/{run_id}/configuration" not in paths
    finally:
        await viewer.aclose()


async def test_seven_roles_use_existing_model_adapter_budget_and_persisted_receipts(client, monkeypatch):
    from backend.intelligence import structured
    calls = []

    async def provider(request):
        body = json.loads(request.content)
        role = next(role for role, spec in agents.AGENTS.items() if f"你是独立的{spec.name} Agent" in body["instructions"])
        source = json.loads(body["input"])["source"]
        calls.append(role)
        output = agents.demo(role, source).model_dump_json()
        return httpx.Response(200, json={"id": "planning-test-response", "model": "planning-test", "status": "completed",
            "usage": {"input_tokens": 100, "output_tokens": 100},
            "output": [{"content": [{"type": "output_text", "text": output}]}]})

    async def adapted(task, source, schema):
        return await structured(task, source, schema, transport=httpx.MockTransport(provider))
    settings = get_settings()
    for key, value in {"model_mode": "real", "model_base_url": "https://model.test/v1", "model_name": "planning-test",
        "model_api_key": "planning-test-key", "model_api_style": "responses", "agent_context_tokens": 50000,
        "model_context_window": 65536, "agent_token_budget": 500000}.items():
        monkeypatch.setattr(settings, key, value)
    monkeypatch.setattr(agents, "structured", adapted)
    project = await create(client, "为客服系统制定实施计划，规划 CRM 接口及历史数据迁移，明确产品适配、人员排期、交付物和验收标准。")
    run = await start(client, project)
    assert run["phase"] == "confirm", run
    assert set(calls) == set(agents.AGENTS) and run["budget"]["actual"] == 1400
    async with SessionLocal() as session:
        records = list(await session.scalars(select(RunSnapshot).where(RunSnapshot.run_id == run["id"])))
        assert len([r for r in records if r.kind == "model_request"]) == 7
        assert len([r for r in records if r.kind == "model_response"]) == 7
        await assert_no_implementation(session, project["id"])


async def test_chat_describes_plan_delivery_without_claiming_actual_implementation(client):
    from backend.tests.test_chat import new_chat, send
    project = await create(client)
    run = await approve(client, project, await start(client, project))
    chat = await new_chat(client, project["id"])
    response = await send(client, chat, "这个项目现在的进度和状态是什么，完成了吗？")
    assert response.status_code == 200, response.text
    answer = response.json()["data"]["messages"][-1]["answer"]
    assert "计划已交付" in answer and "实际成果验收由项目人员负责" in answer
    assert "执行成功" not in answer and "已导入" not in answer
    async with SessionLocal() as session:
        await assert_no_implementation(session, project["id"])
        assert (await session.get(AgentRun, run["id"])).status == "succeeded"
