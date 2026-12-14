import json
from copy import deepcopy
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import func, select

from backend.agent_budget import BudgetExceeded
from backend.config import get_settings
from backend.db import SessionLocal
from backend.models import AgentRun, KnowledgeDocument, Project
from backend.project_planning import agents, materials
from backend.run_snapshots import checksum
from backend.tests.planning_helpers import create, headers
from backend.tests.test_project_planning import start


async def documents(project, count, *, empty_last=False):
    async with SessionLocal() as session:
        row = await session.get(Project, project["id"])
        items = [KnowledgeDocument(tenant_id=row.tenant_id, project_id=row.id, title=f"{project['id'][:8]}资料 {i:03}",
            version=1, body="" if empty_last and i == count - 1 else f"第{i}份资料：保留本项目的实施范围、流程及验收条件。",
            source="项目上传", module="项目资料", license="内部使用", active=True) for i in range(count)]
        session.add_all(items)
        await session.commit()
        return [item.id for item in items]


async def test_all_project_uploads_are_automatic_even_when_old_client_sends_subset(client, monkeypatch):
    project = await create(client)
    ids = await documents(project, 11)
    unrelated = await create(client)
    await documents(unrelated, 3)
    seen = []
    original = agents.invoke

    async def invoke(role, source, mode):
        seen.append({d["id"] for d in source["documents"]})
        return await original(role, source, mode)
    monkeypatch.setattr(agents, "invoke", invoke)
    catalog = (await client.get(f"/api/projects/{project['id']}/planning-sources")).json()["data"]
    assert catalog["count"] == catalog["ready_count"] == 11
    run = await start(client, project, source_ids=ids[:7])
    assert seen and all(sources == set(ids) for sources in seen)
    async with SessionLocal() as session:
        state = (await session.get(AgentRun, run["id"])).state["planning"]
        assert state["source_selection"] == "all"
        assert {d["id"] for d in state["source_manifest"]} == set(ids)


async def test_unparsed_upload_is_reported_without_starting_or_silently_skipping(client):
    project = await create(client)
    await documents(project, 8, empty_last=True)
    catalog = (await client.get(f"/api/projects/{project['id']}/planning-sources")).json()["data"]
    assert catalog["count"] == 8 and catalog["ready_count"] == 7
    response = await client.post(f"/api/projects/{project['id']}/planning-runs", headers=headers(),
        json={"expected_project_version": project["version"]})
    assert response.status_code == 409 and "不会跳过" in response.text
    async with SessionLocal() as session:
        assert await session.scalar(select(func.count()).select_from(AgentRun)) == 0


async def test_version_selection_is_project_scoped_and_new_upload_invalidates_frozen_run(client):
    project = await create(client)
    own = await documents(project, 1)
    other = await create(client)
    unrelated = await documents(other, 1)
    async with SessionLocal() as session:
        document = await session.get(KnowledgeDocument, unrelated[0])
        document.title = (await session.get(KnowledgeDocument, own[0])).title
        document.version = 99
        await session.commit()
    run = await start(client, project)
    assert (await client.get(f"/api/planning-runs/{run['id']}")).status_code == 200
    async with SessionLocal() as session:
        tenant = (await session.get(Project, project["id"])).tenant_id
        session.add(KnowledgeDocument(tenant_id=tenant, project_id=project["id"], title="新补充资料", version=1,
            body="补充接口限流及排期约束，须在新计划中分析。", source="上传", module="接口", license="内部", active=True))
        await session.commit()
    response = await client.get(f"/api/planning-runs/{run['id']}")
    assert response.status_code == 409 and "新增或更新" in response.text
    assert own


def large_source():
    return {"input_id": str(uuid4()), "requirements": "制定完整项目实施计划。", "project": {},
        "documents": [{"id": str(uuid4()), "title": f"完整资料{i}", "body": f"BEGIN-{i}|" + "facts " * 4000 + f"|END-{i}"} for i in range(8)],
        "answers": {}, "answer_refs": [], "analyses": {}, "analysis_refs": {}, "feedback": [], "members": []}


async def test_batches_cover_every_character_and_reuse_persisted_notes(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "model_api_style", "responses")
    monkeypatch.setattr(s, "chat_context_tokens", 12000)
    source = large_source()
    received, saved = [], []

    async def summarize(task, value, schema):
        received.append(deepcopy(value["documents"]))
        return materials.MaterialDigest(text="本批资料约束已核对：按项目范围制定实施、接口检查及验收任务。")

    async def persist(kind, payload):
        assert kind == "planning_materials"
        identifier = str(uuid4())
        saved.append({"id": identifier, **deepcopy(payload)})
        return identifier

    monkeypatch.setattr(materials, "structured", summarize)
    monkeypatch.setattr(materials, "record", persist)
    prepared = await materials.prepare("制定计划", source, materials.MaterialDigest)
    coverage = {d["id"]: [] for d in source["documents"]}
    originals = {d["id"]: d["body"] for d in source["documents"]}
    for batch, snapshot in zip(received, saved, strict=True):
        for part, ref in zip(batch, snapshot["source_refs"], strict=True):
            assert part["body"] == originals[ref["id"]][ref["start"]:ref["end"]]
            assert ref["hash"] == checksum(originals[ref["id"]])
            coverage[ref["id"]].append((ref["start"], ref["end"]))
    for identifier, spans in coverage.items():
        cursor = 0
        for start_at, end_at in sorted(spans):
            assert start_at == cursor
            cursor = end_at
        assert cursor == len(originals[identifier])
    assert prepared["material_processing"]["original_documents"] == 8
    assert materials.fits("制定计划", prepared, materials.MaterialDigest)
    assert not any(k.startswith("_") for k in prepared)
    source["_material_cache"] = saved
    calls = len(received)
    assert await materials.prepare("制定计划", source, materials.MaterialDigest) == prepared
    assert len(received) == calls


async def test_unreliable_or_nonshrinking_summary_never_produces_partial_plan(monkeypatch):
    source = large_source()

    async def oversized(task, value, schema):
        return materials.MaterialDigest(text=" ".join(d["body"] for d in value["documents"]) * 2)

    async def persist(kind, payload):
        return str(uuid4())

    monkeypatch.setattr(materials, "structured", oversized)
    monkeypatch.setattr(materials, "record", persist)
    with pytest.raises(BudgetExceeded, match="没有省略资料"):
        await materials.prepare("制定计划", source, materials.MaterialDigest)


async def test_large_candidate_is_fully_read_before_its_context_is_compacted(monkeypatch):
    source = large_source()
    source["candidate"] = {"title": "待复核方案", "tasks": [{"id": f"T{i}", "description": "acceptance and workflow " * 1000,
        "depends_on": [], "requirement_ids": ["R1"], "owner_role": "负责人", "duration_days": 2} for i in range(3)]}
    original = deepcopy(source["candidate"])
    raw = json.dumps(original, ensure_ascii=False, default=str)
    received, saved = [], []

    async def summarize(task, value, schema):
        received.append(deepcopy(value["documents"]))
        return materials.MaterialDigest(text="已读取本批所有事实、任务编号、职责、依赖及验收约束。")

    async def persist(kind, payload):
        identifier = str(uuid4())
        saved.append({"id": identifier, **deepcopy(payload)})
        return identifier

    monkeypatch.setattr(materials, "structured", summarize)
    monkeypatch.setattr(materials, "record", persist)
    prepared = await materials.prepare("独立复核", source, materials.MaterialDigest)
    spans = []
    for inputs, node in zip(received, saved, strict=True):
        for part, ref in zip(inputs, node["source_refs"], strict=True):
            if ref["kind"] == "candidate":
                assert part["body"] == raw[ref["start"]:ref["end"]]
                spans.append((ref["start"], ref["end"]))
    end = 0
    for start_at, end_at in sorted(spans):
        assert start_at == end
        end = end_at
    assert end == len(raw)
    assert source["candidate"] == original
    assert [t["id"] for t in prepared["candidate"]["tasks"]] == [t["id"] for t in original["tasks"]]
    assert materials.fits("独立复核", prepared, materials.MaterialDigest)


async def test_large_materials_are_persisted_and_citable_across_roles(client, monkeypatch):
    from backend.intelligence import structured
    from backend.project_planning.schemas import Analysis, Finding, Plan
    from backend.run_snapshots import RunSnapshot

    settings = get_settings()
    for key, value in {"model_mode": "real", "model_api_style": "responses", "model_name": "material-fixture",
        "model_base_url": "https://model.test/v1", "model_api_key": "fixture", "agent_context_tokens": 22000,
        "model_context_window": 65536, "agent_token_budget": 500000}.items():
        monkeypatch.setattr(settings, key, value)
    project = await create(client)
    identifiers = await documents(project, 8)
    async with SessionLocal() as session:
        for identifier in identifiers:
            row = await session.get(KnowledgeDocument, identifier)
            row.body = f"BEGIN-{identifier}|" + "workflow facts " * 600 + f"|END-{identifier}"
        await session.commit()
    digest_calls = []

    async def provider(request):
        body = json.loads(request.content)
        source = json.loads(body["input"])["source"]
        assert "_material_cache" not in source
        if body["text"]["format"]["schema"]["properties"].keys() == {"text"}:
            digest_calls.append(source["documents"])
            output = materials.MaterialDigest(text="本批全部资料要求：保留项目范围、流程配置、接口核验及人员验收，未知能力须核实。")
        else:
            role = next(role for role, spec in agents.AGENTS.items() if f"你是独立的{spec.name} Agent" in body["instructions"])
            output = agents.demo(role, source)
            if isinstance(output, Analysis):
                output.findings.append(Finding(text="本批全部资料已列入计划分析依据。", basis="source", evidence_ids=[source["documents"][0]["id"]]))
            if isinstance(output, Plan):
                output.evidence_ids.append(source["documents"][0]["id"])
        return httpx.Response(200, json={"status": "completed", "model": "fixture", "usage": {"input_tokens": 100, "output_tokens": 100},
            "output": [{"content": [{"type": "output_text", "text": output.model_dump_json()}]}]})

    async def adapted(task, source, schema):
        return await structured(task, source, schema, transport=httpx.MockTransport(provider))
    monkeypatch.setattr(agents, "structured", adapted)
    monkeypatch.setattr(materials, "structured", adapted)
    run = await start(client, project)
    assert run["phase"] == "confirm", run.get("blocking_reason")
    assert len(digest_calls) > 1
    async with SessionLocal() as session:
        snapshots = list(await session.scalars(select(RunSnapshot).where(RunSnapshot.run_id == run["id"], RunSnapshot.kind == "planning_materials")))
        assert {i for s in snapshots for i in s.payload["document_ids"]} == set(identifiers)
        assert set(run["plan"]["evidence_ids"]) & {s.id for s in snapshots}
    for snapshot in snapshots:
        response = await client.get(f"/api/planning-runs/{run['id']}/evidence/{snapshot.id}")
        assert response.status_code == 200 and "原始资料" in response.json()["data"]["body"]
