"""One compiler boundary for rule plans, model suggestions and incremental plans."""
from backend.planning_models import PlanValidation
from backend.structured_capabilities import capability_operation, get_capability


def ordered_tasks(tasks):
    pending = {t.task_id: t for t in tasks}
    if len(pending) != len(tasks):
        raise ValueError("duplicate_task_id")
    done, output = set(), []
    while pending:
        ready = [t for t in pending.values() if set(t.depends_on) <= done]
        if not ready:
            raise ValueError("cycle_or_missing_dependency")
        for task in ready:
            done.add(task.task_id)
            output.append(task)
            del pending[task.task_id]
    return tuple(output)


def validate_plan(plan, *, requirements=None, baseline=None, budget=None):
    errors = []
    reqs = {r.requirement_id: r for r in plan.requirements}
    tasks = {t.task_id: t for t in plan.tasks}
    if len(reqs) != len(plan.requirements):
        errors.append("duplicate_requirement_id")
    if requirements is not None and tuple(plan.requirements) != tuple(requirements):
        errors.append("requirements_changed")
    try:
        ordered_tasks(plan.tasks)
    except ValueError as exc:
        errors.append(str(exc))
    covered = set()
    for task in plan.tasks:
        covered.update(task.requirement_ids)
        if not task.requirement_ids or not set(task.requirement_ids) <= reqs.keys():
            errors.append("invalid_requirement_reference:" + task.task_id)
        for key in task.requirement_ids:
            req = reqs.get(key)
            if req and (req.entity != task.entity.value or req.temporal_scope != task.temporal_scope or req.target_id != task.target_id):
                errors.append("requirement_binding_changed:" + task.task_id)
        if task.status != "READY" and not task.message:
            errors.append("unavailable_without_reason:" + task.task_id)
        if task.execution_path == "STRUCTURED_READ":
            for key in task.capability_ids:
                cap = get_capability(key)
                if not cap or cap.attribute not in task.attributes or not cap.supports(capability_operation(task, cap), task.temporal_scope):
                    errors.append("unsupported_capability:" + task.task_id)
                elif cap.entity_type != task.entity.entity_type and not (
                        cap.attribute == "tasks" and cap.entity_type == "task" and task.entity.entity_type == "project"):
                    errors.append("capability_entity_mismatch:" + task.task_id)
            if task.strategy not in {None, "AUTHORIZED_STRUCTURED_READ"}:
                errors.append("structured_strategy_mismatch:" + task.task_id)
        elif task.strategy == "AUTHORIZED_STRUCTURED_READ":
            errors.append("document_cannot_read_business:" + task.task_id)
        if task.strategy == "BOUNDED_ENUMERATION" and not task.require_exhaustive:
            errors.append("unrequested_enumeration:" + task.task_id)
        if task.temporal_scope.mode == "source_version" and task.strategy not in {None, "DOCUMENT_BM25", "BOUNDED_ENUMERATION"}:
            errors.append("historical_vector_not_supported:" + task.task_id)
        if len(task.query_variants) > (task.allocation.max_query_variants if task.allocation else 2):
            errors.append("variant_budget_exceeded:" + task.task_id)
        if task.allocation and (task.allocation.recall > plan.budget.recall or task.allocation.rerank > plan.budget.rerank):
            errors.append("task_budget_exceeded:" + task.task_id)
        for binding in task.input_bindings:
            if binding.from_task_id not in task.depends_on:
                errors.append("input_without_dependency:" + task.task_id)
        for key in task.depends_on:
            parent = tasks.get(key)
            if parent and (parent.entity.value != task.entity.value or parent.temporal_scope.model_dump(exclude={"literal"}) != task.temporal_scope.model_dump(exclude={"literal"})):
                errors.append("dependency_scope_mismatch:" + task.task_id)
            if parent and task.execution_path == "STRUCTURED_READ" and parent.execution_path == "DOCUMENT_HYBRID":
                errors.append("unsupported_cross_phase_dependency:" + task.task_id)
    if reqs.keys() - covered and not plan.clarification and not plan.failure_message:
        errors.append("requirements_without_task")
    if baseline is not None:
        from backend.query_preliminary import protected_terms
        from backend.retrieval_policy import query_identifiers
        if plan.original_query != baseline.original_query or plan.understanding != baseline.understanding or plan.execution_limits != baseline.execution_limits:
            errors.append("authority_or_understanding_changed")
        if baseline.planning_context and (not plan.planning_context or any(
                getattr(plan.planning_context, key) != getattr(baseline.planning_context, key)
                for key in ("request_id", "scope_ref", "version_policy_ref", "capability_snapshot"))):
            errors.append("planning_authority_reference_changed")
        originals = {t.task_id: t for t in baseline.tasks}
        fixed = ("entity", "attributes", "operation", "data_nature", "execution_path", "capability_ids", "requirement_ids", "temporal_scope", "require_exhaustive", "exact_entity_constraint")
        for task in plan.tasks:
            original = originals.get(task.task_id)
            if original and any(getattr(task, k) != getattr(original, k) for k in fixed):
                errors.append("task_semantics_changed:" + task.task_id)
            reference = original or next((t for t in baseline.tasks if set(task.requirement_ids) <= set(t.requirement_ids)), None)
            if reference:
                generated = "\n".join((task.query, *task.query_variants))
                if set(protected_terms(generated)) - set(protected_terms(reference.query)) or set(query_identifiers(generated)) - set(query_identifiers(reference.query)):
                    errors.append("invented_query_literal:" + task.task_id)
                if task.query != reference.query and not task.query.startswith(reference.query + "\n"):
                    errors.append("query_constraints_changed:" + task.task_id)
    if budget and plan.execution_limits.max_context_tokens > budget.limits.max_context_tokens:
        errors.append("context_ceiling_exceeded")
    return PlanValidation(valid=not errors, errors=tuple(dict.fromkeys(errors)))
