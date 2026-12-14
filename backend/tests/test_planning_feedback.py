"""Human rejection feeds the current plan to the planner, then requires new review."""
from collections import Counter
from copy import deepcopy

import pytest
from sqlalchemy import func, select

from backend.config import get_settings
from backend.db import SessionLocal
from backend.models import AgentRun, Approval, ProjectArtifact, WorkflowOutbox
from backend.project_planning import agents, checks
from backend.project_planning.schemas import Question, RevisionIntent
from backend.run_snapshots import RunSnapshot
from backend.tests.planning_helpers import create, headers
from backend.tests.test_api import role_client
from backend.tests.test_project_planning import post, start


@pytest.mark.parametrize("execution_mode", ["inline", "worker"])
async def test_rejection_revises_current_plan_and_requires_new_review_and_confirmation(client, monkeypatch, execution_mode):
    project = await create(client)
    run = await start(client, project)
    original_plan = deepcopy(run["plan"])
    old_hash, old_revision = run["plan_hash"], run["revision"]
    async with SessionLocal() as session:
        original_state = checks.state_for(await session.get(AgentRun, run["id"]))
        original_refs = dict(original_state.planning.analysis_refs)
        original_plan_id = original_state.planning.plan_snapshot_id
    run = (await post(client, run, "submit")).json()["data"]
    old_approval = run["approval"]["id"]
    approver = await role_client(client, project["id"], "approver", "feedback-review@example.com")
    calls, seen = [], []
    original_invoke = agents.invoke
    comment = "请把首项任务描述改为逐项确认范围与交接责任，其他任务保持不变。"

    async def revise(role, source, mode):
        calls.append(role)
        if role == "planner":
            assert source["current_plan"] == original_plan
            assert source["revision_request"]["content"] == comment
            seen.append(bool(source.get("interpret_revision")))
            if source.get("interpret_revision"):
                return RevisionIntent(summary="用户要求修改首项任务描述，保留其他任务与专业结论。",
                    changes=["首项任务补充逐项确认范围与交接责任"], roles=[])
            assert source["revision_request"]["interpretation"]["changes"]
            result = await original_invoke(role, source, mode)
            result.tasks[0].description = "逐项确认范围与交接责任，并保留项目人员签字核对记录。"
            return result
        if role == "reviewer":
            assert source["revision_baseline"] == original_plan
            assert source["candidate"] != source["revision_baseline"]
        return await original_invoke(role, source, mode)

    monkeypatch.setattr(agents, "invoke", revise)
    monkeypatch.setattr(get_settings(), "execution_mode", execution_mode)
    command_headers = headers()
    payload = {"expected_version": run["version"], "approval_version": run["approval"]["version"],
        "decision": "rejected", "comment": comment}
    try:
        empty = await post(approver, run, "confirm", decision="rejected", comment="  ", approval_version=run["approval"]["version"])
        assert empty.status_code == 422
        response = await approver.post(f"/api/planning-runs/{run['id']}/confirm", headers=command_headers, json=payload)
        assert response.status_code == 200, response.text
        queued = response.json()["data"]
        assert queued["status"] == "running" and queued["phase"] == "draft"
        assert queued["review"] is queued["model_review"] is queued["approval"] is None
        assert queued["risk_report"]["blockers"]  # The old draft does not cover the new request yet.
        assert queued["revision_request"]["base_plan_snapshot_id"] == original_plan_id
        replay = await approver.post(f"/api/planning-runs/{run['id']}/confirm", headers=command_headers, json=payload)
        assert replay.status_code == 200 and replay.json() == response.json()
        if execution_mode == "worker":
            assert not calls
            async with SessionLocal() as session:
                event = await session.scalar(select(WorkflowOutbox).where(WorkflowOutbox.run_id == run["id"], WorkflowOutbox.processed.is_(False)))
                event_id = event.id
            from backend.worker import process_event
            await process_event(event_id, raise_errors=True)
            await process_event(event_id, raise_errors=True)
        revised = (await client.get(f"/api/planning-runs/{run['id']}")).json()["data"]
        assert calls == ["planner", "planner", "reviewer"] and seen == [True, False]
        assert revised["phase"] == "confirm" and revised["status"] == "preparing_materials"
        assert revised["revision"] == old_revision + 1 and revised["plan_hash"] != old_hash
        assert revised["review"]["verdict"] == "pass" and not revised["artifact_id"]
        assert revised["plan"]["tasks"][0]["description"] != original_plan["tasks"][0]["description"]
        assert revised["plan"]["tasks"][1] == original_plan["tasks"][1]
        async with SessionLocal() as session:
            state = checks.state_for(await session.get(AgentRun, run["id"]))
            assert state.planning.analysis_refs == original_refs
            assert (await session.get(Approval, old_approval)).status == "rejected"
            assert (await session.get(RunSnapshot, original_plan_id)).payload["plan"] == original_plan
            assert await session.scalar(select(func.count()).select_from(ProjectArtifact).where(ProjectArtifact.run_id == run["id"])) == 0
        stale = await post(approver, revised, "confirm", decision="approved", approval_version=run["approval"]["version"])
        assert stale.status_code == 409
        submitted = (await post(client, revised, "submit")).json()["data"]
        assert submitted["approval"]["id"] != old_approval
        approved = await post(approver, submitted, "confirm", decision="approved", approval_version=submitted["approval"]["version"])
        assert approved.status_code == 200, approved.text
        assert approved.json()["data"]["status"] == "succeeded" and approved.json()["data"]["artifact_id"]
        workspace = (await client.get(f"/api/planning-runs/{run['id']}/workspace")).json()["data"]
        assert any(event["kind"] == "planning_revision_intent" for event in workspace["events"])
    finally:
        await approver.aclose()


async def test_feedback_reanalyzes_only_affected_specialists(client, monkeypatch):
    run = await start(client, await create(client))
    calls, original = Counter(), agents.invoke

    async def resource_change(role, source, mode):
        calls[role] += 1
        if role == "planner" and source.get("interpret_revision"):
            return RevisionIntent(summary="用户改变了可投入工时，需要重新核对资源与排期。",
                changes=["按每周两天投入调整排期"], roles=["resources"])
        return await original(role, source, mode)

    monkeypatch.setattr(agents, "invoke", resource_change)
    response = await post(client, run, "feedback", content="人员每周只能投入两天，请调整排期。")
    assert response.status_code == 200, response.text
    revised = (await client.get(f"/api/planning-runs/{run['id']}")).json()["data"]
    assert revised["phase"] == "confirm"
    assert calls == {"planner": 2, "resources": 1, "reviewer": 1}
    assert revised["revision_request"]["interpretation"]["roles"] == ["resources"]


async def test_ambiguous_feedback_pauses_for_clarification_and_does_not_deliver(client, monkeypatch):
    run = await start(client, await create(client))
    original = agents.invoke

    async def ambiguous(role, source, mode):
        if role == "planner" and source.get("interpret_revision"):
            return RevisionIntent(summary="用户认为排期过长，但没有明确新的时间约束。", questions=[
                Question(id="resources_feedback_deadline", role="resources", text="请明确希望调整到的时间和可投入人员。",
                    impact="需要明确约束才能修订排期。", fact_key="resource.availability")])
        return await original(role, source, mode)

    monkeypatch.setattr(agents, "invoke", ambiguous)
    response = await post(client, run, "feedback", content="这个排期不行，请改快一点。")
    assert response.status_code == 200, response.text
    paused = (await client.get(f"/api/planning-runs/{run['id']}")).json()["data"]
    assert paused["status"] == "preparing_materials" and paused["phase"] == "analyze"
    assert paused["questions"][0]["id"] == "resources_feedback_deadline"
    assert paused["plan_hash"] == run["plan_hash"] and paused["review"] is None
    assert not paused["artifact_id"] and "submit" not in paused["allowed_actions"]


async def test_real_planner_uses_separate_intent_contract_and_current_plan(client, monkeypatch):
    from backend.project_planning.schemas import Plan

    run = await start(client, await create(client))
    seen = []

    async def model(prompt, source, schema):
        role = next(role for role, spec in agents.AGENTS.items() if prompt.startswith(f"你是独立的{spec.name} Agent"))
        seen.append((role, schema))
        if schema is RevisionIntent:
            assert "先理解" in prompt and source["current_plan"] == run["plan"]
            return RevisionIntent(summary="修改任务表述并保留已有方案结构和人员安排。", changes=["完善任务说明"])
        if role == "planner" and source.get("revision_request"):
            assert schema is Plan and source["revision_request"]["interpretation"]
            assert "不得仅把意见抄入风险" in prompt
        if role == "reviewer" and source.get("revision_request"):
            assert source["revision_baseline"] == run["plan"]
            assert "逐项核验" in prompt
        return agents.demo(role, source)

    # Existing demo Run stays demo; start a real run to exercise the real invoke path.
    await client.post(f"/api/runs/{run['id']}/cancel", headers=headers())
    monkeypatch.setattr(get_settings(), "model_mode", "real")
    monkeypatch.setattr(agents, "structured", model)
    project = (await client.get(f"/api/projects/{run['project_id']}")).json()["data"]
    run = await start(client, project)
    seen.clear()
    response = await post(client, run, "feedback", content="请完善任务说明，其他安排保持不变。")
    assert response.status_code == 200, response.text
    final = (await client.get(f"/api/planning-runs/{run['id']}")).json()["data"]
    assert final["phase"] == "confirm", final
    assert seen[0] == ("planner", RevisionIntent) and seen[1] == ("planner", Plan)
    assert seen[-1][0] == "reviewer"
