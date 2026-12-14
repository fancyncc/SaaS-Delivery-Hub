"""Build a request-local planning view; authorization is enforced by readers."""
import hashlib
import json

from backend.planning_models import BudgetSnapshot, PlanningContext
from backend.retrieval_contracts import ExecutionLimits
from backend.structured_capabilities import REGISTRY


def request_limits(context_tokens=1800):
    from backend.config import get_settings
    s = get_settings()
    return ExecutionLimits(max_total_tasks=s.retrieval_max_total_tasks,
        max_parallel_tasks=s.retrieval_max_parallel_tasks, max_retrieval_calls=s.retrieval_max_calls,
        max_read_calls=s.retrieval_max_reads, max_scan_pages=s.retrieval_max_scan_pages,
        max_rerank_candidates=s.retrieval_max_total_rerank,
        max_context_tokens=max(1, min(8000, context_tokens)), deadline_seconds=s.retrieval_deadline_seconds)


def build_context(plan, budget, *, revision=1):
    capabilities = tuple(sorted({key for task in plan.tasks for key in task.capability_ids}))
    fingerprint = hashlib.sha256(json.dumps([REGISTRY[key].model_dump() for key in capabilities], sort_keys=True).encode()).hexdigest()
    selection = hashlib.sha256(json.dumps([t.temporal_scope.model_dump() for t in plan.tasks], sort_keys=True).encode()).hexdigest()
    # These opaque references identify this request and requested version policy.
    # They are not grants or assertions about per-document readiness.
    return PlanningContext(request_id=budget.request_id, revision=revision,
        scope_ref="request:" + budget.request_id, version_policy_ref="selection:" + selection,
        capability_snapshot=fingerprint, capability_ids=capabilities,
        budget=BudgetSnapshot(remaining={key: budget.remaining(key) for key in budget.used},
            remaining_seconds=budget.seconds_remaining()))


def model_context(context):
    return {"capabilities": [{"id": key, "meaning": REGISTRY[key].semantic_definition} for key in context.capability_ids],
        "strategies": context.strategies, "policies": context.policies,
        "remaining": context.budget.model_dump()}
