import asyncio
import re
from datetime import UTC, datetime
from uuid import UUID

import httpx
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.access import accessible_project_or_404, project_access, require_project_permission
from backend.audit import audit_event
from backend.config import get_settings
from backend.db import get_session
from backend.execution import dispatch
from backend.models import AgentRun, Approval, IdempotencyRecord, Project, Tenant
from backend.project_planning import checks, governance, service
from backend.project_planning.schemas import (
    KIND,
    LABELS,
    ROLE_NAMES,
    ROLES,
    Answers,
    BudgetAdjustment,
    Decision,
    EditPlan,
    EvidenceRequest,
    Feedback,
    ManualResolution,
    PlanningState,
    Review,
    Start,
    UsageReconciliation,
    Versioned,
)
from backend.run_snapshots import append, capture, checksum
from backend.schemas import PlanningGraphState
from backend.security import Principal, current_principal, idempotency_key
from backend.state_machine import transition_project

router = APIRouter(prefix="/api", tags=["project planning"])


async def context(session, run_id, user, permission="run.view", *, locked=False):
    query = select(AgentRun).where(AgentRun.id == str(run_id))
    if locked:
        query = query.with_for_update().execution_options(populate_existing=True)
    run = await session.scalar(query)
    if not run or run.workflow_kind != KIND:
        raise HTTPException(404, "计划编制记录不存在")
    project = await accessible_project_or_404(session, run.project_id, user)
    await require_project_permission(session, project, user, permission)
    await checks.sources(session, run)
    return run, project


def scope(user, operation, resource):
    return "planning:" + operation + ":" + checksum([user.user_id, str(resource)])[:32]


async def replay(session, user, operation, resource, key, payload):
    row = await session.scalar(select(IdempotencyRecord).where(IdempotencyRecord.tenant_id == user.tenant_id,
        IdempotencyRecord.scope == scope(user, operation, resource), IdempotencyRecord.key == key))
    if row:
        if row.response["request_hash"] != checksum(payload.model_dump(mode="json")):
            raise HTTPException(409, "相同幂等键不能用于不同内容")
        return row.response["response"]
    return None


def version(run, payload):
    if run.version != payload.expected_version:
        raise HTTPException(409, "计划版本已变化，请刷新后重试；你的输入尚未保存")


async def view(session, run, project, user):
    await checks.sources(session, run)
    state = checks.state_for(run)
    planning = state.planning
    access = await project_access(session, project, user)
    perms = set(access["permissions"])
    actions = []
    if run.status == "preparing_materials":
        if (planning.questions or planning.clarification_questions) and "project.task.write" in perms:
            actions.append("answer")
        if planning.awaiting_resume and not planning.questions and "run.start" in perms:
            actions.append("continue")
        if planning.phase == "confirm" and "run.start" in perms:
            actions += ["edit", "submit", "feedback"]
    if run.status == "blocked" and "run.retry" in perms:
        actions.append("retry")
        if planning.plan and "run.start" in perms:
            actions.append("edit")
    if run.status == "blocked" and planning.clarification_questions and "project.task.write" in perms:
        actions.append("answer")
    if run.status in {"blocked", "preparing_materials"}:
        if "approval.decide" in perms:
            actions.append("resolve_issue")
        if "run.start" in perms and user.tenant_id == run.tenant_id and (
            user.company_role_code == "company_admin" or user.workspace_kind == "personal"):
            actions.append("adjust_budget")
        if "run.start" in perms:
            actions.append("lookup_evidence")
    if run.status in checks.ACTIVE and "run.cancel" in perms:
        actions.append("cancel")
    owner = await session.get(Tenant, project.tenant_id)
    self_confirm = bool(owner and owner.kind == "personal" and owner.personal_owner_id == user.user_id)
    if run.started_by == user.user_id and not self_confirm:
        actions = [a for a in actions if a != "resolve_issue"]
    if run.status == "waiting_approval":
        if "approval.decide" in perms and (run.started_by != user.user_id or self_confirm):
            actions += ["confirm", "reject"]
    if run.status == "succeeded" and "run.start" in perms:
        actions.append("revise")
    approval = await session.get(Approval, planning.approval_id) if planning.approval_id else None
    from backend.execution_journal import ExecutionEvent
    events = list(await session.scalars(select(ExecutionEvent).where(ExecutionEvent.execution_id == run.id,
        ExecutionEvent.kind == "step").order_by(ExecutionEvent.sequence)))
    actual = {event.role: event for event in events}
    roles = []
    for role in ROLES:
        rows = [row for row in planning.history if row["role"] == role]
        latest = rows[-1] if rows else None
        selected = role not in {"business", "product", "data", "resources"} or bool(planning.routing and role in planning.routing.roles)
        active_role = run.status == "running" and (planning.phase == "route" and role == "coordinator"
            or planning.phase == "analyze" and selected and role in {"business", "product", "data", "resources"} and role not in planning.analyses
            or planning.phase == "draft" and role == "planner" or planning.phase == "review" and role == "reviewer")
        role_status = "running" if active_role else latest["status"] if latest else "pending" if selected else "skipped"
        if run.status == "preparing_materials" and any(q.role == role for q in planning.questions):
            role_status = "waiting_information"
        elif run.status == "preparing_materials" and planning.phase == "analyze" and selected and role in {"business", "product", "data", "resources"} and role not in planning.analyses:
            role_status = "waiting_resume"
        recorded = actual.get(role)
        if recorded and active_role:
            role_status = recorded.status if recorded.status in {"running", "validating"} else "pending" if role not in planning.analyses and role in {"business", "product", "data", "resources"} else recorded.status
        roles.append({"id": role, "name": ROLE_NAMES[role], "status": role_status,
            "reason": "本轮总控未选用此分析角色" if not selected else "", "calls": len(rows),
            "duration_ms": recorded.detail.get("duration_ms") if recorded else None, "analysis": planning.analyses.get(role), "snapshot_id": latest["snapshot_id"] if latest else None})
    live_report = planning.risk_report
    if planning.plan:
        source = await service.source_context(session, run, state)
        live_report = await governance.risk_report(session, run, planning, source,
            await checks.plan_issues(session, project, planning.plan, source))
    if live_report and (live_report.blockers or not planning.risk_report or live_report.report_hash != planning.risk_report.report_hash):
        actions = [action for action in actions if action not in {"submit", "confirm"}]
    return {"id": run.id, "project_id": run.project_id, "workflow_kind": KIND, "planning_only": True,
        "run_number": run.run_number,
        "version": run.version, "status": run.status, "phase": planning.phase, "mode": planning.mode,
        "step": {"route": 2, "analyze": 3, "draft": 4, "review": 5, "confirm": 5, "deliver": 6}[planning.phase],
        "steps": LABELS, "roles": roles, "routing": planning.routing, "questions": planning.questions,
        "clarification_questions": planning.clarification_questions or planning.questions,
        "awaiting_resume": planning.awaiting_resume,
        "answers": planning.answers, "plan": planning.plan, "revision": planning.revision,
        "plan_hash": planning.plan_hash, "review": planning.review, "history": planning.history,
        "model_review": planning.model_review, "risk_report": live_report,
        "control": await governance.public_control(session, run, planning),
        "feedback": planning.feedback, "revision_request": planning.revision_request,
        "repair_count": planning.repair_count, "max_repairs": planning.max_repairs,
        "previous_run_id": planning.previous_run_id, "artifact_id": planning.artifact_id,
        "approval": {"id": approval.id, "version": approval.version, "status": approval.status} if approval else None,
        "blocking_reason": state.blocking_reason, "allowed_actions": actions,
        "budget": {"rounds": planning.rounds, "max_rounds": planning.max_rounds,
                   "reserved": state.agent.tokens_reserved, "actual": state.agent.tokens_actual}}


async def finish(session, request, user, operation, resource, key, payload, run):
    from backend.execution_journal import sync_run
    await governance.journal_stop(session, run, checks.state_for(run).planning)
    await sync_run(session, run)
    project = await session.get(Project, run.project_id)
    response = jsonable_encoder({"data": await view(session, run, project, user)})
    session.add(IdempotencyRecord(tenant_id=user.tenant_id, scope=scope(user, operation, resource), key=key,
        response={"request_hash": checksum(payload.model_dump(mode="json")), "response": response}))
    session.add(audit_event(request, user, "planning." + operation, run.id, {"version": run.version, "phase": run.current_node}))
    await session.commit()
    return response


@router.post("/projects/{project_id}/planning-runs")
async def start(project_id: UUID, payload: Start, request: Request, background_tasks: BackgroundTasks, user: Principal = Depends(current_principal),
                key: str = Depends(idempotency_key), session: AsyncSession = Depends(get_session)):
    project = await accessible_project_or_404(session, str(project_id), user)
    await require_project_permission(session, project, user, "run.start")
    await session.refresh(project, with_for_update=True)
    old = await replay(session, user, "start", project_id, key, payload)
    if old:
        await context(session, old["data"]["id"], user)
        return old
    if project.version != payload.expected_project_version:
        raise HTTPException(409, "项目版本已变化，请刷新")
    if project.lifecycle_status in {"completed", "cancelled", "archived"}:
        raise HTTPException(409, "当前项目状态不能编制计划")
    if await session.scalar(select(AgentRun.id).where(AgentRun.project_id == project.id, AgentRun.workflow_kind == KIND, AgentRun.status.in_(checks.ACTIVE))):
        raise HTTPException(409, "项目已有活动流程，请处理或取消后再编制")
    previous = None
    if payload.previous_run_id:
        prior, prior_project = await context(session, payload.previous_run_id, user)
        if prior_project.id != project.id or prior.status != "succeeded":
            raise HTTPException(409, "只能基于当前项目已交付的计划创建修订")
        if not payload.feedback.strip():
            raise HTTPException(422, "请说明事实变化、实施反馈或计划修改要求")
        previous = checks.state_for(prior).planning
    from backend.project_planning.checks import source_manifest
    refs = await source_manifest(session, project, payload.source_ids)
    number = (await session.scalar(select(func.max(AgentRun.run_number)).where(AgentRun.project_id == project.id)) or 0) + 1
    settings = get_settings()
    planning = PlanningState(mode="demo" if payload.mode == "demo" or settings.model_mode == "deterministic" else "real",
        source_manifest=refs, source_selection="all", revision=previous.revision + 1 if previous else 1,
        previous_run_id=str(payload.previous_run_id) if previous else None,
        previous_plan=previous.plan.model_dump(mode="json") if previous else None,
        feedback=[payload.feedback] if payload.feedback.strip() else [],
        changes=[*(previous.changes if previous else []), *([payload.feedback] if payload.feedback.strip() else [])],
        max_rounds=settings.planning_max_rounds, max_repairs=settings.planning_max_repairs)
    run = AgentRun(tenant_id=project.tenant_id, project_id=project.id, workflow_kind=KIND, run_number=number,
        started_by=user.user_id, trace_id=request.state.trace_id, current_node="planning_route")
    session.add(run)
    await session.flush()
    # Quota policy is frozen at creation. Project and tenant scopes survive new versions.
    await governance.initialize(session, run, state := PlanningGraphState(
        project_id=UUID(project.id), run_id=UUID(run.id), planning=planning, status=run.status))
    transition_project(project, "in_progress")
    run.state = state.model_dump(mode="json")
    original = await capture(session, run, project)
    setup = await append(session, run, "planning_setup", planning.model_dump(mode="json"))
    planning.input_hash = checksum([original.content_hash, setup.content_hash])
    service.store(run, state)
    await dispatch(session, run, background=background_tasks)
    return await finish(session, request, user, "start", project_id, key, payload, run)


@router.get("/planning-runs/{run_id}")
async def get(run_id: UUID, user: Principal = Depends(current_principal), session: AsyncSession = Depends(get_session)):
    run, project = await context(session, run_id, user)
    return {"data": await view(session, run, project, user)}


@router.get("/planning-runs/{run_id}/workspace")
async def get_workspace(run_id: UUID, user: Principal = Depends(current_principal), session: AsyncSession = Depends(get_session)):
    from backend.project_planning.presentation import workspace
    run, project = await context(session, run_id, user)
    return {"data": await workspace(session, run, project)}


@router.get("/planning-runs/{run_id}/evidence/{evidence_id}")
async def get_evidence(run_id: UUID, evidence_id: UUID, user: Principal = Depends(current_principal), session: AsyncSession = Depends(get_session)):
    from backend.project_planning.presentation import evidence_detail
    run, project = await context(session, run_id, user)
    return {"data": await evidence_detail(session, run, str(evidence_id))}


@router.get("/planning-runs/{run_id}/plans/{snapshot_id}")
async def get_saved_plan(run_id: UUID, snapshot_id: UUID, user: Principal = Depends(current_principal), session: AsyncSession = Depends(get_session)):
    from backend.run_snapshots import RunSnapshot, verify
    run, project = await context(session, run_id, user)
    row = await session.get(RunSnapshot, str(snapshot_id))
    if not row or row.run_id != run.id or row.tenant_id != run.tenant_id or row.kind != "planning_plan":
        raise HTTPException(404, "本轮方案版本不存在")
    verify(row, run)
    return {"data": {"plan": row.payload["plan"], "revision": row.payload["revision"], "plan_hash": row.content_hash}}


@router.get("/projects/{project_id}/planning-runs")
async def list_runs(project_id: UUID, limit: int = Query(default=25, ge=1, le=100),
                    before_run_number: int | None = Query(default=None, ge=1),
                    user: Principal = Depends(current_principal), session: AsyncSession = Depends(get_session)):
    from backend.project_planning.presentation import summary
    project = await accessible_project_or_404(session, str(project_id), user)
    await require_project_permission(session, project, user, "run.view")
    query = select(AgentRun).where(AgentRun.project_id == project.id, AgentRun.tenant_id == project.tenant_id, AgentRun.workflow_kind == KIND)
    latest_id = await session.scalar(query.with_only_columns(AgentRun.id).order_by(AgentRun.run_number.desc()).limit(1))
    if before_run_number is not None:
        query = query.where(AgentRun.run_number < before_run_number)
    rows = list(await session.scalars(query.order_by(AgentRun.run_number.desc()).limit(limit + 1)))
    result = []
    for row in rows[:limit]:
        item = {"id": row.id, "run_number": row.run_number, "status": row.status,
            "created_at": row.created_at.isoformat(), "updated_at": row.updated_at.isoformat()}
        try:
            await checks.sources(session, row)
        except HTTPException:
            item.update({"readable": False, "reason": "引用资料已失效，无法查看派生方案"})
        else:
            planning = checks.state_for(row).planning
            item.update({"readable": True, "summary": summary(row), "revision": planning.revision,
                "previous_run_id": planning.previous_run_id, "artifact_id": planning.artifact_id,
                "feedback": planning.feedback})
        result.append(item)
    return {"data": {"items": result, "latest_run_id": latest_id,
        "next_before": rows[limit - 1].run_number if len(rows) > limit else None}}


@router.post("/planning-runs/{run_id}/answers")
async def answer(run_id: UUID, payload: Answers, request: Request, key: str = Depends(idempotency_key),
                 user: Principal = Depends(current_principal), session: AsyncSession = Depends(get_session)):
    run, project = await context(session, run_id, user, "project.task.write", locked=True)
    old = await replay(session, user, "answers", run_id, key, payload)
    if old:
        return old
    version(run, payload)
    state = checks.state_for(run)
    planning = state.planning
    if run.status not in {"preparing_materials", "blocked"} or not (planning.questions or planning.clarification_questions):
        raise HTTPException(409, "当前没有待答问题")
    known = {q.id: q for q in planning.clarification_questions or planning.questions}
    planning.clarification_questions = list(known.values())
    if not set(payload.answers) <= known.keys() or any(not text.strip() or len(text) > 4000 for text in payload.answers.values()):
        raise HTTPException(422, "请仅回答当前问题，每项不超过 4000 字")
    row = await append(session, run, "planning_answers", {"actor_id": user.user_id, "answers": payload.answers,
        "questions": [known[identifier].model_dump(mode="json") for identifier in payload.answers]})
    planning.answer_refs.append(row.id)
    planning.input_hash = checksum([planning.input_hash, row.content_hash])
    planning.review, planning.review_snapshot_id, planning.review_plan_hash = None, None, ""
    answered = set(planning.clarification_answer_ids)
    for identifier, text in payload.answers.items():
        if re.fullmatch(r"[\s，。！？,.!?]*(?:不知道|不确定|暂不清楚|不清楚|待确认|未知|unknown|unsure)[\s，。！？,.!?]*", text, re.I):
            planning.answers.pop(identifier, None)
            answered.discard(identifier)
            continue
        planning.answers[identifier] = text.strip()
        if planning.governance_version == governance.VERSION:
            await governance.save_answer(session, run, planning, identifier, text.strip(), row.id)
        answered.add(identifier)
        planning.analyses.pop(known[identifier].role, None)
        planning.analysis_refs.pop(known[identifier].role, None)
        if known[identifier].role not in planning.routing.roles:
            planning.routing.roles.append(known[identifier].role)
    planning.clarification_answer_ids = sorted(answered)
    planning.questions = [q for q in known.values() if q.id not in answered]
    planning.awaiting_resume = not planning.questions
    if run.status == "preparing_materials":
        governance.stop_record(planning, "EVIDENCE_MISSING", "补充已保存，关键问题仍需独立核验。",
            "请继续补齐信息。" if planning.questions else "请主动继续，由 Agent 核验补充内容。", resumable=True)
    service.store(run, state)
    return await finish(session, request, user, "answers", run_id, key, payload, run)


@router.post("/planning-runs/{run_id}/continue")
async def continue_planning(run_id: UUID, payload: Versioned, request: Request, background_tasks: BackgroundTasks,
                key: str = Depends(idempotency_key), user: Principal = Depends(current_principal),
                session: AsyncSession = Depends(get_session)):
    run, project = await context(session, run_id, user, "run.start", locked=True)
    old = await replay(session, user, "continue", run_id, key, payload)
    if old:
        return old
    version(run, payload)
    state = checks.state_for(run)
    planning = state.planning
    if run.status != "preparing_materials" or not planning.awaiting_resume or planning.questions:
        raise HTTPException(409, "请先提交全部所需补充信息，再继续执行 Agent")
    await service.actor(session, run)
    await governance.require_resume(session, run, planning)
    planning.awaiting_resume = False
    planning.stop = None
    planning.clarification_questions = []
    planning.clarification_answer_ids = []
    planning.phase = "analyze"
    await append(session, run, "planning_continue", {"actor_id": user.user_id, "answer_refs": planning.answer_refs})
    service.move(run, "running")
    service.store(run, state)
    await dispatch(session, run, background=background_tasks)
    return await finish(session, request, user, "continue", run_id, key, payload, run)


@router.put("/planning-runs/{run_id}/plan")
async def edit(run_id: UUID, payload: EditPlan, request: Request, key: str = Depends(idempotency_key),
               user: Principal = Depends(current_principal), session: AsyncSession = Depends(get_session)):
    run, project = await context(session, run_id, user, "run.start", locked=True)
    old = await replay(session, user, "edit", run_id, key, payload)
    if old:
        return old
    version(run, payload)
    state = checks.state_for(run)
    if run.status not in {"preparing_materials", "blocked"} or not state.planning.plan or state.planning.questions:
        raise HTTPException(409, "当前不能编辑计划，请先回答问题或处理待确认版本")
    await service.save_plan(session, run, state, payload.plan)
    state.blocking_reason = None
    service.move(run, "running")
    service.store(run, state)
    await dispatch(session, run)
    return await finish(session, request, user, "edit", run_id, key, payload, run)


@router.post("/planning-runs/{run_id}/submit")
async def submit(run_id: UUID, payload: Versioned, request: Request, key: str = Depends(idempotency_key),
                 user: Principal = Depends(current_principal), session: AsyncSession = Depends(get_session)):
    run, project = await context(session, run_id, user, "run.start", locked=True)
    old = await replay(session, user, "submit", run_id, key, payload)
    if old:
        return old
    version(run, payload)
    state = checks.state_for(run)
    planning = state.planning
    if run.status != "preparing_materials" or planning.phase != "confirm" or planning.questions:
        raise HTTPException(409, "当前计划不能提交确认")
    await checks.current_review(session, run, state)
    approval = Approval(tenant_id=run.tenant_id, run_id=run.id, kind="plan", requested_by=user.subject,
        payload={"planning_only": True, "plan_hash": planning.plan_hash, "input_hash": planning.input_hash,
            "review_snapshot_id": planning.review_snapshot_id, "revision": planning.revision,
            "risk_report_hash": planning.risk_report.report_hash, "rule_version": governance.VERSION})
    session.add(approval)
    await session.flush()
    planning.approval_id = approval.id
    service.move(run, "waiting_approval")
    governance.stop_record(planning, "HUMAN_CONFIRMATION", "计划已提交，等待独立人工确认。", "请有确认权限的成员审阅当前版本。", resumable=True)
    service.store(run, state)
    return await finish(session, request, user, "submit", run_id, key, payload, run)


@router.post("/planning-runs/{run_id}/confirm")
async def confirm(run_id: UUID, payload: Decision, request: Request, background_tasks: BackgroundTasks, key: str = Depends(idempotency_key),
                  user: Principal = Depends(current_principal), session: AsyncSession = Depends(get_session)):
    run, project = await context(session, run_id, user, "approval.decide", locked=True)
    old = await replay(session, user, "confirm", run_id, key, payload)
    if old:
        return old
    version(run, payload)
    state = checks.state_for(run)
    planning = state.planning
    owner = await session.get(Tenant, project.tenant_id)
    if run.started_by == user.user_id and not (owner and owner.kind == "personal" and owner.personal_owner_id == user.user_id):
        raise HTTPException(403, "公司项目的发起人不能确认自己的计划")
    approval = await session.scalar(select(Approval).where(Approval.id == planning.approval_id).with_for_update())
    if (run.status != "waiting_approval" or not approval or approval.status != "pending"
            or approval.version != payload.approval_version or approval.run_id != run.id or approval.kind != "plan"):
        raise HTTPException(409, "确认版本已变化，请刷新")
    if payload.decision == "approved":
        await checks.current_review(session, run, state)
    else:
        await checks.current_plan(session, run, state)
    expected = {"planning_only": True, "plan_hash": planning.plan_hash, "input_hash": planning.input_hash,
        "review_snapshot_id": planning.review_snapshot_id, "revision": planning.revision}
    if planning.risk_report:
        expected.update(risk_report_hash=planning.risk_report.report_hash, rule_version=governance.VERSION)
    if approval.payload != expected:
        raise HTTPException(409, "审批材料与当前计划不一致")
    if payload.decision == "rejected" and not payload.comment.strip():
        raise HTTPException(422, "退回计划必须填写具体修改意见")
    approval.status, approval.comment = payload.decision, payload.comment
    approval.decided_by, approval.decided_at = user.subject, datetime.now(UTC)
    approval.version += 1
    await append(session, run, "planning_confirmation", {"approval_id": approval.id, "actor_id": user.user_id,
        "decision": payload.decision, "plan_hash": planning.plan_hash, "comment": payload.comment})
    if payload.decision == "approved":
        await service.deliver(session, run, state)
    else:
        await service.request_revision(session, run, state, payload.comment, user.user_id)
        await dispatch(session, run, background=background_tasks)
    return await finish(session, request, user, "confirm", run_id, key, payload, run)


@router.post("/planning-runs/{run_id}/feedback")
async def feedback(run_id: UUID, payload: Feedback, request: Request, background_tasks: BackgroundTasks, key: str = Depends(idempotency_key),
                   user: Principal = Depends(current_principal), session: AsyncSession = Depends(get_session)):
    run, project = await context(session, run_id, user, "run.start", locked=True)
    old = await replay(session, user, "feedback", run_id, key, payload)
    if old:
        return old
    version(run, payload)
    state = checks.state_for(run)
    planning = state.planning
    if run.status != "preparing_materials" or planning.phase != "confirm":
        raise HTTPException(409, "仅未提交确认的计划可直接反馈；已交付计划请新建修订版本")
    if not payload.content.strip():
        raise HTTPException(422, "请填写具体计划修改意见")
    await service.request_revision(session, run, state, payload.content, user.user_id)
    await dispatch(session, run, background=background_tasks)
    return await finish(session, request, user, "feedback", run_id, key, payload, run)


@router.post("/planning-runs/{run_id}/retry")
async def retry(run_id: UUID, payload: Versioned, request: Request, key: str = Depends(idempotency_key),
                user: Principal = Depends(current_principal), session: AsyncSession = Depends(get_session)):
    run, project = await context(session, run_id, user, "run.retry", locked=True)
    old = await replay(session, user, "retry", run_id, key, payload)
    if old:
        return old
    version(run, payload)
    if run.status != "blocked":
        raise HTTPException(409, "当前计划未阻塞")
    await service.actor(session, run)
    state = checks.state_for(run)
    await governance.require_resume(session, run, state.planning)
    if state.planning.questions:
        raise HTTPException(409, "请先保存当前全部关键问题的补充信息，再重试")
    if state.planning.routing and set(state.planning.routing.roles) - state.planning.analyses.keys():
        state.planning.phase = "analyze"
    state.blocking_reason = None
    state.planning.stop = None
    service.move(run, "running")
    service.store(run, state)
    await dispatch(session, run)
    return await finish(session, request, user, "retry", run_id, key, payload, run)


@router.post("/planning-runs/{run_id}/budget-adjustments")
async def adjust_budget(run_id: UUID, payload: BudgetAdjustment, request: Request,
    key: str = Depends(idempotency_key), user: Principal = Depends(current_principal), session: AsyncSession = Depends(get_session)):
    run, _ = await context(session, run_id, user, "run.start", locked=True)
    old = await replay(session, user, "budget-adjustment", run_id, key, payload)
    if old:
        return old
    version(run, payload)
    if run.status not in {"blocked", "preparing_materials"} or user.tenant_id != run.tenant_id or not (
        user.company_role_code == "company_admin" or user.workspace_kind == "personal"):
        raise HTTPException(403, "仅空间管理员可为暂停的计划追加本轮额度")
    try:
        row = await governance.budget(session, run)
    except governance.GuardStop as exc:
        raise HTTPException(409, {"code": exc.code, "reason": str(exc)}) from exc
    increments = payload.model_dump(exclude={"expected_version", "reason"})
    if not any(increments.values()):
        raise HTTPException(422, "请填写至少一项追加额度")
    row.policy = {**row.policy, **{name: row.policy[name] + amount for name, amount in increments.items()}}
    await append(session, run, "planning_budget_adjustment", {"actor_id": user.user_id,
        "reason": payload.reason, "increments": increments, "policy": row.policy})
    state = checks.state_for(run)
    service.store(run, state)
    return await finish(session, request, user, "budget-adjustment", run_id, key, payload, run)


@router.post("/planning-runs/{run_id}/issue-resolutions")
async def resolve_issue(run_id: UUID, payload: ManualResolution, request: Request,
    key: str = Depends(idempotency_key), user: Principal = Depends(current_principal), session: AsyncSession = Depends(get_session)):
    run, project = await context(session, run_id, user, "approval.decide", locked=True)
    old = await replay(session, user, "resolve-issue", run_id, key, payload)
    if old:
        return old
    version(run, payload)
    owner = await session.get(Tenant, project.tenant_id)
    if run.status not in {"blocked", "preparing_materials"} or (
        run.started_by == user.user_id and not (owner and owner.kind == "personal" and owner.personal_owner_id == user.user_id)):
        raise HTTPException(403, "人工核验需要独立的有确认权限成员，且当前计划尚未提交")
    state = checks.state_for(run)
    planning = state.planning
    source = await service.source_context(session, run, state)
    await governance.apply_resolutions(session, run, planning,
        Review(verdict="pass", reason="由独立人工核验材料并登记解决依据。", resolutions=[payload.resolution]), checks.evidence_ids(source))
    planning.questions = [q for q in planning.questions if planning.issue_bindings.get(q.id) != payload.resolution.issue_id]
    planning.review, planning.review_snapshot_id, planning.review_plan_hash = None, None, ""
    planning.phase = "analyze" if planning.routing and set(planning.routing.roles) - planning.analyses.keys() else "draft"
    await append(session, run, "planning_manual_resolution", {"actor_id": user.user_id, **payload.resolution.model_dump()})
    service.store(run, state)
    return await finish(session, request, user, "resolve-issue", run_id, key, payload, run)


@router.post("/planning-runs/{run_id}/evidence-lookups")
async def lookup_evidence(run_id: UUID, payload: EvidenceRequest, request: Request,
    key: str = Depends(idempotency_key), user: Principal = Depends(current_principal), session: AsyncSession = Depends(get_session)):
    from backend.project_planning.evidence import lookup
    run, _ = await context(session, run_id, user, "run.start", locked=True)
    old = await replay(session, user, "lookup-evidence", run_id, key, payload)
    if old:
        return old
    version(run, payload)
    if run.status not in {"blocked", "preparing_materials"}:
        raise HTTPException(409, "当前计划不能补证")
    previous_status = run.status
    state = checks.state_for(run)
    service.move(run, "running")
    service.store(run, state)
    expected = run.version
    await session.commit()
    try:
        ref = await lookup(session, run, str(payload.gap_id), tool=payload.tool, arguments=payload.arguments)
    except asyncio.CancelledError:
        import anyio
        from sqlalchemy.ext.asyncio import async_sessionmaker

        from backend.execution_journal import sync_run
        # The temporary running state has already committed. A disconnected
        # HTTP request must not leave an execution with no worker job running.
        with anyio.CancelScope(shield=True):
            async with async_sessionmaker(session.bind, expire_on_commit=False)() as writer:
                writer.info["rls_context"] = dict(session.info.get("rls_context", {}))
                current = await writer.get(AgentRun, run.id, with_for_update=True)
                if current and current.version == expected and current.status == "running":
                    interrupted = checks.state_for(current)
                    service.move(current, "blocked")
                    interrupted.blocking_reason = "补证调用已中断，已派发次数和未结算预约继续保留。"
                    governance.stop_record(interrupted.planning, "TOOL_FAILED", interrupted.blocking_reason,
                        "可保存人工材料，或核对补证结果与剩余额度后主动重试。", resumable=True)
                    service.store(current, interrupted)
                    await governance.journal_stop(writer, current, interrupted.planning)
                    await sync_run(writer, current)
                    await writer.commit()
        raise
    except (governance.GuardStop, HTTPException, ValueError, TimeoutError, OSError, httpx.HTTPError) as exc:
        await session.rollback()
        await session.refresh(run, with_for_update=True)
        if run.version != expected or run.status != "running":
            raise HTTPException(409, "运行状态已变化") from exc
        service.move(run, "blocked")
        state.blocking_reason = str(exc) if isinstance(exc, governance.GuardStop) else "补证调用未完成，请核对工具和参数。"
        governance.stop_record(state.planning, exc.code if isinstance(exc, governance.GuardStop) else (
            "POLICY_DENIED" if isinstance(exc, HTTPException) and exc.status_code in {401, 403, 404} else "TOOL_FAILED"),
            state.blocking_reason, "可继续保存人工材料；补证失败不会被认定为事实成立。")
    else:
        await session.refresh(run, with_for_update=True)
        if run.version != expected or run.status != "running":
            raise HTTPException(409, "运行状态已变化")
        if ref:
            state.planning.evidence_refs.append(ref)
            state.planning.input_hash = checksum([state.planning.input_hash, ref])
            state.planning.review, state.planning.review_snapshot_id, state.planning.review_plan_hash = None, None, ""
            from backend.project_planning.governance_models import PlanningGap
            gap = await session.get(PlanningGap, str(payload.gap_id), populate_existing=True)
            if gap is None:
                raise HTTPException(409, "待补证问题已变化，请刷新后重试")
            gap.status = "pending_verification"
            gap.answer_hash = checksum(["evidence", ref])
            gap.verification_refs = list(dict.fromkeys([*gap.verification_refs, ref]))
            planning = state.planning
            affected = {q.role for q in planning.questions if planning.issue_bindings.get(q.id) == gap.id}
            planning.questions = [q for q in planning.questions if planning.issue_bindings.get(q.id) != gap.id]
            for role in affected:
                planning.analyses.pop(role, None)
                planning.analysis_refs.pop(role, None)
            planning.awaiting_resume = not planning.questions
            planning.phase = "analyze"
        service.move(run, previous_status)
    service.store(run, state)
    return await finish(session, request, user, "lookup-evidence", run_id, key, payload, run)


@router.post("/planning-runs/{run_id}/usage-reconciliations")
async def reconcile_usage(run_id: UUID, payload: UsageReconciliation, request: Request,
    key: str = Depends(idempotency_key), user: Principal = Depends(current_principal), session: AsyncSession = Depends(get_session)):
    from backend.project_planning.governance_models import PlanningBudget
    run, _ = await context(session, run_id, user, "run.start", locked=True)
    old = await replay(session, user, "reconcile-usage", run_id, key, payload)
    if old:
        return old
    version(run, payload)
    if run.status != "blocked" or user.tenant_id != run.tenant_id or not (
        user.company_role_code == "company_admin" or user.workspace_kind == "personal"):
        raise HTTPException(403, "仅本空间管理员可核对暂停计划的历史用量")
    row = await session.get(PlanningBudget, governance.identifier(payload.scope,
        run.project_id if payload.scope == "project" else run.tenant_id), with_for_update=True)
    if not row or row.policy.get("usage_known", False):
        raise HTTPException(409, "该范围无需历史用量核对，已知消耗不能被覆盖")
    if payload.model_calls < row.model_calls or payload.tokens < row.tokens_held:
        raise HTTPException(409, "核对结果不能减少已登记消耗")
    row.model_calls, row.tokens_held = payload.model_calls, payload.tokens
    row.policy = {**row.policy, "usage_known": True}
    await append(session, run, "planning_usage_reconciliation", {"actor_id": user.user_id, **payload.model_dump()})
    service.store(run, checks.state_for(run))
    return await finish(session, request, user, "reconcile-usage", run_id, key, payload, run)


@router.get("/projects/{project_id}/planning-sources")
async def get_planning_sources(project_id: UUID, user: Principal = Depends(current_principal), session: AsyncSession = Depends(get_session)):
    project = await accessible_project_or_404(session, str(project_id), user)
    return {"data": await checks.material_catalog(session, project)}
