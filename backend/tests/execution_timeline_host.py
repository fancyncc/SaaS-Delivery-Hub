"""Isolated browser fixture: deliberately different role durations and one tool error."""
import asyncio

from fastapi import HTTPException

from backend import chat_tools
from backend.main import app  # noqa: F401
from backend.project_planning import agents

original_role = agents.invoke
original_tool = chat_tools.call_tool


async def invoke(role, source, mode):
    await asyncio.sleep(3 if role == "business" else .3)
    return await original_role(role, source, mode)


async def call_tool(session, user, name, arguments, schema):
    await asyncio.sleep(.3)
    if "触发故障" in arguments.get("query", ""):
        raise HTTPException(503, "测试工具暂时不可用")
    return await original_tool(session, user, name, arguments, schema)


agents.invoke = invoke
chat_tools.call_tool = call_tool
