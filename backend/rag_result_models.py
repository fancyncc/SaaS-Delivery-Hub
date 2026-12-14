"""Evidence-preserving post-retrieval contracts; bodies live only in evidence."""
from typing import Literal

from pydantic import Field

from backend.retrieval_contracts import Contract


class EvidenceSpan(Contract):
    span_id: str
    evidence_id: str
    start: int = Field(ge=0)
    end: int = Field(gt=0)
    content_hash: str
    source_version: str | None = None


class SupportQuote(Contract):
    evidence_id: str
    quote: str = Field(min_length=1, max_length=4000)


class SupportAssessment(Contract):
    requirement_id: str
    status: Literal["COVERED", "PARTIAL", "UNKNOWN", "MISSING"]
    supporting_evidence: tuple[SupportQuote, ...] = ()
    missing_information: tuple[str, ...] = ()
    context_complete: bool = False


class SemanticAssessments(Contract):
    assessments: tuple[SupportAssessment, ...] = Field(default=(), max_length=32)


class SpanSelection(Contract):
    selected_span_ids: tuple[str, ...] = Field(default=(), max_length=256)


class CompressionGap(Contract):
    evidence_id: str
    requirement_ids: tuple[str, ...] = ()
    reason: str


class CompressionResult(Contract):
    status: Literal["VALID", "PARTIAL", "BUDGET_EXCEEDED", "INVALID"]
    compression_method: Literal["RULE_ONLY", "RULE_AND_LLM"] = "RULE_ONLY"
    retained: dict[str, tuple[str, ...]] = Field(default_factory=dict)
    spans: tuple[EvidenceSpan, ...] = ()
    protected_span_ids: tuple[str, ...] = ()
    validation: dict[str, bool] = Field(default_factory=dict)
    token_usage: dict = Field(default_factory=dict)
    compression_gaps: tuple[CompressionGap, ...] = ()
    restorations: int = 0
    fallback_reason: str | None = None


class AllowedClaim(Contract):
    claim_id: str
    requirement_ids: tuple[str, ...]
    evidence_ids: tuple[str, ...]
    span_ids: tuple[str, ...] = ()
    claim: str


class AnswerDecision(Contract):
    decision: Literal["ANSWER", "PARTIAL_ANSWER", "CLARIFICATION_REQUIRED", "INSUFFICIENT_EVIDENCE", "CONFLICT"]
    allowed_claims: tuple[AllowedClaim, ...] = ()
    unresolved_requirements: tuple[dict, ...] = ()
    forbidden_claims: tuple[str, ...] = ()
    answer_constraints: dict = Field(default_factory=dict)
    stop_reason: str


class RagToolResult(Contract):
    rag_request_id: str
    status: Literal["COMPLETED", "FAILED"] = "COMPLETED"
    evidence: tuple[dict, ...] = ()
    citations: tuple[dict, ...] = ()
    coverage_result: dict = Field(default_factory=dict)
    final_coverage_result: dict = Field(default_factory=dict)
    compression_result: CompressionResult | None = None
    answer_decision: AnswerDecision
    execution_summary: dict = Field(default_factory=dict)
    trace_id: str
