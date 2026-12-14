import json

from backend.db import SessionLocal
from backend.models import AgentRun, KnowledgeDocument, Project
from backend.run_snapshots import append
from backend.tests.planning_helpers import create
from backend.tests.test_api import role_client
from backend.tests.test_project_planning import approve, start


async def test_workspace_projects_requirements_evidence_and_review_without_model_journals(client):
    project = await create(client)
    run = await start(client, project)
    async with SessionLocal() as session:
        private = await append(session, await session.get(AgentRun, run["id"]), "model_request", {"payload": "PRIVATE-MODEL-REQUEST-CANARY"})
        private_id = private.id
        await session.commit()
    response = await client.get(f"/api/planning-runs/{run['id']}/workspace")
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["requirements"] and all(item["text"] for item in data["requirements"])
    assert data["reviews"][-1]["result"]["verdict"] == "pass"
    assert data["reviews"][-1]["revision"] == run["revision"]
    assert data["plans"][-1]["plan_hash"] == run["plan_hash"]
    saved = await client.get(f"/api/planning-runs/{run['id']}/plans/{data['plans'][0]['id']}")
    assert saved.status_code == 200 and saved.json()["data"]["plan"] == run["plan"]
    assert (await client.get(f"/api/planning-runs/{run['id']}/plans/{private_id}")).status_code == 404
    assert "PRIVATE-MODEL-REQUEST-CANARY" not in json.dumps(data)
    assert (await client.get(f"/api/planning-runs/{run['id']}/evidence/{private_id}")).status_code == 404
    for item in data["evidence"]:
        evidence = await client.get(f"/api/planning-runs/{run['id']}/evidence/{item['id']}")
        assert evidence.status_code == 200 and evidence.json()["data"]["body"]
        assert evidence.json()["data"]["title"] == item["title"]
    summary = (await client.get(f"/api/projects/{project['id']}")).json()["data"]["planning_summary"]
    assert summary["label"] == "复核通过，待提交确认" and summary["view"] == "plan"
    tasks = (await client.get("/api/tasks")).json()["data"]
    assert next(t for t in tasks if t["run_id"] == run["id"])["planning_summary"] == summary


async def test_workspace_history_paginates_and_hides_invalid_derived_content(client):
    project = await create(client)
    async with SessionLocal() as session:
        tenant_id = (await session.get(Project, project["id"])).tenant_id
        doc = KnowledgeDocument(tenant_id=tenant_id, project_id=project["id"], title="本轮人员约束", version=1,
            module="排期", source="客户资料", license="项目授权", body="客服主管负责审核，每名成员每周可投入两天。", active=True)
        session.add(doc)
        await session.commit()
        source_id = doc.id
    old = await approve(client, project, await start(client, project, source_ids=[source_id]))
    old_data = (await client.get(f"/api/planning-runs/{old['id']}/workspace")).json()["data"]
    assert old_data["confirmations"][-1]["actor_name"]
    assert "actor_id" not in old_data["confirmations"][-1]
    project = (await client.get(f"/api/projects/{project['id']}")).json()["data"]
    new = await start(client, project, previous_run_id=old["id"], feedback="项目人员投入减少，需要重新编制人员排期。")
    first = (await client.get(f"/api/projects/{project['id']}/planning-runs?limit=1")).json()["data"]
    assert first["latest_run_id"] == new["id"] and first["items"][0]["previous_run_id"] == old["id"]
    assert first["next_before"] == first["items"][0]["run_number"]
    second = (await client.get(f"/api/projects/{project['id']}/planning-runs?limit=1&before_run_number={first['next_before']}")).json()["data"]
    assert second["items"][0]["id"] == old["id"] and second["next_before"] is None
    async with SessionLocal() as session:
        (await session.get(KnowledgeDocument, source_id)).active = False
        await session.commit()
    assert (await client.get(f"/api/planning-runs/{new['id']}/workspace")).status_code == 409
    assert (await client.get(f"/api/planning-runs/{old['id']}/evidence/{source_id}")).status_code == 409
    assert (await client.get(f"/api/planning-runs/{old['id']}/plans/{old_data['plans'][0]['id']}")).status_code == 409
    hidden = (await client.get(f"/api/projects/{project['id']}/planning-runs")).json()["data"]["items"]
    assert all(not item["readable"] and "feedback" not in item and "artifact_id" not in item for item in hidden)


async def test_workspace_and_evidence_cannot_cross_project_access(client):
    project, other = await create(client), await create(client)
    run, other_run = await start(client, project), await start(client, other)
    other_workspace = (await client.get(f"/api/planning-runs/{other_run['id']}/workspace")).json()["data"]
    evidence_id = other_workspace["evidence"][0]["id"]
    viewer = await role_client(client, project["id"], "viewer", "workspace-viewer@example.com")
    try:
        assert (await viewer.get(f"/api/planning-runs/{run['id']}/workspace")).status_code == 200
        assert (await viewer.get(f"/api/projects/{project['id']}/planning-runs")).status_code == 200
        assert (await viewer.get(f"/api/planning-runs/{run['id']}/evidence/{evidence_id}")).status_code == 404
        assert (await viewer.get(f"/api/planning-runs/{run['id']}/plans/{other_workspace['plans'][0]['id']}")).status_code == 404
        assert (await viewer.get(f"/api/planning-runs/{other_run['id']}/workspace")).status_code == 404
        assert (await viewer.get(f"/api/projects/{other['id']}/planning-runs")).status_code == 404
    finally:
        await viewer.aclose()
