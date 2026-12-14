"""One authorized chat flow; transport controls only answer delivery."""
from datetime import UTC, datetime
from time import monotonic

from backend.chat import (
    answer_instructions,
    answer_question,
    cited_sources,
    numbered_evidence,
    runtime_status_block,
)
from backend.chat_planning import plan_query
from backend.config import get_settings


async def reply(session, row, user, payload, api_schema, memo, progress=None):
    from backend.retrieval_trace_store import traced_request
    done = None
    deltas = []
    async with traced_request(user, payload.question.strip(), scope={"entrypoint": "chat",
            "conversation_id": row.id, "project_ids": [row.project_id] if row.project_id else [],
            "request_id": str(payload.request_id)}) as recorder:
        async for kind, item in _reply(session, row, user, payload, api_schema, memo, progress):
            if kind == "done":
                done = item
            elif kind == "delta":
                deltas.append(item)
            else:
                yield kind, item
    if done is not None:
        for delta in deltas:
            yield "delta", delta
        if recorder:
            done = {**done, "retrieval_trace_id": recorder.trace_id,
                "retrieval_trace_complete": recorder.data["complete"], "retrieval_trace_storage": recorder.data["storage"]}
        yield "done", done


async def _reply(session, row, user, payload, api_schema, memo, progress=None):
    from backend.chat_context import build_context, context_status
    from backend.chat_tools import tool_context

    question, steps = payload.question.strip(), []
    started = monotonic()
    plan_step = await progress.event(title="判断问题与查询范围", status="running", role="planner") if progress else None
    if progress:
        yield "execution", {"execution_id": progress.identifier}
    from backend.chat_routing import capability_route, memory_candidates
    route = capability_route(question)
    if route == "retrieval":
        from backend.entity_memory_recall import coverage
        if coverage(question, memory_candidates(row, memo)) is not None:
            route = "memory"
    from backend.retrieval_trace import current_trace
    if current_trace():
        current_trace().metadata(capability_route=route)
    if route != "retrieval":
        result, sources, routed_steps = await routed_reply(session, row, user, payload, api_schema, memo, route, progress)
        steps.extend(routed_steps)
        if progress:
            await progress.event(title="判断问题与查询范围", status="completed", role="planner", step_id=plan_step,
                detail={"summary": {"repository": "已进入授权仓库读取", "memory": "已检查记忆上下文覆盖度",
                    "workflow": "已进入规划操作安全门", "write": "写入请求已由安全门处理"}[route]})
        for step in steps:
            yield "step", step
        yield "delta", {"text": result["answer"]}
        async for item in persist_reply(session, row, user, payload, result, sources, steps, progress,
                terminal=True, retrieval_plan=None, answer_step=None, started=started):
            yield item
        return
    yield "step", {"stage": "plan", "summary": "正在判断问题是否需要补充上下文"}
    state = (await context_status(session, row))["state"] if get_settings().chat_context_mode == "on" else None
    plan = await plan_query(question, row.messages, state=state, project_id=row.project_id)
    terminal = plan.action in {"clarify", "unavailable"}
    retrieval_plan = plan.retrieval_plan
    steps.append({"stage": "plan", "action": plan.action, "query": plan.query})
    if retrieval_plan is not None:
        steps.append({"stage": "query_understanding", "plan": retrieval_plan.model_dump(mode="json")})
    if progress:
        await progress.event(title="判断问题与查询范围", status="completed", role="planner", step_id=plan_step,
            detail={"summary": "查询理解暂不可用" if plan.action == "unavailable" else "需要用户澄清问题" if plan.action == "clarify" else "已确定本轮查询范围",
                "duration_ms": round((monotonic() - started) * 1000, 3)})
    yield "step", steps[-1]
    if terminal:
        result = {"answer": plan.failure_message if plan.action == "unavailable" else plan.clarification,
            "citations": [], "mode": "understanding_unavailable" if plan.action == "unavailable" else "clarification"}
        yield "delta", {"text": result["answer"]}
    else:
        yield "step", {"stage": "act", "summary": "正在检索授权资料和查询实时状态"}
        query = plan.query
        sources, route = [], "retrieval"
        from backend.query_answer import query_reports
        from backend.query_plan import query_context, understand_query
        from backend.retrieval_execution import execution_scope
        if retrieval_plan is None:
            with query_context(question, plan.query):
                retrieval_plan = await understand_query(query)
            steps.append({"stage": "query_understanding", "plan": retrieval_plan.model_dump(mode="json")})
        yield "step", {"stage": "query_understanding", "plan": retrieval_plan.model_dump(mode="json")}
        with query_context(question, plan.query), query_reports(), execution_scope(retrieval_plan) as execution:
            async for observation in tool_context(session, row, user, query, api_schema, progress):
                sources = observation["sources"]
                route = observation.get("route", "retrieval")
                steps.append({"stage": "tool", "round": observation["round"],
                    "tool": observation.get("tool", "search_authorized_context"),
                    "summary": f"第 {observation['round']} 轮工具调用完成"})
                yield "step", steps[-1]
            from backend.query_answer import reports
            retrieval_reports = list(reports())
            steps.append({"stage": "task_execution", **execution.snapshot()})
        steps.append({"stage": "query_understanding", "plans": [r["query_plan"] for r in retrieval_reports]})
        steps.append({"stage": "observe", "source_count": len(sources),
            "retrieval": "runtime" if route == "runtime" else "hybrid" if get_settings().rag_mode == "real" else "keyword"})
        yield "step", steps[-1]
        started = monotonic()
        answer_step = await progress.event(title="核对来源并生成回答", status="running", role="answer") if progress else None
        from backend.query_answer import filter_temporal_sources
        from backend.retrieval_versions import assert_evidence_current
        sources = filter_temporal_sources(sources, retrieval_reports)
        await assert_evidence_current(session, sources)
        context, memo, sources = await build_context(session, row, question, memo, sources)
        from backend.query_answer import select_source_context
        sources = select_source_context(sources, execution)
        steps.append({"stage": "final_retrieval_budget", **execution.snapshot()})
        await assert_evidence_current(session, sources)
        from backend.query_answer import gate_response, generation_gate
        gate = generation_gate(question, sources, retrieval_reports, execution=execution)
        if "valid_evidence_ids" in gate:
            sources = [h for h in sources if h["id"] in gate["valid_evidence_ids"]]
        from backend.retrieval_trace import current_trace, record_stage
        recorder = current_trace()
        record_stage("final_answer_gate", sources, sources, parameters={"gate": gate})
        gate = {k: v for k, v in gate.items() if k not in {"evidence_records", "final_coverage_result"}}
        steps.append({"stage": "answer_gate", **gate})
        blocked = gate_response(gate)
        if blocked:
            if recorder:
                recorder.manifest("generation_context", sources, gate=gate, submitted=False,
                    generation_id=str(payload.request_id))
            result = blocked
            yield "delta", {"text": result["answer"]}
        elif payload.stream and get_settings().model_mode == "real" and not (sources and sources[0].get("kind") == "scope"):
            from backend.llm_stream import stream_text
            yield "step", {"stage": "answer", "summary": "正在根据本轮来源生成回答"}
            answer = gate.get("notice", "") + runtime_status_block(sources)
            generated = ""
            async for delta in stream_text(answer_instructions() +
                    " 本次直接流式输出正文，不输出 JSON 或 citation_ids 字段。引用使用 evidence 顺序编号 [1]。",
                    {"question": question, "context": context, "memory": memo,
                     "evidence": numbered_evidence(sources), "answer_gate": gate}, trace_sources=sources):
                generated += delta
            # Do not publish unverified tokens: failed checks cannot retract an SSE delta.
            from backend.answer_verification import verify_answer
            verification = await verify_answer(question, generated, sources)
            generated = verification.pop("answer", generated)
            answer += generated
            result = {"answer": answer, "citations": cited_sources(answer, sources), "mode": "llm", "verification": verification}
            yield "delta", {"text": answer}
        else:
            if recorder and (get_settings().model_mode != "real" or sources and sources[0].get("kind") == "scope"):
                recorder.manifest("generation_context", sources, gate=gate,
                    submitted=False,
                    generation_id=str(payload.request_id), parameters={"mode": get_settings().model_mode})
            result = await answer_question(question, row.messages, memo, sources, context={**context, "answer_gate": gate})
            if gate.get("notice"):
                result["answer"] = gate["notice"] + result["answer"]
            yield "delta", {"text": result["answer"]}
    async for item in persist_reply(session, row, user, payload, result, sources if not terminal else [], steps, progress,
            terminal=terminal, retrieval_plan=retrieval_plan, answer_step=answer_step if not terminal else None, started=started):
        yield item


async def persist_reply(session, row, user, payload, result, sources, steps, progress, *, terminal, retrieval_plan, answer_step, started):
    from backend.chat_mcp import authorized_conversation
    from backend.chat_routes import save
    question = payload.question.strip()
    await authorized_conversation(session, row.id, user, version=payload.expected_version)
    from backend.retrieval_versions import assert_evidence_current
    await assert_evidence_current(session, sources)
    if any(s.get("kind") == "repository_source" for s in sources):
        import asyncio

        from backend.chat_repositories import assert_current
        await asyncio.to_thread(assert_current, row, user, sources)
    from backend.project_memory import recall, validate_chat_evidence
    selected_memory = [s for s in sources if s.get("kind") == "project_memory"]
    await validate_chat_evidence(session, row, user, selected_memory)
    if selected_memory:
        recall(session, user, purpose="chat", conversation=row, request_id=str(payload.request_id), query=question,
            selected=[{"id": s["memory_id"], "version": s["version"], "source": s["source"]} for s in selected_memory])
    message = {"request_id": str(payload.request_id), "question": question,
        "created_at": datetime.now(UTC).isoformat(), "steps": steps,
        "memory_usage": [{"id": s["memory_id"], "version": s["version"], "title": s["title"]} for s in selected_memory], **result}
    from backend.retrieval_trace import current_trace, digest, record_stage
    if current_trace():
        message["retrieval_trace_id"] = current_trace().trace_id
        current_trace().metadata(stop_reason=result.get("stop_reason", "ANSWER_VERIFIED" if result.get("verification") else
            "CLARIFICATION_REQUIRED" if result.get("mode") == "clarification" else "ANSWER_COMPLETE"))
        record_stage("answer_result", parameters={"answer_hash": digest(result["answer"]),
            "citation_refs": [current_trace().snapshot(citation) for citation in result.get("citations", [])],
            "mode": result.get("mode")})
    if retrieval_plan is not None and retrieval_plan.understanding is not None:
        from backend.query_conversation import state_for_message
        message["understanding_state"] = state_for_message(retrieval_plan.understanding,
            source_id=str(payload.request_id), previous=row.messages)
    if progress:
        record = await progress.check()
        message["execution_id"] = progress.identifier
        from backend.execution_journal import emit
        if not terminal:
            await emit(session, progress.identifier, kind="step", status="completed", title="核对来源并生成回答",
                role="answer", step_id=answer_step, attempt=progress.attempt,
                detail={"summary": "回答及引用已生成，将与对话一起保存", "source_count": len(result["citations"]),
                    "duration_ms": round((monotonic() - started) * 1000, 3)})
        record.status, record.lease_until = "completed", None
        await emit(session, progress.identifier, kind="execution", status="completed", title="本轮回答已保存",
            detail={"summary": "请结合来源和回答中的待核实事项使用结果"})
    saved = await save(session, row, payload.expected_version, messages=[*row.messages, message],
        title=row.title if row.messages or row.title != "新对话" else question[:120])
    yield "done", saved


async def routed_reply(session, row, user, payload, api_schema, memo, route, progress):
    import re

    from backend.chat_progress import tracked_tool
    from backend.chat_routing import (
        memory_answer,
        memory_candidates,
        memory_coverage,
        unavailable_result,
    )
    question, sources = payload.question.strip(), []
    steps = [{"stage": "capability_route", "route": route}]
    if route == "write":
        return unavailable_result("WRITE_NOT_ALLOWED"), sources, steps
    if route == "workflow":
        from backend.chat_actions import proposal
        return await proposal(session, row, user, question), sources, steps
    if route == "memory":
        import json
        try:
            learned = [item for item in json.loads(memo or "[]") if isinstance(item, dict) and item.get("memory_type") == "long_term"]
        except (ValueError, TypeError):
            learned = []
        from backend.entity_memory_recall import coverage as entity_coverage
        if learned and entity_coverage(question, memory_candidates(row, memo)) is None and not re.search(
            r"逐字|原话|原文|exact|verbatim", question, re.I):
            sources = [{"id": "learned:" + item["id"], "title": "后台整理的历史知识",
                "text": item["content"], "source": "用户历史陈述（未经执行验证）", "kind": "conversation_memory",
                "memory_version": item["version"], "provenance": item["source"], "authority": "user_reported"} for item in learned]
            steps.append({"stage": "memory_route", "action": "learned_recall", "count": len(sources)})
            return memory_answer(sources), sources, steps
        report = memory_coverage(question, memory_candidates(row, memo))
        steps.append({"stage": "memory_coverage", **{k: v for k, v in report.items() if k != "sources"}})
        if report.get("reason") == "entity_ambiguous":
            return {"answer": "个人记录中有多个同名对象，请先选择更具体的项目或对话范围，或为对象使用不同名称。",
                "citations": [], "mode": "clarification"}, sources, steps
        if report.get("memory_domain") == "personal_entity" and not report["complete"]:
            if "narrow_scope" in report["missing"]:
                return {"answer": "个人记录较多，请指定联系人、组织名称或更具体的范围。",
                    "citations": [], "mode": "clarification"}, sources, steps
            result = unavailable_result("EVIDENCE_MISSING")
            result["answer"] = "当前没有这项可靠记录。你可以在对话中补充具体信息，我会在后台整理。"
            return result, sources, steps
        if report["complete"]:
            sources = report["sources"]
            steps.append({"stage": "memory_route", "action": "direct", "reason": report["reason"]})
        else:
            observation = await tracked_tool(session, user, "recall_conversation_memory",
                {"conversation_id": row.id, "query": question, "include_saved": payload.use_memory}, api_schema, progress)
            sources = observation["sources"]
            steps.append({"stage": "memory_route", "action": "recall", "coverage": observation["coverage"]})
        result = memory_answer(sources) if sources else unavailable_result("EVIDENCE_MISSING")
        return result, sources, steps
    from backend.agent_errors import failure
    from backend.chat_repositories import binding
    try:
        grant = binding(row, user)
    except Exception as exc:
        if failure(exc)["code"] != "REPOSITORY_UNBOUND":
            raise
        return unavailable_result("REPOSITORY_UNBOUND"), [], steps
    matched = re.search(r"(?<![\w/])((?:[\w.-]+[/\\])*[\w.-]+\.(?:py|ts|vue|tsx|js|md|sql|toml|yml|yaml))(?:[:：](\d+))?", question)
    arguments = {"conversation_id": row.id, "query": question}
    if matched:
        arguments.update(path=matched[1], line_start=int(matched[2]) if matched[2] else 1)
    observation = await tracked_tool(session, user, "read_repository_source", arguments, api_schema, progress)
    sources = observation["sources"]
    steps.append({"stage": "repository_read", "repository_id": grant.id, "source_count": len(sources),
        "paths": [s["location"] for s in sources]})
    if not sources:
        return unavailable_result("EVIDENCE_MISSING"), [], steps
    result = await answer_question(question, [], "", sources, context={"repository_id": grant.id,
        "policy": "仅依据本轮授权原文件片段回答；每个事实引用文件和行号，不能推断未读取文件。"})
    result["stop_reason"] = "REPOSITORY_EVIDENCE_READ"
    return result, sources, steps
