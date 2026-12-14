"""Project brief editing, independent of plan generation and execution tools."""
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.access import accessible_project_or_404, require_project_permission
from backend.audit import audit_event
from backend.config import get_settings
from backend.db import get_session
from backend.models import AgentRun, ProjectDocument
from backend.project_planning.checks import ACTIVE
from backend.project_planning.schemas import KIND
from backend.schemas import ProjectCreate
from backend.security import Principal, current_principal

router = APIRouter(prefix="/api", tags=["project brief"])


class ProjectRevision(ProjectCreate):
    expected_version: int = Field(ge=1)


@router.patch("/projects/{project_id}")
async def revise_project(project_id: UUID, payload: ProjectRevision, request: Request,
    user: Principal = Depends(current_principal), session: AsyncSession = Depends(get_session)):
    project = await accessible_project_or_404(session, str(project_id), user)
    await require_project_permission(session, project, user, "project.edit")
    await session.refresh(project, with_for_update=True)
    if project.lifecycle_status in {"completed", "archived", "cancelled"}:
        raise HTTPException(409, "已完成、归档或取消的项目为只读")
    if project.version != payload.expected_version:
        raise HTTPException(409, "项目已更新，请刷新后重试")
    active = await session.scalar(select(AgentRun.id).where(AgentRun.project_id == project.id,
        AgentRun.workflow_kind == KIND, AgentRun.status.in_(ACTIVE)).limit(1))
    if active:
        raise HTTPException(409, "请先取消本轮计划编制，再修改项目资料并重新编制")
    doc = await session.scalar(select(ProjectDocument).where(ProjectDocument.project_id == project.id))
    if doc is None:
        raise HTTPException(409, "项目文书缺失")
    before = dict(doc.content)
    values = payload.model_dump(mode="json", exclude={"expected_version", "company_id", "assisting_company_id", "customer_name"})
    project.name, project.requirements_text = payload.name, payload.requirements_text
    project.version += 1
    doc.content = {**doc.content, **values, "customer_name": project.customer_name}
    if get_settings().rag_mode == "real":
        from backend.retrieval_sources import sync_project
        await sync_project(session, project)
    session.add(audit_event(request, user, "project.details_revised", project.id, {"before": before, "after": doc.content}))
    await session.commit()
    return {"data": {"id": project.id, "version": project.version}}
