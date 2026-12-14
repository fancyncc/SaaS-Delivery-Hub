"""Safety boundaries: assert refused actions and durable counters, not model wording."""
import asyncio
import json
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import select

from backend.config import get_settings
from backend.db import SessionLocal
from backend.models import AgentRun, KnowledgeDocument, Project, ProjectMembership
from backend.project_planning import agents, checks, governance
from backend.project_planning.governance_models import PlanningAction, PlanningBudget, PlanningGap
from backend.project_planning.schemas import Issue, Question, Review
from backend.run_snapshots import RunSnapshot
from backend.tests.planning_helpers import create, headers
from backend.tests.test_api import role_client
from backend.tests.test_project_planning import approve, post, start


@pytest.mark.parametrize("verdict", ["blocked", "clarify"])
async def test_rule_merge_preserves_original_severity_and_questions(client, monkeypatch, verdict):
    original = agents.invoke

    async def output(role, source, mode):
        if role == "reviewer":
            return Review(verdict=verdict, reason="人员工时未确认，当前不能确定排期。",
                issues=[Issue(target="resources", detail="需要核实负责人每周可投入的工时。")],
                questions=[Question(id="resources_capacity", role="resources", text="负责人每周能投入几天？", impact="决定排期可行性。")]
                if verdict == "clarify" else [])
        result = await original(role, source, mode)
        if role == "planner":
            result.tasks[0].owner_role = "实施 Agent"
        return result

    monkeypatch.setattr(agents, "invoke", output)
    run = await start(client, await create(client))
    assert run["review"]["verdict"] == run["model_review"]["verdict"] == verdict
    assert run["repair_count"] == 0
    assert run["risk_report"]["blockers"]
    if verdict == "clarify":
        assert run["questions"][0]["id"] == "resources_capacity"
        assert run["control"]["stop"]["cause"] == "EVIDENCE_MISSING"
    else:
        assert run["status"] == "blocked"
    async with SessionLocal() as session:
        row = await session.scalar(select(RunSnapshot).where(RunSnapshot.run_id == run["id"], RunSnapshot.kind == "planning_review"))
        assert row.payload["model_review"]["verdict"] == verdict


@pytest.mark.parametrize("after_submit", [False, True])
async def test_revoked_assignee_is_rechecked_at_submit_and_confirmation(client, monkeypatch, after_submit):
    project = await create(client)
    member = await role_client(client, project["id"], "implementation_consultant", "guard-assignee@example.com")
    try:
        user_id = (await member.get("/api/auth/me")).json()["data"]["id"]
        original = agents.invoke

        async def assigned(role, source, mode):
            result = await original(role, source, mode)
            if role == "planner":
                result.tasks[0].assignee_id = UUID(user_id)
            return result

        monkeypatch.setattr(agents, "invoke", assigned)
        run = await start(client, project)
        if after_submit:
            run = (await post(client, run, "submit")).json()["data"]
        async with SessionLocal() as session:
            row = await session.scalar(select(ProjectMembership).where(ProjectMembership.project_id == project["id"], ProjectMembership.user_id == user_id))
            mid = row.id
        assert (await client.delete(f"/api/projects/{project['id']}/members/{mid}", headers=headers())).status_code == 200
        live = (await client.get(f"/api/planning-runs/{run['id']}")).json()["data"]
        assert any(r["rule_code"] == "ASSIGNEE_INACTIVE" for r in live["risk_report"]["blockers"])
        assert "submit" not in live["allowed_actions"] and "confirm" not in live["allowed_actions"]
        if after_submit:
            approver = await role_client(client, project["id"], "approver", "guard-approver@example.com")
            try:
                response = await post(approver, run, "confirm", decision="approved", approval_version=run["approval"]["version"])
            finally:
                await approver.aclose()
        else:
            response = await post(client, run, "submit")
        assert response.status_code == 409, response.text
    finally:
        await member.aclose()


async def test_rule_warnings_survive_planner_omission_in_markdown_and_json(client, monkeypatch):
    original = agents.invoke

    async def omitted(role, source, mode):
        result = await original(role, source, mode)
        if role == "product":
            result.findings[-1].text = "外部鉴权接口尚未获得正式授权，需要项目人员核实。"
        if role == "planner":
            result.risks = ["项目需关注一般实施风险。"]
        return result

    monkeypatch.setattr(agents, "invoke", omitted)
    project = await create(client)
    run = await approve(client, project, await start(client, project))
    response = await client.get(f"/api/artifacts/{run['artifact_id']}")
    assert "外部鉴权接口尚未获得正式授权" in response.text
    record = (await client.get(f"/api/artifacts/{run['artifact_id']}?format=json")).json()
    assert record["risk_report"]["report_hash"] == run["risk_report"]["report_hash"]
    assert run["control"]["stop"]["cause"] == "GOAL_REACHED"


def ask_forever(monkeypatch, *, initial_only=False):
    original = agents.invoke
    calls = 0

    async def questioned(role, source, mode):
        nonlocal calls
        result = await original(role, source, mode)
        if role == "business":
            calls += 1
            if not initial_only or not source["answers"]:
                result.questions = [Question(id=f"business_capacity_{calls}", role="business",
                    text=f"请第 {calls} 次确认每周可投入天数？", impact="影响排期可行性。")]
        return result
    monkeypatch.setattr(agents, "invoke", questioned)


async def test_partial_saves_do_not_increment_rounds_and_answers_require_verification(client, monkeypatch):
    ask_forever(monkeypatch, initial_only=True)
    run = await start(client, await create(client))
    qid = run["questions"][0]["id"]
    for text in ("负责人每周可投入两天。", "负责人每周可投入三天。"):
        run = (await post(client, run, "answers", answers={qid: text})).json()["data"]
        assert run["control"]["usage"]["batches"] == 1
        assert run["control"]["gaps"][0]["requests"] == 1
        assert run["control"]["gaps"][0]["status"] == "pending_verification"
    response = await post(client, run, "continue")
    assert response.status_code == 200, response.text
    run = (await client.get(f"/api/planning-runs/{run['id']}")).json()["data"]
    assert run["phase"] == "confirm"
    assert all(g["status"] == "resolved" for g in run["control"]["gaps"])


@pytest.mark.parametrize("limit_type", ["rounds", "no_progress"])
async def test_rephrasing_cannot_reset_supplement_limits_and_materials_remain_saveable(client, monkeypatch, limit_type):
    monkeypatch.setattr(get_settings(), "planning_max_no_progress", 5 if limit_type == "rounds" else 2)
    ask_forever(monkeypatch)
    run = await start(client, await create(client))
    original_gap = run["control"]["gaps"][0]["id"]
    for cycle in range(3):
        qid = run["questions"][0]["id"]
        saved = await post(client, run, "answers", answers={qid: f"当前人员投入说明为每周 {cycle + 1} 天。"})
        assert saved.status_code == 200, saved.text
        response = await post(client, saved.json()["data"], "continue")
        assert response.status_code == 200, response.text
        run = (await client.get(f"/api/planning-runs/{run['id']}")).json()["data"]
        assert run["control"]["gaps"][0]["id"] == original_gap
        if run["status"] == "blocked":
            break
    assert run["status"] == "blocked", run
    assert run["control"]["stop"]["cause"] == ("CLARIFICATION_LIMIT" if limit_type == "rounds" else "NO_PROGRESS")
    assert run["control"]["gaps"][0]["requests"] <= 3
    qid = run["questions"][0]["id"]
    saved = await post(client, run, "answers", answers={qid: "此为上限之后保存的补充材料，暂不发起模型调用。"})
    assert saved.status_code == 200, saved.text
    assert saved.json()["data"]["status"] == "blocked"
    assert saved.json()["data"]["control"]["usage"]["batches"] == run["control"]["usage"]["batches"]


async def test_omitting_old_review_issue_cannot_produce_pass(client, monkeypatch):
    original = agents.invoke
    seen = 0

    async def forgetful(role, source, mode):
        nonlocal seen
        if role == "reviewer":
            seen += 1
            if seen == 1:
                return Review(verdict="revise", reason="缺少实际可核对的验收依据。",
                    issues=[Issue(target="planner", detail="需要补充可核对的验收材料和具体标准。")])
            return Review(verdict="pass", reason="本轮判断通过，但没有逐项核验旧问题。")
        return await original(role, source, mode)

    monkeypatch.setattr(agents, "invoke", forgetful)
    run = await start(client, await create(client))
    assert run["status"] == "blocked"
    assert run["model_review"]["verdict"] == "pass" and run["review"]["verdict"] == "blocked"
    assert any(r["rule_code"] == "REVIEW_UNRESOLVED" for r in run["risk_report"]["blockers"])


async def test_persistent_model_limit_counts_real_attempts_before_network(client, monkeypatch):
    from backend.intelligence import structured
    calls = []

    async def provider(request):
        body = json.loads(request.content)
        role = next(role for role, spec in agents.AGENTS.items() if f"你是独立的{spec.name} Agent" in body["instructions"])
        source = json.loads(body["input"])["source"]
        calls.append(role)
        return httpx.Response(200, json={"status": "completed", "usage": {"input_tokens": 100, "output_tokens": 100},
            "output": [{"content": [{"type": "output_text", "text": agents.demo(role, source).model_dump_json()}]}]})

    async def adapter(task, source, schema):
        return await structured(task, source, schema, transport=httpx.MockTransport(provider))

    for name, value in {"model_mode": "real", "model_base_url": "https://guard.test", "model_name": "test-model",
        "model_api_key": "test-only", "model_api_style": "responses", "agent_context_tokens": 50000,
        "model_context_window": 65536, "planning_max_model_calls": 3}.items():
        monkeypatch.setattr(get_settings(), name, value)
    monkeypatch.setattr(agents, "structured", adapter)
    run = await start(client, await create(client))
    assert run["status"] == "blocked", run
    assert len(calls) == run["control"]["usage"]["model_calls"] == 3
    assert run["control"]["stop"]["cause"] == "MODEL_BUDGET_LIMIT"
    async with SessionLocal() as session:
        actions = list(await session.scalars(select(PlanningAction).where(PlanningAction.run_id == run["id"], PlanningAction.kind == "model")))
        assert len(actions) == 3 and all(a.status == "completed" for a in actions)


async def test_last_budget_slot_is_atomic_and_unknown_usage_survives_new_sessions(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "planning_max_model_calls", 1)
    run = await start(client, await create(client))

    async def reserve():
        async with SessionLocal() as session:
            try:
                await governance.reserve_model(session, await session.get(AgentRun, run["id"]), str(uuid4()), 200)
                await session.commit()
                return True
            except governance.GuardStop:
                await session.rollback()
                return False
    assert sorted(await asyncio.gather(reserve(), reserve())) == [False, True]
    async with SessionLocal() as session:
        row = await session.get(PlanningBudget, run["id"])
        assert row.model_calls == 1 and row.tokens_held == 200
        assert row.tokens_actual == 0 and row.active_seconds > 0


async def test_project_budget_survives_cancel_and_new_run(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "planning_project_model_calls", 1)
    project = await create(client)
    first = await start(client, project)
    async with SessionLocal() as session:
        await governance.reserve_model(session, await session.get(AgentRun, first["id"]), str(uuid4()), 200)
        await session.commit()
    assert (await client.post(f"/api/runs/{first['id']}/cancel", headers=headers())).status_code == 200
    project = (await client.get(f"/api/projects/{project['id']}")).json()["data"]
    second = await start(client, project)
    async with SessionLocal() as session:
        with pytest.raises(governance.GuardStop):
            await governance.reserve_model(session, await session.get(AgentRun, second["id"]), str(uuid4()), 200)
        await session.rollback()
    assert first["id"] != second["id"]


async def test_legacy_unknown_usage_refuses_retry(client):
    run = await start(client, await create(client))
    async with SessionLocal() as session:
        row = await session.get(AgentRun, run["id"])
        state = checks.state_for(row)
        state.planning.governance_version = ""
        row.state = state.model_dump(mode="json")
        row.status = "blocked"
        await session.commit()
    response = await post(client, run, "retry")
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "LEGACY_USAGE_UNKNOWN"


async def test_budget_adjustment_is_explicit_idempotent_and_preserves_consumption(client):
    run = await start(client, await create(client))
    key = headers()
    payload = {"expected_version": run["version"], "reason": "为核验已补充材料增加一次调用。", "model_calls": 1}
    path = f"/api/planning-runs/{run['id']}/budget-adjustments"
    one, two = await client.post(path, headers=key, json=payload), await client.post(path, headers=key, json=payload)
    assert one.status_code == two.status_code == 200, one.text
    assert one.json() == two.json()
    result = one.json()["data"]
    assert result["control"]["policy"]["model_calls"] == run["control"]["policy"]["model_calls"] + 1
    assert result["control"]["usage"] == run["control"]["usage"]


async def test_storage_failure_never_publishes_or_commits_approval(client, monkeypatch):
    project = await create(client)
    run = (await post(client, await start(client, project), "submit")).json()["data"]
    approver = await role_client(client, project["id"], "approver", "guard-storage@example.com")

    async def unavailable(_):
        raise OSError("test-only storage failure")

    monkeypatch.setattr("backend.storage.persist", unavailable)
    try:
        response = await post(approver, run, "confirm", decision="approved", approval_version=run["approval"]["version"])
        assert response.status_code == 503, response.text
    finally:
        await approver.aclose()
    run = (await client.get(f"/api/planning-runs/{run['id']}")).json()["data"]
    assert run["status"] == "waiting_approval" and run["artifact_id"] is None
    assert run["approval"]["status"] == "pending"


async def test_selected_material_supplement_is_bounded_and_cached(client, monkeypatch):
    ask_forever(monkeypatch)
    project = await create(client)
    async with SessionLocal() as session:
        tenant_id = (await session.get(Project, project["id"])).tenant_id
        doc = KnowledgeDocument(tenant_id=tenant_id, project_id=project["id"], title="排期依据", version=1,
            module="业务", source="客户资料", license="项目授权", body="业务负责人每周可投入两天，排期由项目人员确认。", active=True)
        session.add(doc)
        await session.commit()
        doc_id = doc.id
    run = await start(client, project, source_ids=[doc_id])
    assert run["status"] == "preparing_materials", run
    assert run["control"]["usage"]["evidence_calls"] == 1
    assert run["questions"] and run["control"]["gaps"][0]["status"] == "open"
    async with SessionLocal() as session:
        row = await session.get(AgentRun, run["id"])
        assert checks.state_for(row).planning.evidence_refs
        assert await session.scalar(select(PlanningGap.evidence_calls).where(PlanningGap.project_id == project["id"])) == 1


async def test_manual_verification_requires_an_independent_actor_and_real_answer_evidence(client, monkeypatch):
    ask_forever(monkeypatch, initial_only=True)
    project = await create(client)
    run = await start(client, project)
    qid = run["questions"][0]["id"]
    run = (await post(client, run, "answers", answers={qid: "负责人每周可投入三天，已有负责人书面确认。"})).json()["data"]
    gap_id = run["control"]["gaps"][0]["id"]
    async with SessionLocal() as session:
        row = await session.scalar(select(RunSnapshot).where(RunSnapshot.run_id == run["id"], RunSnapshot.kind == "planning_answers"))
        ref = row.id
    approver = await role_client(client, project["id"], "approver", "guard-verification@example.com")
    try:
        own = await post(client, run, "issue-resolutions", resolution={"issue_id": gap_id, "reason": "已核对书面确认与人员可用时间。", "evidence_ids": [ref]})
        assert own.status_code == 403
        invalid = await post(approver, run, "issue-resolutions", resolution={"issue_id": gap_id, "reason": "已核对书面确认与人员可用时间。", "evidence_ids": [str(uuid4())]})
        assert invalid.status_code == 422
        result = await post(approver, run, "issue-resolutions", resolution={"issue_id": gap_id, "reason": "已核对书面确认与人员可用时间。", "evidence_ids": [ref]})
        assert result.status_code == 200, result.text
        assert result.json()["data"]["control"]["gaps"][0]["status"] == "resolved"
        assert result.json()["data"]["review"] is None
    finally:
        await approver.aclose()


async def test_evidence_cap_preserves_old_counts_after_a_refused_reservation(client, monkeypatch):
    ask_forever(monkeypatch)
    run = await start(client, await create(client))
    gap_id = run["control"]["gaps"][0]["id"]
    for _ in range(2):
        async with SessionLocal() as session:
            await governance.reserve_evidence(session, await session.get(AgentRun, run["id"]), gap_id, str(uuid4()))
            await session.commit()
    async with SessionLocal() as session:
        with pytest.raises(governance.GuardStop, match="上限"):
            await governance.reserve_evidence(session, await session.get(AgentRun, run["id"]), gap_id, str(uuid4()))
        await session.rollback()
    async with SessionLocal() as session:
        assert (await session.get(PlanningBudget, run["id"])).evidence_calls == 2
        assert (await session.get(PlanningGap, gap_id)).evidence_calls == 2


async def test_unknown_legacy_scope_requires_explicit_reconciliation(client):
    project = await create(client)
    first = await start(client, project)
    await client.post(f"/api/runs/{first['id']}/cancel", headers=headers())
    async with SessionLocal() as session:
        run = await session.get(AgentRun, first["id"])
        for scope in await governance.scopes(session, run):
            if scope.scope != "run":
                scope.policy = {**scope.policy, "usage_known": False}
        await session.commit()
    project = (await client.get(f"/api/projects/{project['id']}")).json()["data"]
    second = await start(client, project)
    assert second["status"] == "blocked" and second["control"]["stop"]["cause"] == "LEGACY_USAGE_UNKNOWN"
    for scope in ("project", "tenant"):
        response = await post(client, second, "usage-reconciliations", scope=scope, model_calls=4, tokens=400,
            reason="管理员依据历史模型请求和服务账单核对累计消耗。", source_reference="历史服务账单 guard-test-20261123")
        assert response.status_code == 200, response.text
        second = response.json()["data"]
    assert all(row["usage_known"] for row in second["control"]["scope_limits"])
    assert (await post(client, second, "retry")).status_code == 200


async def test_server_status_is_preserved_when_model_omits_blockers(client, monkeypatch):
    from backend import intelligence
    from backend.chat import ChatAnswer, answer_question
    monkeypatch.setattr(get_settings(), "model_mode", "real")

    async def incomplete(*args, **kwargs):
        return ChatAnswer(answer="这份方案可以继续查看。", citation_ids=[])

    monkeypatch.setattr(intelligence, "structured", incomplete)
    sources = [{"id": "runtime:test", "kind": "runtime", "title": "当前授权状态", "text": json.dumps({"projects": [
        {"project": "测试项目", "run": {"status": "blocked", "guard": {"blockers": ["负责人授权已失效"], "warnings": [],
            "stop": {"next_step": "修正负责人后重新复核"}}}}]})}]
    result = await answer_question("当前状态", [], "", sources)
    assert "负责人授权已失效" in result["answer"]
    assert "修正负责人后重新复核" in result["answer"]
    assert result["citations"][0]["id"] == "runtime:test"


async def test_new_revision_gaps_do_not_rewrite_published_plan(client, monkeypatch):
    project = await create(client)
    original = await approve(client, project, await start(client, project))
    content = (await client.get(f"/api/artifacts/{original['artifact_id']}")).text
    ask_forever(monkeypatch)
    project = (await client.get(f"/api/projects/{project['id']}")).json()["data"]
    newer = await start(client, project, previous_run_id=original["id"], feedback="新增排期约束，需要重新核实人员投入时间。")
    assert newer["questions"] and newer["status"] == "preparing_materials"
    response = await client.get(f"/api/artifacts/{original['artifact_id']}")
    assert response.status_code == 200 and response.text == content


async def test_official_search_and_read_share_gap_quota_and_wait_for_explicit_continue(client, monkeypatch):
    from backend.tools import official_web
    monkeypatch.setattr(get_settings(), "official_web_enabled", True)
    monkeypatch.setattr(get_settings(), "official_products", {"guard": {"name": "Guard", "domains": ["docs.guard.test"],
        "topics": {"capacity": "资源投入"}, "versions": []}})
    calls = []
    original = agents.invoke

    async def questioned(role, source, mode):
        result = await original(role, source, mode)
        if role == "business" and not source.get("supplemental_evidence"):
            result.questions = [Question(id="business_capacity", role="business", text="每周可投入几天？", impact="影响排期可行性。")]
        return result

    async def search(arguments, scope):
        calls.append("search")
        return {"status": "found", "results": [{"title": "资源说明", "url": "https://docs.guard.test/capacity", "reference": "guard-test-reference"}]}

    async def read(arguments, scope):
        calls.append("read")
        return {"status": "retrieved", "sources": [{"id": "official-guard", "kind": "official_web", "title": "资源说明",
            "source": "https://docs.guard.test/capacity", "text": "用于测试补证链路的说明：每周可投入三天。"}]}

    monkeypatch.setattr(agents, "invoke", questioned)
    monkeypatch.setattr(official_web, "search", search)
    monkeypatch.setattr(official_web, "read", read)
    run = await start(client, await create(client))
    gap_id = run["control"]["gaps"][0]["id"]
    response = await post(client, run, "evidence-lookups", gap_id=gap_id, tool="search_official_docs", arguments={"product": "guard", "topic": "capacity"})
    assert response.status_code == 200, response.text
    run = response.json()["data"]
    assert run["control"]["last_evidence"]["results"][0]["reference"] == "guard-test-reference"
    assert run["questions"] and run["control"]["usage"]["evidence_calls"] == 1
    response = await post(client, run, "evidence-lookups", gap_id=gap_id, tool="read_official_page", arguments={"reference": "guard-test-reference"})
    assert response.status_code == 200, response.text
    run = response.json()["data"]
    assert run["status"] == "preparing_materials" and run["awaiting_resume"]
    assert not run["questions"] and run["control"]["gaps"][0]["status"] == "pending_verification"
    assert run["control"]["usage"]["evidence_calls"] == 2 and calls == ["search", "read"]
    assert run["review"] is None
    response = await post(client, run, "continue")
    assert response.status_code == 200, response.text
    run = (await client.get(f"/api/planning-runs/{run['id']}")).json()["data"]
    assert run["phase"] == "confirm" and run["control"]["gaps"][0]["status"] == "resolved"


async def test_interrupted_evidence_request_stops_temporary_running_state(client, monkeypatch):
    from backend.tools import official_web
    monkeypatch.setattr(get_settings(), "official_web_enabled", True)
    monkeypatch.setattr(get_settings(), "official_products", {"guard": {"name": "Guard", "domains": ["docs.guard.test"],
        "topics": {"capacity": "资源投入"}, "versions": []}})
    ask_forever(monkeypatch)
    run = await start(client, await create(client))
    entered = asyncio.Event()

    async def paused(*args):
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(official_web, "search", paused)
    task = asyncio.create_task(post(client, run, "evidence-lookups", gap_id=run["control"]["gaps"][0]["id"],
        tool="search_official_docs", arguments={"product": "guard", "topic": "capacity"}))
    await asyncio.wait_for(entered.wait(), 10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    current = (await client.get(f"/api/planning-runs/{run['id']}")).json()["data"]
    assert current["status"] == "blocked" and current["control"]["stop"]["cause"] == "TOOL_FAILED"
    assert current["control"]["usage"]["evidence_calls"] == 1
