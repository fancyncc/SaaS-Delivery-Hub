"""Bounded supplemental reads. Identity, scope and tool allowlist are server-owned."""
import asyncio
from copy import deepcopy
from time import monotonic
from uuid import uuid4

import httpx
from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from backend.models import AgentRun
from backend.planning_progress import serialized_writer
from backend.project_planning import checks, governance
from backend.project_planning.governance_models import PlanningAction, PlanningBudget, PlanningGap
from backend.run_snapshots import RunSnapshot, append, checksum

ALLOWED = {"search_selected_materials", "search_official_docs", "read_official_page"}


async def lookup(session, run, gap_id, *, tool="search_selected_materials", arguments=None):
    from backend.project_planning.service import actor
    if tool not in ALLOWED:
        raise HTTPException(403, "补证工具不在白名单")
    arguments = arguments or {}
    if tool == "search_selected_materials" and arguments:
        raise HTTPException(422, "资料范围和检索内容由服务端问题登记确定")
    if tool != "search_selected_materials":
        from backend.tool_registry import available
        if tool not in available():
            raise HTTPException(403, "官方补证工具尚未启用")
        arguments = available()[tool].parameters.model_validate(arguments)
    factory = async_sessionmaker(session.bind, expire_on_commit=False)
    rls = deepcopy(session.info.get("rls_context", {}))
    expected_version, request_id = run.version, str(uuid4())
    async with serialized_writer(factory, run.id) as writer:
        writer.info["rls_context"] = rls
        await writer.execute(update(AgentRun).where(AgentRun.id == run.id).values(version=AgentRun.version))
        current = await writer.get(AgentRun, run.id)
        if current.version != expected_version or current.status != "running":
            raise HTTPException(409, "运行状态已变化，禁止继续补证")
        await actor(writer, current)
        documents = await checks.sources(writer, current)
        gap = await writer.get(PlanningGap, gap_id)
        if not gap or gap.project_id != run.project_id:
            raise HTTPException(404, "本轮问题不存在")
        key = checksum([gap_id, tool, arguments.model_dump() if tool != "search_selected_materials" else {},
            [(d.id, d.version, checksum(d.body)) for d in documents]])
        prior = list(await writer.scalars(select(PlanningAction).where(PlanningAction.project_id == run.project_id,
            PlanningAction.gap_id == gap_id, PlanningAction.kind == "evidence")))
        cached = next((a for a in prior if a.status == "completed" and a.detail.get("cache_key") == key), None)
        if cached:
            return None  # Already considered evidence must not trigger another analysis loop.
        if tool == "search_official_docs":
            quota = await governance.budget(writer, current)
            if min(quota.policy["evidence_calls"] - quota.evidence_calls,
                quota.policy["gap_evidence_calls"] - gap.evidence_calls) < 2:
                raise governance.GuardStop("EVIDENCE_CALL_LIMIT", "剩余补证次数不足以完成官方搜索和正文读取，请人工补充。")
        await governance.reserve_evidence(writer, current, gap_id, request_id)
        material = [{"id": d.id, "title": d.title, "body": d.body} for d in documents]
        gap_text = gap.question["text"]
        policy = (await governance.budget(writer, current)).policy
        await append(writer, current, "planning_evidence_request", {"request_id": request_id, "gap_id": gap_id, "tool": tool})
        await writer.commit()
    started = monotonic()
    error = None
    try:
        async with asyncio.timeout(policy["request_seconds"]):
            if tool == "search_selected_materials":
                from backend.chat import ranked_chunks
                result = {"sources": ranked_chunks([{**d, "text": d["body"], "source": "当前计划选定资料"} for d in material], gap_text, 3)}
            else:
                from backend.tools.official_web import read, search
                result = await (search(arguments, run.id) if tool == "search_official_docs" else read(arguments, run.id))
    except (HTTPException, ValueError, TimeoutError, OSError, httpx.HTTPError) as exc:
        error, result = exc, {"sources": [], "status": "unavailable", "reason": "补证服务未完成核验"}
    async with serialized_writer(factory, run.id) as writer:
        writer.info["rls_context"] = rls
        await writer.execute(update(AgentRun).where(AgentRun.id == run.id).values(version=AgentRun.version))
        current = await writer.get(AgentRun, run.id)
        action = await writer.get(PlanningAction, request_id)
        elapsed = monotonic() - started
        for scope in await governance.scopes(writer, current):
            await writer.execute(update(PlanningBudget).where(PlanningBudget.id == scope.id)
                .values(active_seconds=PlanningBudget.active_seconds + elapsed - action.detail.get("request_seconds", 0))
                .execution_options(synchronize_session=False))
        action.status = "failed" if error else "completed"
        body_hash = checksum(sorted((source.get("text", ""), source.get("source", ""), str(source.get("version", "")))
            for source in result.get("sources", [])))
        action.detail = {"cache_key": key, "result_hash": body_hash, "seconds": monotonic() - started,
            "tool": tool, "error": type(error).__name__ if error else ""}
        if current.version != expected_version or current.status != "running":
            action.status = "interrupted"
            await writer.commit()
            raise HTTPException(409, "运行已停止，迟到的补证结果不再用于计划")
        await actor(writer, current)
        await checks.sources(writer, current)
        row = await append(writer, current, "planning_evidence", {"gap_id": gap_id, "request_id": request_id,
            "tool": tool, "result": result, "error": type(error).__name__ if error else ""})
        await writer.commit()
        duplicate = any(a.detail.get("result_hash") == body_hash for a in prior)
        if error:
            raise error
        return row.id if result.get("sources") and not duplicate else None


async def load(session, run, references):
    result = []
    for ref in references:
        row = await session.get(RunSnapshot, ref)
        if not row or row.kind != "planning_evidence":
            raise HTTPException(409, "补证快照缺失")
        from backend.run_snapshots import verify
        verify(row, run)
        result.append({"id": row.id, "sources": row.payload["result"].get("sources", [])})
    return result
