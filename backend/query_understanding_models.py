"""Semantic contracts carry user intent, never permissions or execution budgets."""
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

IntentType = Literal["fact", "comparison", "condition", "enumeration", "reason", "identifier", "priority", "exception", "definition", "calculation", "eligibility"]


class UnderstandingModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class SourceReference(UnderstandingModel):
    """Offsets use Python character indices in the governed, normalized source."""
    source_id: str = "current"
    quote: str = Field(min_length=1, max_length=8000)
    start: int | None = Field(default=None, ge=0)
    end: int | None = Field(default=None, ge=0)
    role: Literal["entity", "attribute", "relationship", "constraint", "completeness"]


class UnresolvedItem(UnderstandingModel):
    kind: Literal["entity", "attribute", "relationship", "constraint", "unparsed_text", "system_failure"]
    text: str = Field(min_length=1, max_length=4000)
    source_id: str = "current"
    target_ids: tuple[str, ...] = ()
    constraint_ids: tuple[str, ...] = ()


class ExactMention(UnderstandingModel):
    kind: Literal["identifier", "literal"]
    text: str
    start: int
    end: int


class EntityReference(UnderstandingModel):
    entity_id: str = Field(min_length=1, max_length=80)
    value: str = Field(min_length=1, max_length=200)
    entity_type: Literal["project", "task", "policy", "document", "platform", "unknown"] = "unknown"
    role: Literal["target", "background", "excluded", "unresolved"] = "target"
    source_id: str = "current"


class Constraint(UnderstandingModel):
    constraint_id: str = Field(min_length=1, max_length=80)
    kind: Literal["date", "version", "numeric", "unit", "negation", "exclusion", "condition", "scope", "time", "correction"]
    text: str = Field(min_length=1, max_length=2000)
    source_id: str = "current"
    logic: Literal["AND", "OR", "MIXED", "UNSPECIFIED"] = "UNSPECIFIED"


class QueryTarget(UnderstandingModel):
    target_id: str = Field(min_length=1, max_length=80)
    entity_ids: tuple[str, ...] = Field(default=(), max_length=4)
    attribute: str | None = Field(default=None, max_length=100)
    original_attribute: str = Field(default="", max_length=200)
    intents: tuple[IntentType, ...] = Field(min_length=1, max_length=11)
    constraint_ids: tuple[str, ...] = Field(default=(), max_length=32)
    require_exhaustive: bool = False
    query: str = Field(min_length=1, max_length=4000)
    source_text: str = Field(min_length=1, max_length=4000)
    grounding_refs: tuple[SourceReference, ...] = Field(default=(), max_length=24)
    query_kind: Literal["field_value", "field_definition", "calculation_rule", "reason", "explanation", "rules", "recorded_reason"] = "explanation"
    data_nature: Literal["business_record", "document_evidence", "unknown"] = "document_evidence"
    operation: Literal["read", "count", "list", "define", "explain", "rules", "calculate"] = "read"


class Ambiguity(UnderstandingModel):
    kind: Literal["entity", "attribute", "condition", "time", "relationship"]
    message: str = Field(min_length=1, max_length=500)
    critical: bool = True
    target_ids: tuple[str, ...] = ()


class PreliminaryResult(UnderstandingModel):
    original_query: str
    normalized_query: str
    protected_terms: tuple[str, ...] = ()
    candidate_intents: tuple[str, ...] = ()
    candidate_entities: tuple[EntityReference, ...] = ()
    candidate_attributes: tuple[str, ...] = ()
    constraint_hints: tuple[Constraint, ...] = ()
    context_candidates: tuple[EntityReference, ...] = ()
    risk_signals: tuple[str, ...] = ()
    exact_mentions: tuple[ExactMention, ...] = ()


class SemanticUnderstanding(UnderstandingModel):
    """Provider output; runtime/validation status is deliberately not model writable."""
    resolved_query: str = Field(min_length=1, max_length=8000)
    intents: tuple[IntentType, ...] = Field(min_length=1, max_length=11)
    entities: tuple[EntityReference, ...] = Field(default=(), max_length=16)
    targets: tuple[QueryTarget, ...] = Field(default=(), max_length=16)
    constraints: tuple[Constraint, ...] = Field(default=(), max_length=32)
    global_constraint_ids: tuple[str, ...] = Field(default=(), max_length=32)
    ambiguities: tuple[Ambiguity, ...] = Field(default=(), max_length=8)
    requires_clarification: bool = False
    clarification_question: str | None = Field(default=None, max_length=500)
    unresolved_items: tuple[UnresolvedItem, ...] = Field(default=(), max_length=16)


class UnderstandingStatus(StrEnum):
    READY = "ready"
    FALLBACK_READY = "fallback_ready"
    DEGRADED = "degraded"
    CLARIFICATION_REQUIRED = "clarification_required"
    FAILED = "failed"


class UnderstandingTrace(UnderstandingModel):
    preliminary_intents: tuple[str, ...] = ()
    final_intents: tuple[str, ...] = ()
    protected_terms: tuple[str, ...] = ()
    risk_signals: tuple[str, ...] = ()
    validation_status: Literal["VALID", "REPAIRABLE", "AMBIGUOUS", "INVALID"] = "INVALID"
    validation_errors: tuple[str, ...] = ()
    repairs: tuple[str, ...] = ()
    execution_status: UnderstandingStatus = UnderstandingStatus.FAILED
    llm_called: bool = False
    llm_calls: int = 0
    fallback_used: bool = False
    fallback_reason: str | None = None
    latency_ms: float = 0
    usage: dict[str, int] | None = None
    verification: str = "schema_and_text_grounding_only"
    schema_version: int = 2
    prompt_version: str = "understanding-2"
    rule_version: str = "understanding-rules-2"
    model_id: str | None = None
    parse_mode: str = ""
    template_ids: tuple[str, ...] = ()
    matched_spans: tuple[SourceReference, ...] = ()
    residual_spans: tuple[SourceReference, ...] = ()
    strategy: Literal["rules_first", "model_first"] = "model_first"
    rules_attempted: bool = False
    rule_status: str | None = None
    rule_errors: tuple[str, ...] = ()
    llm_trigger_reason: str | None = None


class QueryUnderstanding(SemanticUnderstanding):
    schema_version: int = 2
    original_query: str
    normalized_query: str
    protected_terms: tuple[str, ...] = ()
    status: UnderstandingStatus
    trace: UnderstandingTrace
    parse_completeness: Literal["full", "partial", "none"] = "full"
    failure_message: str | None = None
