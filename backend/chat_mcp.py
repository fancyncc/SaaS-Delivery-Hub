"""Authenticated, stateless MCP 2025-11-25 tools over Streamable HTTP.

The embedded agent shares the same dispatcher. Tenant/user identity is always
injected by the server, never accepted as a tool argument.
"""
import json
import logging
from typing import Literal
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from backend.agent_budget import BudgetExceeded
from backend.chat import evidence
from backend.chat_routes import customer, owned, require_unarchived
from backend.config import get_settings
from backend.db import get_session
from backend.rate_limit import enforce_rate_limit
from backend.resource_limits import work_budget
from backend.retrieval_execution import BudgetExhausted

router = APIRouter(prefix="/api/mcp", tags=["mcp"])


class SearchArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")
    conversation_id: UUID
    query: str = Field(min_length=1, max_length=8000)
    output_format: Literal["legacy", "rag"] = "legacy"


class RepositoryArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")
    conversation_id: UUID
    query: str = Field(min_length=1, max_length=4000)
    path: str | None = Field(default=None, max_length=500)
    line_start: int = Field(default=1, ge=1, le=1000000)


class MemoryArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")
    conversation_id: UUID
    query: str = Field(min_length=1, max_length=4000)
    include_saved: bool = True


SPECIAL_TOOLS = {"read_repository_source": RepositoryArguments, "recall_conversation_memory": MemoryArguments}


TOOLS = [{"name": "search_authorized_context", "description": "检索指定私有对话范围内的资料、平台说明和授权实时状态。只读。",
    "inputSchema": SearchArguments.model_json_schema(),
    "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}}]


async def authorized_conversation(session, identifier, user, *, version=None, permission="project.view"):
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from sqlalchemy import select

    from backend.access import accessible_project_or_404, require_project_permission
    from backend.models import AuthSession
    from backend.worker import actor_context
    if user.session_id != "worker":
        valid = await session.scalar(select(AuthSession.id).where(AuthSession.id == user.session_id,
            AuthSession.user_id == user.user_id, AuthSession.tenant_id == user.tenant_id,
            AuthSession.revoked_at.is_(None), AuthSession.expires_at > datetime.now(UTC)))
        if not valid:
            raise HTTPException(401, "登录会话已失效")
    principal = await actor_context(session, SimpleNamespace(actor_id=user.user_id, tenant_id=user.tenant_id))
    row = await owned(session, identifier, principal, hydrate_history=False)
    await session.refresh(row, attribute_names=["version", "archived", "project_id", "tool_state", "tool_state_version"])
    require_unarchived(row)
    if version is not None and row.version != version:
        raise HTTPException(409, "对话在工具调用期间已更新，本次结果未保存")
    if row.project_id:
        project = await accessible_project_or_404(session, row.project_id, principal)
        await require_project_permission(session, project, principal, permission)
    return row


async def call_tool(session, user, name, arguments, api_schema):
    from backend.agent_audit import audited_call
    from backend.tool_registry import available
    if name not in {TOOLS[0]["name"], *SPECIAL_TOOLS, *available()}:
        raise ValueError("unknown tool")
    if name == TOOLS[0]["name"] or name in SPECIAL_TOOLS:
        args = (SPECIAL_TOOLS[name] if name in SPECIAL_TOOLS else SearchArguments).model_validate(arguments)
        identifier, query = args.conversation_id, args.query
    else:
        identifier, query = UUID(str(arguments.get("conversation_id", ""))), name
    await authorized_conversation(session, identifier, user)
    from backend.retrieval_trace_store import traced_request
    async with traced_request(user, query, scope={"entrypoint": "mcp", "conversation_id": str(identifier)}) as recorder:
        async def execute():
            return await _call_tool(session, user, name, arguments, api_schema)
        result = await audited_call(user, name, arguments, execute)
        if recorder and isinstance(result, dict):
            recorder.manifest("retrieval_context", result.get("evidence", []), gate=result.get("answer_decision"))
            result["trace_id"] = recorder.trace_id
    return result


async def _call_tool(session, user, name, arguments, api_schema):
    if name in SPECIAL_TOOLS:
        args = SPECIAL_TOOLS[name].model_validate(arguments)
        row = await authorized_conversation(session, args.conversation_id, user)
        version = row.version
        from sqlalchemy import update

        from backend.chat_models import ChatConversation
        state = dict(row.tool_state)
        counts = dict(state.get("counts", {})) if state.get("turn") == str(version) else {}
        if counts.get(name, 0) >= 4:
            raise HTTPException(429, "本轮工具调用额度已耗尽，请缩小问题后在下一轮重试")
        counts[name] = counts.get(name, 0) + 1
        state.update(turn=str(version), counts=counts)
        changed = await session.execute(update(ChatConversation).where(ChatConversation.id == row.id,
            ChatConversation.version == version, ChatConversation.tool_state_version == row.tool_state_version)
            .values(tool_state=state, tool_state_version=row.tool_state_version + 1))
        if not changed.rowcount:
            raise HTTPException(409, "工具调用额度发生并发冲突")
        await session.commit()
        if name == "read_repository_source":
            import asyncio

            from backend.chat_repositories import read_repository
            result = {"sources": await asyncio.to_thread(read_repository, row, user, args.query, args.path, args.line_start)}
        else:
            from backend.chat_routes import memory
            from backend.chat_routing import recall_memory
            from backend.memory_items import effective_memory
            row = await owned(session, row.id, user, runtime_history=True)
            legacy = (await memory(user, session))["data"]["content"] if args.include_saved else ""
            memo = await effective_memory(session, user, row, legacy, question=args.query) if args.include_saved else ""
            result = await recall_memory(session, row, user, args.query, memo)
        await authorized_conversation(session, row.id, user, version=version)
        return result
    if name == TOOLS[0]["name"]:
        args = SearchArguments.model_validate(arguments)
        row = await authorized_conversation(session, args.conversation_id, user)
        version = row.version
        if args.output_format == "rag":
            from backend.answer_gate_service import assess_answer
            from backend.query_answer import (
                generation_gate,
                query_reports,
                reports,
                select_source_context,
            )
            from backend.query_evidence import answer_gate, coverage
            from backend.query_plan import understand_query
            from backend.rag_result_models import CompressionResult
            from backend.rag_tool_result import (
                build_result,
                merge_structured_coverage,
                retrieval_stop_reason,
            )
            from backend.retrieval_execution import execution_scope
            plan = await understand_query(args.query, messages=row.messages, project_id=row.project_id)
            with execution_scope(plan) as budget, query_reports():
                sources = await evidence(session, row, user, args.query, api_schema)
                sources = select_source_context(sources, budget)
                from backend.retrieval_versions import assert_evidence_current
                await assert_evidence_current(session, sources)
                observations = list(reports())
                gate = generation_gate(args.query, sources, observations, execution=budget)
                if "valid_evidence_ids" in gate:
                    sources = [h for h in sources if h["id"] in gate["valid_evidence_ids"]]
                final_report = gate.get("final_coverage_result") or coverage(plan, sources)
                prior = next((r for r in reversed(observations) if r.get("retrieval_coverage")), {})
                compression = CompressionResult.model_validate(prior["compression_result"]) if prior.get("compression_result") else None
                original_report = merge_structured_coverage(plan, prior.get("retrieval_coverage") or final_report, final_report)
                stop = prior.get("answer_decision", {}).get("stop_reason") or retrieval_stop_reason(plan, original_report, budget)
                decision = assess_answer(plan, sources, final_report, compression, stop, gate if gate.get("decision") else answer_gate(plan, sources, final_report))
                result = build_result(plan, sources, original_report, compression, decision, budget, final_coverage=final_report).model_dump(mode="json")
        else:
            result = await evidence(session, row, user, args.query, api_schema)
        await authorized_conversation(session, row.id, user, version=version)
        return result
    from backend.access import accessible_project_or_404, require_project_permission
    from backend.tool_registry import available, execute
    if name not in available():
        raise ValueError("unknown tool")
    arguments = dict(arguments)
    identifier = UUID(str(arguments.pop("conversation_id", "")))
    row = await authorized_conversation(session, identifier, user, permission=available()[name].permission)
    project = None
    if row.project_id:
        project = await accessible_project_or_404(session, row.project_id, user)
        await require_project_permission(session, project, user, available()[name].permission)
    elif not available()[name].external:
        raise HTTPException(403, "业务检查工具需要绑定项目的对话")
    # Per-turn MCP budget survives independent HTTP calls and reserves before network I/O.
    from sqlalchemy import select, update

    from backend.chat_models import ChatConversation
    locked = await session.scalar(select(ChatConversation).where(ChatConversation.id == row.id).with_for_update())
    version = locked.version
    available()[name].parameters.model_validate(arguments)
    state = dict(locked.tool_state)
    turn = str(locked.version)
    counts = dict(state.get("counts", {})) if state.get("turn") == turn else {}
    key = name
    if counts.get(key, 0) >= available()[name].limit:
        raise HTTPException(429, "本轮可选工具额度已耗尽，请在下一轮提问时重试")
    counts[key] = counts.get(key, 0) + 1
    state = {**state, "turn": turn, "counts": counts, "calls": state.get("calls", [])[-8:]}
    changed = await session.execute(update(ChatConversation).where(ChatConversation.id == row.id,
        ChatConversation.tenant_id == user.tenant_id, ChatConversation.user_id == user.user_id,
        ChatConversation.version == version, ChatConversation.archived.is_(False),
        ChatConversation.tool_state_version == locked.tool_state_version).values(
            tool_state=state, tool_state_version=locked.tool_state_version + 1))
    if not changed.rowcount:
        raise HTTPException(409, "工具调用额度发生并发冲突，请重新读取对话")
    await session.commit()  # Reserve before network I/O; a failed response cannot reset the budget.
    result = await execute(session, project, name, arguments,
                           scope=f"chat:{user.tenant_id}:{user.user_id}:{row.id}:turn:{version}")
    locked = await authorized_conversation(session, row.id, user, version=version, permission=available()[name].permission)
    state = dict(locked.tool_state)
    state["calls"] = [*state.get("calls", []), {"tool": name, "version": "1", "output": result}][-8:]
    changed = await session.execute(update(ChatConversation).where(ChatConversation.id == row.id,
        ChatConversation.tenant_id == user.tenant_id, ChatConversation.user_id == user.user_id,
        ChatConversation.version == version, ChatConversation.archived.is_(False),
        ChatConversation.tool_state_version == locked.tool_state_version).values(
            tool_state=state, tool_state_version=locked.tool_state_version + 1))
    if not changed.rowcount:
        raise HTTPException(409, "工具结果发生并发冲突，来源未保存")
    await session.commit()
    return result


def tool_list():
    from backend.tool_registry import available
    additions = []
    for name, spec in available().items():
        schema = spec.parameters.model_json_schema()
        schema["properties"]["conversation_id"] = {"type": "string", "format": "uuid"}
        schema["required"] = [*schema.get("required", []), "conversation_id"]
        additions.append({"name": name, "description": spec.description, "inputSchema": schema,
            "annotations": {"readOnlyHint": True, "destructiveHint": False,
                "idempotentHint": False, "openWorldHint": spec.external}})
    return TOOLS + [{"name": name, "description": "读取当前绑定的授权仓库原文件" if name == "read_repository_source" else "检索当前私有对话历史及授权记忆",
        "inputSchema": schema.model_json_schema(), "annotations": {"readOnlyHint": True, "destructiveHint": False,
            "idempotentHint": False, "openWorldHint": False}} for name, schema in SPECIAL_TOOLS.items()] + additions


@router.get("")
@router.delete("")
async def unsupported():
    return Response(status_code=405)


@router.post("")
async def rpc(request: Request, user=Depends(customer), session=Depends(get_session)):
    origin = request.headers.get("origin")
    allowed = {value.strip().rstrip('/') for value in get_settings().cors_origins.split(',')}
    allowed.add(get_settings().frontend_base_url.rstrip('/'))
    if origin and origin.rstrip('/') not in allowed:
        raise HTTPException(403, "Origin not allowed")
    await enforce_rate_limit(f"mcp:{user.tenant_id}:{user.user_id}", 30, 60)
    try:
        body = await request.json()
    except ValueError:
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
    if not isinstance(body, dict) or body.get("jsonrpc") != "2.0" or not isinstance(body.get("method"), str):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
    identifier = body.get("id")
    if identifier is not None and type(identifier) not in {str, int}:
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
    if "id" not in body:
        return Response(status_code=202)
    method, params = body["method"], body.get("params", {})
    envelope = {"jsonrpc": "2.0", "id": identifier}
    if not isinstance(params, dict):
        return {**envelope, "error": {"code": -32602, "message": "Invalid params"}}
    if method == "initialize":
        return {**envelope, "result": {"protocolVersion": "2025-11-25", "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "saas-authorized-context", "version": "1.0.0"}}}
    if request.headers.get("MCP-Protocol-Version", "2025-11-25") != "2025-11-25":
        raise HTTPException(400, "Unsupported MCP protocol version")
    if method == "ping":
        return {**envelope, "result": {}}
    if method == "tools/list":
        return {**envelope, "result": {"tools": tool_list()}}
    if method == "tools/call":
        async with work_budget(user, "retrieval"):
            try:
                result = await call_tool(session, user, params.get("name"), params.get("arguments", {}), request.app.openapi())
            except (HTTPException, httpx.HTTPError, TimeoutError, BudgetExceeded, BudgetExhausted) as exc:
                logging.getLogger(__name__).exception("MCP authorized retrieval failed")
                from backend.agent_errors import failure
                error = failure(exc)
                return {**envelope, "result": {"isError": True, "failure": error,
                    "content": [{"type": "text", "text": json.dumps(error, ensure_ascii=False)}]}}
            except (ValueError, ValidationError):
                return {**envelope, "error": {"code": -32602, "message": "Invalid tool name or arguments",
                    "data": {"code": "VALIDATION_FAILED", "next_step": "请使用 tools/list 返回的工具名称和参数结构。"}}}
            return {**envelope, "result": {"content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}], "isError": False}}
    return {**envelope, "error": {"code": -32601, "message": "Method not found"}}
