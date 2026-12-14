"""Task-level contracts, authoritative field semantics and whole-request limits."""
import asyncio

import pytest
from pydantic import ValidationError

from backend.query_plan import build_plan
from backend.retrieval_contracts import EvidenceRecord, ExecutionLimits, RetrievalTask, TaskTime
from backend.retrieval_execution import (
    BudgetExhausted,
    ExecutionBudget,
    current_budget,
    execution_scope,
)
from backend.structured_capabilities import match_capability


def test_mixed_question_has_independent_tasks_and_requirements():
    p = build_plan("当前项目负责人是谁，逾期任务有多少，按制度应该怎么处理？")
    assert [t.execution_path for t in p.tasks] == ["STRUCTURED_READ", "STRUCTURED_READ", "DOCUMENT_HYBRID"]
    assert p.tasks[0].attributes == ("owner",) and p.tasks[1].operation == "count"
    assert len({r.requirement_id for r in p.requirements}) == len(p.requirements)
    assert all(set(t.requirement_ids) <= {r.requirement_id for r in p.requirements} for t in p.tasks)


def test_fields_definitions_and_time_are_not_keyword_only_routes():
    for query in ("负责人有哪些职责？", "当前Token有效期是多少？", "API V2 如何认证？", "编号 PLAN-007 上限多少？"):
        assert all(t.execution_path == "DOCUMENT_HYBRID" for t in build_plan(query).tasks), query
    p = build_plan("API V2 如何认证？")
    assert not p.clarification and p.tasks[0].temporal_scope.mode == "product_version"
    old = build_plan("V2项目负责人是谁？")
    assert old.tasks[0].status == "CAPABILITY_UNAVAILABLE" and old.tasks[0].execution_path is None
    assert build_plan("有哪些项目？").tasks[0].operation == "list"
    assert match_capability("task", "blocking_reason", "explain", TaskTime())
    assert match_capability("project", "blocking_reason", "explain", TaskTime()) is None


def test_comparison_groups_compatible_attributes_and_keeps_critical_rules():
    p = build_plan("比较 PLAN-7 和 PLAN-70 的限额与条件")
    assert len(p.tasks) == 2
    assert [t.entity.value for t in p.tasks] == ["PLAN-7", "PLAN-70"]
    assert all(t.exact_entity_constraint and t.include_shared_rules for t in p.tasks)
    p = build_plan("PLAN-007 是否允许退款？")
    assert p.tasks[0].expand_rule_context
    assert any(r.attribute == "exception" and r.critical for r in p.requirements)


def test_model_cannot_add_acl_arbitrary_readers_or_synthetic_structured_scores():
    p = build_plan("当前项目负责人是谁？")
    data = p.tasks[0].model_dump()
    for changes in ({"tenant_id": "other"}, {"capability_ids": ["arbitrary.reader"]}):
        with pytest.raises(ValidationError):
            RetrievalTask.model_validate({**data, **changes})
    with pytest.raises(ValidationError):
        EvidenceRecord(evidence_id="e", source_type="structured", source_id="p", content="owner", fusion_score=1)


def test_identifiers_field_semantics_and_compatible_projections():
    key = "12345678-1234-1234-1234-123456789abc"
    plan = build_plan(f"任务 {key} 的状态是什么？")
    assert plan.temporal.mode == "latest" and not plan.clarification
    assert plan.tasks[0].entity.value == key
    assert plan.tasks[0].execution_path == "STRUCTURED_READ"
    dated = build_plan(f"截至2026-12-08任务 {key} 的状态是什么？")
    assert dated.temporal.dates == ("2026-12-08",)
    assert dated.tasks[0].status == "CAPABILITY_UNAVAILABLE"
    combined = build_plan("当前项目状态和负责人是谁？")
    assert len(combined.tasks) == 1 and set(combined.tasks[0].attributes) == {"status", "owner"}
    assert combined.tasks[0].execution_path == "STRUCTURED_READ"
    assert build_plan("我能申请退款吗？").tasks[0].execution_path == "DOCUMENT_HYBRID"
    unsupported = build_plan("当前项目已导入多少成员？").tasks[0]
    assert unsupported.status == "CAPABILITY_UNAVAILABLE" and unsupported.attributes == ("imported_member_count",)


async def test_global_reservations_are_shared_deduplicated_and_deadline_bound():
    limits = ExecutionLimits(max_total_tasks=2, max_retrieval_calls=2)
    with execution_scope(limits=limits) as b:
        assert b.reserve("tasks", key="t1")
        assert not b.reserve("tasks", key="t1")
        with execution_scope(limits=ExecutionLimits(max_total_tasks=32)) as nested:
            assert nested is current_budget() is b
            b.reserve("tasks", key="t2")
            with pytest.raises(BudgetExhausted):
                b.reserve("tasks", key="t3")
        async def reserve():
            try:
                return b.reserve("retrieval_calls")
            except BudgetExhausted:
                return False
        assert sum(await asyncio.gather(*(reserve() for _ in range(5)))) == 2
    assert current_budget() is None
    b = ExecutionBudget(ExecutionLimits(deadline_seconds=.01))
    with pytest.raises(BudgetExhausted):
        await b.bounded(lambda: asyncio.sleep(1))
