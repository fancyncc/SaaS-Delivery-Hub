"""Request-wide reservations and deadlines shared by initial tasks, repairs and tools."""
import asyncio
import time
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Lock
from uuid import uuid4

from backend.retrieval_contracts import ExecutionLimits


class BudgetExhausted(RuntimeError):
    pass


class ExecutionBudget:
    def __init__(self, limits=None):
        self.limits = limits or ExecutionLimits()
        self.started = time.monotonic()
        self.request_id = str(uuid4())
        self.used = {key: 0 for key in ("tasks", "retrieval_calls", "read_calls", "scan_pages", "rerank_candidates", "context_tokens", "supplement_rounds", "planning_calls", "postprocess_calls")}
        self.trace = []
        self.results = {}
        self.stop_reasons = set()
        self._keys = set()
        self._lock = Lock()
        self.semaphore = asyncio.Semaphore(self.limits.max_parallel_tasks)
        self.task_states = {}
        self.task_outputs = {}
        self.task_inputs = {}
        self.semantic_support = {}
        self.raw_evidence = {}

    def seconds_remaining(self):
        return max(0, self.limits.deadline_seconds - (time.monotonic() - self.started))

    def constrain(self, limits):
        """Narrow ceilings without resetting spent resources or the start time."""
        values = {key: min(value, getattr(limits, key)) for key, value in self.limits.model_dump().items()}
        self.limits = ExecutionLimits(**values)
        self.semaphore = asyncio.Semaphore(self.limits.max_parallel_tasks)

    def remaining(self, resource):
        return max(0, getattr(self.limits, "max_" + ("total_tasks" if resource == "tasks" else resource)) - self.used[resource])

    def reserve(self, resource, amount=1, *, key=None):
        with self._lock:
            if time.monotonic() - self.started >= self.limits.deadline_seconds:
                self.stop_reasons.add("deadline_exhausted")
                raise BudgetExhausted("deadline_exhausted")
            if key and (resource, key) in self._keys:
                return False
            if amount < 0 or self.remaining(resource) < amount:
                self.stop_reasons.add(resource + "_exhausted")
                raise BudgetExhausted(resource + "_exhausted")
            self.used[resource] += amount
            if key:
                self._keys.add((resource, key))
            return True

    async def bounded(self, call):
        remaining = self.limits.deadline_seconds - (time.monotonic() - self.started)
        if remaining <= 0:
            self.stop_reasons.add("deadline_exhausted")
            raise BudgetExhausted("deadline_exhausted")
        try:
            async with asyncio.timeout(remaining):
                return await call()
        except TimeoutError as exc:
            self.stop_reasons.add("deadline_exhausted")
            raise BudgetExhausted("deadline_exhausted") from exc

    def snapshot(self):
        return {"used": dict(self.used), "limits": self.limits.model_dump(),
            "stop_reasons": sorted(self.stop_reasons), "events": list(self.trace)}


_budget: ContextVar[ExecutionBudget | None] = ContextVar("retrieval_execution_budget", default=None)
_plan: ContextVar[object | None] = ContextVar("retrieval_root_plan", default=None)


def current_budget():
    return _budget.get()


def current_plan():
    return _plan.get()


@contextmanager
def planning_scope(budget):
    token = _budget.set(current_budget() or budget)
    try:
        yield current_budget()
    finally:
        _budget.reset(token)


class BudgetSession:
    """Count actual retrieval reads, retaining the caller's one authorized session."""
    def __init__(self, session):
        self.session = session.session if isinstance(session, BudgetSession) else session

    def __getattr__(self, name):
        return getattr(self.session, name)

    async def _read(self, method, *args, **kwargs):
        budget = current_budget()
        if budget:
            budget.reserve("read_calls")
        return await getattr(self.session, method)(*args, **kwargs)

    async def execute(self, *args, **kwargs):
        return await self._read("execute", *args, **kwargs)

    async def scalar(self, *args, **kwargs):
        return await self._read("scalar", *args, **kwargs)

    async def scalars(self, *args, **kwargs):
        return await self._read("scalars", *args, **kwargs)

    async def get(self, *args, **kwargs):
        return await self._read("get", *args, **kwargs)


@contextmanager
def execution_scope(plan=None, limits=None):
    if current_budget() is not None:
        token = _plan.set(plan or current_plan())
        try:
            yield current_budget()
        finally:
            _plan.reset(token)
        return
    value = getattr(plan, "_execution_budget", None) or ExecutionBudget(limits or (plan.execution_limits if plan else None))
    budget_token, plan_token = _budget.set(value), _plan.set(plan)
    try:
        yield value
    finally:
        _plan.reset(plan_token)
        _budget.reset(budget_token)
