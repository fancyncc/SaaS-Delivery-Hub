"""Requirement-specific support checks; entity association is never a ranking score."""
import re

from backend.evidence_coverage import assess_candidate, decompose_question
from backend.query_plan import IDENTIFIER, attribute_aliases
from backend.retrieval_contracts import EvidenceLink, EvidenceRecord, RequirementCoverage
from backend.retrieval_policy import object_identifiers

CAUSE = re.compile(r"因为|由于|原因(?:是|在于|[:：])|因此|导致|缘于|\b(?:because|due to|caused by|reason is|results? from)\b", re.I)
RULE_PATTERNS = {
    "applicability": r"适用|条件|前提|只有|仅当|\b(?:conditions?|applies?|only if)\b",
    "restriction": r"限制|不得|不能|禁止|不超过|至少|至多|\b(?:restriction|must not|at least|maximum)\b",
    "exception": r"例外|除外|除非|不适用|\b(?:exception|unless|except|not apply)\b",
}


def causal_support(query, text):
    if not CAUSE.search(text):
        return False
    topics = re.findall(r"退款|审批|延期|阻塞|限额|额度|上限|认证|迁移|重试|\b(?:approval|delay|blocked|limit|refund|retry)\b", query, re.I)
    return not topics or any(term.casefold() in text.casefold() for term in topics)


def direct_identity(entity, hit):
    if entity == "*":
        return True
    if entity.casefold() in {v.casefold() for v in hit.get("scope_entity_ids", [])}:
        return True
    ids = hit.get("entity_ids") or object_identifiers(hit)
    if IDENTIFIER.fullmatch(entity):
        return entity.casefold() in {v.casefold() for v in ids}
    # Names must identify a source/heading, rather than merely occur in prose.
    return any(entity.casefold() == str(hit.get(k, "")).strip().casefold() for k in ("title", "heading"))


def identity_type(entity, hit):
    if entity.casefold() in {v.casefold() for v in hit.get("scope_entity_ids", [])}:
        return "PROJECT"
    return hit.get("entity_type", "") if direct_identity(entity, hit) else ""


def shared_applicability(entity, hit, direct):
    """Only explicit universal type rules with known target type can be verified."""
    if not hit.get("shared_rule"):
        return "REJECTED", ()
    known = [h for h in direct if identity_type(entity, h)]
    types = {identity_type(entity, h).casefold() for h in known}
    declarations = hit.get("applicability_declarations", [])
    if not known or len(types) != 1 or not declarations:
        return "UNVERIFIED", ()
    wanted_type = next(iter(types))
    if any(d.get("entity_type", "").casefold() == wanted_type and d.get("unconditional") is True for d in declarations):
        return "VERIFIED", tuple(h["id"] for h in known)
    return "UNVERIFIED", ()


def document_records(plan, hits):
    output = []
    frame = decompose_question(plan.original_query + "\n" + plan.resolved_query)
    direct = [h for h in hits if not h.get("shared_rule")]
    for h in hits:
        if h.get("kind") in {"runtime", "scope", "tool_result", "retrieval_status"}:
            continue
        body = h.get("text", "")
        assessment = assess_candidate(frame, h)
        attrs = set(assessment["covered_atoms"])
        attrs.update(key for key, pattern in RULE_PATTERNS.items() if re.search(pattern, body, re.I))
        for req in plan.requirements:
            if any(alias.casefold() in body.casefold() for alias in attribute_aliases(req.attribute)):
                attrs.add(req.attribute)
        kinds = {"fact", "policy_clause"}
        if not h.get("shared_rule"):
            for req in plan.requirements:
                if any(re.search(re.escape(alias) + r'["\']?\s*(?:[:：=为是]\s*\S|\d)', body, re.I)
                        for alias in attribute_aliases(req.attribute)):
                    kinds.add("field_value")
        if causal_support(plan.original_query, body):
            kinds.add("causal_evidence")
            attrs.add("causal_evidence")
        if re.search(r"定义|含义|表示|是指|\b(?:definition|means|description)\b", body, re.I):
            kinds.add("definition")
        if re.search(r"[=×÷]|(?:公式|计算规则|计算方式)\s*[:：为]\s*\S.{3,}|\b(?:min\(|max\()", body, re.I) and not re.search(r"(?:公式|计算规则|计算方式)\s*[:：为]?\s*(?:未知|暂无|未提供|待确认)", body):
            kinds.add("formula")
        links = []
        for entity in dict.fromkeys(r.entity for r in plan.requirements):
            if h.get("shared_rule"):
                state, basis = shared_applicability(entity, h, direct)
                relation = "SHARED"
            else:
                state, basis = ("VERIFIED", (h["id"],)) if direct_identity(entity, h) else ("UNVERIFIED", ())
                relation = "DIRECT"
            links.append(EvidenceLink(entity_id=entity, relation_type=relation, applicability=state,
                requirement_ids=tuple(r.requirement_id for r in plan.requirements if r.entity == entity),
                basis_evidence_ids=basis, basis_locator=h.get("location", {}),
                support_role="necessary" if h.get("evidence_role") == "supporting" else "primary"))
        output.append(EvidenceRecord(evidence_id=h["id"], source_type="document",
            source_id=str(h.get("document_id", h.get("source_id", h["id"]))), content=body,
            attributes=tuple(sorted(attrs)), evidence_types=tuple(sorted(kinds)), links=tuple(links),
            product_versions=tuple(dict.fromkeys(int(v) for v in re.findall(r"(?:API|接口|协议|产品)[\s/]*(?:版本)?[Vv](\d+)",
                h.get("title", "") + "\n" + h.get("heading", "") + "\n" + body))),
            source_version=str(h["version"]) if h.get("version") is not None else None,
            build_id=h.get("build_id"), citation_locator={**h.get("location", {}), "heading": h.get("heading", "")},
            task_ids=tuple(h.get("retrieval_task_ids", [])), fusion_score=h.get("score"), rerank_score=h.get("rerank_score")))
    return output


def coverage_items(plan, hits, *, completeness="unknown", conflicts=()):
    records = document_records(plan, hits)
    for hit in hits:
        if hit.get("kind") == "runtime":
            if hit.get("evidence_records"):
                records.extend(EvidenceRecord.model_validate(r) for r in hit["evidence_records"])
            else:
                from backend.retrieval_router import structured_records
                records.extend(e for task in plan.tasks if task.execution_path == "STRUCTURED_READ"
                    for e in structured_records(hit, task))
    conflict_ids = {key for pair in conflicts for key in pair}
    output = []
    for req in plan.requirements:
        owners = [t for t in plan.tasks if req.requirement_id in t.requirement_ids]
        structured = any(t.execution_path == "STRUCTURED_READ" for t in owners)
        blocked = any(t.status != "READY" for t in owners)
        eligible, outdated, unknown = [], [], []
        for e in records:
            if structured != (e.source_type == "structured"):
                continue
            links = [link for link in e.links if link.entity_id == req.entity and link.applicability == "VERIFIED"]
            if not links or (req.attribute != "fact" and req.attribute not in e.attributes):
                continue
            if req.evidence_type not in e.evidence_types:
                continue
            labels = ("原因", "reason") if req.evidence_type in {"causal_evidence", "recorded_reason"} else attribute_aliases(req.attribute)
            if any(re.search(re.escape(label) + r'["\']?\s*[:：为是]?\s*(?:尚未|未记录|未提供|未知|待确认|暂无|未维护|未明确)', e.content, re.I) for label in labels):
                continue
            # Generic shared clauses cannot supply a recorded actual field value.
            if req.evidence_type == "field_value" and all(link.relation_type == "SHARED" for link in links):
                continue
            if req.temporal_scope.mode == "source_version" and e.source_version not in {str(v) for v in req.temporal_scope.versions}:
                (outdated if e.source_version is not None else unknown).append(e.evidence_id)
                continue
            if req.temporal_scope.mode == "product_version" and not set(req.temporal_scope.versions).intersection(e.product_versions):
                if e.product_versions:
                    outdated.append(e.evidence_id)
                else:
                    unknown.append(e.evidence_id)
                continue
            if req.evidence_type == "recorded_reason" and not e.value:
                continue
            eligible.append(e.evidence_id)
        status = "COVERED" if eligible else "OUTDATED" if outdated else "UNKNOWN" if unknown else "MISSING"
        exhaustive = completeness == "complete_scope"
        if structured:
            exhaustive = bool(eligible) and all(isinstance(e.value, dict) and e.value.get("truncated") is False
                and e.value.get("count") == len(e.value.get("items", [])) for e in records if e.evidence_id in eligible)
        reason = "" if eligible else "capability_unavailable" if blocked else "missing_version_metadata" if unknown else "no_verified_support"
        if conflict_ids.intersection(eligible):
            status, reason = "CONFLICT", "unresolved_source_conflict"
        elif req.evidence_type == "field_value" and req.entity != "*" and not structured and len(eligible) > 1:
            literals = []
            for e in records:
                if e.evidence_id not in eligible or re.search(r"默认|如果|仅当|除非|条件|\b(?:unless|only if)\b", e.content, re.I):
                    continue
                for alias in attribute_aliases(req.attribute):
                    match = re.search(re.escape(alias) + r'["\']?\s*[:：=为是]\s*(\d+(?:\.\d+)?)', e.content, re.I)
                    if match:
                        scope = e.citation_locator.get("path") or e.citation_locator.get("heading") or ""
                        literals.append((alias.casefold() + ":" + str(scope), match[1]))
                        break
            if any(len({value for key, value in literals if key == alias}) > 1 for alias, _ in literals):
                status, reason = "CONFLICT", "inconsistent_explicit_field_values"
        elif eligible and req.attribute == "applicability" and any(
                e.evidence_id in eligible and re.search(r"不适用|not apply", e.content, re.I) for e in records):
            status, reason = "NOT_APPLICABLE", "explicit_non_applicability"
        elif eligible and req.require_exhaustive and not exhaustive:
            status, reason = "PARTIAL", "enumeration_not_verified"
        output.append(RequirementCoverage(requirement_id=req.requirement_id, status=status,
            evidence_ids=tuple(eligible or outdated or unknown), missing_reason=reason,
            completeness_verified=bool(eligible and req.require_exhaustive and exhaustive)))
    return output, records


def comparison_checks(plan, hits):
    if "comparison" not in plan.intents or len(plan.entities) < 2:
        return []
    checks = []
    for attr in plan.attributes:
        if attr not in {"limit", "deadline", "employee_count", "project_count"}:
            continue
        values = {}
        for entity in plan.entities:
            for h in hits:
                if not direct_identity(entity, h):
                    continue
                for alias in attribute_aliases(attr):
                    pattern = re.escape(alias) + r'["\']?\s*(?:[:：=为是]\s*)?(\d+(?:\.\d+)?)\s*(分钟|小时|工作日|天|美元|人民币|元|%|人)?'
                    found = re.search(pattern, h.get("text", ""), re.I)
                    if found:
                        values[entity] = {"literal_value": found[1], "unit": found[2],
                            "basis": h.get("statistical_basis"), "evidence_id": h["id"]}
                        break
        units = {v["unit"] for v in values.values()}
        bases = {v["basis"] for v in values.values()}
        verified = len(values) == len(plan.entities) and None not in units and len(units) == 1 and None not in bases and len(bases) == 1
        checks.append({"attribute": attr, "values": values,
            "status": "VERIFIED" if verified else "INCOMPATIBLE_UNITS" if len(units - {None}) > 1 else "UNVERIFIED_BASIS_OR_UNIT",
            "allow_numeric_order": verified})
    return checks
