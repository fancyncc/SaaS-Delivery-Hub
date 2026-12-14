"""Execute admitted tasks through existing authorized readers; no SQL text route."""
import hashlib
import json

import httpx
from fastapi import HTTPException

from backend.retrieval_contracts import EvidenceLink, EvidenceRecord
from backend.retrieval_execution import BudgetExhausted, current_budget
from backend.structured_capabilities import capability_operation, get_capability


def task_key(task):
    return hashlib.sha256(json.dumps({"entity": task.entity.model_dump(), "attributes": task.attributes,
        "requirements": task.requirement_ids, "exact_entity_constraint": task.exact_entity_constraint,
        "operation": task.operation, "time": task.temporal_scope.model_dump(), "query": task.query,
        "capabilities": task.capability_ids, "strategy": task.strategy,
        "variants": task.query_variants, "dependencies": task.depends_on},
        sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def admit_task(task, budget=None):
    budget = budget or current_budget()
    if task.status != "READY":
        if budget:
            budget.trace.append({"stage": "task", "task_id": task.task_id, "status": task.status, "reason": task.reason_code})
        return False
    if budget:
        try:
            return budget.reserve("tasks", key=task_key(task))
        except BudgetExhausted as exc:
            budget.trace.append({"stage": "task", "task_id": task.task_id, "status": "BUDGET_EXHAUSTED", "reason": str(exc)})
            return False
    return True


def structured_records(source, task):
    """One typed evidence record per actual record/field, including registered NULLs."""
    snapshot = json.loads(source["text"])
    output = []
    for cap_id in task.capability_ids:
        cap = get_capability(cap_id)
        if not cap:
            continue
        attr = cap.attribute
        operation = capability_operation(task, cap)
        values = []
        if attr == "project_count":
            value = snapshot.get("matched_projects") if task.operation == "count" else {
                "count": snapshot.get("matched_projects"), "items": snapshot.get("projects", []), "truncated": snapshot.get("truncated", True)}
            values = [("authorized_projects", value, {})]
        elif attr == "identity":
            values = [("current_user", {k: snapshot.get(k) for k in ("my_name", "workspace", "company_role")}, {})]
        elif attr == "tasks":
            tasks = snapshot.get("tasks", {})
            values = [("authorized_tasks", tasks.get("count") if task.operation == "count" else tasks, {})] if "count" in tasks else []
        elif attr == "blocking_reason":
            values = [(row["id"], row.get("blocking_reason"), {"record_version": str(row["version"])})
                for row in snapshot.get("tasks", {}).get("items", [])]
        elif cap.entity_type == "task" and attr in {"status", "owner", "deadline"}:
            key = {"status": "status", "owner": "assignee", "deadline": "due_date"}[attr]
            values = [(row["id"], row.get(key), {"record_version": str(row["version"])})
                for row in snapshot.get("tasks", {}).get("items", [])]
        else:
            for row in snapshot.get("projects", []):
                key = "project_status" if attr == "status" else "pending_approvals" if attr == "approvals" else attr
                if key in row:
                    values.append((row.get("project", "authorized_project"), row[key], {}))
                elif attr in row.get("brief", {}):
                    values.append((row.get("project", "authorized_project"), row["brief"][attr], {}))
        for locator, value, extra in values:
            if task.entity.value != "*" and cap.entity_type == "project":
                from backend.chat_runtime_query import project_codes
                if project_codes(task.entity.value) and not project_codes(task.entity.value) & project_codes(locator):
                    continue
            identifier = source["id"] + ":" + hashlib.sha256(f"{locator}:{attr}".encode()).hexdigest()[:12]
            output.append(EvidenceRecord(evidence_id=identifier, source_type="structured", source_id=source["id"],
                content=json.dumps(value, ensure_ascii=False), value=value, attributes=(attr,),
                evidence_types=("recorded_reason" if attr == "blocking_reason" else "aggregate" if operation == "count" else "field_value",),
                links=(EvidenceLink(entity_id=task.entity.value, requirement_ids=task.requirement_ids,
                    applicability="VERIFIED", basis_locator={"reader_id": cap.reader_id, "field": attr, "record": locator}),),
                observed_at=snapshot.get("observed_at"), citation_locator={"record": locator, "field": attr},
                task_ids=(task.task_id,), authority_scope=(cap_id,), **extra))
            if attr in {"tasks", "project_count"} and task.operation == "count" and any(word in task.query for word in ("列出", "明细", "详情", "列表")):
                collection = snapshot.get("tasks", {}) if attr == "tasks" else {
                    "count": snapshot.get("matched_projects"), "items": snapshot.get("projects", []), "truncated": snapshot.get("truncated", True)}
                output.append(output[-1].model_copy(update={"evidence_id": identifier + ":items", "value": collection,
                    "attributes": ("task_items" if attr == "tasks" else "project_items",), "evidence_types": ("field_value",)}))
    return output


async def execute_structured(session, user, project_id, plan):
    from backend.chat_runtime import runtime_evidence
    from backend.chat_runtime_query import RuntimeQuery
    from backend.retrieval_scheduler import scheduled_tasks, task_finished

    budget = current_budget()
    if plan.failure_message or not plan.validation.valid:
        return []
    sources = []
    if budget:
        for task in plan.tasks:
            if task.status != "READY":
                budget.trace.append({"stage": "task_execution", "task_id": task.task_id,
                    "status": task.status, "execution_path": None, "reason": task.reason_code})
    for task in scheduled_tasks(plan, "STRUCTURED_READ", budget):
        if task.execution_path != "STRUCTURED_READ":
            if task.status != "READY" and budget:
                budget.trace.append({"stage": "task_execution", "task_id": task.task_id, "status": task.status,
                    "execution_path": None, "reason": task.reason_code})
            continue
        key = task_key(task)
        if budget and key in budget.results:
            sources.extend(budget.results[key])
            task_finished(task, budget.results[key], budget)
            budget.trace.append({"stage": "task_execution", "task_id": task.task_id, "status": "REUSED", "execution_path": "STRUCTURED_READ"})
            continue
        if not admit_task(task, budget):
            continue
        caps = [get_capability(key) for key in task.capability_ids]
        if any(cap is None or cap.reader_id != "authorized_runtime" or not cap.supports(capability_operation(task, cap), task.temporal_scope) for cap in caps):
            continue
        fields = frozenset(field for cap in caps if cap for field in cap.runtime_fields)
        request = RuntimeQuery(fields=fields, direct=not any(t.execution_path == "DOCUMENT_HYBRID" for t in plan.tasks))
        event = {"stage": "task_execution", "task_id": task.task_id, "execution_path": "STRUCTURED_READ",
            "capability_ids": list(task.capability_ids)}
        try:
            from backend.retrieval_execution import BudgetSession
            async def call(task=task, request=request):
                from backend.query_plan import entity_query
                doc_entities = tuple(t.entity.value for t in plan.tasks if t.execution_path == "DOCUMENT_HYBRID" and t.entity.value != "*")
                scope_query = entity_query(plan.resolved_query, "", doc_entities)
                return await runtime_evidence(BudgetSession(session), user, task.query, project_id,
                    request=request, scope_query=task.query if task.entity.value != "*" else scope_query,
                    task_entities=(task.entity.value,) if task.entity.entity_type == "task" and task.entity.value != "*" else ())
            # SQLAlchemy sessions cannot execute SQL concurrently. Keep SQL reads
            # serial here; the shared semaphore also bounds independent adapters.
            if budget:
                async with budget.semaphore:
                    found = await budget.bounded(call)
            else:
                found = await call()
            for source in found:
                snapshot = json.loads(source["text"])
                ambiguous_project = task.entity.entity_type == "project" and task.entity.value == "*" and project_id is None and snapshot.get("matched_projects", 0) > 1
                ambiguous_task = task.operation in {"read", "explain"} and task.entity.entity_type == "task" and snapshot.get("tasks", {}).get("count", 0) > 1
                if (ambiguous_project or ambiguous_task) and not any(word in task.query for word in ("所有", "哪些", "各个", "列表", "我的项目", "我的任务", "逾期任务")) and task.operation != "count":
                    event.update(status="NEEDS_CLARIFICATION", message="匹配了多个对象，请指定具体项目或任务。")
                    continue
                records = structured_records(source, task)
                source.update(task_ids=[task.task_id], structured_capability_ids=list(task.capability_ids),
                    evidence_records=[r.model_dump(mode="json") for r in records],
                    execution_path="STRUCTURED_READ")
                sources.append(source)
            if event.get("status") != "NEEDS_CLARIFICATION":
                event.update(status="READ", evidence_count=sum(len(s.get("evidence_records", [])) for s in found),
                    null_policy="report_unrecorded", fallback=False)
            if budget:
                budget.results[key] = [s for s in sources if task.task_id in s.get("task_ids", [])]
        except BudgetExhausted as exc:
            event.update(status="BUDGET_EXHAUSTED", reason=str(exc))
        except HTTPException as exc:
            if exc.status_code in {401, 403, 404}:
                raise
            event.update(status="UNAVAILABLE", reason="structured_reader_failed", fallback=False)
        except (httpx.HTTPError, OSError):
            event.update(status="UNAVAILABLE", reason="structured_reader_failed", fallback=False)
        task_finished(task, [s for s in sources if task.task_id in s.get("task_ids", [])], budget,
            failed=event.get("status") not in {"READ"})
        if budget:
            budget.trace.append(event)
        from backend.retrieval_trace import record_stage
        task_sources = [s for s in sources if task.task_id in s.get("task_ids", [])]
        record_stage("structured_read", outputs=task_sources, unit="evidence",
            status="completed" if event.get("status") == "READ" else "failed", parameters=event)
    return sources
