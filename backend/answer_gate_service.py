"""Final answerability, distinct from coverage rates and retrieval termination."""
import hashlib
from dataclasses import dataclass

from backend.rag_result_models import AllowedClaim, AnswerDecision

DECISIONS = {"answer": "ANSWER", "partial": "PARTIAL_ANSWER", "clarify": "CLARIFICATION_REQUIRED",
    "insufficient": "INSUFFICIENT_EVIDENCE", "unavailable": "INSUFFICIENT_EVIDENCE", "conflict": "CONFLICT"}


@dataclass(frozen=True)
class NecessaryConditionsRule:
    """Code-registered rule bound to a verified original policy, never model input."""
    rule_id: str
    entity: str
    policy_evidence_id: str
    policy_sha256: str
    expected_values: dict
    unwaivable: bool = True
    exception_free: bool = True


# No enterprise delivery rules have been registered in this project. Illustrative
# PDF rules must not silently become executable business authority.
REGISTERED_RULES: tuple[NecessaryConditionsRule, ...] = ()


def assess_answer(plan, rows, report, compression, stop_reason, legacy_gate, *, registered_rules=REGISTERED_RULES):
    from backend.rag_tool_result import final_evidence
    available = {r["id"]: r for r in final_evidence(rows, report)}
    reqs = {r.requirement_id: r for r in plan.requirements}
    decisions = report.get("items", [])
    items = {i["requirement_id"]: i for i in decisions}
    state = DECISIONS.get(legacy_gate["decision"], "INSUFFICIENT_EVIDENCE")
    if compression and (compression.status == "INVALID" or not compression.validation.get("within_budget", False) or any(not compression.validation.get(key, True) for key in ("original_spans_valid", "citations_valid", "dependencies_valid"))):
        state = "INSUFFICIENT_EVIDENCE"
        available = {}
    allowed, unresolved = [], []
    for req in plan.requirements:
        item = items.get(req.requirement_id, {"status": "MISSING", "missing_reason": "no_final_support"})
        ids = tuple(key for key in item.get("evidence_ids", ()) if key in available)
        if item["status"] in {"COVERED", "NOT_APPLICABLE"} and ids:
            spans = tuple(key for identifier in ids for key in available[identifier].get("retained_span_ids", ()))
            allowed.append(AllowedClaim(claim_id="claim:" + req.requirement_id, requirement_ids=(req.requirement_id,),
                evidence_ids=ids, span_ids=spans, claim=f"依据关联原文说明 {req.entity} 的{req.attribute}"))
        elif req.required:
            unresolved.append({"requirement_id": req.requirement_id, "status": item["status"], "reason": item.get("missing_reason", "")})
    # Optional registered ALL predicates can establish a negative core conclusion
    # without pretending every other requirement was retrieved or is false.
    for rule in registered_rules:
        policy = available.get(rule.policy_evidence_id)
        if not policy or hashlib.sha256(policy["text"].encode()).hexdigest() != rule.policy_sha256 or not rule.unwaivable or not rule.exception_free:
            continue
        if not any(e["evidence_id"] == rule.policy_evidence_id and any(link["entity_id"] == rule.entity and link["applicability"] == "VERIFIED" for link in e["links"]) for e in report.get("evidence_records", ())):
            continue
        if any(key not in reqs or reqs[key].entity != rule.entity for key in rule.expected_values):
            continue
        failed = []
        for key, expected in rule.expected_values.items():
            item = items.get(key, {})
            if item.get("status") != "COVERED":
                continue
            records = [e for e in report.get("evidence_records", ()) if e["evidence_id"] in available and e["evidence_id"] in item.get("evidence_ids", ()) and e["source_type"] == "structured"]
            if records and all(e["value"] is not None for e in records):
                if any(type(e["value"]) is not type(expected) or e["value"] != expected for e in records):
                    failed.append(key)
        if failed and not plan.completeness_required and not any(i["status"] == "CONFLICT" for i in decisions):
            ids = tuple(dict.fromkeys([rule.policy_evidence_id, *(identifier for key in failed for identifier in items[key]["evidence_ids"] if identifier in available)]))
            allowed.append(AllowedClaim(claim_id="rule:" + rule.rule_id, requirement_ids=tuple(failed), evidence_ids=ids,
                span_ids=tuple(k for identifier in ids for k in available[identifier].get("retained_span_ids", ())),
                claim="至少一项不可豁免的必要条件已确认不满足，因此不满足该规则的全部必要条件。"))
            state = "ANSWER"
    if state == "ANSWER" and unresolved and not any(c.claim_id.startswith("rule:") for c in allowed):
        state = "PARTIAL_ANSWER" if allowed else "INSUFFICIENT_EVIDENCE"
    forbidden = list(legacy_gate.get("blocked_conclusions", ()))
    exhaustive = not unresolved and bool(report.get("complete")) and (not compression or compression.status == "VALID")
    if not exhaustive:
        forbidden.extend(("unsupported_exhaustive_claim", "unsupported_unique_cause"))
    for c in allowed:
        if not set(c.evidence_ids) <= available.keys() or not set(c.requirement_ids) <= reqs.keys():
            raise ValueError("invalid_answer_claim_reference")
        if compression and not set(c.span_ids) <= {s.span_id for s in compression.spans}:
            raise ValueError("invalid_answer_span_reference")
    return AnswerDecision(decision=state, allowed_claims=tuple(allowed), unresolved_requirements=tuple(unresolved),
        forbidden_claims=tuple(dict.fromkeys(forbidden)), stop_reason=stop_reason,
        answer_constraints={"require_citations": True, "disclose_evidence_gaps": bool(unresolved),
            "allow_unsupported_inference": False, "allow_exhaustive_claim": exhaustive})
