"""Planner invariants: immutable goals, bounded proposals, dependencies and repairs."""
import asyncio

import pytest
from pydantic import ValidationError

from backend.config import get_settings
from backend.plan_validation import ordered_tasks, validate_plan
from backend.planning_models import PlanningProposal, TaskSuggestion
from backend.query_plan import understand_query
from backend.query_planner import apply_proposal, plan_retrieval
from backend.query_understanding_models import (
    EntityReference,
    QueryTarget,
    QueryUnderstanding,
    UnderstandingTrace,
)
from backend.retrieval_contracts import ExecutionLimits, TaskInput
from backend.retrieval_execution import (
    BudgetExhausted,
    ExecutionBudget,
    current_budget,
    execution_scope,
    planning_scope,
)
from backend.retrieval_replanning import apply_patch, coverage_gaps, incremental_plan
from backend.retrieval_scheduler import scheduled_tasks, task_finished


def custom_understanding():
    query = "查询 PLAN-007 的特殊赔付口径，以及查询 PLAN-008 的特殊报销口径。"
    return QueryUnderstanding(original_query=query, normalized_query=query, resolved_query=query, intents=("fact",),
        entities=(EntityReference(entity_id="a", value="PLAN-007"), EntityReference(entity_id="b", value="PLAN-008")),
        targets=tuple(QueryTarget(target_id=key, entity_ids=(key,), attribute=None, original_attribute=attr,
            intents=("fact",), query=f"{code} 的{attr}", source_text=f"查询 {code} 的{attr}")
            for key, code, attr in [("a", "PLAN-007", "特殊赔付口径"), ("b", "PLAN-008", "特殊报销口径")]),
        status="ready", trace=UnderstandingTrace(validation_status="VALID"))


async def test_context_freezes_obligations_and_request_budget_survives_planning(monkeypatch):
    monkeypatch.setattr(get_settings(), "model_mode", "deterministic")
    plan = await understand_query("比较 PLAN-007 和 PLAN-008 的上限与条件")
    assert plan.schema_version == 5 and plan.validation.valid and len(plan.requirements) >= 4
    assert plan.planning_context.capability_ids == ()
    assert all(t.strategy and t.allocation for t in plan.tasks)
    with execution_scope(plan) as budget:
        started = budget.started
        budget.reserve("read_calls")
        with execution_scope(plan) as again:
            assert again is budget and again.used["read_calls"] == 1 and again.started == started
    assert current_budget() is None
    broken = plan.model_copy(update={"requirements": plan.requirements[:-1]})
    assert not validate_plan(broken, requirements=plan.requirements).valid
    changed_scope = plan.model_copy(update={"planning_context": plan.planning_context.model_copy(update={"scope_ref": "other-request"})})
    assert not validate_plan(changed_scope, baseline=plan).valid


@pytest.mark.parametrize("change", ["entity", "version", "path", "literal"])
async def test_validator_rejects_semantic_and_literal_changes(change):
    plan = await understand_query("PLAN-007 的上限是多少？")
    t = plan.tasks[0]
    updates = {"entity": {"entity": t.entity.model_copy(update={"value": "PLAN-008"})},
        "version": {"temporal_scope": t.temporal_scope.model_copy(update={"versions": (99,)})},
        "path": {"execution_path": "STRUCTURED_READ", "capability_ids": ("project.owner",)},
        "literal": {"query_variants": (t.query + " V99",)}}[change]
    candidate = plan.model_copy(update={"tasks": (t.model_copy(update=updates),)})
    assert not validate_plan(candidate, requirements=plan.requirements, baseline=plan).valid


async def test_complicated_planner_model_is_bounded_and_has_no_authority(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "model_mode", "real")
    monkeypatch.setattr(s, "retrieval_planner_llm_enabled", True)
    calls = []
    async def provider(prompt, source, schema):
        calls.append(source)
        assert schema is PlanningProposal
        assert "scope_ref" not in source["context"] and "tenant_id" not in str(source)
        return PlanningProposal(suggestions=(TaskSuggestion(task_id="T001", strategy="DOCUMENT_HYBRID", terms=("赔付规则",)),))
    monkeypatch.setattr("backend.intelligence.structured", provider)
    budget = ExecutionBudget()
    plan = await plan_retrieval(custom_understanding(), budget)
    assert plan.validation.valid and len(calls) == 1 and budget.used["planning_calls"] == 1
    assert plan.tasks[0].query_variants and any(e.get("accepted") for e in plan.planning_trace)
    assert plan.requirements[0].attribute == "特殊赔付口径"
    for forbidden in ({"sql": "select 1"}, {"scope_ref": "all-tenants"}, {"execution_limits": {}}):
        with pytest.raises(ValidationError):
            PlanningProposal.model_validate(forbidden)


async def test_understanding_and_planner_share_one_call_allowance(monkeypatch):
    monkeypatch.setattr(get_settings(), "model_mode", "real")
    monkeypatch.setattr(get_settings(), "retrieval_planner_llm_enabled", True)
    calls = []
    async def provider(prompt, source, schema):
        calls.append(schema.__name__)
        assert schema.__name__ == "SemanticUnderstanding"
        return custom_understanding().model_dump(exclude={"schema_version", "original_query", "normalized_query", "protected_terms", "status", "trace", "parse_completeness", "failure_message"})
    from backend.query_understanding_models import SemanticUnderstanding
    async def typed_provider(prompt, source, schema):
        return SemanticUnderstanding.model_validate(await provider(prompt, source, schema))
    monkeypatch.setattr("backend.intelligence.structured", typed_provider)
    plan = await understand_query(custom_understanding().original_query)
    assert plan.validation.valid and calls == ["SemanticUnderstanding"], plan.understanding.trace
    assert any(e.get("stop") == "shared_planning_budget_exhausted" for e in plan.planning_trace)


@pytest.mark.parametrize("failure", ["timeout", "invented_id", "cycle"])
async def test_bad_model_proposal_keeps_the_valid_rule_plan(monkeypatch, failure):
    monkeypatch.setattr(get_settings(), "model_mode", "real")
    monkeypatch.setattr(get_settings(), "retrieval_planner_llm_enabled", True)
    async def provider(*args):
        if failure == "timeout":
            raise TimeoutError("provider failed")
        return PlanningProposal(suggestions=(TaskSuggestion(task_id="T001", strategy="DOCUMENT_HYBRID",
            terms=("PLAN-999",) if failure == "invented_id" else (), depends_on=("T001",) if failure == "cycle" else ()),))
    monkeypatch.setattr("backend.intelligence.structured", provider)
    plan = await plan_retrieval(custom_understanding(), ExecutionBudget())
    assert plan.validation.valid and not plan.tasks[0].query_variants and not plan.tasks[0].depends_on
    assert any(e.get("accepted") is False for e in plan.planning_trace)


async def test_dag_orders_tasks_binds_ids_and_blocks_empty_dependencies():
    plan = await understand_query("PLAN-007 的上限是多少？")
    first = plan.tasks[0]
    second = first.model_copy(update={"task_id": "child", "depends_on": (first.task_id,),
        "input_bindings": (TaskInput(from_task_id=first.task_id),)})
    plan = plan.model_copy(update={"tasks": (second, first)})
    assert ordered_tasks(plan.tasks)[0] == first
    budget = ExecutionBudget()
    visited = []
    for task in scheduled_tasks(plan, "DOCUMENT_HYBRID", budget):
        visited.append(task.task_id)
        task_finished(task, [{"id": "evidence"}], budget)
    assert visited == [first.task_id, "child"] and budget.task_inputs["child"] == {first.task_id: ["evidence"]}
    budget = ExecutionBudget()
    for task in scheduled_tasks(plan, "DOCUMENT_HYBRID", budget):
        task_finished(task, [], budget)
    assert budget.task_states["child"] == "BLOCKED"
    cycle = first.model_copy(update={"depends_on": ("child",)})
    assert not validate_plan(plan.model_copy(update={"tasks": (second, cycle)})).valid


async def test_patch_only_adds_existing_goals_and_never_resets_budget():
    plan = await understand_query("PLAN-007 的上限是多少？")
    with execution_scope(plan) as budget:
        before = budget.started
        budget.reserve("tasks", key="initial")
        report = {"items": [{"requirement_id": plan.requirements[0].requirement_id, "status": "MISSING"}]}
        patch = incremental_plan(plan, report, budget)
        revised = apply_patch(plan, patch, budget)
        assert revised.plan_id == plan.plan_id and revised.revision == 2 and revised.requirements == plan.requirements
        assert revised.planning_context.scope_ref == plan.planning_context.scope_ref
        assert revised.planning_context.version_policy_ref == plan.planning_context.version_policy_ref
        assert budget.started == before and budget.used["tasks"] == 1 and budget.used["supplement_rounds"] == 1
        with pytest.raises(ValueError, match="stale"):
            apply_patch(revised, patch, budget)
        bad = patch.added_tasks[0].model_copy(update={"entity": patch.added_tasks[0].entity.model_copy(update={"value": "PLAN-999"})})
        with pytest.raises(ValueError):
            apply_patch(plan, patch.model_copy(update={"added_tasks": (bad,)}), budget)
        assert not incremental_plan(plan, {"items": []}, budget).added_tasks


async def test_capability_absence_is_not_a_recoverable_search_gap():
    plan = await understand_query("当前项目字段 `support_level` 的当前值是多少？")
    report = {"items": [{"requirement_id": r.requirement_id, "status": "MISSING"} for r in plan.requirements]}
    assert all(not g.recoverable for g in coverage_gaps(plan, report))
    assert not incremental_plan(plan, report, ExecutionBudget()).added_tasks


async def test_task_collection_can_be_scoped_to_a_project_without_weakening_capability_checks():
    plan = await understand_query("XL-99999 当前逾期任务有几项？")
    assert plan.validation.valid and plan.tasks[0].entity.entity_type == "project"
    assert plan.tasks[0].capability_ids == ("task.tasks",)
    bad = plan.tasks[0].model_copy(update={"attributes": ("owner",), "capability_ids": ("task.owner",)})
    assert not validate_plan(plan.model_copy(update={"tasks": (bad,)})).valid


async def test_expired_planning_time_and_used_calls_cannot_be_reset():
    budget = ExecutionBudget(ExecutionLimits(deadline_seconds=.01))
    await asyncio.sleep(.02)
    with pytest.raises(BudgetExhausted):
        budget.reserve("planning_calls")
    budget = ExecutionBudget()
    budget.reserve("planning_calls")
    budget.constrain(ExecutionLimits(max_total_tasks=1))
    assert budget.used["planning_calls"] == 1 and budget.remaining("tasks") == 1
    with pytest.raises(BudgetExhausted):
        budget.reserve("planning_calls")


async def test_unregistered_suggestions_cannot_create_a_reader():
    plan = await understand_query("PLAN-007 的上限是多少？")
    with pytest.raises(ValueError):
        apply_proposal(plan, PlanningProposal(suggestions=(TaskSuggestion(task_id="unknown", strategy="DOCUMENT_HYBRID"),)))


async def test_understanding_timeout_is_clamped_to_the_request_deadline(monkeypatch):
    from time import monotonic

    from backend.query_understanding import understand
    monkeypatch.setattr(get_settings(), "model_mode", "real")
    async def slow(*args):
        await asyncio.sleep(1)
    monkeypatch.setattr("backend.intelligence.structured", slow)
    budget = ExecutionBudget(ExecutionLimits(deadline_seconds=.1))
    started = monotonic()
    with planning_scope(budget):
        result = await understand("PLAN-007 的上限是多少？", strategy="model_first")
    assert monotonic() - started < .6 and result.trace.fallback_reason == "timeout"
    assert budget.used["planning_calls"] == 1


async def test_structured_tasks_do_not_take_document_reranking_quota():
    plan = await understand_query("当前项目负责人是谁，以及 PLAN-007 的上限是多少？")
    doc = next(t for t in plan.tasks if t.execution_path == "DOCUMENT_HYBRID")
    assert doc.allocation.rerank == plan.budget.rerank
