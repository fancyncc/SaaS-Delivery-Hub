"""PDF contract examples and adversarial provenance regression cases."""
import pytest

from backend.query_conversation import conversation_input
from backend.query_grounding import reference
from backend.query_preliminary import preliminary_parse
from backend.query_understanding import understand
from backend.query_understanding_models import (
    Constraint,
    EntityReference,
    QueryTarget,
    SemanticUnderstanding,
)
from backend.query_understanding_validation import UnderstandingValidator
from backend.tests.test_query_understanding import model


def shared_comparison():
    query = "比较 PLAN-007 和 PLAN-008 当前的额度上限，以及全部适用条件。"
    entities = (EntityReference(entity_id="a", value="PLAN-007"), EntityReference(entity_id="b", value="PLAN-008"))
    targets = []
    for entity in entities:
        for attr, original, complete in (("limit", "额度上限", False), ("condition", "适用条件", True)):
            refs = [reference(query, entity.value, "entity"), reference(query, original, "attribute"),
                reference(query, query, "relationship")]
            if complete:
                refs.append(reference(query, "全部适用条件", "completeness"))
            targets.append(QueryTarget(target_id=entity.entity_id+attr, entity_ids=(entity.entity_id,),
                attribute=attr, original_attribute=original, intents=("fact", "comparison") if not complete else ("condition", "enumeration", "comparison"),
                require_exhaustive=complete, query=entity.value+" 当前的"+("全部" if complete else "")+original,
                source_text=original, grounding_refs=tuple(refs), query_kind="rules" if complete else "field_value"))
    return query, SemanticUnderstanding(resolved_query=query, intents=("fact", "comparison", "condition", "enumeration"),
        entities=entities, targets=tuple(targets))


async def test_shared_subjects_keep_four_targets_and_local_completeness(monkeypatch):
    from backend.query_plan import understand_query
    query, semantic = shared_comparison()
    model(monkeypatch, semantic)
    plan = await understand_query(query, strategy="model_first")
    assert plan.understanding.status.value == "ready", plan.understanding.trace.validation_errors
    assert {(t.entity.value, t.attributes[0], t.require_exhaustive) for t in plan.tasks} == {
        ("PLAN-007", "limit", False), ("PLAN-008", "limit", False),
        ("PLAN-007", "condition", True), ("PLAN-008", "condition", True)}


async def test_explicit_new_entity_inherits_only_the_grounded_history_attribute(monkeypatch):
    query, previous = "那 PLAN-008 呢？", "PLAN-007 的额度上限是多少？"
    semantic = SemanticUnderstanding(resolved_query="PLAN-008 的额度上限是多少？", intents=("fact",),
        entities=(EntityReference(entity_id="b", value="PLAN-008"),),
        targets=(QueryTarget(target_id="limit", entity_ids=("b",), attribute="limit", original_attribute="额度上限",
            intents=("fact",), query="PLAN-008 的额度上限是多少？", source_text=query, query_kind="field_value",
            grounding_refs=(reference(query, "PLAN-008", "entity"), reference(previous, "额度上限", "attribute", source_id="prior"),
                reference(query, query, "relationship"))),))
    model(monkeypatch, semantic)
    result = await understand(query, messages=[{"request_id": "prior", "question": previous}], strategy="model_first")
    assert result.status.value == "ready", result.trace.validation_errors
    assert result.targets[0].attribute == "limit" and not result.trace.fallback_used


def test_equivalent_constraint_fragment_is_accepted_but_lost_operator_is_not():
    query = "PLAN-007 的上限不得超过30分钟。"
    context = conversation_input(query)
    preliminary = preliminary_parse(query, context)
    target = QueryTarget(target_id="limit", entity_ids=("a",), attribute="limit", original_attribute="上限", intents=("fact",),
        query=query, source_text=query, query_kind="field_value", constraint_ids=("c",))
    semantic = SemanticUnderstanding(resolved_query=query, intents=("fact",),
        entities=(EntityReference(entity_id="a", value="PLAN-007"),), targets=(target,),
        constraints=(Constraint(constraint_id="c", kind="condition", text="不得超过30分钟"),))
    assert UnderstandingValidator().validate(semantic, preliminary, context).status == "VALID"
    bad = semantic.model_copy(update={"constraints": (semantic.constraints[0].model_copy(update={"text": "30分钟"}),)})
    assert UnderstandingValidator().validate(bad, preliminary, context).status == "INVALID"


def test_refs_cannot_justify_a_cross_product_or_forged_source_span():
    query = "PLAN-007 的上限，以及 PLAN-008 的例外。"
    refs = (reference(query, "PLAN-007", "entity"), reference(query, "例外", "attribute"), reference(query, query, "relationship"))
    target = QueryTarget(target_id="wrong", entity_ids=("a",), attribute="exception", original_attribute="例外", intents=("fact",),
        query="PLAN-007 的例外", source_text=query, grounding_refs=refs)
    semantic = SemanticUnderstanding(resolved_query=query, intents=("fact",), entities=(EntityReference(entity_id="a", value="PLAN-007"),), targets=(target,))
    context = conversation_input(query)
    assert UnderstandingValidator().validate(semantic, preliminary_parse(query, context), context).status == "INVALID"
    query, semantic = shared_comparison()
    bad = semantic.targets[0].grounding_refs[0].model_copy(update={"start": 0})
    target = semantic.targets[0].model_copy(update={"grounding_refs": (bad, *semantic.targets[0].grounding_refs[1:])})
    semantic = semantic.model_copy(update={"targets": (target, *semantic.targets[1:])})
    assert UnderstandingValidator().validate(semantic, preliminary_parse(query, conversation_input(query)), conversation_input(query)).status == "INVALID"


async def test_clear_question_timeout_is_not_an_entity_ambiguity(monkeypatch):
    from backend.config import get_settings
    monkeypatch.setattr(get_settings(), "model_mode", "real")
    async def unavailable(*args, **kwargs):
        raise TimeoutError("provider timeout")
    monkeypatch.setattr("backend.intelligence.structured", unavailable)
    result = await understand("不需要比较 PLAN-007 和 PLAN-008，只告诉我 PLAN-007 当前的额度上限。")
    assert result.status.value in {"fallback_ready", "degraded", "failed"}
    assert not result.requires_clarification and not result.ambiguities


@pytest.mark.parametrize("query,complete", [("PLAN-007 有哪些适用条件？", False), ("列出 PLAN-007 的全部适用条件", True)])
async def test_fallback_distinguishes_listing_from_exhaustiveness(query, complete):
    result = await understand(query)
    assert result.status.value == "ready", result.trace
    assert all(t.require_exhaustive is complete for t in result.targets)
    assert result.trace.template_ids and not result.trace.residual_spans


@pytest.mark.parametrize("stream", [False, True])
async def test_system_failure_skips_tools_and_preserves_separate_pending_state(client, monkeypatch, stream):
    from backend.config import get_settings
    from backend.tests.test_chat import new_chat, send
    monkeypatch.setattr(get_settings(), "model_mode", "real")
    async def unavailable(*args, **kwargs):
        raise TimeoutError("provider unavailable")
    async def forbidden(*args, **kwargs):
        raise AssertionError("failed understanding must not execute retrieval")
        yield
    monkeypatch.setattr("backend.intelligence.structured", unavailable)
    monkeypatch.setattr("backend.chat_tools.tool_context", forbidden)
    chat = await new_chat(client)
    response = await send(client, chat, "不需要比较 PLAN-007 和 PLAN-008，只告诉我 PLAN-007 当前的额度上限。", stream=stream)
    assert response.status_code == 200, response.text
    message = (await client.get(f"/api/chat/conversations/{chat['id']}")).json()["data"]["messages"][-1]
    assert message["mode"] == "understanding_unavailable" and not message["citations"]
    assert message["understanding_state"]["confirmed"] is None
    assert message["understanding_state"]["pending"]["status"] == "failed"
    assert "哪个对象" not in message["answer"]


async def test_partial_template_retains_only_confirmed_target_and_reports_residual():
    from backend.query_answer import generation_gate
    from backend.query_plan import understand_query
    query = "查询 PLAN-007 的上限，以及查询 PLAN-008 发生服务中断后的特殊赔偿口径。"
    plan = await understand_query(query)
    assert plan.understanding.status.value == "degraded", plan.understanding.trace
    assert [(t.entity.value, t.attributes) for t in plan.tasks] == [("PLAN-007", ("limit",))]
    assert plan.understanding.trace.residual_spans and plan.understanding.unresolved_items
    evidence = {"id": "a", "document_id": "d", "kind": "paragraph", "title": "登记", "heading": "", "location": {},
        "text": "id: PLAN-007\n上限：30。", "entity_ids": ["plan-007"]}
    gate = generation_gate(query, [evidence], [{"query_plan": plan.model_dump(mode="json")}])
    assert gate["decision"] != "answer" and gate["unresolved_items"]


async def test_partial_plan_preserves_all_confirmed_requirements_despite_execution_cap():
    from backend.query_plan import understand_query
    plan = await understand_query("查询 PLAN-007 的上限，以及查询 PLAN-008 的例外，以及查询 PLAN-009 发生服务中断后的特殊赔偿口径。")
    assert plan.understanding.status.value == "degraded", plan.understanding.trace
    assert {(t.entity.value, t.attributes) for t in plan.tasks} == {("PLAN-007", ("limit",)), ("PLAN-008", ("exception",))}
    assert {(r.entity, r.attribute) for r in plan.requirements} == {("PLAN-007", "limit"), ("PLAN-008", "exception")}
    assert plan.execution_limits.max_total_tasks == 1 and plan.understanding.unresolved_items


async def test_llm_only_and_hint_arms_use_same_schema_and_one_call(monkeypatch):
    from backend.config import get_settings
    from backend.query_understanding_models import SemanticUnderstanding
    from backend.tests.test_query_understanding import semantic
    query = "PLAN-007 的上限是多少？"
    inputs = []
    async def provider(task, source, schema):
        assert schema is SemanticUnderstanding
        inputs.append(source)
        return semantic(query)
    monkeypatch.setattr(get_settings(), "model_mode", "real")
    monkeypatch.setattr("backend.intelligence.structured", provider)
    for variant in ("llm_only", "with_hints"):
        result = await understand(query, semantic_variant=variant, strategy="model_first")
        assert result.status.value == "ready" and result.trace.llm_calls == 1
    assert "preliminary" not in inputs[0] and "preliminary" in inputs[1]
    assert inputs[0]["protected_terms"] == inputs[1]["protected_terms"]


async def test_failed_is_not_scored_as_correct_clarification_and_rate_uses_releases():
    from scripts.evaluate_query_understanding import evaluate
    cases = [{"id": "clear", "question": "PLAN-007 的上限是多少？", "intents": ["fact"], "targets": [["PLAN-007", "limit", False]]},
        {"id": "ambiguous", "question": "它的上限是多少？", "messages": [{"request_id": "prior", "question": "比较 PLAN-007 和 PLAN-008"}],
            "intents": ["fact"], "targets": [], "clarification_required": True}]
    report = await evaluate(cases, fault="timeout", enable_fallback=False)
    for arm in ("B_llm_only", "C_with_hints"):
        metric = report["experiments"][arm]["metrics"]
        assert metric["continued_count"] == 0 and metric["wrong_release_rate"] is None
        assert metric["clarification_recall"] == 0
    assert report["model_calls_are_injected"]


async def test_noncomparison_common_subjects_and_independent_clauses():
    common = await understand("PLAN-007 和 PLAN-008 的额度上限，以及全部适用条件。")
    assert common.status.value == "ready", common.trace
    entities = {e.entity_id: e.value for e in common.entities}
    assert {(entities[k], t.attribute, t.require_exhaustive) for t in common.targets for k in t.entity_ids} == {
        ("PLAN-007", "limit", False), ("PLAN-008", "limit", False),
        ("PLAN-007", "condition", True), ("PLAN-008", "condition", True)}
    independent = await understand("查询 PLAN-007 的上限以及查询 PLAN-008 的全部例外。")
    assert independent.status.value == "ready", independent.trace
    entities = {e.entity_id: e.value for e in independent.entities}
    assert {(entities[k], t.attribute, t.require_exhaustive) for t in independent.targets for k in t.entity_ids} == {
        ("PLAN-007", "limit", False), ("PLAN-008", "exception", True)}


@pytest.mark.parametrize("query", ["PLAN-007 的上限，以及 PLAN-008 的例外。", "PLAN-007 的上限以及 PLAN-008 的例外。"])
def test_independent_clause_cannot_use_another_entity_attribute(query):
    semantic = SemanticUnderstanding(resolved_query=query, intents=("fact",),
        entities=(EntityReference(entity_id="a", value="PLAN-007"),),
        targets=(QueryTarget(target_id="wrong", entity_ids=("a",), attribute="exception", original_attribute="例外",
            intents=("fact",), query="PLAN-007 的例外", source_text=query,
            grounding_refs=(reference(query, "PLAN-007", "entity"), reference(query, "例外", "attribute"),
                reference(query, query, "relationship"))),))
    context = conversation_input(query)
    result = UnderstandingValidator().validate(semantic, preliminary_parse(query, context), context)
    assert result.status == "INVALID" and "entity_attribute_binding_mismatch:wrong" in result.errors


def test_historical_attribute_cannot_override_current_field_or_use_unknown_source():
    query, previous = "那 PLAN-008 的例外呢？", "PLAN-007 的额度上限是多少？"
    context = conversation_input(query, [{"request_id": "prior", "question": previous}])
    target = QueryTarget(target_id="wrong", entity_ids=("b",), attribute="limit", original_attribute="额度上限",
        intents=("fact",), query="PLAN-008 的额度上限", source_text=query,
        grounding_refs=(reference(query, "PLAN-008", "entity"), reference(previous, "额度上限", "attribute", source_id="prior"),
            reference(query, query, "relationship")))
    semantic = SemanticUnderstanding(resolved_query=query, intents=("fact",),
        entities=(EntityReference(entity_id="b", value="PLAN-008"),), targets=(target,))
    validator = UnderstandingValidator()
    result = validator.validate(semantic, preliminary_parse(query, context), context)
    assert "history_attribute_overrides_current:wrong" in result.errors
    refs = tuple(r.model_copy(update={"source_id": "missing"}) if r.role == "attribute" else r for r in target.grounding_refs)
    invalid_source = semantic.model_copy(update={"targets": (target.model_copy(update={"grounding_refs": refs}),)})
    assert "unknown_source_reference:wrong" in validator.validate(invalid_source, preliminary_parse(query, context), context).errors


def test_source_span_cannot_extend_past_the_source():
    from backend.query_grounding import validate_reference
    ref = reference("上限", "上限", "attribute").model_copy(update={"end": 99})
    with pytest.raises(ValueError, match="source_span_mismatch"):
        validate_reference(ref, {"current": "上限"})


@pytest.mark.parametrize("pronoun,wrong", [("前者", "PLAN-008"), ("后者", "PLAN-007")])
def test_ordinal_pronouns_reject_wrong_historical_entity(pronoun, wrong):
    previous, query = "比较 PLAN-007 和 PLAN-008", pronoun + "的上限是多少？"
    context = conversation_input(query, [{"request_id": "prior", "question": previous}])
    semantic = SemanticUnderstanding(resolved_query=wrong+" 的上限是多少？", intents=("fact",),
        entities=(EntityReference(entity_id="a", value=wrong, source_id="prior"),),
        targets=(QueryTarget(target_id="limit", entity_ids=("a",), attribute="limit", original_attribute="上限",
            intents=("fact",), query=wrong+" 的上限是多少？", source_text=query),))
    result = UnderstandingValidator().validate(semantic, preliminary_parse(query, context), context)
    assert "ordinal_reference_mismatch:a" in result.errors


def test_release_denominator_and_legacy_not_labeled_as_model():
    from scripts.evaluate_query_understanding import _metrics
    base = {"intents": ["fact"], "fallback_used": False, "continued": True, "wrong_release": False,
        "clarified": False, "intents_exact": True, "entities_exact": True, "bindings_exact": True,
        "protected_retained": True, "needs_exact": True, "latency_ms": 1, "llm_calls": 0,
        "usage": None, "status": "legacy_ready"}
    rows = [{"expected_intents": ["fact"], "expected_clarification": False,
        "value": {**base, "continued": i < 13, "wrong_release": i < 5}} for i in range(20)]
    metrics = _metrics(rows, "value")
    assert metrics["wrong_release_count"] == 5 and metrics["wrong_release_rate"] == 5/13
    assert metrics["model_wrong_release_rate"] is None


async def test_direct_mcp_understanding_failure_is_a_tool_error(client, monkeypatch):
    from backend.config import get_settings
    from backend.tests.test_chat import new_chat
    monkeypatch.setattr(get_settings(), "model_mode", "real")
    async def unavailable(*args, **kwargs):
        raise TimeoutError("provider unavailable")
    async def forbidden(*args, **kwargs):
        raise AssertionError("failed understanding must not execute evidence lookup")
    monkeypatch.setattr("backend.intelligence.structured", unavailable)
    monkeypatch.setattr("backend.chat._evidence", forbidden)
    chat = await new_chat(client)
    response = await client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "search_authorized_context", "arguments": {"conversation_id": chat["id"],
            "query": "不需要比较 PLAN-007 和 PLAN-008，只告诉我 PLAN-007 当前的额度上限。"}}})
    assert response.status_code == 200 and response.json()["result"]["isError"]
