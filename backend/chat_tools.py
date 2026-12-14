"""Bounded native function calling; model chooses queries, server fixes scope."""
import json

import httpx
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from backend.chat_mcp import call_tool as call_tool
from backend.config import get_settings
from backend.context_budget import preflight
from backend.prompt_boundary import DATA_BOUNDARY


class QueryArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(min_length=1, max_length=4000)


async def tool_context(session, row, user, query, schema, progress=None):
    """Two rounds by default, four with official web; scope is always server-owned."""
    from backend.chat_progress import tracked_tool
    s = get_settings()
    from backend.query_plan import build_plan
    from backend.retrieval_execution import current_plan
    plan = current_plan() or build_plan(query)
    structured_only = bool(plan.tasks) and not any(t.execution_path == "DOCUMENT_HYBRID" for t in plan.tasks)
    if structured_only or s.model_api_style != "chat_completions" or s.model_mode != "real":
        result = await tracked_tool(session, user, "search_authorized_context", {"conversation_id": row.id, "query": query}, schema, progress)
        yield {"sources": result, "round": 1, "route": "runtime" if structured_only else "retrieval"}
        return
    local = s.llm_mode == "local"
    base = s.llm_local_base_url if local else s.model_base_url
    key = s.llm_local_api_key if local else s.model_api_key
    model = s.llm_local_model if local else s.model_name
    if not base or not model or (not local and not key):
        raise HTTPException(503, "工具规划模型尚未配置")
    tool = {"type": "function", "function": {"name": "search_authorized_context",
        "description": "查询本轮固定授权范围内的资料和实时状态。可用更具体的关键词补充一次检索。",
        "parameters": QueryArguments.model_json_schema()}}
    from backend.tool_registry import available
    optional = available()
    catalog = [tool] + [{"type": "function", "function": {"name": name,
        "description": spec.description, "parameters": spec.parameters.model_json_schema()}}
        for name, spec in optional.items() if row.project_id or spec.external]
    sources, supplemental, internal_calls = [], [], 0
    version = row.version
    messages = [{"role": "system", "content": "先调用检索工具。观察结果后，仅在缺少必要资料时再检索一次；资料足够则停止调用。"
        + DATA_BOUNDARY + "只读，不执行或声称执行业务动作。不要输出内部推理。"},
        {"role": "user", "content": query}]
    if optional:
        messages[0]["content"] += (" 可选业务工具只能检查当前绑定项目。官方工具仅用于明确要求最新官方信息或本轮产品资料不足的公开问题。"
            "搜索结果摘要不能作为事实引用，需读取正文；资料服务失败时说明核验未完成。公开产品目录："
            + json.dumps(s.official_products, ensure_ascii=False))
    async with httpx.AsyncClient(timeout=s.model_timeout) as client:
        for round_number in range(1, 5 if s.official_web_enabled else 3):
            payload = {"model": model, "stream": False, "messages": messages, "tools": catalog,
                "tool_choice": {"type": "function", "function": {"name": "search_authorized_context"}} if round_number == 1 else "auto",
                "max_tokens": min(1024, s.model_max_output_tokens)}
            reservation = preflight(payload)
            response = await client.post(base.rstrip("/") + "/chat/completions",
                headers={"Authorization": f"Bearer {key}"} if key else {}, json=payload)
            if response.status_code in {401, 403}:
                raise HTTPException(503, "生成模型认证失败，请检查 MODEL_API_KEY 和 MODEL_BASE_URL；本次回答未保存")
            response.raise_for_status()
            reservation.settle(response.json().get("usage"))
            message = response.json()["choices"][0]["message"]
            calls = message.get("tool_calls", [])
            if not calls:
                if round_number == 1:
                    # Some compatible gateways ignore tools/tool_choice. The
                    # mandatory read is server-owned; never parse model prose
                    # as a command, query, scope override, or authorization.
                    sources = await tracked_tool(session, user, "search_authorized_context",
                        {"conversation_id": row.id, "query": query}, schema, progress)
                    yield {"sources": sources, "round": 1, "tool": "search_authorized_context",
                           "planning_mode": "server_fallback"}
                return
            if len(calls) != 1:
                raise HTTPException(502, "模型工具调用超过本轮预算")
            call = calls[0]
            name = call["function"]["name"]
            if name != "search_authorized_context" and (name not in optional or round_number == 1):
                raise HTTPException(502, "模型请求了未授权工具")
            if name == "search_authorized_context":
                from backend.query_answer import reports
                # Query Plan owns the bounded evidence-repair loop. A native
                # planner must not restart it and multiply its round budget.
                if internal_calls and reports():
                    return
                if internal_calls >= 2:
                    raise HTTPException(502, "本轮内部检索额度已耗尽")
                internal_calls += 1
                args = QueryArguments.model_validate_json(call["function"]["arguments"])
                sources = await tracked_tool(session, user, name,
                    {"conversation_id": row.id, "query": (query + "\n" + args.query)[:8000]}, schema, progress)
                observation = sources
            else:
                args = optional[name].parameters.model_validate_json(call["function"]["arguments"])
                observation = await tracked_tool(session, user, name,
                    {"conversation_id": row.id, **args.model_dump(mode="json")}, schema, progress)
                supplemental.extend(observation.get("sources", []))
                if name == "check_project_brief" or observation.get("result", {}).get("status") == "unavailable":
                    supplemental.append({"id": f"tool-{name}-{round_number}", "title": optional[name].description,
                        "kind": "tool_result", "source": "授权只读工具", "text": json.dumps(observation["result"], ensure_ascii=False)})
            from backend.chat_mcp import authorized_conversation
            await authorized_conversation(session, row.id, user, version=version)
            yield {"sources": sources + supplemental, "round": round_number, "tool": name}
            if sources and sources[0].get("kind") == "scope":
                return
            messages.append({"role": "assistant", "content": None, "tool_calls": calls})
            messages.append({"role": "tool", "tool_call_id": call["id"], "content": json.dumps(observation, ensure_ascii=False)})
