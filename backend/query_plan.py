"""Server-owned retrieval plans. Model proposals never contain authority or SQL."""
from __future__ import annotations

import re
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr

from backend.evidence_coverage import CONCEPTS, decompose_question
from backend.planning_models import PlanningContext, PlanValidation
from backend.query_understanding_models import QueryUnderstanding
from backend.retrieval_contracts import EvidenceRequirement, ExecutionLimits, RetrievalTask
from backend.retrieval_policy import OBJECT_IDENTIFIER

IDENTIFIER = OBJECT_IDENTIFIER
_query_context: ContextVar[tuple[str, str] | None] = ContextVar("retrieval_query_context", default=None)


@contextmanager
def query_context(original: str, resolved: str):
    token = _query_context.set((original, resolved))
    try:
        yield
    finally:
        _query_context.reset(token)
Intent = Literal["fact", "comparison", "condition", "enumeration", "reason", "identifier", "priority"]
QueryKind = Literal["field_value", "field_definition", "calculation_rule", "reason", "explanation"]


class PlanModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class TemporalSelection(PlanModel):
    mode: Literal["latest", "version", "as_of", "range", "historical"] = "latest"
    versions: tuple[int, ...] = ()
    dates: tuple[str, ...] = ()
    literal: str = ""


class Condition(PlanModel):
    kind: Literal["applicable", "exclude", "exception", "additional", "literal"]
    text: str


class ConditionLogic(PlanModel):
    operator: Literal["AND", "OR", "MIXED", "UNSPECIFIED"] = "UNSPECIFIED"
    clauses: tuple[Condition, ...] = ()
    # Kept verbatim: a flat rule parser cannot safely invent nesting/precedence.
    expression: str = ""


class RetrievalBudget(PlanModel):
    recall: int = Field(default=30, ge=1, le=60)
    rerank: int = Field(default=32, ge=1, le=96)
    units: int = Field(default=8, ge=1, le=64)
    structural_units: int = Field(default=12, ge=0, le=64)
    context_tokens: int = Field(default=1200, ge=1, le=8000)
    repair_rounds: int = Field(default=1, ge=0, le=2)


class Subquery(PlanModel):
    query: str
    entity: str = ""
    purpose: Literal["original", "resolved", "expanded", "comparison", "repair"]


class RetrievalPlan(PlanModel):
    schema_version: int = 5
    plan_id: str = ""
    revision: int = 1
    status: Literal["READY", "PARTIAL", "NEEDS_CLARIFICATION", "CAPABILITY_UNAVAILABLE", "BUDGET_EXHAUSTED", "FAILED"] = "READY"
    planning_context: PlanningContext | None = None
    validation: PlanValidation = Field(default_factory=PlanValidation)
    planning_trace: tuple[dict, ...] = ()
    _execution_budget: object = PrivateAttr(default=None)
    original_query: str
    resolved_query: str
    intents: tuple[Intent, ...]
    query_kinds: tuple[QueryKind, ...]
    entities: tuple[str, ...] = ()
    attributes: tuple[str, ...] = ()
    scope_terms: tuple[str, ...] = ()
    temporal: TemporalSelection = Field(default_factory=TemporalSelection)
    conditions: ConditionLogic = Field(default_factory=ConditionLogic)
    completeness_required: bool = False
    route: Literal["structured", "identifier_hybrid", "hybrid"] = "hybrid"
    structured_fields: tuple[str, ...] = ()
    subqueries: tuple[Subquery, ...]
    evidence_requirements: tuple[str, ...]
    budget: RetrievalBudget
    parser: Literal["rules", "rules+llm", "rules_fallback", "llm", "degraded"] = "rules"
    clarification: str = ""
    tasks: tuple[RetrievalTask, ...] = ()
    requirements: tuple[EvidenceRequirement, ...] = ()
    execution_limits: ExecutionLimits = Field(default_factory=ExecutionLimits)
    understanding: QueryUnderstanding | None = None
    failure_message: str = ""


def temporal_selection(text: str) -> TemporalSelection:
    versions = tuple(dict.fromkeys(int(value) for groups in re.findall(
        r"(?i)(?<![A-Za-z0-9])v(\d+)(?![A-Za-z0-9])|第\s*(\d+)\s*版|版本\s*[:：]?\s*(\d+)", text)
        for value in groups if value))
    # UUIDs and business identifiers can contain date-shaped digit sequences.
    # Only inspect text outside exact identifiers for temporal constraints.
    date_text = IDENTIFIER.sub(" ", text)
    dates = tuple(dict.fromkeys(re.findall(r"(?<![A-Za-z0-9_-])\d{4}[-年/]\d{1,2}(?:[-月/]\d{1,2}日?)?(?![\d-])", date_text)))
    if versions:
        return TemporalSelection(mode="version", versions=versions, literal=text)
    if dates:
        return TemporalSelection(mode="range" if len(dates) > 1 else "as_of", dates=dates, literal=text)
    if re.search(r"历史|以前|过去|旧版|当时|\b(?:historical|previous|old version)\b", text, re.I):
        return TemporalSelection(mode="historical", literal=text)
    return TemporalSelection()


def comparison_entities(text: str) -> tuple[str, ...]:
    codes = tuple(dict.fromkeys(IDENTIFIER.findall(text)))
    if len(codes) >= 2:
        return codes[:4]
    quoted = list(dict.fromkeys(re.findall(r'[“「"]([^”」"\n]+)[”」"]', text)))
    if len(quoted) == 2:
        return tuple(quoted)
    match = re.search(r"(?:比较|对比|compare)\s*(.+?)\s*(?:与|和|及|versus|vs\.?|and)\s*(.+?)(?:的|[?？]|$)", text, re.I)
    return tuple(value.strip() for value in match.groups()) if match else codes


def entity_query(text: str, target: str, entities: tuple[str, ...]) -> str:
    # Longest exact name first: removing PLAN-7 must never corrupt PLAN-70.
    alternatives = "|".join(re.escape(e) for e in sorted(entities, key=len, reverse=True))
    pattern = r"(?<![A-Za-z0-9_-])(?:" + alternatives + r")(?![A-Za-z0-9_-])"
    return re.sub(pattern, lambda m: m[0] if m[0] == target else "", text) if alternatives else text


def condition_logic(text: str) -> ConditionLogic:
    clauses = []
    for clause in re.split(r"[，,；;。\n]+", text):
        kind = next((kind for pattern, kind in (
            (r"除非|例外|except|unless", "exception"),
            (r"不适用|排除|不得|不能|不包括|not apply|exclude|must not", "exclude"),
            (r"还须|额外|附加|additionally", "additional"),
            (r"如果|仅当|只有|至少|至多|必须|条件|限制|\bif\b|condition|require", "applicable"),
        ) if re.search(pattern, clause, re.I)), None)
        if kind:
            clauses.append(Condition(kind=kind, text=clause.strip()))
    has_and = bool(re.search(r"并且|且|同时|以及|\bAND\b", text, re.I))
    has_or = bool(re.search(r"或者|或|\bOR\b", text, re.I))
    op = "MIXED" if has_and and has_or else "AND" if has_and else "OR" if has_or else "UNSPECIFIED"
    return ConditionLogic(operator=op, clauses=tuple(clauses), expression=text if clauses or has_and or has_or else "")


def build_plan(question: str, *, resolved: str | None = None, context_budget: int = 1800) -> RetrievalPlan:
    """Frozen rule baseline and fallback templates; normal async entry uses understanding."""
    from backend.chat_runtime_query import runtime_query
    text = resolved or question
    # Never discard explicit constraints during reference resolution.
    query = text if text == question else question + "\n" + text
    intents: list[Intent] = ["fact"]
    for intent, pattern in (
        ("enumeration", r"全部|所有|列出|有哪些|哪些|逐项|\b(?:all|enumerate|list|every)\b|\bwhat\s+(?:should|must)\b[^?]*\band\b"),
        ("condition", r"条件|例外|除非|限制|至少|至多|不适用|如果|仅当|只有|\b(?:if|conditions?|unless|except|requirements?)\b"),
        ("comparison", r"比较|对比|区别|差异|\b(?:compare|versus|vs\.?|difference)\b"),
        ("reason", r"为什么|为何|原因|缘由|\b(?:why|reasons?|causes?)\b"),
        ("priority", r"优先|顺序|先后|\b(?:priority|precedence|order)\b"),
    ):
        if re.search(pattern, query, re.I):
            intents.append(intent)  # type: ignore[arg-type]
    codes = tuple(dict.fromkeys(IDENTIFIER.findall(query)))
    if codes or re.search(r"编号|\$\[|\b\d+(?:\.\d+)+\b", query):
        intents.append("identifier")
    quoted = tuple(dict.fromkeys(re.findall(r'[“「"]([^”」"\n]+)[”」"]', text)))
    named = re.match(r"^(?:请问|请说明|请解释)?\s*([A-Za-z][A-Za-z0-9 _.-]{0,60})的(?:限额|字段|属性|条件|有效期|原因)", text)
    entities = comparison_entities(query) if "comparison" in intents else codes or quoted or ((named[1].strip(),) if named else ())
    kinds: list[QueryKind] = []
    if "reason" in intents:
        kinds.append("reason")
    if re.search(r"怎么算|计算|公式|计费规则|calculation|formula", query, re.I):
        kinds.append("calculation_rule")
    if re.search(r"字段.*(?:定义|含义|意思|类型)|(?:定义|含义).*字段|field.*(?:definition|meaning|type)", query, re.I):
        kinds.append("field_definition")
    elif re.search(r"字段|属性|上限|限额|额度|\b(?:fields?|attributes?|properties|limit|quota)\b", query, re.I):
        kinds.append("field_value")
    live = runtime_query(query)
    if live.direct:
        kinds.append("field_value")
    frame = decompose_question(query)
    attrs = list(frame.required_atoms)
    # Explicit field names are kept separately from generic concept aliases.
    attrs.extend(re.findall(r"`([^`\n]+)`", query))
    attrs.extend(re.findall(r"(?:字段|field)\s+([A-Za-z_][A-Za-z0-9_.]*)", query, re.I))
    live_context = bool(re.search(r"项目|任务|负责人|上线|联系人|我的|逾期|截止|到期", query))
    attrs.extend(sorted(live.fields) if live.direct or live_context else ())
    attrs = list(dict.fromkeys(attrs))[:16]
    queries = [Subquery(query=question, purpose="original")]
    if text != question:
        queries.append(Subquery(query=query, purpose="resolved"))
    if "comparison" in intents and len(entities) > 1:
        for entity in entities:
            branch_query = entity_query(query, entity, entities)
            queries.append(Subquery(query=branch_query, entity=entity, purpose="comparison"))
    else:
        from backend.retrieval_policy import retrieval_question
        expanded = retrieval_question(query)
        # Dictionary/schema expansion is only valid for definitions, not values/reasons.
        if "field_definition" in kinds:
            expanded += " 字段定义 数据字典 schema"
        if expanded != query:
            queries.append(Subquery(query=expanded[:8000], purpose="expanded"))
        if "condition" in intents:
            queries.append(Subquery(query=query + " 适用条件 排除 例外 exceptions restrictions", purpose="expanded"))
    broad = "enumeration" in intents or "comparison" in intents
    complex_query = broad or len(intents) > 2 or len(attrs) > 2
    temporal = temporal_selection(query)
    clarification = ""
    if "comparison" in intents and len(entities) < 2:
        clarification = "请明确需要比较的两个对象及比较属性。"
    if temporal.mode in {"historical", "as_of", "range"}:
        # Upload timestamps are NOT business-effective dates. No such authority exists yet.
        clarification = "请指定文档版本号。当前资料未维护可核验的业务生效日期，无法按历史日期确定生效版本。"
    if len(temporal.versions) > 1:
        clarification = "请先指定一个文档版本；当前不合并多个版本的条款来回答。"
    budget = RetrievalBudget(recall=60 if broad else 40 if complex_query else 30,
        rerank=96 if broad else 48 if complex_query else 32,
        units=64 if broad else 16 if complex_query else 8,
        structural_units=64 if "enumeration" in intents else 12,
        context_tokens=max(1, min(context_budget, 3600 if broad else 2400 if complex_query else 1200)),
        repair_rounds=2 if complex_query else 1)
    requirements = [f"{entity}:{attr}" for entity in (entities or ("*",)) for attr in (attrs or ("fact",))]
    if "reason" in intents:
        requirements.append("causal_evidence")
    if "enumeration" in intents:
        requirements.append("bounded_complete_scope")
    from backend.config import get_settings
    from backend.task_planner import attach_tasks
    settings = get_settings()
    return attach_tasks(RetrievalPlan(original_query=question, resolved_query=text, intents=tuple(intents),
        query_kinds=tuple(dict.fromkeys(kinds or ["explanation"])), entities=entities,
        attributes=tuple(attrs), scope_terms=tuple(dict.fromkeys((*frame.scope_atoms,
            *re.findall(r"[A-Za-z0-9_./-]+\.(?:md|pdf|docx|json|csv|txt)", query, re.I)))), temporal=temporal,
        conditions=condition_logic(query), completeness_required="enumeration" in intents,
        route="structured" if live.direct else "identifier_hybrid" if codes else "hybrid",
        structured_fields=tuple(sorted(live.fields)) if live.direct else (),
        subqueries=tuple(queries), evidence_requirements=tuple(requirements), budget=budget,
        clarification=clarification,
        execution_limits=ExecutionLimits(max_context_tokens=budget.context_tokens,
            max_total_tasks=settings.retrieval_max_total_tasks, max_parallel_tasks=settings.retrieval_max_parallel_tasks,
            max_retrieval_calls=settings.retrieval_max_calls, max_read_calls=settings.retrieval_max_reads,
            max_scan_pages=settings.retrieval_max_scan_pages, deadline_seconds=settings.retrieval_deadline_seconds,
            max_rerank_candidates=min(settings.retrieval_max_total_rerank, budget.rerank * 3))))


class PlanProposal(PlanModel):
    """An LLM can suggest only literal entities/fields and bounded recall wording."""
    entities: tuple[str, ...] = Field(default=(), max_length=4)
    attributes: tuple[str, ...] = Field(default=(), max_length=8)
    queries: tuple[str, ...] = Field(default=(), max_length=2)


async def understand_query(question: str, *, context_budget: int = 1800, messages=(), state=None, project_id=None,
        semantic_variant="with_hints", allow_fallback=True, strategy="rules_first") -> RetrievalPlan:
    from backend.retrieval_execution import (
        ExecutionBudget,
        current_budget,
        current_plan,
        planning_scope,
    )
    if current_plan() is not None:
        return current_plan()
    context = _query_context.get()
    from backend.planning_context import request_limits
    from backend.query_planner import plan_retrieval
    from backend.query_understanding import understand
    budget = current_budget() or ExecutionBudget(request_limits(context_budget))
    with planning_scope(budget):
        value = await understand(context[0] if context else question, messages=messages, state=state, project_id=project_id,
            resolved_hint=context[1] if context and context[1] != context[0] else None,
            semantic_variant=semantic_variant, allow_fallback=allow_fallback, strategy=strategy)
        return await plan_retrieval(value, budget, context_budget=context_budget)


def attribute_aliases(attribute: str) -> tuple[str, ...]:
    return next((c.aliases for c in CONCEPTS if c.key == attribute), (attribute,))
