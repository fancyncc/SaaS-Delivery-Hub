"""Planner contracts. Model proposals contain references, never authority or SQL."""
from typing import Literal

from pydantic import Field

from backend.retrieval_contracts import Contract, RetrievalTask

Strategy = Literal["AUTHORIZED_STRUCTURED_READ", "DOCUMENT_HYBRID", "DOCUMENT_BM25", "BOUNDED_ENUMERATION"]


class BudgetSnapshot(Contract):
    remaining: dict[str, int] = Field(default_factory=dict)
    remaining_seconds: float = 0


class PlanningContext(Contract):
    request_id: str
    revision: int = 1
    scope_ref: str
    version_policy_ref: str
    capability_snapshot: str
    capability_ids: tuple[str, ...] = ()
    strategies: tuple[Strategy, ...] = ("DOCUMENT_HYBRID", "DOCUMENT_BM25", "BOUNDED_ENUMERATION")
    policies: tuple[str, ...] = ("no_fact_substitution", "preserve_requirements", "no_acl_from_model", "latest_from_postgresql")
    budget: BudgetSnapshot


class PlanValidation(Contract):
    valid: bool = True
    errors: tuple[str, ...] = ()


class TaskSuggestion(Contract):
    task_id: str
    strategy: Strategy
    terms: tuple[str, ...] = Field(default=(), max_length=4)
    depends_on: tuple[str, ...] = Field(default=(), max_length=8)
    priority: Literal["normal", "high"] = "normal"


class PlanningProposal(Contract):
    suggestions: tuple[TaskSuggestion, ...] = Field(default=(), max_length=16)


class CoverageGap(Contract):
    gap_id: str
    requirement_id: str
    status: str
    reason: str
    recoverable: bool = False
    entity_ids: tuple[str, ...] = ()
    expected_versions: tuple[int, ...] = ()
    observed_versions: tuple[str, ...] = ()
    priority: Literal["critical", "normal"] = "normal"
    suggested_strategy: str = ""


class PlanPatch(Contract):
    base_plan_id: str
    base_revision: int
    gap_ids: tuple[str, ...] = ()
    added_tasks: tuple[RetrievalTask, ...] = ()
    stop_reason: str = ""
