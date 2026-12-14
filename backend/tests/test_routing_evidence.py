"""Contract acceptance: shared applicability, actual fields, completeness and failure."""

import httpx
from sqlalchemy import select

from backend import knowledge_retrieval as pipeline
from backend.db import SessionLocal
from backend.entity_metadata import annotate_entities
from backend.evidence_validation import coverage_items
from backend.knowledge_index import index_document, register
from backend.knowledge_index_models import RetrievalUnit
from backend.models import KnowledgeDocument, Tenant
from backend.query_answer import generation_gate
from backend.query_plan import build_plan
from backend.retrieval_contracts import ExecutionLimits
from backend.retrieval_execution import execution_scope
from backend.retrieval_router import execute_structured


def unit(key, entity, body, entity_type="PLAN", **extra):
    return {"id": key, "document_id": "doc-"+key, "title": "Policy", "heading": "", "text": body,
        "kind": "paragraph", "version": 1, "location": {}, "entity_ids": [entity.casefold()] if entity else [],
        "entity_type": entity_type, "source_chunk_ids": [key], "evidence_role": "direct", **extra}


def test_metadata_requires_an_identity_not_a_mention_and_types_remain_explicit():
    nodes = [{"id": "a", "text": "请参考 PLAN-007 的说明", "kind": "paragraph", "location": {}},
        {"id": "b", "text": '{"id":"PLAN-007","type":"PLAN","limit":30}', "kind": "json_record", "location": {}}]
    annotate_entities(nodes, "s")
    assert not nodes[0]["entity_ids"]
    assert nodes[1]["entity_keys"] == {"plan-007": True} and nodes[1]["entity_type"] == "PLAN"
    rules = [{"id": "c", "text": "适用于所有 PLAN 类型计划。", "kind": "paragraph", "location": {}},
        {"id": "d", "text": "条件：未使用。", "kind": "paragraph", "location": {}}]
    annotate_entities(rules, "policy")
    assert rules[1]["applicability_declarations"][0]["unconditional"]
    rules.append({"id": "e", "text": "但特殊情况除外。", "kind": "paragraph", "location": {}})
    annotate_entities(rules, "policy")
    assert not rules[1]["applicability_declarations"][0]["unconditional"]


def test_shared_rule_is_verified_per_entity_and_cannot_replace_an_actual_value():
    p = build_plan("比较 PLAN-007 和 PLAN-008 的条件和额度")
    a = unit("a", "PLAN-007", "id: PLAN-007\ntype: PLAN\n额度：30。")
    b = unit("b", "PLAN-008", "id: PLAN-008\ntype: OTHER\n额度：60。", entity_type="OTHER")
    shared = unit("s", "", "条件：未使用。适用于所有 PLAN 类型计划。默认额度：100。", shared_rule=True,
        applicability_declarations=[{"entity_type": "PLAN", "unconditional": True, "basis_node": "policy:scope"}])
    items, records = coverage_items(p, [a, b, shared])
    r = next(e for e in records if e.evidence_id == "s")
    assert {link.entity_id: link.applicability for link in r.links} == {"PLAN-007": "VERIFIED", "PLAN-008": "UNVERIFIED"}
    refs = {r.requirement_id: r for r in p.requirements}
    assert any(i.status == "COVERED" and refs[i.requirement_id].entity == "PLAN-007" and refs[i.requirement_id].attribute == "condition" for i in items)
    actual = build_plan("PLAN-007 的额度是多少？")
    items, _ = coverage_items(actual, [{**a, "text": "id: PLAN-007\ntype: PLAN"}, shared])
    assert all(i.status == "MISSING" for i in items)


def test_wrong_time_topic_only_reason_and_critical_exceptions_do_not_pass_gate():
    p = build_plan("PLAN-007 V2 上限是多少？")
    items, _ = coverage_items(p, [unit("old", "PLAN-007", "上限：30。")])
    assert any(i.status == "OUTDATED" for i in items)
    why = build_plan("为什么 PLAN-007 需要审批？")
    evidence = unit("weather", "PLAN-007", "由于下雨，因此比赛延期。")
    report = {"query_plan": why.model_dump(mode="json")}
    assert generation_gate(why.original_query, [evidence], [report])["decision"] == "insufficient"
    permission = build_plan("PLAN-007 是否允许退款？")
    gate = generation_gate(permission.original_query, [unit("rule", "PLAN-007", "适用条件：未使用。")],
        [{"query_plan": permission.model_dump(mode="json")}])
    assert gate.get("blocked_conclusions") and gate["decision"] != "answer"


async def test_structured_outage_never_substitutes_document_values(monkeypatch):
    from types import SimpleNamespace

    from backend.tests.test_api import project  # noqa: F401 -- shared helpers remain authorized
    plan = build_plan("当前项目负责人是谁？")
    async def unavailable(*args, **kwargs):
        raise httpx.ConnectError("offline")
    monkeypatch.setattr("backend.chat_runtime.runtime_evidence", unavailable)
    with execution_scope(plan) as budget:
        assert await execute_structured(None, SimpleNamespace(), None, plan) == []
        assert budget.trace[-1]["status"] == "UNAVAILABLE" and not budget.trace[-1]["fallback"]
    fake_document = unit("old", "", "负责人：旧联系人。")
    gate = generation_gate(plan.original_query, [fake_document], [{"query_plan": plan.model_dump(mode="json")}])
    assert gate["decision"] == "insufficient"


async def test_enumeration_scans_all_pages_but_context_can_remain_partial(monkeypatch):
    async def count(values):
        return [max(1, len(v)//4) for v in values]
    async def rerank(question, hits):
        return [{**h, "rerank_score": .9} for h in hits]
    monkeypatch.setattr("backend.knowledge_index.model_counts", count)
    monkeypatch.setattr(pipeline, "token_counts", count)
    monkeypatch.setattr(pipeline, "rerank", rerank)
    async with SessionLocal() as session:
        tenant = await session.scalar(select(Tenant).where(Tenant.slug == "legacy-demo"))
        doc = KnowledgeDocument(tenant_id=tenant.id, title="完整条款", version=1, module="test", source="rules.md",
            license="test", body="# 条件\n"+"\n".join(f"- 条件{i}：必须满足要求。" for i in range(80)))
        session.add(doc)
        await session.flush()
        source = await register(session, doc)
        await index_document(session, source)
        first = await session.scalar(select(RetrievalUnit).where(RetrievalUnit.document_id == source.id).order_by(RetrievalUnit.ordinal))
        async def recall(*args, **kwargs):
            return [pipeline.hit(first, doc, score=1)], {"bm25": 1, "vector": 0}
        monkeypatch.setattr(pipeline, "recall", recall)
        result = await pipeline.run(session, tenant.id, "列出全部条件", [], 1800,
            {"relevance_mode": "rules", "min_rerank_score": .5})
        enum = result["enumeration"]
        assert enum["scan_complete"] and enum["items_found"] == 80 and enum["pages_scanned"] == 3
        assert not enum["answer_complete"] and enum["completeness"] == "partial"
        assert result["answer_gate"]["decision"] != "answer"
        from backend.enumeration_retrieval import traverse
        with execution_scope(limits=ExecutionLimits(max_scan_pages=1)):
            _, limited, _ = await traverse(session, [pipeline.hit(first, doc)], {source.id: (source, doc)})
            assert limited.has_more and not limited.scan_complete and limited.items_found == 32


async def test_shared_policy_pipeline_retains_identity_and_scope_citations(monkeypatch):
    async def count(values):
        return [max(1, len(v)//4) for v in values]
    async def rerank(question, hits):
        return [{**h, "rerank_score": .95} for h in hits]
    monkeypatch.setattr("backend.knowledge_index.model_counts", count)
    monkeypatch.setattr(pipeline, "token_counts", count)
    monkeypatch.setattr(pipeline, "rerank", rerank)
    async with SessionLocal() as session:
        tenant = await session.scalar(select(Tenant).where(Tenant.slug == "legacy-demo"))
        sources = []
        for title, name, body in (
            ("实体登记", "entity.json", '{"PLAN-007":{"id":"PLAN-007","type":"PLAN","limit":30}}'),
            ("公共条款", "rules.md", "# 适用范围\n适用于所有 PLAN 类型计划。\n\n# 条件\n条件：未使用。"),
        ):
            doc = KnowledgeDocument(tenant_id=tenant.id, title=title, version=1, module="test", source=name, license="test", body=body)
            session.add(doc)
            await session.flush()
            source = await register(session, doc, filename=name)
            await index_document(session, source)
            sources.append(source)
        units = list(await session.scalars(select(RetrievalUnit)))
        async def lexical(tenants, ids, query, **kwargs):
            target = sources[1].id if "所有" in query else sources[0].id
            return [(u.id, 1.0) for u in units if u.document_id == target and target in ids]
        monkeypatch.setattr("backend.knowledge_search.search", lexical)
        # Generation-context accounting now includes identity, scope citations
        # and version-bound span references, not only embedding-token text.
        result = await pipeline.run(session, tenant.id, "PLAN-007 的适用条件是什么？", [], 6000,
            {"relevance_mode": "rules", "min_rerank_score": .5})
        assert result["chunks"] and "未使用" in result["evidence_text"], result["diagnostics"]
        assert any(h["document_id"] == sources[0].id for h in result["chunks"])
        records = result["evidence_coverage"]["evidence_records"]
        assert any(link["relation_type"] == "SHARED" and link["applicability"] == "VERIFIED"
            for record in records for link in record["links"])


def test_comparison_units_and_product_versions_are_checked():
    p = build_plan("比较 PLAN-007 和 PLAN-008 的限额，哪个更大？")
    gate = generation_gate(p.original_query, [unit("a", "PLAN-007", "限额：30元。"), unit("b", "PLAN-008", "限额：50美元。")],
        [{"query_plan": p.model_dump(mode="json")}])
    assert gate["decision"] == "partial" and "numeric_order" in gate["blocked_conclusions"]
    p = build_plan("API V2 的上限是多少？")
    old = unit("v1", "", "API V1 上限：30。")
    items, _ = coverage_items(p, [old])
    assert any(i.status == "OUTDATED" for i in items)


async def test_unsupported_live_field_never_calls_document_retrieval(client, monkeypatch):
    from unittest.mock import AsyncMock

    from backend.tests.test_chat import new_chat, send
    retrieval = AsyncMock()
    monkeypatch.setattr("backend.chat.retrieve", retrieval)
    response = await send(client, await new_chat(client), "当前项目字段 `unknown_field` 的当前值是多少？")
    assert response.status_code == 200
    message = response.json()["data"]["messages"][-1]
    assert message["mode"] == "insufficient" and not message["citations"]
    retrieval.assert_not_awaited()


def test_context_budget_keeps_dependencies_atomic(monkeypatch):
    from backend.config import get_settings
    from backend.query_answer import select_source_context
    from backend.retrieval_execution import ExecutionBudget
    monkeypatch.setattr(get_settings(), "model_mode", "real")
    sources = [{"id": "rule", "text": "允许退款", "required_source_ids": ["exception"]},
        {"id": "exception", "text": "例外条款"*2000}, {"id": "other", "text": "独立事实"}]
    chosen = select_source_context(sources, ExecutionBudget(ExecutionLimits(max_context_tokens=80)))
    assert [s["id"] for s in chosen] == ["other"]
    assert select_source_context(sources[:1], ExecutionBudget()) == []


def test_conflicts_survive_context_omission_and_leave_independent_facts_answerable():
    import json

    from backend.query_evidence import coverage
    from backend.retrieval_router import structured_records

    plan = build_plan("当前项目负责人是谁，PLAN-007 的上限是多少？")
    a, b = unit("a", "PLAN-007", "上限：30。"), unit("b", "PLAN-007", "上限：60。")
    initial = coverage(plan, [a, b])
    conflicts = {i["requirement_id"]: i["evidence_ids"] for i in initial["items"] if i["status"] == "CONFLICT"}
    assert conflicts
    observation = {"query_plan": plan.model_dump(mode="json"), "evidence_coverage": {"conflict_requirements": conflicts}}
    assert generation_gate(plan.original_query, [a], [observation])["decision"] == "conflict"
    task = next(t for t in plan.tasks if t.execution_path == "STRUCTURED_READ")
    live = {"id": "runtime:owner", "kind": "runtime", "text": json.dumps({"projects": [
        {"project": "XL-107", "owner": {"name": "当前负责人"}}]})}
    live["evidence_records"] = [r.model_dump(mode="json") for r in structured_records(live, task)]
    gate = generation_gate(plan.original_query, [live, a], [observation])
    assert gate["decision"] == "partial"
    assert set(gate["blocked_conclusions"]) == set(conflicts)


def test_count_and_bounded_details_have_separate_completeness_requirements():
    import json

    from backend.query_evidence import coverage
    from backend.retrieval_router import structured_records

    plan = build_plan("当前项目有多少逾期任务，请列出详情")
    assert {r.attribute for r in plan.requirements} == {"tasks", "task_items"}
    for total, truncated, expected in ((3, True, "PARTIAL"), (1, False, "COVERED")):
        source = {"id": "runtime:tasks", "kind": "runtime", "text": json.dumps({"tasks": {
            "count": total, "items": [{"id": "t1"}], "truncated": truncated}})}
        source["evidence_records"] = [r.model_dump(mode="json") for r in structured_records(source, plan.tasks[0])]
        report = coverage(plan, [source])
        assert report["items"][0]["status"] == "COVERED"
        assert report["items"][1]["status"] == expected


async def test_entity_backfill_preview_and_apply_preserve_publication_and_vector_identity(monkeypatch):
    from backend.knowledge_index_models import DocumentNode
    from scripts.backfill_entity_metadata import backfill

    async def count(values):
        return [max(1, len(v)//4) for v in values]
    monkeypatch.setattr("backend.knowledge_index.model_counts", count)
    async with SessionLocal() as session:
        tenant = await session.scalar(select(Tenant).where(Tenant.slug == "legacy-demo"))
        doc = KnowledgeDocument(tenant_id=tenant.id, title="对象登记", version=1, module="test",
            source="entity.json", license="test", body='{"id":"PLAN-007","type":"PLAN","limit":30}')
        session.add(doc)
        await session.flush()
        source = await register(session, doc, filename="entity.json")
        await index_document(session, source)
        nodes = list(await session.scalars(select(DocumentNode).where(DocumentNode.document_id == source.id)))
        units = list(await session.scalars(select(RetrievalUnit).where(RetrievalUnit.document_id == source.id)))
        keys = {"entity_metadata_schema", "entity_keys", "entity_ids", "entity_type", "applicability_declarations"}
        for node in nodes:
            node.structure = {k: v for k, v in node.structure.items() if k not in keys}
        for chunk in units:
            chunk.location = {k: v for k, v in chunk.location.items() if k not in keys}
        await session.commit()
        identity = [(u.id, u.node_id, u.location["build_id"], u.content_hash, u.embedding_fingerprint, u.vector_revision) for u in units]
        publication = (source.latest_version, source.text_version, source.vector_version, source.text_build_id, source.active_build_id)
        preview = await backfill(session, source, doc)
        assert preview["status"] == "preview" and preview["chunks"] == len(units)
        assert all("entity_metadata_schema" not in n.structure for n in nodes)
        result = await backfill(session, source, doc, apply=True)
        await session.commit()
        assert result["status"] == "applied"
        assert any(n.structure.get("entity_keys", {}).get("plan-007") for n in nodes)
        assert any("plan-007" in u.location.get("entity_ids", []) for u in units)
        assert identity == [(u.id, u.node_id, u.location["build_id"], u.content_hash, u.embedding_fingerprint, u.vector_revision) for u in units]
        assert publication == (source.latest_version, source.text_version, source.vector_version, source.text_build_id, source.active_build_id)


async def test_exact_task_uuid_never_returns_other_task_rows(client):
    import json

    from backend.tests.test_api import project
    from backend.tests.test_chat import new_chat, send
    from backend.tests.test_chat_live_queries import seed_tasks

    p = await project(client)
    tasks, _ = await seed_tasks(client, p, count=2)
    response = await send(client, await new_chat(client, p["id"]), f"任务 {tasks[0].id} 的状态是什么？")
    assert response.status_code == 200
    message = response.json()["data"]["messages"][-1]
    source = next(s for s in message["citations"] if s["kind"] == "runtime")
    snapshot = json.loads(source["text"])
    assert snapshot["tasks"]["count"] == 1
    assert [row["id"] for row in snapshot["tasks"]["items"]] == [tasks[0].id]
