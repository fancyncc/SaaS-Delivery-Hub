"""Browser-only deterministic fixture for a project with missing information."""
import asyncio

from backend.main import app  # noqa: F401
from backend.project_planning import agents
from backend.project_planning.schemas import Question

original = agents.invoke


async def invoke(role, source, mode):
    await asyncio.sleep(.3)
    result = await original(role, source, mode)
    if role in {"business", "resources"} and role + "_detail" not in source["answers"]:
        result.questions = [Question(id=role + "_detail", role=role,
            text="谁负责审核业务流程？" if role == "business" else "项目人员每周可投入几天？",
            impact="影响计划责任分工和人员排期。")]
    return result


agents.invoke = invoke
