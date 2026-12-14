"""Typed task/evidence contracts. AccessScope is intentionally absent from model plans."""
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

ExecutionPath = Literal["STRUCTURED_READ", "DOCUMENT_HYBRID"]
CoverageStatus = Literal["COVERED", "PARTIAL", "MISSING", "CONFLICT", "OUTDATED", "UNKNOWN", "NOT_APPLICABLE"]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class EntityRef(Contract):
    value: str
    entity_type: Literal["project", "task", "policy", "document", "platform", "unknown"] = "unknown"
    binding: Literal["explicit", "resolved_reference", "authorized_scope", "unresolved"] = "explicit"
    canonical_id: str | None = None


class TaskTime(Contract):
    mode: Literal["current", "source_version", "effective_at", "event_range", "historical", "product_version"] = "current"
    versions: tuple[int, ...] = ()
    dates: tuple[str, ...] = ()
    literal: str = ""


class EvidenceRequirement(Contract):
    requirement_id: str
    target_id: str = ""
    entity: str = "*"
    attribute: str
    evidence_type: Literal["field_value", "recorded_reason", "causal_evidence", "definition", "policy_clause", "formula", "aggregate", "fact"]
    required: bool = True
    critical: bool = False
    require_exhaustive: bool = False
    temporal_scope: TaskTime = Field(default_factory=TaskTime)
    constraint_ids: tuple[str, ...] = ()
    derived_from: str = "query_target"
    acceptance_criteria: tuple[str, ...] = ("target_entity", "requested_attribute", "requested_version", "locatable_source")


class TaskBudget(Contract):
    top_k: int = Field(default=5, ge=1, le=20)
    recall: int = Field(default=30, ge=1, le=60)
    rerank: int = Field(default=32, ge=1, le=96)
    context_token_hint: int = Field(default=1200, ge=0, le=8000)
    max_query_variants: int = Field(default=0, ge=0, le=2)


class TaskInput(Contract):
    from_task_id: str
    field: Literal["evidence_ids"] = "evidence_ids"


class RetrievalTask(Contract):
    task_id: str
    target_id: str = ""
    original_query: str
    query: str
    entity: EntityRef
    attributes: tuple[str, ...]
    operation: Literal["read", "count", "list", "define", "explain", "rules", "calculate"] = "read"
    data_nature: Literal["business_record", "document_evidence"] = "document_evidence"
    execution_path: ExecutionPath | None = "DOCUMENT_HYBRID"
    status: Literal["READY", "NEEDS_CLARIFICATION", "CAPABILITY_UNAVAILABLE", "BUDGET_EXHAUSTED", "BLOCKED"] = "READY"
    capability_ids: tuple[str, ...] = ()
    requirement_ids: tuple[str, ...] = ()
    exact_entity_constraint: bool = False
    include_shared_rules: bool = False
    expand_rule_context: bool = False
    require_exhaustive: bool = False
    temporal_scope: TaskTime = Field(default_factory=TaskTime)
    depends_on: tuple[str, ...] = ()
    query_variants: tuple[str, ...] = ()
    strategy: Literal["AUTHORIZED_STRUCTURED_READ", "DOCUMENT_HYBRID", "DOCUMENT_BM25", "BOUNDED_ENUMERATION"] | None = None
    allocation: TaskBudget | None = None
    input_bindings: tuple[TaskInput, ...] = ()
    reason_code: str = "DOCUMENT_EVIDENCE"
    message: str = ""

    @model_validator(mode="after")
    def executable(self):
        if self.status == "READY" and self.execution_path is None:
            raise ValueError("ready tasks need an execution path")
        if self.status != "READY" and self.execution_path is not None:
            raise ValueError("unresolved tasks cannot execute")
        if self.execution_path == "STRUCTURED_READ" and not self.capability_ids:
            raise ValueError("structured reads need registered capabilities")
        if self.execution_path == "STRUCTURED_READ":
            from backend.structured_capabilities import get_capability
            if any(get_capability(key) is None for key in self.capability_ids):
                raise ValueError("unregistered structured capability")
        if self.exact_entity_constraint and not self.entity.value:
            raise ValueError("an exact constraint needs an entity")
        return self


class EvidenceLink(Contract):
    entity_id: str
    requirement_ids: tuple[str, ...] = ()
    relation_type: Literal["DIRECT", "SHARED"] = "DIRECT"
    applicability: Literal["VERIFIED", "UNVERIFIED", "REJECTED"] = "UNVERIFIED"
    basis_evidence_ids: tuple[str, ...] = ()
    basis_locator: dict[str, JsonValue] = Field(default_factory=dict)
    # Relationship to an entity is separate from its role in an answer package.
    support_role: Literal["primary", "necessary", "optional"] = "primary"


class EvidenceRecord(Contract):
    evidence_id: str
    source_type: Literal["structured", "document"]
    source_id: str
    content: str
    value: JsonValue = None
    unit: str | None = None
    product_versions: tuple[int, ...] = ()
    attributes: tuple[str, ...] = ()
    evidence_types: tuple[str, ...] = ()
    links: tuple[EvidenceLink, ...] = ()
    source_version: str | None = None
    record_version: str | None = None
    build_id: str | None = None
    observed_at: str | None = None
    effective_from: str | None = None
    effective_to: str | None = None
    citation_locator: dict[str, JsonValue] = Field(default_factory=dict)
    task_ids: tuple[str, ...] = ()
    authority_scope: tuple[str, ...] = ()
    fusion_score: float | None = None
    rerank_score: float | None = None

    @model_validator(mode="after")
    def no_synthetic_scores(self):
        if self.source_type == "structured" and (self.fusion_score is not None or self.rerank_score is not None):
            raise ValueError("structured records do not participate in document ranking")
        return self


class RequirementCoverage(Contract):
    requirement_id: str
    status: CoverageStatus
    evidence_ids: tuple[str, ...] = ()
    missing_reason: str = ""
    completeness_verified: bool = False
    supporting_span_ids: tuple[str, ...] = ()
    verification: str = "deterministic"


class EnumerationResult(Contract):
    scope_resolved: bool = False
    scope_ids: tuple[str, ...] = ()
    pages_scanned: int = 0
    items_found: int = 0
    expected_items: int | None = None
    has_more: bool | None = None
    scan_complete: bool = False
    answer_complete: bool = False
    completeness: Literal["complete", "partial", "unknown"] = "unknown"
    stop_reason: str = "scope_unknown"


class ExecutionLimits(Contract):
    max_postprocess_calls: int = Field(default=2, ge=0, le=3)
    max_planning_calls: int = Field(default=1, ge=0, le=1)
    max_total_tasks: int = Field(default=8, ge=1, le=32)
    max_parallel_tasks: int = Field(default=4, ge=1, le=8)
    max_supplement_rounds: int = Field(default=2, ge=0, le=2)
    max_retrieval_calls: int = Field(default=24, ge=1, le=96)
    max_read_calls: int = Field(default=128, ge=1, le=512)
    max_scan_pages: int = Field(default=32, ge=1, le=128)
    max_rerank_candidates: int = Field(default=192, ge=1, le=512)
    max_context_tokens: int = Field(default=1800, ge=1, le=8000)
    deadline_seconds: float = Field(default=45, gt=0, le=120)
