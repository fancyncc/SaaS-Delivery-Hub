"""Intent-specific coverage and answer decisions, independent of relevance scores."""
from __future__ import annotations

import re

from backend.evidence_coverage import assess_candidate, decompose_question
from backend.query_plan import IDENTIFIER, RetrievalPlan, attribute_aliases, entity_query
from backend.retrieval_policy import object_identifiers

CAUSAL = re.compile(r"因为|由于|原因(?:是|在于|[:：])|因此|导致|缘于|\b(?:because|due to|caused by|reason is|results? from)\b", re.I)


def entity_matches(entity: str, item: dict) -> bool:
    if not entity or entity == "*":
        return True
    if item.get("shared_rule"):
        return entity in item.get("shared_targets", [])
    if IDENTIFIER.fullmatch(entity):
        # Parent packages may have shed identity metadata; evaluate constituent text too.
        available = item.get("entity_ids") or object_identifiers(item)
        if available:
            return entity.casefold() in available
        return bool(re.search(r"(?<![\w-])" + re.escape(entity) + r"(?![\w-])",
            item.get("text", ""), re.I))
    return entity.casefold() in "\n".join(str(item.get(k, ""))
        for k in ("title", "heading", "text", "identity_context")).casefold()


def coverage(plan: RetrievalPlan, hits: list[dict], *, completeness: str = "unknown") -> dict:
    direct = [h for h in hits if h.get("evidence_role", "direct") == "direct"]
    frame = decompose_question(plan.original_query + "\n" + plan.resolved_query)
    matrix = {}
    for entity in plan.entities or ("*",):
        scoped = [h for h in direct if entity_matches(entity, h)]
        for attr in plan.attributes or ("fact",):
            ids = []
            for h in scoped:
                assessment = h.get("answerability") or assess_candidate(frame, h)
                body = (h.get("heading", "") + "\n" + h.get("text", "")).casefold()
                if (attr == "fact" or (attr == "version" and plan.temporal.versions and h.get("version") in plan.temporal.versions)
                        or attr in assessment.get("covered_atoms", ())
                        or any(re.search(r"(?<![a-z0-9_])" + re.escape(a.casefold()) + r"(?![a-z0-9_])", body)
                               for a in attribute_aliases(attr))):
                    ids.extend(h.get("source_chunk_ids", [h["id"]]))
            matrix[f"{entity}:{attr}"] = list(dict.fromkeys(ids))
        if "reason" in plan.intents:
            matrix[f"{entity}:causal_evidence"] = [h["id"] for h in scoped if CAUSAL.search(h.get("text", ""))]
    # Explicit requested exception/negative terms remain visible as obligations.
    if "condition" in plan.intents:
        for entity in plan.entities or ("*",):
            scoped = [h for h in direct if entity_matches(entity, h)]
            for label, pattern, requested in (
                ("exceptions", r"除非|例外|不适用|\b(?:unless|except|exception|not apply)\b", r"例外|除非|exceptions?|unless|except"),
                ("exclusions", r"不得|不能|禁止|不适用|不包括|排除|\b(?:must not|exclude|not apply)\b", r"不得|不能|排除|不适用|不包括|exclude|must not"),
            ):
                if re.search(requested, plan.original_query, re.I):
                    matrix[f"{entity}:{label}"] = [h["id"] for h in scoped if re.search(pattern, h.get("text", ""), re.I)]
    missing = [k for k, ids in matrix.items() if not ids]
    covered = [k for k, ids in matrix.items() if ids]
    from backend.evidence_validation import comparison_checks, coverage_items
    items, records = coverage_items(plan, hits, completeness=completeness)
    if items:
        refs = {r.requirement_id: r for r in plan.requirements}
        missing = list(dict.fromkeys(f"{refs[i.requirement_id].entity}:{refs[i.requirement_id].attribute}"
            for i in items if i.status not in {"COVERED", "NOT_APPLICABLE"}))
        covered = list(dict.fromkeys(f"{refs[i.requirement_id].entity}:{refs[i.requirement_id].attribute}"
            for i in items if i.status in {"COVERED", "NOT_APPLICABLE"}))
    return {"requirements": matrix, "missing": missing, "covered": covered,
        "items": [i.model_dump(mode="json") for i in items],
        "comparison_checks": comparison_checks(plan, hits),
        "evidence_records": [e.model_dump(mode="json") for e in records],
        "evidence_aliases": {alias: h["id"] for h in hits for alias in [*h.get("source_chunk_ids", ()), *h.get("duplicate_source_ids", ())] if alias != h["id"]},
        "complete": not missing and bool(hits) and (not plan.completeness_required or completeness == "complete_scope"
            or any(r.require_exhaustive for r in plan.requirements) and all(i.completeness_verified for i in items if any(r.requirement_id == i.requirement_id and r.require_exhaustive for r in plan.requirements))),
        "enumeration_scope": completeness,
        "condition_logic": plan.conditions.model_dump(mode="json"),
        "verification": "literal_evidence_coverage", "answer_correctness": "not_estimated"}


def answer_gate(plan: RetrievalPlan, hits: list[dict], report: dict, *, conflict=False) -> dict:
    result = _answer_gate(plan, hits, report, conflict=conflict)
    if plan.understanding:
        result["parse_completeness"] = plan.understanding.parse_completeness
        result["unresolved_items"] = [item.model_dump(mode="json") for item in plan.understanding.unresolved_items]
    if plan.understanding and plan.understanding.status.value == "degraded":
        result["understanding_status"] = "degraded"
        result["unconfirmed_query_needs"] = True
        if result["decision"] == "answer":
            result.update(decision="partial", message="查询理解已降级，仅提供已核验片段，不能确认已覆盖全部查询需求。",
                blocked_conclusions=["complete_query_understanding"])
    return result


def _answer_gate(plan: RetrievalPlan, hits: list[dict], report: dict, *, conflict=False) -> dict:
    if plan.failure_message:
        return {"decision": "unavailable", "message": plan.failure_message, "missing": report.get("missing", [])}
    if plan.clarification:
        return {"decision": "clarify", "message": plan.clarification, "missing": report.get("missing", [])}
    conflicting = [i for i in report.get("items", []) if i["status"] == "CONFLICT"]
    if conflicting and any(i["status"] in {"COVERED", "NOT_APPLICABLE"} for i in report.get("items", [])):
        return {"decision": "partial", "message": "部分字段存在未解决的来源冲突，仅回答其他已确认部分。",
            "missing": report["missing"], "blocked_conclusions": [i["requirement_id"] for i in conflicting]}
    if conflict or conflicting:
        return {"decision": "conflict", "message": "来源存在冲突，请核对后再确定结论。", "missing": report["missing"]}
    critical = {r.requirement_id for r in plan.requirements if r.critical}
    blocked = [item for item in report.get("items", []) if item["requirement_id"] in critical
        and item["status"] not in {"COVERED", "NOT_APPLICABLE"}]
    if blocked and any(r.attribute in {"restriction", "exception", "applicability"} and r.critical for r in plan.requirements):
        return {"decision": "partial" if report["covered"] else "insufficient",
            "message": "缺少关键适用条件、限制或例外，不能据此确定是否允许。",
            "missing": report["missing"], "blocked_conclusions": [i["requirement_id"] for i in blocked]}
    if re.search(r"哪个更|谁更|差多少|多多少|少多少|更便宜", plan.original_query) and any(not c["allow_numeric_order"] for c in report.get("comparison_checks", [])):
        return {"decision": "partial" if report["covered"] else "insufficient", "message": "单位或统计口径尚未确认，不能判断数值高低。",
            "missing": report["missing"], "blocked_conclusions": ["numeric_order"]}
    if any(r.critical and r.attribute == "applicability" for r in plan.requirements):
        return {"decision": "partial" if report["covered"] else "insufficient", "message": "可以说明已取得的规则，但尚无经验证的具体适用结论。",
            "missing": report["missing"], "blocked_conclusions": ["unverified_eligibility"]}
    causal = [key for key in report["requirements"] if key.endswith(":causal_evidence")]
    purely_reason = "reason" in plan.intents and not plan.attributes and len(plan.intents) <= 3
    if not hits or (purely_reason and any(key.endswith(":causal_evidence") for key in report["missing"])):
        return {"decision": "insufficient", "message": "当前授权资料缺少可核验的原因证据。" if causal else "当前授权资料不足以回答这个问题。",
            "missing": report["missing"]}
    if report["complete"]:
        return {"decision": "answer", "message": "仅依据已选原文回答，覆盖检查不代表答案正确率。", "missing": []}
    if not report["covered"]:
        return {"decision": "insufficient", "message": "没有找到目标实体及字段的对应证据。", "missing": report["missing"]}
    return {"decision": "partial", "message": "仅回答已有证据的部分，明确列出缺失项；不得推断原因或宣称枚举完整。",
        "missing": report["missing"]}


def mark_conflicts(plan, report, identifiers):
    refs = {r.requirement_id: r for r in plan.requirements}
    for item in report.get("items", []):
        if item["requirement_id"] in identifiers:
            item.update(status="CONFLICT", missing_reason="conflict_detected_before_context_selection")
    if identifiers:
        report["complete"] = False
        report["missing"] = list(dict.fromkeys(f"{refs[i['requirement_id']].entity}:{refs[i['requirement_id']].attribute}"
            for i in report["items"] if i["status"] not in {"COVERED", "NOT_APPLICABLE"}))
        report["covered"] = list(dict.fromkeys(f"{refs[i['requirement_id']].entity}:{refs[i['requirement_id']].attribute}"
            for i in report["items"] if i["status"] in {"COVERED", "NOT_APPLICABLE"}))
        from backend.semantic_coverage import aggregate
        aggregate(report, plan.requirements)


def repair_queries(plan: RetrievalPlan, report: dict) -> list[str]:
    queries = []
    for key in report["missing"][:2]:
        entity, _, attr = key.rpartition(":")
        term = "原因 because due to" if attr == "causal_evidence" else " ".join(attribute_aliases(attr)[:3])
        if plan.tasks and not any(t.execution_path == "DOCUMENT_HYBRID" and t.entity.value == entity
                and any(r.requirement_id in t.requirement_ids and r.attribute == attr for r in plan.requirements) for t in plan.tasks):
            continue
        queries.append(plan.original_query + "\n" + (entity if entity != "*" else "") + " " + term)
    return list(dict.fromkeys(queries))


async def rerank_comparison(question, candidates, plan, rerank):
    """Each object gets its own bounded candidate pool and reranking task."""
    if "comparison" not in plan.intents or len(plan.entities) < 2:
        return await rerank(question, candidates[:plan.budget.rerank])
    pools = []
    quota = max(1, plan.budget.rerank // len(plan.entities))
    for index, entity in enumerate(plan.entities, 1):
        subset = [h for h in candidates if entity_matches(entity, h)][:quota]
        query = entity_query(question, entity, plan.entities)
        ranked = await rerank(query, subset)
        pools.append([{**h, "query_branches": [index], "comparison_entity": entity} for h in ranked])
    result = {}
    for n in range(max(map(len, pools), default=0)):
        for pool in pools:
            if n < len(pool):
                h = pool[n]
                if h["id"] in result:
                    result[h["id"]]["query_branches"].extend(h["query_branches"])
                else:
                    result[h["id"]] = h
    return list(result.values())
