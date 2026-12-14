"""Adversarial contracts for retrieval diversity, evidence preservation and gates."""
import hashlib
import json

import pytest

from backend.answer_gate_service import NecessaryConditionsRule, assess_answer
from backend.config import get_settings
from backend.context_budget import count_tokens
from backend.context_compression import (
    catalog,
    compress_context,
    context_payload,
    validate_extraction,
)
from backend.query_answer import generation_gate
from backend.query_evidence import answer_gate, coverage
from backend.query_plan import understand_query
from backend.rag_result_models import SemanticAssessments, SpanSelection
from backend.rag_tool_result import build_result
from backend.retrieval_diversity import deduplicate_candidates, mmr_select, task_mmr
from backend.retrieval_execution import ExecutionBudget
from backend.semantic_coverage import aggregate, evaluate_support, reuse_support
from backend.tests.test_routing_evidence import unit


async def test_mmr_is_per_task_and_complete_enumeration_bypasses_top_k():
    plan = await understand_query("比较 PLAN-007 和 PLAN-008 的上限")
    rows = [unit(f"{entity}-{i}", entity, f"上限：{i}。", rerank_score=1-i*.01)
        for entity in ("PLAN-007", "PLAN-008") for i in range(8)]
    selected, events = task_mmr(plan, rows)
    assert len(selected) == 10 and {e["selected"] for e in events} == {5}
    enum = await understand_query("列出 PLAN-007 的所有条件")
    selected, events = task_mmr(enum, rows[:8])
    assert len(selected) == 8 and all(e["enumeration_bypass"] for e in events)
    assert len(task_mmr(plan, rows[:1])[0]) == 1


def test_mmr_can_choose_distinct_evidence_and_dedup_keeps_task_associations():
    rows = [unit("a", "PLAN-007", "approval review signature workflow", rerank_score=1),
        unit("b", "PLAN-007", "approval review signature workflow", rerank_score=.99),
        unit("c", "PLAN-007", "security encryption audit", rerank_score=.98),
        unit("d", "PLAN-007", "unrelated", rerank_score=0)]
    assert [r["id"] for r in mmr_select(rows, 2)] == ["a", "c"]
    a = {**rows[0], "retrieval_task_ids": ["T1"], "document_id": "same"}
    b = {**rows[1], "retrieval_task_ids": ["T2"], "document_id": "same"}
    deduped = deduplicate_candidates([a, b])
    assert len(deduped) == 1 and deduped[0]["retrieval_task_ids"] == ["T1", "T2"]
    assert set(deduped[0]["source_chunk_ids"]) == {"a", "b"}
    assert len(deduplicate_candidates([a, {**b, "version": 2}])) == 2


@pytest.mark.parametrize("forged", [False, True])
async def test_semantic_support_quotes_are_validated_and_reused(monkeypatch, forged):
    plan = await understand_query("为什么 PLAN-007 需要审批？")
    row = unit("e", "PLAN-007", "由于跨境风险，因此需要审批。")
    req = plan.requirements[0]
    calls = []
    async def provider(prompt, data, schema):
        calls.append(data)
        assert schema is SemanticAssessments
        return schema(assessments=({"requirement_id": req.requirement_id, "status": "COVERED",
            "supporting_evidence": [{"evidence_id": "e", "quote": "虚构的原因" if forged else row["text"]}]},))
    monkeypatch.setattr(get_settings(), "model_mode", "real")
    monkeypatch.setattr(get_settings(), "retrieval_coverage_llm_enabled", True)
    monkeypatch.setattr("backend.intelligence.structured", provider)
    budget = ExecutionBudget()
    report = await evaluate_support(plan, [row], coverage(plan, [row]), budget)
    if forged:
        assert not report["support_assessments"]
        assert budget.trace[-1]["status"] == "FALLBACK"
    else:
        again = await evaluate_support(plan, [row], coverage(plan, [row]), budget)
        assert len(calls) == 1 and budget.used["postprocess_calls"] == 1
        assert again["items"][0]["verification"] == "semantic_with_validated_quotes"
        missing = reuse_support(plan, coverage(plan, []), report["support_assessments"])
        assert not missing["complete"] and missing["items"][0]["status"] == "MISSING"


async def test_semantic_model_cannot_override_entity_or_version_gate(monkeypatch):
    plan = await understand_query("PLAN-007 V2 的上限是多少？")
    rows = [unit("old", "PLAN-007", "上限：30。", version=1), unit("other", "PLAN-008", "上限：60。", version=2)]
    async def forbidden(*args):
        pytest.fail("invalid metadata must be excluded before model invocation")
    monkeypatch.setattr(get_settings(), "model_mode", "real")
    monkeypatch.setattr(get_settings(), "retrieval_coverage_llm_enabled", True)
    monkeypatch.setattr("backend.intelligence.structured", forbidden)
    result = await evaluate_support(plan, rows, coverage(plan, rows), ExecutionBudget())
    assert all(i["status"] == "OUTDATED" for i in result["items"])


async def test_semantic_coverage_cannot_substitute_documents_for_structured_facts(monkeypatch):
    plan = await understand_query("当前项目负责人是谁？")
    row = unit("stale", "", "负责人：旧联系人。")
    async def forbidden(*args):
        pytest.fail("structured authority may not be replaced with a document")
    monkeypatch.setattr(get_settings(), "model_mode", "real")
    monkeypatch.setattr(get_settings(), "retrieval_coverage_llm_enabled", True)
    monkeypatch.setattr("backend.intelligence.structured", forbidden)
    report = await evaluate_support(plan, [row], coverage(plan, [row]), ExecutionBudget())
    assert not report["complete"] and not report.get("support_assessments")


async def test_missing_version_is_unknown_and_not_a_coverage_denominator_escape():
    plan = await understand_query("API V2 的上限是多少？")
    row = unit("x", plan.requirements[0].entity, "上限：30。")
    result = await evaluate_support(plan, [row], coverage(plan, [row]), ExecutionBudget(), enabled=False)
    assert any(i["status"] == "UNKNOWN" for i in result["items"])
    assert result["summary"]["required_count"] > 0 and result["summary"]["coverage_rate"] == 0
    result["items"][0]["status"] = "NOT_APPLICABLE"
    aggregate(result, plan.requirements)
    assert result["summary"]["required_count"] == len(plan.requirements)-1


async def test_compression_preserves_exception_negation_and_immutable_raw_pool():
    plan = await understand_query("PLAN-007 的条件是什么？")
    core = unit("core", "PLAN-007", "必须通过安全测试。", required_source_ids=["exception"])
    exception = unit("exception", "PLAN-007", "例外：未经书面审批不得豁免。", evidence_role="supporting", supports=["core"])
    original = json.loads(json.dumps([core, exception]))
    budget = ExecutionBudget()
    rows, result = await compress_context([core, exception], coverage(plan, [core, exception]), plan.requirements, 5000, budget)
    assert result.status == "VALID" and result.validation["dependencies_valid"]
    assert {r["id"] for r in rows} == {"core", "exception"}
    assert [core, exception] == original
    rows[0]["text"] = "tampered"
    assert budget.raw_evidence["core"]["text"] == core["text"]
    assert not validate_extraction(original, rows, catalog(original))
    valid, failed = await compress_context(original, coverage(plan, original), plan.requirements, 10, budget)
    assert not valid and failed.status == "BUDGET_EXCEEDED" and failed.compression_gaps
    assert not failed.validation["coverage_preserved"]


async def test_budget_gaps_and_transitive_dependencies_do_not_leave_orphans():
    plan = await understand_query("PLAN-007 的条件是什么？")
    rows = [unit("a", "PLAN-007", "必须符合规则。", required_source_ids=["b"]),
        unit("b", "PLAN-007", "例外必须审批。", evidence_role="supporting", supports=["a"], required_source_ids=["c"]),
        unit("c", "PLAN-007", "未经确认不得执行。", evidence_role="supporting", supports=["b"])]
    final, result = await compress_context(rows, coverage(plan, rows), plan.requirements, 400)
    assert {r["id"] for r in final} in (set(), {"a", "b", "c"})
    assert result.status != "VALID" if not final else result.validation["dependencies_valid"]


async def test_model_span_deletion_restores_protected_originals_without_retrieval(monkeypatch):
    plan = await understand_query("PLAN-007 的条件是什么？")
    row = unit("rule", "PLAN-007", "必须审批。\n" + "背景介绍\n"*100)
    # An unrelated optional context has safely selectable material.
    extra = unit("background", "", "背景介绍\n"*200, evidence_role="supporting", optional_context=True, supports=["rule"])
    report = coverage(plan, [row])
    async def selector(prompt, data, schema):
        assert schema is SpanSelection
        return SpanSelection(selected_span_ids=())
    monkeypatch.setattr(get_settings(), "model_mode", "real")
    monkeypatch.setattr(get_settings(), "retrieval_compression_llm_enabled", True)
    monkeypatch.setattr("backend.intelligence.structured", selector)
    # Mark optional background as direct but not supporting any requirement;
    # it may be removed, unlike the protected rule and its conditions.
    extra["evidence_role"] = "direct"
    final, result = await compress_context([row, extra], report, plan.requirements, 100000, ExecutionBudget())
    assert result.compression_method == "RULE_ONLY"  # already fits: no call
    limit = count_tokens(context_payload([final[0]])).tokens + 100
    final, result = await compress_context([row, extra], report, plan.requirements, limit, ExecutionBudget())
    assert result.compression_method == "RULE_AND_LLM" and result.restorations > 0
    assert final and final[0]["text"] == row["text"]
    assert validate_extraction([row, extra], final, catalog([row, extra]))
    assert result.token_usage["compressed_tokens"] == count_tokens(context_payload(final, result.compression_gaps)).tokens


async def test_dedup_preserves_alias_citations_and_version_bound_span_identity():
    plan = await understand_query("PLAN-007 的上限是多少？")
    a = unit("a", "PLAN-007", "上限：30。", document_id="doc")
    b = {**a, "id": "b", "source_chunk_ids": ["b"]}
    rows, result = await compress_context([a, b], coverage(plan, [a, b]), plan.requirements, 5000)
    assert len(rows) == 1 and "b" in rows[0]["duplicate_source_ids"] and result.status == "VALID"
    assert not validate_extraction([{**a, "version": 2}], rows, catalog([a]))


async def test_overlap_removal_requires_proven_source_coordinates():
    plan = await understand_query("PLAN-007 的条件是什么？")
    text = "条件：必须审批。\n例外：不得豁免。"
    a = unit("a", "PLAN-007", text, document_id="doc", location={"chars": [0, len(text)]})
    start = text.index("例外")
    b = unit("b", "PLAN-007", text[start:], document_id="doc", location={"chars": [start, len(text)]})
    rows, result = await compress_context([a, b], coverage(plan, [a, b]), plan.requirements, 5000)
    assert len(rows) == 1 and "b" in rows[0]["duplicate_source_ids"] and result.status == "VALID"
    b["location"] = {"chars": [0, len(b["text"])]}
    rows, _ = await compress_context([a, b], coverage(plan, [a, b]), plan.requirements, 5000)
    assert len(rows) == 2  # identical wording is insufficient proof of overlap


async def test_answer_gate_revalidates_spans_and_retains_original_coverage():
    plan = await understand_query("PLAN-007 的上限是多少？")
    source = unit("a", "PLAN-007", "上限：30。")
    before = coverage(plan, [source])
    execution = ExecutionBudget()
    rows, compression = await compress_context([source], before, plan.requirements, 5000, execution)
    observation = {"query_plan": plan.model_dump(mode="json"), "evidence_coverage": before, "compression_result": compression.model_dump(mode="json")}
    gate = generation_gate(plan.original_query, rows, [observation], execution=execution)
    assert gate["decision"] == "answer"
    rows[0]["text"] = "上限：999。"
    gate = generation_gate(plan.original_query, rows, [observation], execution=execution)
    assert gate["decision"] == "insufficient" and not gate["valid_evidence_ids"]
    assert before["complete"]


async def test_canonical_result_serializes_body_once_and_does_not_generate_answer():
    plan = await understand_query("PLAN-007 的上限是多少？")
    source = unit("a", "PLAN-007", "上限：30。唯一原文。")
    report = coverage(plan, [source])
    rows, compression = await compress_context([source], report, plan.requirements, 5000)
    decision = assess_answer(plan, rows, report, compression, "EVIDENCE_SUFFICIENT", answer_gate(plan, rows, report))
    result = build_result(plan, rows, report, compression, decision).model_dump(mode="json")
    assert json.dumps(result, ensure_ascii=False).count(source["text"]) == 1
    assert "answer" not in result and result["answer_decision"]["decision"] == "ANSWER"
    assert result["citations"][0]["span_ids"]
    assert set(decision.allowed_claims[0].evidence_ids) <= {r["id"] for r in rows}


async def test_structured_negative_values_remain_covered_with_locatable_claims():
    from backend.retrieval_contracts import EvidenceLink, EvidenceRecord
    plan = await understand_query("当前项目状态是什么？")
    req = plan.requirements[0]
    for value in (False, 0, "failed"):
        record = EvidenceRecord(evidence_id="live:status", source_id="live", source_type="structured",
            content=json.dumps(value), value=value, attributes=(req.attribute,), evidence_types=(req.evidence_type,),
            links=(EvidenceLink(entity_id=req.entity, applicability="VERIFIED"),), citation_locator={"record": "project", "field": "status"})
        row = {"id": "live", "kind": "runtime", "text": '{"private_unused_field":"excluded"}', "evidence_records": [record.model_dump(mode="json")]}
        report = coverage(plan, [row])
        assert report["complete"] and report["items"][0]["status"] == "COVERED"
        decision = assess_answer(plan, [row], report, None, "EVIDENCE_SUFFICIENT", answer_gate(plan, [row], report))
        result = build_result(plan, [row], report, None, decision)
        assert decision.decision == "ANSWER" and decision.allowed_claims[0].evidence_ids == ("live:status",)
        assert result.evidence[0]["id"] == "live:status" and result.citations[0]["source_ref"] == "live"
        assert "private_unused_field" not in result.model_dump_json()
        missing = assess_answer(plan, [], report, None, "NO_PROGRESS", {"decision": "answer"})
        assert missing.decision == "INSUFFICIENT_EVIDENCE"


async def test_original_coverage_keeps_documents_when_final_context_only_has_live_facts():
    from backend.rag_tool_result import merge_structured_coverage
    from backend.retrieval_contracts import EvidenceLink, EvidenceRecord
    plan = await understand_query("当前项目状态是什么，以及 PLAN-007 的上限是多少？")
    structured = next(t for t in plan.tasks if t.execution_path == "STRUCTURED_READ")
    req = next(r for r in plan.requirements if r.requirement_id in structured.requirement_ids)
    fact = EvidenceRecord(evidence_id="live:status", source_id="live", source_type="structured",
        content='"blocked"', value="blocked", attributes=(req.attribute,), evidence_types=(req.evidence_type,),
        links=(EvidenceLink(entity_id=req.entity, applicability="VERIFIED"),))
    live = {"id": "live", "kind": "runtime", "text": "{}", "evidence_records": [fact.model_dump(mode="json")]}
    doc = unit("policy", "PLAN-007", "上限：30。")
    original = coverage(plan, [doc])
    final = coverage(plan, [live])
    merged = merge_structured_coverage(plan, original, final)
    assert merged["complete"] and not final["complete"] and not original["complete"]
    assert all(i["status"] == "COVERED" for i in merged["items"])


async def test_registered_all_rule_can_prove_negative_but_never_exhaustive_failures():
    plan = await understand_query("PLAN-007 的上限和条件是什么？")
    required = plan.requirements
    policy = unit("policy", "PLAN-007", "本规则的必要条件必须全部满足且不存在豁免。")
    fact = unit("fact", "PLAN-007", "false", kind="runtime")
    report = coverage(plan, [policy])
    report["items"] = [{"requirement_id": r.requirement_id, "status": "COVERED" if i == 0 else "UNKNOWN", "evidence_ids": ["fact"] if i == 0 else []} for i, r in enumerate(required)]
    report["evidence_records"].append({"evidence_id": "fact", "source_type": "structured", "value": False})
    report.update(complete=False)
    rule = NecessaryConditionsRule("all", required[0].entity, "policy", hashlib.sha256(policy["text"].encode()).hexdigest(), {required[0].requirement_id: True})
    legacy = {"decision": "partial"}
    result = assess_answer(plan, [policy, fact], report, None, "NO_PROGRESS", legacy, registered_rules=(rule,))
    assert result.decision == "ANSWER" and result.unresolved_requirements
    assert not result.answer_constraints["allow_exhaustive_claim"]
    enum = plan.model_copy(update={"completeness_required": True})
    assert assess_answer(enum, [policy, fact], report, None, "NO_PROGRESS", legacy, registered_rules=(rule,)).decision == "PARTIAL_ANSWER"
    assert assess_answer(plan, [policy, fact], report, None, "NO_PROGRESS", legacy).decision == "PARTIAL_ANSWER"
