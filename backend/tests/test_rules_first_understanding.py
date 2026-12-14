"""Production strategy: complete rules bypass the model; residuals invoke it once."""
import pytest

from backend.config import get_settings
from backend.query_conversation import state_for_message
from backend.query_plan import understand_query
from backend.query_understanding import understand
from backend.query_understanding_models import EntityReference, QueryTarget, SemanticUnderstanding
from backend.retrieval_execution import execution_scope

PARTIAL = "查询 PLAN-007 的上限，以及查询 PLAN-008 的特殊赔偿口径。"


@pytest.mark.parametrize("query", [
    "PLAN-007 的上限是多少？", "当前项目负责人是谁？", "PLAN-007 的全部例外条款有哪些？",
    "比较 PLAN-007 和 PLAN-008 当前的额度上限，以及全部适用条件。",
    "当前项目负责人是谁，以及 PLAN-007 的上限是多少？",
])
async def test_complete_rules_do_not_call_model_even_when_provider_is_unavailable(monkeypatch, query):
    monkeypatch.setattr(get_settings(), "model_mode", "real")
    async def forbidden(*args, **kwargs):
        raise AssertionError("complete rules must bypass the provider")
    monkeypatch.setattr("backend.intelligence.structured", forbidden)
    plan = await understand_query(query)
    trace = plan.understanding.trace
    assert plan.understanding.status.value == "ready", trace
    assert plan.parser == "rules" and trace.parse_mode == "rules_primary"
    assert trace.strategy == "rules_first" and trace.template_ids
    assert trace.llm_calls == 0 and not trace.fallback_used and trace.llm_trigger_reason is None


async def test_unique_history_is_resolved_by_rules_but_true_ambiguity_clarifies(monkeypatch):
    monkeypatch.setattr(get_settings(), "model_mode", "real")
    async def forbidden(*args, **kwargs):
        raise AssertionError("grounded history and explicit ambiguity need no provider")
    monkeypatch.setattr("backend.intelligence.structured", forbidden)
    unique = await understand("那 PLAN-008 呢？", messages=[{"request_id": "prior", "question": "PLAN-007 的额度上限是多少？"}])
    assert unique.status.value == "ready" and unique.targets[0].attribute == "limit"
    assert unique.entities[0].value == "PLAN-008" and not unique.trace.llm_called
    ambiguous = await understand("它的上限是多少？", messages=[{"request_id": "prior", "question": "比较 PLAN-007 和 PLAN-008"}])
    assert ambiguous.status.value == "clarification_required" and not ambiguous.trace.llm_called
    assert ambiguous.trace.parse_mode == "rules_primary"


def complete_semantics():
    return SemanticUnderstanding(resolved_query=PARTIAL, intents=("fact",),
        entities=(EntityReference(entity_id="a", value="PLAN-007"), EntityReference(entity_id="b", value="PLAN-008")),
        targets=(QueryTarget(target_id="a", entity_ids=("a",), attribute="limit", original_attribute="上限", intents=("fact",),
            query="PLAN-007 的上限是多少？", source_text="查询 PLAN-007 的上限", query_kind="field_value"),
            QueryTarget(target_id="b", entity_ids=("b",), attribute=None, original_attribute="特殊赔偿口径", intents=("fact",),
            query="PLAN-008 的特殊赔偿口径", source_text="查询 PLAN-008 的特殊赔偿口径")))


async def test_unmatched_clause_invokes_one_model_and_reuses_the_request_plan(monkeypatch):
    monkeypatch.setattr(get_settings(), "model_mode", "real")
    calls = []
    async def provider(task, source, schema):
        calls.append(source)
        assert source["rules_candidate"]["unresolved_items"]
        return complete_semantics()
    monkeypatch.setattr("backend.intelligence.structured", provider)
    plan = await understand_query(PARTIAL)
    assert plan.understanding.status.value == "ready", plan.understanding.trace
    assert plan.parser == "llm" and len(plan.tasks) == 2
    assert plan.understanding.trace.parse_mode == "llm_fallback"
    assert plan.understanding.trace.llm_trigger_reason == "rules_incomplete"
    with execution_scope(plan):
        assert await understand_query("补充检索不得重开理解调用") is plan
    assert len(calls) == 1


@pytest.mark.parametrize("failure", ["timeout", "invalid", "omit_confirmed", "change_document_to_live"])
async def test_failed_model_keeps_confirmed_rules_and_pending_residual(monkeypatch, failure):
    from backend.query_answer import generation_gate
    monkeypatch.setattr(get_settings(), "model_mode", "real")
    calls = []
    async def provider(*args, **kwargs):
        calls.append(True)
        if failure == "timeout":
            raise TimeoutError("provider unavailable")
        if failure == "invalid":
            raise ValueError("invalid JSON")
        value = complete_semantics()
        if failure == "change_document_to_live":
            return value.model_copy(update={"targets": (value.targets[0].model_copy(update={"data_nature": "business_record"}), value.targets[1])})
        return value.model_copy(update={"targets": value.targets[1:]})
    monkeypatch.setattr("backend.intelligence.structured", provider)
    plan = await understand_query(PARTIAL)
    u = plan.understanding
    assert u.status.value == "degraded" and len(calls) == 1
    assert [(t.entity.value, t.attributes) for t in plan.tasks] == [("PLAN-007", ("limit",))]
    assert u.unresolved_items and u.trace.fallback_used and u.trace.residual_spans
    assert state_for_message(u)["confirmed"] is None
    hit = {"id": "a", "document_id": "d", "kind": "paragraph", "title": "上限", "heading": "", "location": {},
        "text": "id: PLAN-007\n上限：30。", "entity_ids": ["plan-007"]}
    gate = generation_gate(PARTIAL, [hit], [{"query_plan": plan.model_dump(mode="json")}])
    assert gate["decision"] != "answer" and gate["unresolved_items"]


async def test_unknown_live_capability_is_not_reinterpreted_by_model(monkeypatch):
    monkeypatch.setattr(get_settings(), "model_mode", "real")
    async def forbidden(*args, **kwargs):
        raise AssertionError("unregistered capability is not a parsing failure")
    monkeypatch.setattr("backend.intelligence.structured", forbidden)
    plan = await understand_query("当前项目字段 `support_level` 的当前值是多少？")
    assert plan.understanding.status.value == "ready" and plan.understanding.trace.llm_calls == 0
    assert plan.tasks[0].status == "CAPABILITY_UNAVAILABLE" and plan.tasks[0].execution_path is None


@pytest.mark.parametrize("field,attribute", [("状态", "status"), ("负责人", "owner"), ("截止日期", "deadline")])
async def test_explicit_task_fields_are_projected_without_model(monkeypatch, field, attribute):
    monkeypatch.setattr(get_settings(), "model_mode", "real")
    async def forbidden(*args, **kwargs):
        raise AssertionError("explicit task fields need no provider")
    monkeypatch.setattr("backend.intelligence.structured", forbidden)
    identifier = "11111111-2222-4333-8444-555555555555"
    plan = await understand_query(f"任务 {identifier} 的{field}是什么？")
    assert plan.understanding.status.value == "ready" and plan.understanding.trace.llm_calls == 0
    assert len(plan.tasks) == 1 and plan.tasks[0].attributes == (attribute,)
    assert plan.tasks[0].entity.value == identifier and plan.tasks[0].execution_path == "STRUCTURED_READ"


async def test_evaluation_distinguishes_rule_hits_from_llm_fallback_calls():
    from scripts.evaluate_query_understanding import evaluate
    cases = [{"id": "simple", "question": "PLAN-007 的上限是多少？", "intents": ["fact"], "targets": [["PLAN-007", "limit", False]]},
        {"id": "partial", "question": PARTIAL, "intents": ["fact"],
            "targets": [["PLAN-007", "limit", False], ["PLAN-008", "特殊赔偿口径", False]],
            "allowed_partial_targets": [["PLAN-007", "limit", False]]}]
    report = await evaluate(cases, arm="rules_first", fault="timeout")
    metrics = report["experiments"]["D_rules_first"]["metrics"]
    assert metrics["rules_primary_count"] == 1 and metrics["llm_calls"] == 1
    assert metrics["wrong_release_rate"] == 0
