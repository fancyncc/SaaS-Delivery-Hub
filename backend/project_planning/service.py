"""Stateful seven-agent collaboration. Only planning records are written."""
import asyncio
from datetime import UTC, datetime
from time import monotonic
from types import SimpleNamespace

import httpx
from fastapi import HTTPException
from sqlalchemy import func, select

from backend.access import require_project_permission
from backend.agent_budget import BudgetExceeded, ModelScope, model_scope
from backend.execution_journal import ExecutionEvent, emit, ensure_run, interrupt_open, sync_run
from backend.models import AgentStep, Project, ProjectArtifact
from backend.project_planning import agents, checks, governance
from backend.project_planning.governance_models import PlanningBudget
from backend.project_planning.schemas import (
    ROLE_NAMES,
    Analysis,
    Plan,
    Review,
    RevisionIntent,
    RevisionRequest,
    Routing,
)
from backend.run_snapshots import (
    RunSnapshot,
    append,
    audit_buffer,
    audit_writer,
    checksum,
    execution_scope,
    inputs,
    verify,
)
from backend.state_machine import transition_run


def store(run, state):
    state.status = run.status
    state.current_node = "planning_" + state.planning.phase
    state.updated_at = datetime.now(UTC)
    run.current_node = state.current_node
    run.updated_at = state.updated_at
    run.state = state.model_dump(mode="json")
    run.version += 1


def move(run, status):
    if run.status in {"blocked", "preparing_materials", "waiting_approval"} and status != "running":
        transition_run(run, "running")
    transition_run(run, status)


async def actor(session, run):
    from backend.worker import actor_context
    principal = await actor_context(session, SimpleNamespace(actor_id=run.started_by, tenant_id=run.tenant_id))
    project = await session.get(Project, run.project_id)
    if not project or project.deleted_at or project.lifecycle_status in {"cancelled", "archived", "completed"}:
        raise HTTPException(409, "项目当前状态不允许编制计划")
    await require_project_permission(session, project, principal, "run.start")
    return project


async def source_context(session, run, state):
    original = await inputs(session, run)
    if not original:
        raise HTTPException(409, "计划原始输入快照缺失")
    documents = await checks.sources(session, run)
    planning = state.planning
    for identifier in [*planning.answer_refs, *planning.analysis_refs.values()]:
        row = await session.get(RunSnapshot, identifier)
        if not row:
            raise HTTPException(409, "分析或答复证据缺失")
        verify(row, run)
    content = (original.payload.get("document") or {}).get("content", {})
    from backend.project_task_routes import participants
    members = (await session.execute(participants(await session.get(Project, run.project_id)))).all()
    requirement_items = checks.requirements(original.payload["requirements_text"], content.get("acceptance_criteria", ""))
    from backend.project_planning.schemas import Requirement
    for change in planning.changes:
        requirement_items.append(Requirement(id=f"R{len(requirement_items) + 1}", text="用户修订要求：" + change))
    from backend.project_planning.evidence import load
    supplemental = await load(session, run, planning.evidence_refs)
    from backend.project_planning.materials import load_cache
    material_cache = await load_cache(session, run, planning.source_manifest)
    return {"input_id": original.id, "requirements": original.payload["requirements_text"],
        "project_name": original.payload["project"]["name"], "project": content,
        "requirement_items": [r.model_dump() for r in requirement_items],
        "documents": [{"id": d.id, "title": d.title, "body": d.body} for d in documents],
        "_material_cache": material_cache, "_material_manifest_hash": checksum(planning.source_manifest),
        "material_evidence_ids": [item["id"] for item in material_cache],
        "answers": planning.answers, "answer_refs": planning.answer_refs,
        "analyses": {role: result.model_dump(mode="json") for role, result in planning.analyses.items()},
        "analysis_refs": planning.analysis_refs,
        "supplemental_evidence": supplemental, "evidence_refs": planning.evidence_refs,
        "members": [{"id": row[0], "name": row[1]} for row in members],
        "feedback": planning.feedback, "previous_plan": planning.previous_plan,
        "revision_request": planning.revision_request.model_dump(mode="json") if planning.revision_request else None}


async def record_role(session, run, state, role, result, source, *, status="completed"):
    row = await append(session, run, "planning_role", {"role": role, "input_hash": checksum(source),
        "mode": state.planning.mode, "status": status, "result": result})
    sequence = (await session.scalar(select(func.max(AgentStep.sequence)).where(AgentStep.run_id == run.id)) or 0) + 1
    session.add(AgentStep(tenant_id=run.tenant_id, run_id=run.id, sequence=sequence,
        node="planning_" + role, status=status, detail={"role": role, "name": ROLE_NAMES[role], "snapshot_id": row.id,
            **session.info.get("planning_measurement", {}).get(role, {})}))
    state.planning.history.append({"role": role, "status": status, "snapshot_id": row.id})
    active = session.info.get("planning_steps", {}).pop(role, None)
    if active:
        detail = {"snapshot_id": row.id, "summary": result.get("reason", result.get("summary", "已保存角色结果")),
            "view": "review" if role == "reviewer" else "plan" if role == "planner" else "analysis",
            "duration_ms": active.get("duration_ms"), "mode": state.planning.mode}
        if status == "failed":
            detail.update(summary="角色调用或输出校验失败，请检查后重试", error_code=result.get("error", "validation_failed"), retryable=True)
        await emit(session, run.id, kind="step", status="failed" if status == "failed" else "completed",
            title=ROLE_NAMES[role] + " Agent", role=role, step_id=active["step_id"], attempt=active["attempt"], detail=detail)
    return row


class ExecutionChanged(Exception):
    """A cancellation or a newer business version fences a late model result."""


async def prepare_calls(session, run, state, roles):
    await governance.check_legacy(session, run, state.planning)
    await ensure_run(session, run)
    await interrupt_open(session, run.id, reason="此前调用未提交结果，本次保留中断记录并重新执行")
    steps = session.info.setdefault("planning_steps", {})
    for role in roles:
        attempt = (await session.scalar(select(func.count()).select_from(ExecutionEvent).where(
            ExecutionEvent.execution_id == run.id, ExecutionEvent.kind == "step",
            ExecutionEvent.role == role, ExecutionEvent.status == "running")) or 0) + 1
        event = await emit(session, run.id, kind="step", status="running", title=ROLE_NAMES[role] + " Agent",
            role=role, attempt=attempt, detail={"summary": "正在执行角色分析并校验输出", "mode": state.planning.mode})
        steps[role] = {"step_id": event.step_id, "attempt": attempt}
    store(run, state)
    await governance.journal_stop(session, run, state.planning)
    await sync_run(session, run)
    version = run.version
    await session.commit()
    return version


async def resume_call(session, run, expected_version):
    from backend.planning_progress import journal_lock
    if "planning_write_lock" not in session.info:
        lock = journal_lock(run.id)
        await lock.acquire()
        session.info["planning_write_lock"] = lock
    await session.refresh(run, with_for_update=True)
    if run.version != expected_version or run.status != "running":
        raise ExecutionChanged()
    await actor(session, run)
    await checks.sources(session, run)


async def invoke_buffered(role, source, mode, writer=None):
    records, started = [], monotonic()
    token = audit_buffer.set(records)
    writer_token = audit_writer.set(writer)
    try:
        async with asyncio.timeout(get_settings_timeout()):
            result = await agents.invoke(role, source, mode)
        return role, result, records, None, (monotonic() - started) * 1000
    except (BudgetExceeded, HTTPException, ValueError, httpx.HTTPError, TimeoutError, OSError) as exc:
        return role, None, records, exc, (monotonic() - started) * 1000
    finally:
        audit_buffer.reset(token)
        audit_writer.reset(writer_token)


def get_settings_timeout():
    from backend.config import get_settings
    # A role includes bounded retries; each HTTP attempt has its own deadline.
    scope = model_scope.get()
    return (scope.context.get("request_seconds", get_settings().model_timeout) if scope else get_settings().model_timeout) * 3 + 2


async def save_receipts(session, run, role, records, duration):
    for kind, payload in records:
        await append(session, run, kind, {**payload, "planning_role": role})
    active = session.info["planning_steps"][role]
    active["duration_ms"] = round(duration, 3)
    await emit(session, run.id, kind="step", status="validating", title=ROLE_NAMES[role] + " Agent",
        role=role, step_id=active["step_id"], attempt=active["attempt"],
        detail={"summary": "正在核对输出结构、证据引用与业务规则"})
    session.info.setdefault("planning_measurement", {})[role] = {"execution": {
        "duration_ms": round(duration, 3), "trace_id": run.trace_id, "step_id": active["step_id"]}}


async def call_role(session, run, state, role, source):
    version = await prepare_calls(session, run, state, [role])
    from backend.planning_progress import receipt_writer
    writer = receipt_writer(session, run, state, role, session.info["planning_steps"][role])
    _, result, records, error, duration = await invoke_buffered(role, source, state.planning.mode, writer)
    await resume_call(session, run, version)
    await save_receipts(session, run, role, records, duration)
    if error:
        raise error
    return result


async def analyze(session, run, state, source):
    planning = state.planning
    roles = [role for role in planning.routing.roles if role not in planning.analyses]
    if not roles:
        planning.phase = "draft"
        return
    version = await prepare_calls(session, run, state, roles)
    from backend.planning_progress import receipt_writer
    tasks = [asyncio.create_task(invoke_buffered(role, source, planning.mode,
        receipt_writer(session, run, state, role, session.info["planning_steps"][role]))) for role in roles]
    failure = None
    try:
        # Each finished role is validated and committed immediately. Pending model
        # requests never share a database session or retain its write transaction.
        for completed in asyncio.as_completed(tasks):
            role, result, records, error, duration = await completed
            await resume_call(session, run, version)
            await save_receipts(session, run, role, records, duration)
            if not error:
                try:
                    result = Analysis.model_validate(result.model_dump())
                    checks.validate_analysis(role, result, source)
                except (ValueError, HTTPException) as exc:
                    error = exc
            if error:
                await record_role(session, run, state, role, {"error": type(error).__name__}, source, status="failed")
                failure = failure or error
            else:
                row = await record_role(session, run, state, role, result.model_dump(mode="json"), source)
                planning.analyses[role], planning.analysis_refs[role] = result, row.id
            store(run, state)
            version = run.version
            await session.commit()
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    await resume_call(session, run, version)
    if failure:
        raise failure
    planning.questions = [q for role in roles for q in planning.analyses[role].questions]
    if planning.questions:
        planning.clarification_questions = list(planning.questions)
        planning.clarification_answer_ids = []
        planning.awaiting_resume = False
        # Try one bounded supplemental read per canonical gap, then re-analyze
        # affected roles only when it actually adds a new evidence snapshot.
        if source["documents"]:
            gaps = await governance.register_questions(session, run, planning, planning.questions)
            await prepare_calls(session, run, state, [])
            from backend.project_planning.evidence import lookup
            added = []
            for gap in gaps:
                ref = await lookup(session, run, gap.id)
                if ref:
                    added.append(ref)
                    gap.status = "pending_verification"
                    gap.verification_refs = list(dict.fromkeys([*gap.verification_refs, ref]))
            await resume_call(session, run, run.version)
            if added:
                planning.evidence_refs.extend(added)
                planning.input_hash = checksum([planning.input_hash, added])
                for role in {q.role for q in planning.questions}:
                    planning.analyses.pop(role, None)
                    planning.analysis_refs.pop(role, None)
                return
        await governance.publish_questions(session, run, planning, planning.questions)
        governance.stop_record(planning, "EVIDENCE_MISSING", "缺少影响计划的关键事实。", "请保存补充信息，再主动继续。", resumable=True)
        move(run, "preparing_materials")
    else:
        planning.stop = None
        planning.phase = "draft"


async def save_plan(session, run, state, plan):
    planning = state.planning
    if planning.plan_snapshot_id:
        planning.revision += 1
    planning.plan = plan
    row = await append(session, run, "planning_plan", {"input_hash": planning.input_hash,
        "revision": planning.revision, "plan": plan.model_dump(mode="json"), "analysis_refs": planning.analysis_refs})
    planning.plan_snapshot_id, planning.plan_hash = row.id, row.content_hash
    planning.review, planning.review_snapshot_id, planning.review_plan_hash = None, None, ""
    planning.model_review, planning.risk_report = None, None
    planning.stop = None
    planning.phase = "review"


async def request_revision(session, run, state, content, actor_id):
    """Freeze feedback against the current draft; the planner owns interpretation."""
    await checks.current_plan(session, run, state)
    planning = state.planning
    content = content.strip()
    row = await append(session, run, "planning_feedback", {"actor_id": actor_id, "content": content,
        "base_plan_snapshot_id": planning.plan_snapshot_id, "base_plan_hash": planning.plan_hash})
    planning.feedback.append(content)
    planning.changes.append(content)
    planning.input_hash = checksum([planning.input_hash, row.content_hash])
    planning.revision_request = RevisionRequest(content=content, base_plan_snapshot_id=planning.plan_snapshot_id)
    planning.review, planning.review_snapshot_id, planning.review_plan_hash = None, None, ""
    planning.model_review, planning.risk_report = None, None
    planning.approval_id, planning.stop = None, None
    planning.questions, planning.clarification_questions, planning.clarification_answer_ids = [], [], []
    planning.awaiting_resume = False
    state.blocking_reason = None
    planning.phase = "draft"
    move(run, "running")
    store(run, state)


async def interpret_revision(session, run, state, source):
    planning = state.planning
    revision_source = {**source, "current_plan": planning.plan.model_dump(mode="json"), "interpret_revision": True}
    result = RevisionIntent.model_validate((await call_role(session, run, state, "planner", revision_source)).model_dump())
    known = {r["id"] for r in source["requirement_items"]}
    if (len({q.id for q in result.questions}) != len(result.questions)
            or any(not q.id.startswith(q.role + "_") or not set(q.requirement_ids) <= known for q in result.questions)):
        raise HTTPException(422, "修订澄清问题必须绑定对应角色、唯一稳定 ID 及有效需求")
    # Newly required specialist domains cannot be omitted by the model. Existing
    # valid analyses survive wording-only edits and unrelated feedback.
    roles = list(dict.fromkeys([*result.roles, *[q.role for q in result.questions],
        *[role for role in agents.required_roles(source) if role not in planning.routing.roles]]))
    result.roles = roles
    planning.revision_request.interpretation = result
    await record_role(session, run, state, "planner", result.model_dump(mode="json"), revision_source)
    await append(session, run, "planning_revision_intent", {"base_plan_snapshot_id": planning.revision_request.base_plan_snapshot_id,
        **result.model_dump(mode="json")})
    for role in roles:
        planning.analyses.pop(role, None)
        planning.analysis_refs.pop(role, None)
        if role not in planning.routing.roles:
            planning.routing.roles.append(role)
    planning.phase = "analyze" if roles else "draft"
    if result.questions:
        planning.questions = list(result.questions)
        planning.clarification_questions = list(result.questions)
        await governance.publish_questions(session, run, planning, planning.questions)
        governance.stop_record(planning, "EVIDENCE_MISSING", "修改意见需要进一步澄清。",
            "请在资料与分析页保存补充，再主动继续修订。", resumable=True)
        move(run, "preparing_materials")


async def review(session, project, run, state, source):
    planning = state.planning
    await checks.current_plan(session, run, state)
    # Review gets source evidence and candidate, never the planner's conversation
    # or a claim that its own output passed.
    gaps = [g for g in await governance.project_gaps(session, run) if g.id in planning.issue_bindings.values()]
    review_source = {**source, "candidate": planning.plan.model_dump(mode="json"), "plan_hash": planning.plan_hash,
        "open_issues": [{"id": g.id, "detail": g.question, "status": g.status,
            "verification_refs": g.verification_refs} for g in gaps if g.status not in {"resolved", "superseded"}]}
    if planning.revision_request:
        baseline = await session.get(RunSnapshot, planning.revision_request.base_plan_snapshot_id)
        if not baseline or baseline.kind != "planning_plan":
            raise HTTPException(409, "人工修改意见对应的原方案快照不存在")
        verify(baseline, run)
        review_source["revision_baseline"] = baseline.payload["plan"]
    raw = Review.model_validate((await call_role(session, run, state, "reviewer", review_source)).model_dump())
    planning.model_review = raw
    await governance.apply_resolutions(session, run, planning, raw, checks.evidence_ids(source))
    await governance.register_review_issues(session, run, planning, raw)
    issues = await checks.plan_issues(session, project, planning.plan, source)
    planning.risk_report = await governance.risk_report(session, run, planning, source, issues)
    result = governance.merge_review(raw, issues, planning.risk_report)
    known_requirements = {r["id"] for r in source["requirement_items"]}
    if any(not set(issue.requirement_ids) <= known_requirements for issue in result.issues):
        raise HTTPException(422, "复核引用了不存在的需求")
    if len({q.id for q in result.questions}) != len(result.questions):
        raise HTTPException(422, "复核问题 ID 重复")
    if any(not q.id.startswith(q.role + "_") for q in result.questions):
        raise HTTPException(422, "复核问题须使用对应专业角色的稳定 ID")
    await actor(session, run)
    await checks.sources(session, run)
    await record_role(session, run, state, "reviewer", result.model_dump(mode="json"), review_source)
    row = await append(session, run, "planning_review", {"plan_hash": planning.plan_hash,
        "model_review": raw.model_dump(mode="json"), "result": result.model_dump(mode="json"),
        "rule_version": governance.VERSION, "risk_report_hash": planning.risk_report.report_hash,
        "risk_report": planning.risk_report.model_dump(mode="json")})
    planning.review, planning.review_snapshot_id, planning.review_plan_hash = result, row.id, planning.plan_hash
    if result.verdict == "pass":
        governance.stop_record(planning, "HUMAN_CONFIRMATION", "当前版本复核通过，等待人工审阅与提交。", "请审阅并提交计划确认。", resumable=True)
        planning.phase = "confirm"
        move(run, "preparing_materials")
    elif result.verdict == "clarify":
        planning.questions = result.questions
        planning.clarification_questions = list(result.questions)
        planning.clarification_answer_ids = []
        planning.awaiting_resume = False
        planning.phase = "analyze"
        await governance.publish_questions(session, run, planning, planning.questions)
        governance.stop_record(planning, "EVIDENCE_MISSING", result.reason, "请补充具体事实后主动继续。", resumable=True)
        move(run, "preparing_materials")
    elif result.verdict == "blocked":
        planning.questions = result.questions
        if result.questions:
            planning.clarification_questions = list(result.questions)
            await governance.publish_questions(session, run, planning, result.questions)
        raise governance.GuardStop("REVIEW_BLOCKED", result.reason, "请检查复核意见与未解决问题，补充证据或人工修订后再复核。")
    elif planning.repair_count >= planning.max_repairs:
        raise BudgetExceeded("达到计划自动修订次数上限，请检查复核意见并人工修改计划")
    else:
        planning.repair_count += 1
        planning.feedback.append("质量复核要求：" + "；".join(issue.detail for issue in result.issues))
        roles = {issue.target for issue in result.issues if issue.target != "planner"}
        for role in roles:
            planning.analyses.pop(role, None)
            planning.analysis_refs.pop(role, None)
            if role not in planning.routing.roles:
                planning.routing.roles.append(role)
        planning.phase = "analyze" if roles else "draft"


async def advance_round(session, run):
    state = checks.state_for(run)
    planning = state.planning
    quota = await session.get(PlanningBudget, run.id)
    token = model_scope.set(ModelScope(state.agent, {"project_id": run.project_id, "planning_only": True, "mode": planning.mode,
        "token_budget": quota.policy["tokens"] if quota else 0,
        "request_seconds": quota.policy["request_seconds"] if quota else get_settings_timeout()}))
    try:
        project = await actor(session, run)
        await governance.check_legacy(session, run, planning)
        if planning.rounds >= planning.max_rounds:
            raise BudgetExceeded("达到本轮计划编制轮次上限，请新建修订版本")
        planning.rounds += 1
        state.agent.rounds += 1
        source = await source_context(session, run, state)
        if planning.phase == "route":
            routing = Routing.model_validate((await call_role(session, run, state, "coordinator", source)).model_dump())
            routing.roles = list(dict.fromkeys([*agents.required_roles(source), *routing.roles]))
            planning.routing = routing
            await record_role(session, run, state, "coordinator", routing.model_dump(), source)
            planning.phase = "analyze"
        elif planning.phase == "analyze":
            await analyze(session, run, state, source)
        elif planning.phase == "draft":
            if planning.revision_request and planning.revision_request.interpretation is None:
                await interpret_revision(session, run, state, source)
            else:
                draft_source = {**source, "current_plan": planning.plan.model_dump(mode="json") if planning.plan else None}
                candidate = Plan.model_validate((await call_role(session, run, state, "planner", draft_source)).model_dump())
                await actor(session, run)
                await checks.sources(session, run)
                await record_role(session, run, state, "planner", candidate.model_dump(mode="json"), draft_source)
                await save_plan(session, run, state, candidate)
        elif planning.phase == "review":
            await review(session, project, run, state, source)
        else:
            raise HTTPException(409, "当前阶段需要人工处理，不可自动推进")
    except ExecutionChanged:
        await session.rollback()
        await session.refresh(run)
        return
    except (BudgetExceeded, HTTPException, ValueError, httpx.HTTPError, TimeoutError, OSError) as exc:
        for role in list(session.info.get("planning_steps", {})):
            await record_role(session, run, state, role, {"error": type(exc).__name__}, source if "source" in locals() else {}, status="failed")
        state.blocking_reason = (str(exc) if isinstance(exc, BudgetExceeded) else exc.detail
            if isinstance(exc, HTTPException) and isinstance(exc.detail, str) else "计划模型调用或输出校验失败，请检查配置与角色记录后重试")
        move(run, "blocked")
        code = exc.code if isinstance(exc, governance.GuardStop) else "LIMIT_REACHED" if isinstance(exc, BudgetExceeded) else (
            "POLICY_DENIED" if isinstance(exc, HTTPException) and exc.status_code in {401, 403, 404} else "TOOL_FAILED")
        governance.stop_record(planning, code, state.blocking_reason,
            exc.next_step if isinstance(exc, governance.GuardStop) else "检查错误影响，修复问题后主动重试。",
            resumable=code in {"TOOL_FAILED", "REVIEW_BLOCKED", "EVIDENCE_CALL_LIMIT"})
        await append(session, run, "planning_blocked", {"error": type(exc).__name__, "reason": state.blocking_reason})
    finally:
        model_scope.reset(token)
    store(run, state)
    await governance.journal_stop(session, run, planning)
    await sync_run(session, run)
    await session.flush()


async def advance(session, run, *, one_node=False):
    async with execution_scope(session, run):
        if run.status == "pending":
            move(run, "running")
        while run.status == "running":
            await advance_round(session, run)
            if one_node:
                break
    return run


def render(plan, revision, report=None):
    lines = [f"# {plan.title}", f"\n计划版本：{revision}",
        "\n本平台交付实施计划；具体实施及实际成果验收由项目人员负责。以下任务均为待人员实施的安排，不表示已完成。",
        "\n## 目标", plan.goal, "\n## 范围", plan.scope, "\n## 范围边界", *["- " + s for s in plan.exclusions], "\n## 实施任务"]
    for task in plan.tasks:
        lines += [f"\n### {task.id} {task.title}", f"责任角色：{task.owner_role}；指定人员：{task.assignee_id or '待项目确认'}。",
            "需求：" + "、".join(task.requirement_ids), "前置任务：" + ("、".join(task.depends_on) or "无"),
            task.description, f"工作量：{task.effort_days} 人日；预计工期：{task.duration_days} 个工作日。",
            "估算依据：" + task.estimate_basis, "交付物：" + task.deliverable, "验收标准：", *["- " + a for a in task.acceptance]]
    lines += ["\n## 里程碑", *[f"- {m.title}（{'、'.join(m.task_ids)}）：{m.criteria}" for m in plan.milestones],
        "\n## 假设与待核实事项", *["- " + a for a in plan.assumptions], "\n## 风险", *["- " + r for r in plan.risks],
        "\n## 证据引用", *["- " + e for e in plan.evidence_ids]]
    if report:
        lines += ["\n## 程序风险报告", "规则版本：" + report.rule_version,
            "风险报告校验值：" + report.report_hash,
            "\n### 阻塞项", *["- " + r.detail for r in report.blockers],
            "\n### 警告与待核实事项", *["- " + r.detail for r in report.warnings]]
    return "\n".join(lines)


async def deliver(session, run, state):
    await checks.current_review(session, run, state)
    planning = state.planning
    content = render(planning.plan, planning.revision, planning.risk_report)
    from backend.artifacts import digest
    artifact = ProjectArtifact(tenant_id=run.tenant_id, project_id=run.project_id, run_id=run.id,
        kind="implementation_plan", title=planning.plan.title, version=planning.revision, checksum=digest(content), content=content)
    session.add(artifact)
    await session.flush()
    from backend.storage import persist
    try:
        await persist(artifact)
    except Exception as exc:
        raise HTTPException(503, "交付物保存失败，本轮尚未交付，可修复存储后重试确认。") from exc
    # Storage may yield while membership/authorization changes. Recheck before publication.
    await actor(session, run)
    await checks.current_review(session, run, state)
    from backend.config import get_settings
    if get_settings().rag_mode == "real":
        from backend.retrieval_sources import sync_artifact
        await sync_artifact(session, artifact)
    planning.artifact_id, planning.phase = artifact.id, "deliver"
    await append(session, run, "planning_delivery", {"plan_hash": planning.plan_hash, "artifact_id": artifact.id,
        "review_snapshot_id": planning.review_snapshot_id, "planning_only": True,
        "risk_report_hash": planning.risk_report.report_hash, "rule_version": governance.VERSION})
    move(run, "succeeded")
    governance.stop_record(planning, "GOAL_REACHED", "当前版本计划已确认并交付。", "具体实施及实际成果验收由项目人员负责。")
    # Do not mark the business project completed: its people still have to implement.
    store(run, state)
    await sync_run(session, run)
