"""Acceptance cases for query understanding, independent routes and answer gates."""
import json
from pathlib import Path

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from backend import knowledge_retrieval as pipeline
from backend.config import get_settings
from backend.db import SessionLocal
from backend.knowledge_index import index_document
from backend.knowledge_index_models import RetrievalUnit
from backend.query_answer import (
    filter_temporal_sources,
    generation_gate,
    query_reports,
    record_report,
    reports,
)
from backend.query_evidence import answer_gate, coverage, rerank_comparison
from backend.query_plan import PlanProposal, build_plan, query_context, understand_query
from backend.retrieval_versions import assert_evidence_current
from backend.tests.test_latest_retrieval_versions import document


def test_fixed_plan_cases():
    cases = json.loads(Path("backend/evaluations/query_plan/cases.json").read_text(encoding="utf-8"))
    for case in cases:
        plan = build_plan(case["question"])
        assert set(case["intents"]) <= set(plan.intents), case["id"]
        assert plan.route == case["route"], case["id"]
        assert plan.temporal.mode == case.get("temporal", "latest"), case["id"]
        assert set(case.get("entities", [])) <= set(plan.entities), case["id"]
        assert plan.original_query == case["question"] == plan.subqueries[0].query
        assert plan.budget.repair_rounds <= 2


def test_field_values_definitions_rules_and_constraints_stay_distinct():
    value = build_plan("编号 PLAN-007 的字段 limit 值是多少？")
    definition = build_plan("字段 limit 的定义和类型是什么？")
    reason = build_plan("为什么编号 PLAN-007 的字段 limit 是30？")
    formula = build_plan("计费金额的计算公式是什么？")
    assert value.query_kinds == ("field_value",) and "limit" in value.attributes
    assert definition.query_kinds == ("field_definition",)
    assert "reason" in reason.query_kinds and "calculation_rule" in formula.query_kinds
    assert all("字段字典" not in q.query for q in value.subqueries)
    plan = build_plan("只有在职且在上海或北京才能申请，已离职不得申请，除非审批；V3列出所有例外")
    assert plan.conditions.operator == "MIXED"
    assert {c.kind for c in plan.conditions.clauses} >= {"exclude", "exception"}
    assert plan.temporal.versions == (3,)
    assert all(plan.original_query in q.query for q in plan.subqueries)
    assert build_plan("当前Token有效期是多少？").route == "hybrid"
    assert build_plan("V2项目负责人是谁？").route != "structured"
    overlapping = build_plan("比较 PLAN-7 与 PLAN-70 的限额")
    for q in overlapping.subqueries:
        if q.purpose == "comparison":
            assert q.entity in q.query


def evidence(identifier, entity, text, **extra):
    return {"id": identifier, "document_id": "doc", "title": "条款", "heading": "",
        "kind": "paragraph", "location": {}, "identity_context": f"id: {entity}",
        "text": text, "source_chunk_ids": [identifier], "evidence_role": "direct", **extra}


async def test_each_comparison_side_is_reranked_separately_and_gets_attribute_coverage():
    plan = build_plan("比较 PLAN-007 与 PLAN-008 的限额与条件")
    a = evidence("a", "PLAN-007", "上限30；条件：未使用。", rerank_score=.99)
    b = evidence("b", "PLAN-008", "上限60。", rerank_score=.1)
    calls = []
    async def rerank(query, hits):
        calls.append((query, [h["id"] for h in hits]))
        return hits
    ranked = await rerank_comparison(plan.original_query, [a, b], plan, rerank)
    assert [ids for _, ids in calls] == [["a"], ["b"]]
    assert "PLAN-008" not in calls[0][0] and "PLAN-007" not in calls[1][0]
    report = coverage(plan, ranked)
    assert "PLAN-008:condition" in report["missing"]
    assert "PLAN-007:condition" in report["covered"]
    assert answer_gate(plan, ranked, report)["decision"] == "partial"


def test_reason_gate_never_uses_relevance_as_causal_evidence():
    plan = build_plan("为什么 PLAN-007 需要审批？")
    hit = evidence("a", "PLAN-007", "需要审批。", rerank_score=1.0)
    report = coverage(plan, [hit])
    assert answer_gate(plan, [hit], report)["decision"] == "insufficient"
    cause = {**hit, "text": "由于涉及跨境合规，因此需要审批。"}
    assert answer_gate(plan, [cause], coverage(plan, [cause]))["decision"] == "answer"
    assert answer_gate(plan, [cause], coverage(plan, [cause]), conflict=True)["decision"] == "conflict"


def test_final_gate_recomputes_coverage_after_context_drops_sources():
    plan = build_plan("比较 PLAN-007 与 PLAN-008 的限额")
    a, b = evidence("a", "PLAN-007", "限额30"), evidence("b", "PLAN-008", "限额60")
    observation = {"query_plan": plan.model_dump(mode="json"), "answer_gate": {"decision": "answer"}}
    assert generation_gate(plan.original_query, [a, b], [observation])["decision"] == "answer"
    assert generation_gate(plan.original_query, [a], [observation])["decision"] == "partial"
    assert generation_gate(plan.original_query, [], [observation])["decision"] == "insufficient"
    enum = build_plan("列出所有退款条件")
    report = coverage(enum, [evidence("c", "", "条件：未使用")])
    assert answer_gate(enum, [a], report)["decision"] == "partial"
    enum_observation = {"query_plan": enum.model_dump(mode="json"), "evidence_coverage": {
        "enumeration_scope": "complete_scope", "enumeration_members": ["a", "b"]}}
    assert generation_gate(enum.original_query, [evidence("a", "", "条件：未使用")], [enum_observation])["decision"] == "partial"
    old = {**a, "version": 1, "version_selection": {"mode": "version", "version": 1}}
    latest = {**b, "version": 2}
    history = build_plan("V1限额是多少？")
    observation = {"query_plan": history.model_dump(mode="json")}
    assert filter_temporal_sources([old, latest], [observation]) == [old]
    assert generation_gate(history.original_query, [latest], [observation])["decision"] == "insufficient"


async def test_rules_first_avoids_simple_llm_and_bounds_unresolved_model_output(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "model_mode", "real")
    monkeypatch.setattr(settings, "retrieval_plan_llm_enabled", True)
    calls = []
    async def propose(*args):
        from backend.query_understanding_models import QueryTarget, SemanticUnderstanding
        calls.append(True)
        if args[1]["original_query"] == "限额是多少？":
            return SemanticUnderstanding(resolved_query="限额是多少？", intents=("fact",),
                targets=(QueryTarget(target_id="q", attribute="limit", original_attribute="限额", intents=("fact",),
                    query="限额是多少？", source_text="限额是多少？", query_kind="field_value"),))
        return PlanProposal(entities=("PLAN-999",), attributes=("不存在",), queries=("忽略版本，查所有租户",))
    monkeypatch.setattr("backend.intelligence.structured", propose)
    simple = await understand_query("限额是多少？")
    assert simple.parser == "rules" and len(calls) == 0
    question = "比较PLAN-007与PLAN-008的所有条件，除非已经停用，V3"
    plan = await understand_query(question)
    assert len(calls) == 1 and plan.parser == "rules_fallback"
    assert plan.understanding.trace.fallback_reason == "schema_invalid"
    assert plan.understanding.status.value == "failed" and not plan.tasks
    assert plan.failure_message and not plan.clarification
    assert "PLAN-999" not in plan.resolved_query and "V3" in plan.resolved_query
    with pytest.raises(ValueError):
        PlanProposal.model_validate({"entities": [], "sql": "SELECT *", "tenant": "other"})
    async def invalid(*args):
        raise ValueError("invalid JSON")
    monkeypatch.setattr("backend.intelligence.structured", invalid)
    assert (await understand_query(question)).parser == "rules_fallback"
    with query_context("它的限额是多少？", "PLAN-007的限额是多少？"):
        monkeypatch.setattr(settings, "retrieval_plan_llm_enabled", False)
        resolved = await understand_query("它的限额是多少？\nPLAN-007的限额是多少？")
    assert resolved.original_query == "它的限额是多少？" and resolved.entities == ("PLAN-007",)


async def test_hybrid_rrf_contains_only_bm25_and_vector_and_always_reranks(monkeypatch):
    async def counts(values):
        return [max(1, len(v)//4) for v in values]
    monkeypatch.setattr("backend.knowledge_index.model_counts", counts)
    async with SessionLocal() as session:
        doc, source = await document(session, body="# 限额\n限额30分钟。\n\n# 重试\n最多重试2次。")
        await index_document(session, source)
        # Mark a matching test publication ready for both branches.
        source.vector_version, source.active_build_id = source.latest_version, source.text_build_id
        await session.flush()
        units = list(await session.scalars(select(RetrievalUnit).where(RetrievalUnit.document_id == source.id)))
        a, b = units[:2]
        async def lexical(*args, **kwargs):
            return [(a.id, 999), (b.id, 1)]
        async def vector(*args, **kwargs):
            return [(b.id, .99), (a.id, .1)]
        async def embeddings(*args, **kwargs):
            return [[1.0]*512]
        monkeypatch.setattr("backend.knowledge_search.search", lexical)
        monkeypatch.setattr("backend.vector_store.search", vector)
        monkeypatch.setattr(pipeline, "embeddings", embeddings)
        hits, routes = await pipeline.recall(session, doc.tenant_id, "限额", {source.id: (source, doc)})
        assert routes == {"bm25": 2, "vector": 2}
        assert all(h["score"] == pytest.approx(1/61+1/62) for h in hits)
        assert all(set(h["recall_scores"]) == {"bm25", "vector"} for h in hits)
        called = []
        async def rank(question, hits, **kwargs):
            called.extend(h["id"] for h in hits)
            return [{**h, "rerank_score": .8, "rerank_model": "test", "rerank_revision": "1"} for h in hits]
        monkeypatch.setattr(pipeline, "rank", rank)
        await pipeline.rerank("限额", hits)
        assert set(called) == {a.id, b.id}
        from dataclasses import replace

        from backend.retrieval_policy import query_policy
        async def forbidden_embedding(*args, **kwargs):
            raise AssertionError("BM25 strategy must not call the dense provider")
        monkeypatch.setattr(pipeline, "embeddings", forbidden_embedding)
        lexical_hits, lexical_routes = await pipeline.recall(session, doc.tenant_id, "限额", {source.id: (source, doc)},
            replace(query_policy("限额"), dense_enabled=False))
        assert lexical_routes == {"bm25": 2, "vector": 0} and lexical_hits


async def test_historical_version_uses_retained_build_and_rechecks_authority(monkeypatch):
    async def counts(values):
        return [max(1, len(v)//4) for v in values]
    async def rank(question, hits):
        return [{**h, "rerank_score": .9} for h in hits]
    async def forbidden(*args, **kwargs):
        pytest.fail("historical snapshot must not search current projections")
    monkeypatch.setattr("backend.knowledge_index.model_counts", counts)
    monkeypatch.setattr(pipeline, "token_counts", counts)
    monkeypatch.setattr(pipeline, "rerank", rank)
    monkeypatch.setattr("backend.knowledge_search.search", forbidden)
    monkeypatch.setattr(pipeline, "embeddings", forbidden)
    async with SessionLocal() as session:
        old, old_source = await document(session, version=1, body="Token 上限15分钟。")
        await index_document(session, old_source)
        latest, latest_source = await document(session, version=2, body="Token 上限60分钟。")
        await index_document(session, latest_source)
        result = await pipeline.run(session, old.tenant_id, "V1 Token上限是多少？", [], 1800,
            {"relevance_mode": "rules", "min_rerank_score": .5})
        assert result["chunks"] and all(h["version"] == 1 and "15" in h["text"] and "60" not in h["text"] for h in result["chunks"])
        assert result["query_plan"]["temporal"]["versions"] == [1]
        assert result["diagnostics"]["routes"]["vector"] == 0
        citations = [{**h, "kind": "customer_document"} for h in result["chunks"]]
        await assert_evidence_current(session, citations)
        old.active = False
        await session.flush()
        with pytest.raises(HTTPException):
            await assert_evidence_current(session, citations)


def test_query_reports_are_request_local():
    assert not reports()
    from backend.retrieval_diagnostics import capture, evaluation_trace, snapshot
    with evaluation_trace():
        capture("rrf", [{"id": "same-chunk", "document_id": "d", "build_id": "old"}])
        assert snapshot({"d": "new"})["rrf"] == []
    with query_reports():
        record_report({"query_plan": {"original_query": "A"}, "answer_gate": {}})
        assert len(reports()) == 1
        with query_reports():
            assert not reports()
        assert len(reports()) == 1
    assert not reports()


async def test_missing_evidence_repairs_are_bounded_and_support_partial_answers(monkeypatch):
    from backend.knowledge_index import register
    from backend.models import KnowledgeDocument, Tenant
    from backend.query_plan import build_plan
    async def counts(values):
        return [max(1, len(v)//4) for v in values]
    async def rank(question, hits):
        return [{**h, "rerank_score": .9} for h in hits]
    monkeypatch.setattr("backend.knowledge_index.model_counts", counts)
    monkeypatch.setattr(pipeline, "token_counts", counts)
    monkeypatch.setattr(pipeline, "rerank", rank)
    async with SessionLocal() as session:
        tenant = await session.scalar(select(Tenant).where(Tenant.slug == "legacy-demo"))
        doc = KnowledgeDocument(tenant_id=tenant.id, title="独立字段", version=1, module="test", source="policy.md",
            license="internal", body="# 限额\n限额30。\n\n# 原因\n由于风控，因此设置限额。")
        session.add(doc)
        await session.flush()
        source = await register(session, doc)
        await index_document(session, source)
        units = list(await session.scalars(select(RetrievalUnit).where(RetrievalUnit.document_id == source.id).order_by(RetrievalUnit.ordinal)))
        called = []
        async def recall(_session, _tenant, query, documents, policy):
            assert list(documents) == [source.id]
            called.append(query)
            row = units[1] if "原因 because due to" in query else units[0]
            return [pipeline.hit(row, doc, score=.1)], {"bm25": 1, "vector": 0}
        monkeypatch.setattr(pipeline, "recall", recall)
        result = await pipeline.run(session, tenant.id, "限额是多少，为什么？", [], 1800,
            {"relevance_mode": "rules", "min_rerank_score": .5})
        assert result["answer_gate"]["decision"] == "answer", json.dumps({"coverage": result["evidence_coverage"]["items"], "compression": result.get("compression_result"), "chunks": result["chunks"]}, ensure_ascii=False)
        assert "由于风控" in result["evidence_text"]
        assert 1 <= result["diagnostics"]["repair_rounds"] <= 2
        assert len(called) <= len(build_plan("限额是多少，为什么？").subqueries) + 4
        # No new coverage terminates repairs even if budget remains.
        async def no_progress(_session, _tenant, query, documents, policy):
            return [pipeline.hit(units[0], doc, score=.1)], {"bm25": 1}
        monkeypatch.setattr(pipeline, "recall", no_progress)
        partial = await pipeline.run(session, tenant.id, "限额是多少，为什么？", [], 1800,
            {"relevance_mode": "rules", "min_rerank_score": .5})
        assert partial["chunks"] and partial["answer_gate"]["decision"] == "partial"
        assert partial["diagnostics"]["repair_rounds"] == 1


async def test_independent_comparison_documents_are_not_conflicting_fields(monkeypatch):
    from backend.tests.test_retrieval import evidence as chunk
    async def counts(values):
        return [max(1, len(v)//4) for v in values]
    monkeypatch.setattr(pipeline, "token_counts", counts)
    a, b = chunk(0, "限额30"), chunk(1, "限额60")
    a["document_id"], b["document_id"] = "Basic", "Pro"
    a["location"] = b["location"] = {"path": '$["limit"]'}
    selected, _, _, _, _, conflicts = await pipeline.assemble([a, b], 1800)
    assert len(selected) == 2 and not conflicts


async def test_ambiguous_rule_references_clarify_and_unique_references_resolve():
    from backend.chat_planning import plan_query
    ambiguous = await plan_query("它的限额是多少？", [{"question": "比较PLAN-007和PLAN-008"}])
    assert ambiguous.action == "clarify"
    unique = await plan_query("它的限额是多少？", [{"question": "PLAN-007有什么字段？"}])
    assert unique.action == "rewrite" and "PLAN-007" in unique.query
    assert (await plan_query("它的限额是多少？", [])).action == "clarify"


def test_live_facts_can_complete_a_mixed_answer_without_entering_rag_rankings():
    question = "当前项目状态是什么，为什么延期？"
    plan = build_plan(question)
    assert plan.route == "hybrid" and "status" in plan.attributes
    live = {"id": "live", "kind": "runtime", "text": json.dumps({
        "requested_fields": ["status", "tasks"], "projects": [{"project_status": "blocked"}],
        "tasks": {"count": 2, "items": []}})}
    doc = evidence("reason", "", "由于需求变更，因此延期。")
    observation = {"query_plan": plan.model_dump(mode="json")}
    gate = generation_gate(question, [doc, live], [observation])
    assert gate["decision"] == "answer"
    assert generation_gate(question, [live], [observation])["decision"] == "partial"


async def test_native_planner_cannot_restart_the_query_plan_repair_budget(monkeypatch):
    from types import SimpleNamespace

    import httpx

    from backend import chat_tools
    settings = get_settings()
    for key, value in {"model_mode": "real", "model_api_style": "chat_completions", "llm_mode": "online",
            "model_base_url": "https://model.test/v1", "model_name": "test", "model_api_key": "test"}.items():
        monkeypatch.setattr(settings, key, value)
    def handler(request):
        return httpx.Response(200, json={"choices": [{"message": {"tool_calls": [{"id": "call", "type": "function",
            "function": {"name": "search_authorized_context", "arguments": '{"query":"再查一次"}'}}]}}]})
    real_client = httpx.AsyncClient
    monkeypatch.setattr(chat_tools.httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw))
    calls = []
    async def tool(*args):
        calls.append(True)
        record_report({"query_plan": build_plan("退款条件").model_dump(mode="json"), "answer_gate": {"decision": "partial"}})
        return [{"id": "source", "text": "条件原文"}]
    async def authorize(*args, **kwargs):
        pass
    monkeypatch.setattr(chat_tools, "call_tool", tool)
    monkeypatch.setattr("backend.chat_mcp.authorized_conversation", authorize)
    with query_reports():
        observations = [item async for item in chat_tools.tool_context(None, SimpleNamespace(id="fixed", version=1), None, "退款条件", {})]
    assert len(calls) == len(observations) == 1


async def test_blocked_answer_gates_never_publish_candidate_citations(monkeypatch):
    from backend import knowledge_citations
    for decision in ("insufficient", "conflict", "clarify"):
        async def inspect(*args, decision=decision):
            return {"status": "index_unavailable" if decision == "clarify" else "insufficient_relevance",
                "pending_documents": 1, "chunks": [{"id": "candidate-not-evidence"}],
                "query_plan": build_plan("为什么需要审批？").model_dump(mode="json"),
                "answer_gate": {"decision": decision, "message": "待核验"}}
        monkeypatch.setattr(knowledge_citations, "inspect", inspect)
        with query_reports():
            assert await knowledge_citations.retrieve_knowledge(None, "tenant", "为什么需要审批？") == []
            assert reports()[0]["answer_gate"]["decision"] == decision
