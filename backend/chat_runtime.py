"""Narrow read-only tools: filter and authorize before exposing any runtime facts."""
import hashlib
import json
from datetime import UTC, datetime, timedelta, timezone

from fastapi import HTTPException
from sqlalchemy import func, select

from backend.access import accessible_project_filter, project_access
from backend.chat_runtime_query import (
    project_codes,
    references_project,
    runtime_query,
    task_filters,
)
from backend.config import get_settings
from backend.models import (
    AgentRun,
    Approval,
    Project,
    ProjectArtifact,
    ProjectDocument,
    ProjectTask,
    User,
)
from backend.project_data import LIVE_FIELDS


def today():
    # Task deadlines are calendar dates in the application's Chinese workspace.
    return datetime.now(timezone(timedelta(hours=8))).date().isoformat()


async def task_evidence(session, user, query, selection, *, entity_ids=()):
    filters = task_filters(query)
    scoped_projects = selection.with_only_columns(Project.id).order_by(None)
    conditions = [ProjectTask.project_id.in_(scoped_projects), ProjectTask.tenant_id == Project.tenant_id]
    if filters["mine"]:
        conditions.append(ProjectTask.assignee_id == user.user_id)
    if filters["status"]:
        conditions.append(ProjectTask.status == filters["status"])
    if filters["title"]:
        conditions.append(ProjectTask.title.in_({filters["title"], filters["title"].removesuffix("任务")}))
    if entity_ids:
        from sqlalchemy import or_
        conditions.append(or_(ProjectTask.id.in_(entity_ids), ProjectTask.title.in_(entity_ids)))
    overdue = (ProjectTask.due_date < today()) & (ProjectTask.status != "done")
    if filters["overdue"]:
        conditions.append(overdue)
    base = select(ProjectTask).join(Project, Project.id == ProjectTask.project_id).where(*conditions)
    total = await session.scalar(select(func.count()).select_from(base.subquery()))
    overdue_count = await session.scalar(select(func.count()).select_from(base.where(overdue).subquery()))
    # Count before paging. Never let the model count a truncated result list.
    rows = [] if filters["count_only"] else (await session.execute(base.with_only_columns(ProjectTask, Project.name, User.display_name)
        .outerjoin(User, User.id == ProjectTask.assignee_id)
        .order_by(ProjectTask.due_date.is_(None), ProjectTask.due_date, ProjectTask.id).limit(20))).all()
    return {"count": total, "overdue_count": overdue_count, "as_of_date": today(),
        "timezone": "Asia/Shanghai", "filters": filters,
        "truncated": not filters["count_only"] and total > len(rows),
        "items": [{"id": task.id, "project_id": task.project_id, "project": name, "title": task.title,
            "status": task.status, "assignee_id": task.assignee_id, "assignee": assignee,
            "due_date": task.due_date, "blocking_reason": task.blocking_reason,
            "version": task.version} for task, name, assignee in rows]}


async def runtime_evidence(session, user, query: str, project_id: str | None, *, request=None, scope_query=None, task_entities=()) -> list[dict]:
    request = request or runtime_query(query)
    if not request.fields:
        return []
    selection = select(Project).where(accessible_project_filter(user), Project.deleted_at.is_(None))
    if project_id:
        selection = selection.where(Project.id == project_id)
    # Resolve names/IDs only against authorized rows, before bounding details.
    identities = (await session.execute(selection.with_only_columns(Project.id, Project.name))).all()
    scope_query = scope_query or query
    named = [identifier for identifier, name in identities if references_project(scope_query, identifier, name)]
    codes = project_codes(scope_query)
    codes -= {code for value in task_entities for code in project_codes(value)}
    if named:
        selection = selection.where(Project.id.in_(named))
    elif codes:
        matching = [identifier for identifier, name in identities if codes & project_codes(name)]
        selection = selection.where(Project.id.in_(matching))
    total = await session.scalar(select(func.count()).select_from(selection.subquery()))
    candidates = (await session.scalars(selection.order_by(Project.created_at.desc(), Project.id).limit(6))).all()
    items = []
    for project in candidates:
        try:
            access = await project_access(session, project, user)
        except HTTPException as exc:
            if exc.status_code in {403, 404}:
                continue
            raise
        # Only use ids/names obtained from authorized rows to resolve user references.
        explicit = references_project(query, project.id, project.name)
        if project_id and project.id != project_id:
            continue
        items.append((project, access, explicit))
    if not project_id and any(explicit for _, _, explicit in items):
        items = [item for item in items if item[2]]
    details = []
    for project, access, _ in items[:6]:
        permissions = access['permissions']
        item = {"project": project.name, "project_status": project.lifecycle_status, "my_role": access['role'], "my_permissions": sorted(permissions)}
        if "owner" in request.fields and "tasks" not in request.fields:
            owner = await session.get(User, project.owner_user_id) if project.owner_user_id else None
            item["owner"] = {"id": owner.id, "name": owner.display_name} if owner else None
        live_fields = request.fields & LIVE_FIELDS.keys()
        if live_fields:
            material = await session.scalar(select(ProjectDocument).where(ProjectDocument.project_id == project.id,
                ProjectDocument.tenant_id == project.tenant_id))
            item["brief"] = {field: material.content.get(field) if material else None for field in sorted(live_fields)}
        if 'run.view' in permissions and request.fields & {"status", "approvals"}:
            run = await session.scalar(select(AgentRun).where(AgentRun.project_id == project.id, AgentRun.workflow_kind == "planning_v1").order_by(AgentRun.run_number.desc()).limit(1))
            if run:
                item['run'] = {"number": run.run_number, "status": run.status, "node": run.current_node, "page": f"/app/runs/{run.id}"}
                item['run']['workflow_kind'] = run.workflow_kind
                if run.workflow_kind == "planning_v1":
                    item['planning_only'] = True
                    item['run']['meaning'] = "本轮状态只表示计划编制与交付进度；实际实施及成果验收由项目人员负责。"
                    from backend.project_planning import checks, governance, service
                    try:
                        await checks.sources(session, run)
                        planning = checks.state_for(run).planning
                        report = planning.risk_report
                        if planning.plan:
                            source = await service.source_context(session, run, checks.state_for(run))
                            report = await governance.risk_report(session, run, planning, source,
                                await checks.plan_issues(session, project, planning.plan, source))
                        item['run']['guard'] = {"stop": planning.stop.model_dump() if planning.stop else None,
                            "blockers": [r.detail for r in report.blockers] if report else [],
                            "warnings": [r.detail for r in report.warnings] if report else []}
                    except HTTPException:
                        item['run']['guard'] = {"restricted": True, "blockers": ["计划引用资料已失效或不可用，需重新核验。"], "warnings": []}
                if run.state.get('blocking_reason'):
                    item['run']['blocking_reason'] = str(run.state['blocking_reason'])[:500]
                if 'approval.view' in permissions:
                    approvals = (await session.scalars(select(Approval).where(Approval.run_id == run.id, Approval.status == 'pending'))).all()
                    personal = user.workspace_kind == 'personal' and project.tenant_id == user.tenant_id
                    item['pending_approvals'] = [{"kind": a.kind, "version": a.version, "can_decide": 'approval.decide' in permissions and (personal or (run.started_by != user.user_id and a.requested_by not in {user.user_id, user.subject}))} for a in approvals]
        if 'artifact.view' in permissions and "status" in request.fields:
            item['artifact_count'] = await session.scalar(select(func.count()).select_from(ProjectArtifact).where(ProjectArtifact.project_id == project.id))
        details.append(item)
    s = get_settings()
    snapshot = {"scope": "仅当前账号授权范围；项目和任务计数来自数据库全范围统计，项目详情最多6条、任务详情最多20条", "workspace": user.tenant_name, "my_name": user.display_name,
                "requested_fields": sorted(request.fields), "runtime_only": request.direct,
                "company_role": user.company_role_code, "matched_projects": total, "truncated": total > len(details),
                "model_mode": s.model_mode, "model_configured": bool(s.model_base_url and s.model_name and s.model_api_key), "projects": details,
                "observed_at": datetime.now(UTC).isoformat()}
    if "tasks" in request.fields:
        snapshot["tasks"] = await task_evidence(session, user, query, selection, entity_ids=task_entities)
    body = json.dumps(snapshot, ensure_ascii=False, separators=(',', ':'))
    return [{"id": "runtime:" + hashlib.sha256(body.encode()).hexdigest()[:16], "title": "当前授权空间与项目状态",
             "text": body, "source": "只读实时查询 · " + datetime.now(UTC).isoformat(), "kind": "runtime"}]


def render_fields(snapshot, number):
    """Render actual live fields in offline mode, including exact aggregate counts."""
    fields = set(snapshot["requested_fields"])
    lines = []
    if "project_count" in fields:
        lines.append(f"本次授权范围内匹配 {snapshot['matched_projects']} 个项目。[{number}]")
    if "identity" in fields:
        lines.append(f"当前账号：{snapshot['my_name']}，空间：{snapshot['workspace']}。[{number}]")
    for project in snapshot["projects"]:
        prefix = project["project"] + "："
        if "owner" in fields and "tasks" not in fields:
            lines.append(prefix + ("负责人为" + project["owner"]["name"] if project.get("owner") else "尚未设置项目负责人") + f"。[{number}]")
        for field, value in project.get("brief", {}).items():
            display = "、".join(map(str, value)) if isinstance(value, list) else str(value) if value is not None else "未提供"
            lines.append(prefix + LIVE_FIELDS[field] + "为" + display + f"。[{number}]")
        if "approvals" in fields:
            if "pending_approvals" in project:
                lines.append(prefix + f"本轮有 {len(project['pending_approvals'])} 项待审批。[{number}]")
            elif "run.view" in project["my_permissions"] and "approval.view" in project["my_permissions"] and "run" not in project:
                lines.append(prefix + f"尚无计划编制运行，没有本轮待审批事项。[{number}]")
            else:
                lines.append(prefix + f"本轮未取得审批信息，不能据此判断没有待审批事项。[{number}]")
        if "identity" in fields:
            lines.append(prefix + f"我的项目角色为 {project['my_role']}，权限包括" + "、".join(project["my_permissions"]) + f"。[{number}]")
    tasks = snapshot.get("tasks")
    if tasks:
        lines.append(f"符合本轮查询条件的任务共 {tasks['count']} 项，其中逾期未完成 {tasks['overdue_count']} 项"
            + f"（按 {tasks['as_of_date']}，Asia/Shanghai 计算）。[{number}]")
        labels = {"todo": "未开始", "in_progress": "进行中", "blocked": "已阻塞", "pending_review": "待审核",
            "changes_requested": "待修改", "done": "已完成"}
        for task in tasks["items"]:
            lines.append(f"{task['project']} · {task['title']}：负责人 {task['assignee'] or '未分配'}，"
                + f"截止日期 {task['due_date'] or '未设置'}，状态 {labels.get(task['status'], task['status'])}。[{number}]")
            if "blocking_reason" in fields:
                lines.append(f"该任务登记的阻塞原因：{task['blocking_reason'] or '系统尚未登记'}。[{number}]")
        if tasks["truncated"]:
            lines.append("任务详情仅展示前20项，上述数量已统计全部匹配任务。")
    return lines
