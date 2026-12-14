"""Live authorization, provenance and deterministic plan checks."""
import re

from fastapi import HTTPException
from sqlalchemy import select

from backend.models import KnowledgeDocument
from backend.project_planning.schemas import KIND, Issue, Requirement
from backend.run_snapshots import RunSnapshot, checksum, verify
from backend.schemas import PlanningGraphState

ACTIVE = ("pending", "running", "preparing_materials", "waiting_approval", "blocked")


async def project_materials(session, project):
    # Document versions are scoped to their project. No LIMIT or user selection
    # may hide an uploaded source; inactive/obsolete versions are not current.
    documents = list(await session.scalars(select(KnowledgeDocument).where(
        KnowledgeDocument.project_id == project.id, KnowledgeDocument.tenant_id == project.tenant_id,
        KnowledgeDocument.active.is_(True)).order_by(KnowledgeDocument.title, KnowledgeDocument.version.desc(), KnowledgeDocument.id)))
    latest = {}
    for document in documents:
        latest.setdefault(document.title, document)
    return list(latest.values())


async def material_catalog(session, project):
    documents = await project_materials(session, project)
    items = [{"id": d.id, "title": d.title, "version": d.version, "ready": bool(d.body.strip()),
        "characters": len(d.body), "status": d.index_status} for d in documents]
    return {"selection": "all", "count": len(items), "ready_count": sum(item["ready"] for item in items),
        "documents": items}


async def source_manifest(session, project, identifiers=()):
    # Retain validation for old clients without allowing a subset to narrow input.
    for identifier in dict.fromkeys(map(str, identifiers)):
        doc = await session.get(KnowledgeDocument, identifier)
        if not doc or doc.tenant_id != project.tenant_id or doc.project_id != project.id or not doc.active:
            raise HTTPException(404, "项目资料不存在或不在当前授权范围内")
    documents = await project_materials(session, project)
    pending = [d for d in documents if not d.body.strip()]
    if pending:
        raise HTTPException(409, f"还有 {len(pending)} 份项目资料尚未解析完成，请在项目文档页处理后刷新；本轮不会跳过这些资料。")
    return [{"id": d.id, "version": d.version, "hash": checksum(d.body), "title": d.title} for d in documents]


def state_for(run):
    state = PlanningGraphState.model_validate(run.state)
    if run.workflow_kind != KIND or state.planning is None:
        raise HTTPException(409, "该接口仅适用于七 Agent 计划编制")
    return state


async def sources(session, run, *, locked=False):
    result = []
    for ref in state_for(run).planning.source_manifest:
        doc = await session.get(KnowledgeDocument, ref["id"], populate_existing=True, with_for_update=locked)
        if (not doc or doc.tenant_id != run.tenant_id or doc.project_id != run.project_id or not doc.active
                or doc.version != ref["version"] or checksum(doc.body) != ref["hash"]):
            raise HTTPException(409, "计划引用资料已变化或不可用，请取消本轮并选择最新资料重新编制")
        newer = await session.scalar(select(KnowledgeDocument.id).where(
            KnowledgeDocument.tenant_id == doc.tenant_id, KnowledgeDocument.project_id == doc.project_id,
            KnowledgeDocument.title == doc.title, KnowledgeDocument.active.is_(True),
            KnowledgeDocument.version > doc.version).limit(1))
        if newer:
            raise HTTPException(409, "计划引用资料已有新版本，请重新编制")
        result.append(doc)
    if state_for(run).planning.source_selection == "all":
        from backend.models import Project
        project = await session.get(Project, run.project_id)
        current = await project_materials(session, project)
        if {d.id for d in current} != {d.id for d in result}:
            raise HTTPException(409, "项目资料已新增或更新，请重新制定计划以纳入全部当前资料。")
    return result


def requirements(text, acceptance):
    parts = [part.strip() for part in re.split(r"[。；;\n]+", text) if part.strip()]
    if acceptance.strip():
        parts.append("项目验收要求：" + acceptance.strip())
    if len(parts) > 20:
        # Keep all source content rather than silently discarding requirements.
        parts = [text, "项目验收要求：" + acceptance] if acceptance.strip() else [text]
    return [Requirement(id=f"R{i + 1}", text=part) for i, part in enumerate(parts)]


def evidence_ids(source):
    return {source["input_id"], *[d["id"] for d in source["documents"]], *source["answer_refs"],
        *source["analysis_refs"].values(), *source.get("evidence_refs", []), *source.get("material_evidence_ids", [])}


def validate_analysis(role, result, source):
    known = evidence_ids(source)
    if any(not set(f.evidence_ids) <= known for f in result.findings):
        raise HTTPException(422, "专业分析引用了不属于当前计划的证据")
    if any(q.role != role or not q.id.startswith(role + "_") for q in result.questions):
        raise HTTPException(422, "专业分析的问题必须绑定本角色及稳定 ID")
    if len({q.id for q in result.questions}) != len(result.questions):
        raise HTTPException(422, "专业分析的问题 ID 重复")
    if any(not set(q.requirement_ids) <= {r["id"] for r in source["requirement_items"]} for q in result.questions):
        raise HTTPException(422, "问题引用了不存在的需求")


async def plan_issues(session, project, plan, source, *, locked=False):
    known = {r["id"] for r in source["requirement_items"]}
    covered = {identifier for task in plan.tasks for identifier in task.requirement_ids}
    issues = []
    if known != covered:
        issues.append(Issue(target="planner", rule_code="REQUIREMENT_COVERAGE", detail="计划未完整覆盖原始需求或引用了不存在的需求编号。", requirement_ids=sorted(known - covered)))
    if not set(plan.evidence_ids) <= evidence_ids(source):
        issues.append(Issue(target="planner", rule_code="EVIDENCE_SCOPE", detail="计划引用了当前输入及专业分析之外的证据。"))
    from backend.project_task_routes import participants
    if locked:
        from backend.models import ProjectCollaboration
        await session.scalars(select(ProjectCollaboration).where(ProjectCollaboration.project_id == project.id)
            .order_by(ProjectCollaboration.id).with_for_update())
    member_query = participants(project)
    if locked:
        member_query = member_query.with_for_update()
    members = set(await session.scalars(member_query))
    if any(task.assignee_id and str(task.assignee_id) not in members for task in plan.tasks):
        issues.append(Issue(target="planner", rule_code="ASSIGNEE_INACTIVE", detail="任务指定了不属于当前项目有效成员的人员。"))
    if any(re.search(r"agent|智能体|机器人|AI\s*助手|平台自动", task.owner_role, re.I) for task in plan.tasks):
        issues.append(Issue(target="planner", rule_code="IMPLEMENTATION_BOUNDARY", detail="实施任务必须交给项目人员，不能把本平台 Agent 指定为实际实施责任人。"))
    return issues


async def current_plan(session, run, state):
    planning = state.planning
    row = await session.get(RunSnapshot, planning.plan_snapshot_id) if planning.plan_snapshot_id else None
    if not row or row.kind != "planning_plan":
        raise HTTPException(409, "当前计划快照不存在")
    verify(row, run)
    if row.content_hash != planning.plan_hash or row.payload["input_hash"] != planning.input_hash or row.payload["plan"] != planning.plan.model_dump(mode="json"):
        raise HTTPException(409, "计划内容、证据与当前版本不一致")
    return row


async def current_review(session, run, state, *, locked=True):
    planning = state.planning
    await current_plan(session, run, state)
    row = await session.get(RunSnapshot, planning.review_snapshot_id) if planning.review_snapshot_id else None
    if not row:
        raise HTTPException(409, "缺少独立计划复核")
    verify(row, run)
    if (row.kind != "planning_review" or row.payload["plan_hash"] != planning.plan_hash
            or planning.review_plan_hash != planning.plan_hash or row.payload["result"]["verdict"] != "pass"):
        raise HTTPException(409, "当前版本计划尚未通过独立复核")
    from backend.models import Project
    from backend.project_planning import governance
    from backend.project_planning.service import source_context
    await sources(session, run, locked=locked)
    source = await source_context(session, run, state)
    project = await session.get(Project, run.project_id, populate_existing=True, with_for_update=locked)
    if not project or project.deleted_at or locked and project.lifecycle_status in {"cancelled", "archived", "completed"}:
        raise HTTPException(409, "项目当前状态不允许确认或交付计划")
    issues = await plan_issues(session, project, planning.plan, source, locked=locked)
    report = await governance.risk_report(session, run, planning, source, issues)
    if report.blockers:
        raise HTTPException(409, {"code": "PLAN_BLOCKED", "blockers": [r.model_dump() for r in report.blockers]})
    if (not planning.risk_report or row.payload.get("risk_report_hash") != report.report_hash
            or planning.risk_report.report_hash != report.report_hash or row.payload.get("rule_version") != governance.VERSION):
        raise HTTPException(409, "风险或规则版本已变化，必须重新复核")
    return row
