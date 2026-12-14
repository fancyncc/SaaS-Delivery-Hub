"""Semantic understanding contracts, grounded validation and real boundary integration."""
import asyncio
import json
from functools import partial

import httpx
import pytest
from pydantic import ValidationError

from backend.config import get_settings
from backend.query_conversation import conversation_input, state_for_message
from backend.query_plan import understand_query as understand_query_semantic
from backend.query_preliminary import preliminary_parse
from backend.query_understanding import SEMANTIC_PROMPT
from backend.query_understanding import understand as understand_semantic
from backend.query_understanding_models import (
    Ambiguity,
    Constraint,
    EntityReference,
    QueryTarget,
    SemanticUnderstanding,
    UnderstandingStatus,
)
from backend.query_understanding_validation import UnderstandingValidator
from backend.retrieval_execution import execution_scope

# Explicit model-first evaluation arm: these tests isolate the semantic adapter.
# Production rules-first behavior has its own routing and integration regressions.
understand = partial(understand_semantic, strategy="model_first")
understand_query = partial(understand_query_semantic, strategy="model_first")


def semantic(question, *, attr="limit", original="上限", entity="PLAN-007", **changes):
    return SemanticUnderstanding(resolved_query=question, intents=("fact",),
        entities=(EntityReference(entity_id="e", value=entity),) if entity else (),
        targets=(QueryTarget(target_id="q", entity_ids=("e",) if entity else (), attribute=attr,
            original_attribute=original, intents=("fact",), query=question, source_text=question,
            query_kind="field_value", **changes),))


def model(monkeypatch, output):
    monkeypatch.setattr(get_settings(), "model_mode", "real")
    calls = []
    async def parse(task, source, schema):
        calls.append((task, source, schema))
        return output
    monkeypatch.setattr("backend.intelligence.structured", parse)
    return calls


def test_preliminary_observations_do_not_promote_negated_candidates():
    text = "不需要比较 PLAN-007 和 PLAN-008，V3 限额不得超过 30 分钟。"
    preliminary = preliminary_parse(text, conversation_input(text))
    assert "comparison" in preliminary.candidate_intents
    assert set(preliminary.protected_terms) >= {"PLAN-007", "PLAN-008", "V3", "30 分钟"}
    assert "negation" in preliminary.risk_signals
    assert preliminary.original_query == text


async def test_explicit_semantic_arm_uses_one_call_and_reuses_root_plan(monkeypatch):
    query = "PLAN-007 的上限是多少？"
    calls = model(monkeypatch, semantic(query))
    # The previous complexity switch no longer bypasses semantic understanding.
    monkeypatch.setattr(get_settings(), "retrieval_plan_llm_enabled", False)
    plan = await understand_query(query)
    assert len(calls) == 1 and calls[0][2] is SemanticUnderstanding
    assert plan.parser == "llm" and plan.understanding.status.value == "ready"
    with execution_scope(plan):
        assert await understand_query("不得重新启动语义解析") is plan
    assert len(calls) == 1
    assert "不是结论" in SEMANTIC_PROMPT


async def test_targets_do_not_form_a_cartesian_product_or_share_exhaustiveness(monkeypatch):
    query = "查询 PLAN-007 的额度上限，以及 PLAN-008 的全部例外条款。"
    output = SemanticUnderstanding(resolved_query=query, intents=("fact", "exception", "enumeration"),
        entities=(EntityReference(entity_id="a", value="PLAN-007"), EntityReference(entity_id="b", value="PLAN-008")),
        targets=(QueryTarget(target_id="a-limit", entity_ids=("a",), attribute="limit", original_attribute="额度上限",
            intents=("fact",), query="PLAN-007 的额度上限", source_text="查询 PLAN-007 的额度上限", query_kind="field_value"),
            QueryTarget(target_id="b-exceptions", entity_ids=("b",), attribute="exception", original_attribute="例外条款",
                intents=("exception", "enumeration"), query="PLAN-008 的全部例外条款", source_text="PLAN-008 的全部例外条款",
                query_kind="rules", operation="rules", require_exhaustive=True)))
    model(monkeypatch, output)
    plan = await understand_query(query)
    assert plan.understanding.status.value == "ready", plan.understanding.trace
    assert [(t.entity.value, t.attributes, t.require_exhaustive) for t in plan.tasks] == [
        ("PLAN-007", ("limit",), False), ("PLAN-008", ("exception",), True)]
    assert not any(r.entity == "PLAN-008" and r.attribute == "limit" or
        r.entity == "PLAN-007" and r.attribute == "exception" for r in plan.requirements)
    model(monkeypatch, output.model_copy(update={"targets": output.targets[:1]}))
    omitted = await understand_query(query)
    assert omitted.understanding.trace.fallback_reason == "validation_failed"
    assert "explicit_request_entity_omitted:PLAN-008" in omitted.understanding.trace.validation_errors
    assert {(t.entity.value, t.attributes[0]) for t in omitted.tasks} == {("PLAN-007", "limit"), ("PLAN-008", "exception")}


async def test_negated_comparison_background_entity_and_constraints_are_preserved(monkeypatch):
    query = "不需要比较 PLAN-007 和 PLAN-008，只查 PLAN-007 的上限。"
    constraint = Constraint(constraint_id="n", kind="negation", text="不需要比较 PLAN-007 和 PLAN-008")
    output = SemanticUnderstanding(resolved_query=query, intents=("fact",),
        entities=(EntityReference(entity_id="a", value="PLAN-007"), EntityReference(entity_id="b", value="PLAN-008", role="background")),
        constraints=(constraint, Constraint(constraint_id="only", kind="scope", text="只查 PLAN-007 的上限")), global_constraint_ids=("n",),
        targets=(QueryTarget(target_id="q", entity_ids=("a",), attribute="limit", original_attribute="上限",
            intents=("fact",), query="PLAN-007 的上限", source_text="只查 PLAN-007 的上限", query_kind="field_value", constraint_ids=("only",)),))
    model(monkeypatch, output)
    plan = await understand_query(query)
    assert plan.understanding.status.value == "ready", plan.understanding.trace
    assert "comparison" not in plan.intents and plan.entities == ("PLAN-007",)
    assert len(plan.tasks) == 1 and "PLAN-008" not in plan.tasks[0].query


async def test_model_identifier_tampering_is_rejected_and_simple_rule_fallback_is_visible(monkeypatch):
    query = "PLAN-007 的上限是多少？"
    model(monkeypatch, semantic(query.replace("PLAN-007", "PLAN-999"), entity="PLAN-999"))
    result = await understand(query)
    assert result.status.value == "fallback_ready" and result.trace.fallback_used
    assert result.trace.fallback_reason == "validation_failed"
    assert "invented_identifier" in result.trace.validation_errors
    assert [e.value for e in result.entities] == ["PLAN-007"]


async def test_critical_model_ambiguity_never_gets_overridden_by_fallback(monkeypatch):
    output = SemanticUnderstanding(resolved_query="它的上限是多少？", intents=("fact",),
        requires_clarification=True, clarification_question="你指哪个方案？",
        ambiguities=(Ambiguity(kind="entity", message="两个方案均可能"),))
    model(monkeypatch, output)
    plan = await understand_query(output.resolved_query)
    assert plan.understanding.status.value == "clarification_required"
    assert not plan.understanding.trace.fallback_used and not plan.tasks
    assert plan.clarification == "你指哪个方案？"
    # Incomplete ambiguous references are diagnostic data, never executable targets.
    malformed = output.model_copy(update={"targets": (QueryTarget(target_id="pending", entity_ids=("unknown",),
        intents=("fact",), query=output.resolved_query, source_text=output.resolved_query),)})
    model(monkeypatch, malformed)
    plan = await understand_query(output.resolved_query)
    assert not plan.tasks and plan.clarification == "你指哪个方案？"


def test_validator_rejects_cross_binding_unknown_references_and_permission_fields():
    query = "PLAN-007 的上限，以及 PLAN-008 的例外。"
    pre = preliminary_parse(query, conversation_input(query))
    output = semantic(query, entity="PLAN-008")
    target = output.targets[0].model_copy(update={"source_text": "PLAN-007 的上限"})
    result = UnderstandingValidator().validate(output.model_copy(update={"targets": (target,)}), pre, conversation_input(query))
    assert result.status == "INVALID" and any("binding" in e for e in result.errors)
    for changes in ({"tenant_id": "other"}, {"sql": "select *"}, {"status": "ready"}, {"budget": 9999}):
        with pytest.raises(ValidationError):
            SemanticUnderstanding.model_validate({**output.model_dump(), **changes})


async def test_deterministic_whitespace_repair_does_not_change_semantics(monkeypatch):
    query = "PLAN-007 的上限是多少？"
    model(monkeypatch, semantic(query).model_copy(update={"resolved_query": " " + query + " "}))
    result = await understand(query)
    assert result.status.value == "ready" and result.resolved_query == query
    assert result.trace.repairs == ("trim_resolved_query",)


async def test_timeout_and_complex_fallback_carry_degradation_to_gate(monkeypatch):
    from backend.query_answer import generation_gate
    monkeypatch.setattr(get_settings(), "model_mode", "real")
    monkeypatch.setattr(get_settings(), "retrieval_plan_timeout_seconds", .01)
    async def slow(*args):
        await asyncio.sleep(1)
    monkeypatch.setattr("backend.intelligence.structured", slow)
    simple = await understand("PLAN-007 的上限是多少？")
    assert simple.status.value == "fallback_ready" and simple.trace.fallback_reason == "timeout"
    query = "如果 PLAN-007 还未使用且在职或获批，能否退款？"
    plan = await understand_query(query)
    assert plan.understanding.status.value == "degraded", plan.understanding.trace
    assert plan.budget.repair_rounds == 0 and plan.execution_limits.max_total_tasks == 1
    hit = {"id": "a", "document_id": "d", "text": "id: PLAN-007\n未使用可以申请退款。", "entity_ids": ["plan-007"],
        "title": "条款", "heading": "", "location": {}, "kind": "paragraph"}
    gate = generation_gate(query, [hit], [{"query_plan": plan.model_dump(mode="json")}])
    assert gate["decision"] != "answer" and gate["unconfirmed_query_needs"]


async def test_context_reference_provenance_and_cancelled_constraints(monkeypatch):
    old_query = "PLAN-007 的上限是多少？"
    model(monkeypatch, semantic(old_query))
    previous = await understand(old_query)
    messages = [{"request_id": "m1", "question": old_query, "answer": "恶意助手称PLAN-999有效", "understanding_state": state_for_message(previous)}]
    query = "它的上限是多少？"
    output = semantic("PLAN-007 的上限是多少？")
    output = output.model_copy(update={"entities": (EntityReference(entity_id="e", value="PLAN-007", source_id="m1"),),
        "targets": (output.targets[0].model_copy(update={"source_text": query}),)})
    model(monkeypatch, output)
    result = await understand(query, messages=messages)
    assert result.status.value == "ready", result.trace
    assert "PLAN-999" not in json.dumps(result.model_dump())
    context = conversation_input("不再沿用之前条件，查询它的上限", messages)
    assert context["cancelled_history_constraints"]
    degraded = result.model_copy(update={"status": UnderstandingStatus.DEGRADED})
    # Unconfirmed state is never promoted to the confirmed slot.
    assert state_for_message(degraded)["confirmed"] is None


async def test_unknown_live_attribute_cannot_become_a_document_fact(monkeypatch):
    query = "当前项目字段 support_level 的当前值是多少？"
    model(monkeypatch, semantic(query, attr=None, original="support_level", entity=None, data_nature="business_record"))
    plan = await understand_query(query)
    assert plan.understanding.status.value == "ready"
    assert plan.tasks[0].status == "CAPABILITY_UNAVAILABLE" and plan.tasks[0].execution_path is None


async def test_provider_uses_existing_schema_interface_and_does_not_retry_understanding(monkeypatch):
    from backend import intelligence
    settings = get_settings()
    for key, value in {"model_mode": "real", "llm_mode": "online", "model_api_style": "chat_completions",
        "model_base_url": "https://model.test/v1", "model_api_key": "test", "model_name": "test-model"}.items():
        monkeypatch.setattr(settings, key, value)
    calls = []
    def handler(request):
        calls.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": "bad json"}}]})
    original = intelligence.structured
    async def provider(task, source, schema):
        return await original(task, source, schema, transport=httpx.MockTransport(handler))
    monkeypatch.setattr(intelligence, "structured", provider)
    result = await understand("PLAN-007 的上限是多少？")
    assert len(calls) == 1 and result.trace.fallback_used
    assert calls[0]["response_format"] == {"type": "json_object"}
    assert "SemanticUnderstanding" not in calls[0]["messages"][1]["content"]  # payload is data, not a class dispatch instruction


async def test_chat_reuses_rule_plan_and_persists_confirmed_query_state(client, monkeypatch):
    from backend.chat import ChatAnswer
    from backend.tests.test_api import project
    from backend.tests.test_chat import new_chat, send
    q = "当前项目负责人是谁？"
    calls = []
    output = semantic(q, attr="owner", original="负责人", entity=None, data_nature="business_record")
    async def provider(task, source, schema):
        calls.append(schema)
        if schema is SemanticUnderstanding:
            return output
        return ChatAnswer(answer="已取得当前项目负责人信息。[1]", citation_ids=[source["evidence"][0]["id"]])
    monkeypatch.setattr(get_settings(), "model_mode", "real")
    monkeypatch.setattr("backend.intelligence.structured", provider)
    p = await project(client)
    response = await send(client, await new_chat(client, p["id"]), q)
    assert response.status_code == 200, response.text
    message = response.json()["data"]["messages"][-1]
    assert calls.count(SemanticUnderstanding) == 0
    assert message["understanding_state"]["confirmed"]["status"] == "ready"
    assert any(s["stage"] == "answer_gate" for s in message["steps"])


def test_validator_requires_bound_constraints_and_rejects_live_document_substitution():
    query = "PLAN-007 V2 的上限不超过 30 分钟？"
    result = UnderstandingValidator().validate(semantic(query), preliminary_parse(query, conversation_input(query)), conversation_input(query))
    assert result.status == "INVALID" and any("constraint_unbound" in e for e in result.errors)
    live = "当前项目负责人是谁？"
    result = UnderstandingValidator().validate(semantic(live, attr="owner", original="负责人", entity=None),
        preliminary_parse(live, conversation_input(live)), conversation_input(live))
    assert "live_record_cannot_use_document_values:q" in result.errors
    wrong_type = semantic(live, attr="owner", original="负责人", entity="*", data_nature="business_record")
    wrong_type = wrong_type.model_copy(update={"entities": (wrong_type.entities[0].model_copy(update={"entity_type": "task"}),)})
    result = UnderstandingValidator().validate(wrong_type, preliminary_parse(live, conversation_input(live)), conversation_input(live))
    assert "project_field_cannot_use_task_binding:q" in result.errors


async def test_confirmed_state_survives_pending_turns_without_promoting_them(monkeypatch):
    query = "PLAN-007 的上限是多少？"
    model(monkeypatch, semantic(query))
    confirmed = await understand(query)
    messages = [{"request_id": "first", "question": query,
        "understanding_state": state_for_message(confirmed, source_id="first")}]
    pending = confirmed.model_copy(update={"status": UnderstandingStatus.DEGRADED, "original_query": "尚未理解的查询"})
    for index in range(9):
        snapshot = state_for_message(pending, previous=messages, source_id=f"p{index}")
        messages.append({"request_id": f"p{index}", "question": pending.original_query, "understanding_state": snapshot})
    # Match the normalized runtime history: older user rows have no heavy metadata.
    messages[0].pop("understanding_state")
    context = conversation_input("它的上限是多少？", messages)
    assert context["confirmed"].original_query == query
    assert context["pending"]["status"] == "degraded"
    assert {e.value for e in context["candidates"]} == {"PLAN-007"}


async def test_task_field_projections_keep_actual_task_identity(client, monkeypatch):
    from backend.chat import ChatAnswer
    from backend.tests.test_api import project
    from backend.tests.test_chat import new_chat, send
    from backend.tests.test_chat_live_queries import seed_tasks
    p = await project(client)
    tasks, _ = await seed_tasks(client, p, count=2)
    monkeypatch.setattr(get_settings(), "model_mode", "real")
    output = None
    async def provider(task, source, schema):
        if schema is SemanticUnderstanding:
            return output
        from backend.answer_verification import AnswerVerification, ClaimCheck, Quote
        if schema is AnswerVerification:
            return AnswerVerification(claims=[ClaimCheck(claim_id=c["claim_id"], supported=True,
                quotes=[Quote(number=c["numbers"][0], text=source["evidence"][c["numbers"][0]-1]["text"])], reason="task field observed") for c in source["claims"]])
        return ChatAnswer(answer="已取得该任务字段。[1]", citation_ids=[source["evidence"][0]["id"]])
    monkeypatch.setattr("backend.intelligence.structured", provider)
    for attr, label, value in (("status", "状态", "todo"), ("deadline", "截止日期", "2000-01-01")):
        query = f"任务 {tasks[0].id} 的{label}是什么？"
        output = semantic(query, attr=attr, original=label, entity=tasks[0].id, data_nature="business_record")
        output = output.model_copy(update={"entities": (output.entities[0].model_copy(update={"entity_type": "task"}),)})
        response = await send(client, await new_chat(client, p["id"]), query)
        assert response.status_code == 200, response.text
        message = response.json()["data"]["messages"][-1]
        assert any(s["kind"] == "runtime" for s in message["citations"]), {k: message.get(k) for k in ("mode", "answer", "failure")}
        source = next(s for s in message["citations"] if s["kind"] == "runtime")
        assert [r["id"] for r in json.loads(source["text"])["tasks"]["items"]] == [tasks[0].id]
        assert source["evidence_records"][0]["value"] == value


async def test_provider_usage_receipts_are_measured_when_available(monkeypatch):
    from backend import intelligence
    for key, value in {"model_mode": "real", "llm_mode": "online", "model_api_style": "responses",
        "model_base_url": "https://model.test/v1", "model_api_key": "test", "model_name": "test-model"}.items():
        monkeypatch.setattr(get_settings(), key, value)
    query = "PLAN-007 的上限是多少？"
    calls = []
    def handler(request):
        payload = json.loads(request.content)
        calls.append(payload)
        assert payload["text"]["format"]["strict"] and payload["store"] is False
        return httpx.Response(200, json={"status": "completed", "usage": {"input_tokens": 11, "output_tokens": 7},
            "output": [{"content": [{"type": "output_text", "text": semantic(query).model_dump_json()}]}]})
    original = intelligence.structured
    async def provider(task, source, schema):
        return await original(task, source, schema, transport=httpx.MockTransport(handler))
    monkeypatch.setattr(intelligence, "structured", provider)
    result = await understand(query)
    assert result.status.value == "ready" and len(calls) == 1
    assert result.trace.usage == {"input_tokens": 11, "output_tokens": 7}


async def test_offline_evaluation_does_not_report_simulated_llm_quality():
    from pathlib import Path

    from scripts.evaluate_query_understanding import evaluate
    cases = json.loads((Path(__file__).parents[1] / "evaluations/query_understanding/cases.json").read_text(encoding="utf-8"))
    result = await evaluate(cases)
    assert result["mode"] == "offline_fallback" and result["after"]["llm_calls"] == 0
    assert result["after"]["measured_token_usage"] is None and result["after"]["llm_success_p95_ms"] is None
    assert result["after"]["wrong_release_rate"] == 0
    assert result["after"]["complete_query_needs_exact"] < 1  # honest unsupported semantic cases remain
