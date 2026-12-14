from collections import Counter

import pytest
from sqlalchemy import select

from backend.db import SessionLocal
from backend.models import WorkflowOutbox
from backend.project_planning import agents
from backend.project_planning.schemas import Question
from backend.run_snapshots import RunSnapshot
from backend.tests.planning_helpers import create, headers
from backend.tests.test_api import role_client
from backend.tests.test_project_planning import post, start


@pytest.fixture
def missing_information(monkeypatch):
    original, calls = agents.invoke, Counter()

    async def invoke(role, source, mode):
        calls[role] += 1
        result = await original(role, source, mode)
        if role in {"business", "resources"} and role + "_detail" not in source["answers"]:
            result.questions = [Question(id=role + "_detail", role=role,
                text="请补充业务审核负责人。" if role == "business" else "请补充人员可投入时间。",
                impact="该信息影响责任分工和排期。")]
        return result

    monkeypatch.setattr(agents, "invoke", invoke)
    return calls


async def test_save_supplements_is_separate_from_explicit_continue(client, missing_information):
    project = await create(client)
    response = await client.post(f"/api/projects/{project['id']}/planning-runs", headers=headers(),
        json={"expected_project_version": project["version"]})
    initial = response.json()["data"]
    assert initial["status"] == "pending" and not initial["history"]
    run = (await client.get(f"/api/planning-runs/{initial['id']}")).json()["data"]
    before = missing_information.copy()
    rounds = run["budget"]["rounds"]
    assert len(run["questions"]) == 2
    assert all(role["status"] == "waiting_information" for role in run["roles"] if role["id"] in {"business", "resources"})
    assert (await post(client, run, "continue")).status_code == 409

    saved = await post(client, run, "answers", answers={"business_detail": "客服主管负责审核。"})
    run = saved.json()["data"]
    assert run["status"] == "preparing_materials" and not run["awaiting_resume"]
    assert len(run["questions"]) == 1 and len(run["clarification_questions"]) == 2
    assert "continue" not in run["allowed_actions"]
    assert missing_information == before and run["budget"]["rounds"] == rounds
    assert (await post(client, run, "continue")).status_code == 409

    saved = await post(client, run, "answers", answers={"resources_detail": "每周两天。"})
    run = saved.json()["data"]
    assert run["awaiting_resume"] and "continue" in run["allowed_actions"]
    assert all(role["status"] == "waiting_resume" for role in run["roles"] if role["id"] in {"business", "resources"})
    assert missing_information == before and run["budget"]["rounds"] == rounds
    # Reloading the project/Run must not start another analysis or lose answers.
    reloaded = (await client.get(f"/api/planning-runs/{run['id']}")).json()["data"]
    assert reloaded["answers"] == run["answers"] and reloaded["awaiting_resume"]
    assert (await client.get(f"/api/projects/{project['id']}")).json()["data"]["latest_run"]["id"] == run["id"]

    key = headers()
    payload = {"expected_version": run["version"]}
    continued = await client.post(f"/api/planning-runs/{run['id']}/continue", headers=key, json=payload)
    assert continued.status_code == 200, continued.text
    completed = (await client.get(f"/api/planning-runs/{run['id']}")).json()["data"]
    assert completed["phase"] == "confirm" and not completed["awaiting_resume"]
    assert not completed["clarification_questions"]
    after = missing_information.copy()
    assert after["business"] == after["resources"] == 2
    assert after["product"] == before["product"]
    replay = await client.post(f"/api/planning-runs/{run['id']}/continue", headers=key, json=payload)
    assert replay.status_code == 200 and missing_information == after
    async with SessionLocal() as session:
        assert len(list(await session.scalars(select(WorkflowOutbox).where(WorkflowOutbox.run_id == run["id"])))) == 2
        evidence = list(await session.scalars(select(RunSnapshot).where(
            RunSnapshot.run_id == run["id"], RunSnapshot.kind == "planning_answers")))
        assert len(evidence) == 2 and all(row.payload["questions"] for row in evidence)


async def test_continue_checks_permissions_versions_and_current_saved_answers(client, missing_information):
    project = await create(client)
    run = await start(client, project)
    helper = await role_client(client, project["id"], "approver", "supplement-helper@example.com")
    try:
        saved = await post(helper, run, "answers", answers={"business_detail": "业务负责人。", "resources_detail": "每周三天。"})
        assert saved.status_code == 200, saved.text
        ready = saved.json()["data"]
        assert "continue" not in ready["allowed_actions"]
        assert (await post(helper, ready, "continue")).status_code == 403
        assert (await post(client, run, "continue")).status_code == 409
        # Withdraw a previously answered item: an unknown answer must block continuation.
        saved = await post(client, ready, "answers", answers={"business_detail": "不知道"})
        run = saved.json()["data"]
        assert not run["awaiting_resume"] and "business_detail" not in run["answers"]
        assert (await post(client, run, "continue")).status_code == 409
        assert missing_information["planner"] == 0
        assert (await post(client, run, "answers", answers={"foreign_question": "不属于本轮的问题。"})).status_code == 422
    finally:
        await helper.aclose()


async def test_local_restart_recovers_pending_run_but_never_resumes_saved_supplements(client, missing_information, monkeypatch):
    from backend.config import get_settings
    from backend.execution import recover_local_events

    monkeypatch.setattr(get_settings(), "execution_mode", "worker")
    run = await start(client, await create(client))
    assert run["status"] == "pending"
    monkeypatch.setattr(get_settings(), "execution_mode", "inline")
    await recover_local_events()
    run = (await client.get(f"/api/planning-runs/{run['id']}")).json()["data"]
    assert len(run["questions"]) == 2
    saved = await post(client, run, "answers", answers={"business_detail": "客服主管。", "resources_detail": "每周三天。"})
    assert saved.json()["data"]["awaiting_resume"]
    before = missing_information.copy()
    await recover_local_events()
    assert missing_information == before
    assert (await client.get(f"/api/planning-runs/{run['id']}")).json()["data"]["awaiting_resume"]


async def test_local_startup_and_background_delivery_do_not_execute_same_job_twice(client, missing_information, monkeypatch):
    import asyncio

    from backend import worker
    from backend.config import get_settings
    from backend.execution import process_local_event

    monkeypatch.setattr(get_settings(), "execution_mode", "worker")
    run = await start(client, await create(client))
    async with SessionLocal() as session:
        identifier = await session.scalar(select(WorkflowOutbox.id).where(WorkflowOutbox.run_id == run["id"]))
    original, consumed = worker.process_event, []

    async def observed(identifier):
        consumed.append(identifier)
        await asyncio.sleep(.01)
        await original(identifier)

    monkeypatch.setattr(worker, "process_event", observed)
    await asyncio.gather(process_local_event(identifier), process_local_event(identifier))
    assert consumed == [identifier]
    assert missing_information["business"] == missing_information["resources"] == 1
