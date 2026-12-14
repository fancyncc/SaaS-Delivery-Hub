"""Explicit shared-knowledge publication, revision and revocation APIs."""
import time
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend import project_memory as memory
from backend.audit import audit_event
from backend.db import get_session
from backend.models import IdempotencyRecord
from backend.project_memory_models import (
    MemoryRecallEvent,
    ProjectMemoryCandidate,
    ProjectMemoryItem,
    ProjectMemoryRevision,
)
from backend.run_snapshots import checksum
from backend.security import Principal, current_principal, idempotency_key

router = APIRouter(prefix="/api/projects/{project_id}", tags=["project memory"])


class Source(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["conversation", "document"]
    id: str = Field(min_length=1, max_length=36)
    message_id: str | None = Field(default=None, max_length=36)
    version: int | None = Field(default=None, ge=1)
    quote: str = Field(min_length=1, max_length=12000)


class Proposal(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    key: str = Field(min_length=1, max_length=100, pattern=r"^[a-z][a-z0-9_.-]*$")
    kind: Literal["constraint", "decision", "fact", "method"]
    title: str = Field(min_length=1, max_length=160)
    content: str = Field(min_length=1, max_length=12000)
    audience: Literal["project", "company"] = "project"
    applicability: dict[str, str] = Field(default_factory=dict, max_length=10)
    valid_until: float | None = None
    review_at: float | None = None
    source: Source | None = None

    @field_validator("title", "content")
    @classmethod
    def not_blank(cls, value):
        if not value.strip():
            raise ValueError("内容不能为空")
        return value.strip()

    @field_validator("applicability")
    @classmethod
    def bounded_applicability(cls, value):
        if any(len(k) > 80 or len(v) > 200 for k, v in value.items()):
            raise ValueError("适用条件过长")
        return value


class RevisionProposal(Proposal):
    expected_version: int = Field(ge=1)


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_version: int = Field(ge=1)
    expected_item_version: int = Field(default=0, ge=0)
    comment: str = Field(default="", max_length=2000)


class Revoke(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_version: int = Field(ge=1)
    reason: str = Field(min_length=1, max_length=2000)


async def replay(session, user, project, operation, key, payload):
    scope = "memory:" + operation + ":" + checksum([user.user_id, project.id])[:32]
    row = await session.scalar(select(IdempotencyRecord).where(IdempotencyRecord.tenant_id == user.tenant_id,
        IdempotencyRecord.scope == scope, IdempotencyRecord.key == key))
    if row and row.response["hash"] != checksum(payload):
        raise HTTPException(409, "相同幂等键不能用于不同内容")
    return scope, row.response["result"] if row else None


async def finish(session, request, user, project, operation, identifier, key, scope, payload, result):
    session.add(IdempotencyRecord(tenant_id=user.tenant_id, scope=scope, key=key,
        response={"hash": checksum(payload), "result": result}))
    session.add(audit_event(request, user, "memory." + operation, identifier,
        {"project_id": project.id, "version": result.get("data", {}).get("version")}))
    await session.commit()
    return result


@router.get("/memory-items")
async def items(project_id: UUID, user: Principal = Depends(current_principal), session: AsyncSession = Depends(get_session)):
    project, access = await memory.context(session, project_id, user)
    rows = list(await session.scalars(select(ProjectMemoryItem).where(ProjectMemoryItem.project_id == project.id)
        .order_by(ProjectMemoryItem.key)))
    values = []
    for row in rows:
        value = memory.view(row)
        if memory.can_see(value, user):
            value["sources_current"] = await memory.sources_current(session, row.source_refs)
            value["effective"] = value["effective"] and value["sources_current"]
            values.append(value)
    return {"data": {"items": values, "permissions": sorted(access["permissions"])}}


@router.get("/memory-candidates")
async def candidates(project_id: UUID, user: Principal = Depends(current_principal), session: AsyncSession = Depends(get_session)):
    project, access = await memory.context(session, project_id, user)
    rows = list(await session.scalars(select(ProjectMemoryCandidate).where(ProjectMemoryCandidate.project_id == project.id)
        .order_by(ProjectMemoryCandidate.created_at.desc())))
    return {"data": [dict(memory.candidate_view(row), expired=row.expires_at <= time.time(),
        can_approve="memory.approve" in access["permissions"] and (
            row.proposed_by != user.user_id or user.workspace_kind == "personal"))
        for row in rows if memory.candidate_visible(row, user, access["permissions"])]}


@router.post("/memory-candidates")
async def propose(project_id: UUID, payload: Proposal, request: Request,
                  key: str = Depends(idempotency_key), user: Principal = Depends(current_principal),
                  session: AsyncSession = Depends(get_session)):
    project, _ = await memory.context(session, project_id, user, "memory.propose", write=True)
    data = payload.model_dump(mode="json")
    scope, old = await replay(session, user, project, "propose", key, data)
    if old:
        return old
    row = await memory.propose(session, project, user, payload)
    return await finish(session, request, user, project, "propose", row.id, key, scope, data,
        {"data": memory.candidate_view(row)})


@router.patch("/memory-items/{identifier}")
async def revise(project_id: UUID, identifier: UUID, payload: RevisionProposal, request: Request,
                 key: str = Depends(idempotency_key), user: Principal = Depends(current_principal),
                 session: AsyncSession = Depends(get_session)):
    project, _ = await memory.context(session, project_id, user, "memory.propose", write=True)
    data = {"id": str(identifier), **payload.model_dump(mode="json")}
    scope, old = await replay(session, user, project, "revise", key, data)
    if old:
        return old
    item = await memory.item_or_404(session, project, identifier, user)
    if item.version != payload.expected_version or item.key != payload.key:
        raise HTTPException(409, "知识版本已变化或主题不一致")
    proposal = Proposal.model_validate(payload.model_dump(exclude={"expected_version"}))
    row = await memory.propose(session, project, user, proposal, expected_item_version=item.version)
    return await finish(session, request, user, project, "revise", row.id, key, scope, data,
        {"data": memory.candidate_view(row)})


@router.post("/memory-candidates/{identifier}/{decision}")
async def decide(project_id: UUID, identifier: UUID, decision: Literal["approve", "reject"],
                 payload: Decision, request: Request, key: str = Depends(idempotency_key),
                 user: Principal = Depends(current_principal), session: AsyncSession = Depends(get_session)):
    project, access = await memory.context(session, project_id, user,
        "memory.approve" if decision == "approve" else "memory.view", write=True)
    row = await session.scalar(select(ProjectMemoryCandidate).where(
        ProjectMemoryCandidate.id == str(identifier), ProjectMemoryCandidate.project_id == project.id)
        .execution_options(populate_existing=True))
    if not row or not memory.candidate_visible(row, user, access["permissions"]):
        raise HTTPException(404, "候选不存在")
    data = {"id": str(identifier), **payload.model_dump(mode="json")}
    scope, old = await replay(session, user, project, decision, key, data)
    if old:
        return old
    row = await memory.decide(session, project, user, row, payload, decision)
    return await finish(session, request, user, project, decision, row.id, key, scope, data,
        {"data": memory.candidate_view(row)})


@router.post("/memory-drafts/{identifier}/submit")
async def submit_draft(project_id: UUID, identifier: UUID, payload: Decision, request: Request,
                       key: str = Depends(idempotency_key), user: Principal = Depends(current_principal),
                       session: AsyncSession = Depends(get_session)):
    project, _ = await memory.context(session, project_id, user, "memory.propose", write=True)
    row = await session.scalar(select(ProjectMemoryCandidate).where(ProjectMemoryCandidate.id == str(identifier),
        ProjectMemoryCandidate.project_id == project.id, ProjectMemoryCandidate.proposed_by == user.user_id))
    if not row:
        raise HTTPException(404, "草稿不存在")
    data = {"id": str(identifier), **payload.model_dump(mode="json")}
    scope, old = await replay(session, user, project, "submit_draft", key, data)
    if old:
        return old
    await memory.submit_draft(session, project, user, row, payload.expected_version)
    return await finish(session, request, user, project, "submit_draft", row.id, key, scope, data,
        {"data": memory.candidate_view(row)})


@router.post("/memory-items/{identifier}/revoke")
async def revoke(project_id: UUID, identifier: UUID, payload: Revoke, request: Request,
                 key: str = Depends(idempotency_key), user: Principal = Depends(current_principal),
                 session: AsyncSession = Depends(get_session)):
    project, _ = await memory.context(session, project_id, user, "memory.revoke", write=True)
    data = {"id": str(identifier), **payload.model_dump(mode="json")}
    scope, old = await replay(session, user, project, "revoke", key, data)
    if old:
        return old
    row = await memory.item_or_404(session, project, identifier, user)
    if row.version != payload.expected_version or row.status != "active":
        raise HTTPException(409, "知识已变化或撤销")
    if not payload.reason.strip():
        raise HTTPException(422, "请填写撤销原因")
    row.status, row.version = "revoked", row.version + 1
    await memory.revision(session, row, user, "revoke", payload.reason.strip())
    return await finish(session, request, user, project, "revoke", row.id, key, scope, data,
        {"data": memory.view(row)})


@router.get("/memory-items/{identifier}/revisions")
async def revisions(project_id: UUID, identifier: UUID, user: Principal = Depends(current_principal),
                    session: AsyncSession = Depends(get_session)):
    project, _ = await memory.context(session, project_id, user)
    await memory.item_or_404(session, project, identifier, user)
    rows = list(await session.scalars(select(ProjectMemoryRevision).where(ProjectMemoryRevision.item_id == str(identifier),
        ProjectMemoryRevision.project_id == project.id).order_by(ProjectMemoryRevision.version.desc())))
    return {"data": [{"id": r.id, "version": r.version, "operation": r.operation, "actor_id": r.actor_id,
        "created_at": r.created_at, "reason": r.reason, "payload": r.payload}
        for r in rows if memory.can_see(r.payload, user)]}


@router.get("/memory-usage")
async def usage(project_id: UUID, user: Principal = Depends(current_principal), session: AsyncSession = Depends(get_session)):
    project, _ = await memory.context(session, project_id, user)
    # Usage of a private conversation remains private, even to project approvers.
    rows = list(await session.scalars(select(MemoryRecallEvent).where(MemoryRecallEvent.project_id == project.id,
        MemoryRecallEvent.user_id == user.user_id).order_by(MemoryRecallEvent.created_at.desc()).limit(50)))
    return {"data": [{"id": r.id, "purpose": r.purpose, "conversation_id": r.conversation_id,
        "run_id": r.run_id, "selected": r.selected, "created_at": r.created_at} for r in rows]}
