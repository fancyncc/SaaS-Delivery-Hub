import pytest

from backend import intelligence
from backend.chat_planning import plan_query
from backend.config import get_settings
from backend.query_understanding_models import QueryTarget, SemanticUnderstanding


@pytest.mark.parametrize("question", [
    "这个平台有哪些功能，各自从哪里进入？",
    "这个平台的角色权限有哪些？",
    "这个系统怎么创建公司？",
])
async def test_explicit_platform_reference_does_not_require_clarification(monkeypatch, question):
    monkeypatch.setattr(get_settings(), "model_mode", "real")

    calls = []
    async def parse(*args, **kwargs):
        calls.append(True)
        return SemanticUnderstanding(resolved_query=question, intents=("fact",),
            targets=(QueryTarget(target_id="q", intents=("fact",), query=question, source_text=question),))

    monkeypatch.setattr(intelligence, "structured", parse)
    result = await plan_query(question, [])
    assert result.action == "keep"
    assert result.query == question
    assert not result.clarification
    assert len(calls) == 1 and result.retrieval_plan.understanding.status.value == "ready"


@pytest.mark.parametrize("question", ["它怎么办", "那个平台有哪些功能？", "这个平台的那个问题怎么办？"])
async def test_unresolved_references_still_use_clarification(monkeypatch, question):
    monkeypatch.setattr(get_settings(), "model_mode", "real")

    async def clarify(task, source, schema):
        assert source["original_query"] == question
        return SemanticUnderstanding(resolved_query=question, intents=("fact",),
            requires_clarification=True, clarification_question="请说明具体对象。")

    monkeypatch.setattr(intelligence, "structured", clarify)
    result = await plan_query(question, [])
    assert result.action == "clarify"
    assert result.clarification and result.retrieval_plan.understanding.trace.llm_calls == 0
