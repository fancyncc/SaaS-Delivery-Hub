"""Coverage-driven, append-only plan revisions under the original request budget."""
from backend.plan_validation import validate_plan
from backend.planning_context import build_context
from backend.planning_models import CoverageGap, PlanPatch
from backend.retrieval_router import task_key


def coverage_gaps(plan, report):
    items = report.get("items", [])
    if not items:
        missing = set(report.get("missing", ()))
        items = [{"requirement_id": r.requirement_id, "status": "MISSING", "missing_reason": "missing_evidence"}
            for r in plan.requirements if f"{r.entity}:{r.attribute}" in missing]
    result = []
    refs = {r.requirement_id: r for r in plan.requirements}
    for item in items:
        if item["status"] in {"COVERED", "NOT_APPLICABLE"}:
            continue
        recoverable = item["status"] in {"MISSING", "PARTIAL", "CONFLICT", "UNKNOWN"} and any(
            t.status == "READY" and t.execution_path == "DOCUMENT_HYBRID" and item["requirement_id"] in t.requirement_ids for t in plan.tasks)
        req = refs[item["requirement_id"]]
        result.append(CoverageGap(gap_id="gap:" + item["requirement_id"], requirement_id=item["requirement_id"],
            status=item["status"], reason=item.get("missing_reason", "") or "missing_evidence", recoverable=recoverable,
            entity_ids=(req.entity,), expected_versions=req.temporal_scope.versions,
            observed_versions=tuple(dict.fromkeys(str(e["source_version"]) for e in report.get("evidence_records", ()) if e["evidence_id"] in item.get("evidence_ids", ()) and e.get("source_version") is not None)),
            priority="critical" if req.critical else "normal", suggested_strategy="targeted_attribute_query" if recoverable else "stop_without_scope_expansion"))
    return tuple(result)


def incremental_plan(plan, report, budget):
    from backend.query_plan import attribute_aliases
    gaps = coverage_gaps(plan, report)
    stop = ""
    if not gaps:
        stop = "requirements_satisfied"
    elif not budget or budget.seconds_remaining() <= 0 or any(not budget.remaining(key) for key in (
            "tasks", "supplement_rounds", "retrieval_calls", "read_calls", "rerank_candidates")):
        stop = "budget_exhausted"
    elif plan.understanding and plan.understanding.parse_completeness != "full":
        stop = "incomplete_understanding"
    elif not any(g.recoverable for g in gaps):
        stop = "no_recoverable_gap"
    added, seen = [], {task_key(t) for t in plan.tasks}
    reqs = {r.requirement_id: r for r in plan.requirements}
    for gap in (() if stop else gaps):
        if not gap.recoverable or gap.requirement_id not in reqs:
            continue
        req = reqs[gap.requirement_id]
        base = next(t for t in plan.tasks if t.execution_path == "DOCUMENT_HYBRID" and gap.requirement_id in t.requirement_ids)
        aliases = attribute_aliases(req.attribute)
        term = "原因 because due to" if req.evidence_type == "causal_evidence" else " ".join(aliases[:3] if plan.revision == 1 else aliases[3:] or aliases[:3])
        task = base.model_copy(update={"task_id": f"P{plan.revision+1}:{len(added)+1}",
            "query": base.query + "\n" + term, "query_variants": (), "depends_on": (), "input_bindings": (),
            "requirement_ids": (req.requirement_id,), "reason_code": "COVERAGE_GAP_REPAIR",
            "allocation": base.allocation.model_copy(update={"max_query_variants": 0}) if base.allocation else None})
        if task_key(task) in seen:
            continue
        seen.add(task_key(task))
        added.append(task)
        if len(added) >= min(2, budget.remaining("tasks")):
            break
    return PlanPatch(base_plan_id=plan.plan_id, base_revision=plan.revision,
        gap_ids=tuple(g.gap_id for g in gaps if g.recoverable), added_tasks=tuple(added),
        stop_reason=stop or ("" if added else "duplicate_or_no_progress"))


def apply_patch(plan, patch, budget):
    if patch.base_plan_id != plan.plan_id or patch.base_revision != plan.revision:
        raise ValueError("stale_plan_patch")
    if not patch.added_tasks:
        return plan
    if plan.planning_context and plan.planning_context.request_id != budget.request_id:
        raise ValueError("patch_request_mismatch")
    if len(patch.added_tasks) > budget.remaining("tasks") or not budget.remaining("supplement_rounds"):
        raise ValueError("patch_budget_exceeded")
    for task in patch.added_tasks:
        if not all("gap:" + key in patch.gap_ids for key in task.requirement_ids):
            raise ValueError("patch_without_coverage_gap")
        parents = [t for t in plan.tasks if set(task.requirement_ids) <= set(t.requirement_ids)]
        fixed = ("entity", "attributes", "operation", "execution_path", "data_nature", "temporal_scope", "capability_ids", "require_exhaustive", "strategy", "exact_entity_constraint", "include_shared_rules", "expand_rule_context")
        if task.execution_path != "DOCUMENT_HYBRID" or not any(
                all(getattr(t, key) == getattr(task, key) for key in fixed) and task.query.startswith(t.query + "\n") for t in parents):
            raise ValueError("patch_task_semantics_changed")
    candidate = plan.model_copy(update={"tasks": (*plan.tasks, *patch.added_tasks), "revision": plan.revision + 1, "status": "PARTIAL"})
    checked = validate_plan(candidate, requirements=plan.requirements, baseline=plan, budget=budget)
    if not checked.valid:
        raise ValueError("invalid_plan_patch:" + ",".join(checked.errors))
    budget.reserve("supplement_rounds")
    context = build_context(candidate, budget, revision=plan.revision + 1)
    if plan.planning_context:
        context = context.model_copy(update={"version_policy_ref": plan.planning_context.version_policy_ref})
    return candidate.model_copy(update={"validation": checked, "planning_context": context,
        "planning_trace": (*plan.planning_trace, {"stage": "incremental_planning", **patch.model_dump(mode="json")})})
