"""Topological admission with data-only result bindings; no instruction passing."""
from backend.plan_validation import ordered_tasks


def scheduled_tasks(plan, path, budget):
    for task in ordered_tasks(plan.tasks):
        if task.execution_path != path:
            continue
        missing = [key for key in task.depends_on if not budget or budget.task_states.get(key) != "SUCCEEDED"]
        if missing:
            if budget:
                budget.task_states[task.task_id] = "BLOCKED"
                budget.trace.append({"stage": "dependency", "task_id": task.task_id, "status": "BLOCKED", "dependencies": missing})
            continue
        if budget:
            budget.task_inputs[task.task_id] = {binding.from_task_id: list(budget.task_outputs.get(binding.from_task_id, ()))
                for binding in task.input_bindings}
        yield task


def task_finished(task, rows, budget, *, failed=False):
    if not budget:
        return
    ids = tuple(dict.fromkeys([*budget.task_outputs.get(task.task_id, ()), *(row["id"] for row in rows if row.get("id"))]))
    budget.task_outputs[task.task_id] = ids
    budget.task_states[task.task_id] = "FAILED" if failed else "SUCCEEDED" if ids else "EMPTY"
    budget.trace.append({"stage": "dependency_result", "task_id": task.task_id,
        "status": budget.task_states[task.task_id], "evidence_ids": list(ids)})
