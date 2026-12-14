"""Compatibility chat decision backed by the unified semantic understanding call."""
from typing import Literal

from pydantic import BaseModel, Field

from backend.query_plan import RetrievalPlan, understand_query


class QueryPlan(BaseModel):
    action: Literal["keep", "rewrite", "clarify", "unavailable"]
    query: str = Field(max_length=8000)
    clarification: str = Field(max_length=500)
    retrieval_plan: RetrievalPlan | None = None
    failure_message: str = ""


async def plan_query(question, messages, state=None, project_id=None):
    from backend.knowledge_retrieval import needs_retrieval
    from backend.query_plan import build_plan
    # Greetings never enter enterprise semantic understanding.
    plan = (await understand_query(question, messages=messages, state=state, project_id=project_id)
        if needs_retrieval(question) else build_plan(question))
    if plan.failure_message:
        return QueryPlan(action="unavailable", query=plan.resolved_query, clarification="",
            failure_message=plan.failure_message, retrieval_plan=plan)
    if plan.clarification:
        return QueryPlan(action="clarify", query=plan.resolved_query, clarification=plan.clarification, retrieval_plan=plan)
    return QueryPlan(action="keep" if plan.resolved_query == question else "rewrite",
        query=plan.resolved_query, clarification="", retrieval_plan=plan)
