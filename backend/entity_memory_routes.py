"""Typed private memory editing and live business entity inspection."""
import json
import time
from typing import Literal, cast
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from backend import entity_memory as memory
from backend.chat_models import MemoryItem
from backend.chat_routes import customer, owned
from backend.db import get_session
from backend.entity_memory_fields import FIELDS, validate_value
from backend.entity_memory_models import MemoryAssertion, MemoryAssertionRevision
from backend.memory_items import authorize_scope, commit, enabled
from backend.models import uid
from backend.security import Principal

router = APIRouter(prefix="/api/chat/entity-memory", tags=["entity memory"])


class AssertionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    entity_type: Literal["user", "repository", "local_task", "contact", "organization"] = "user"
    reference_id: str | None = Field(default=None, max_length=80)
    name: str = Field(default="", max_length=160)
    field: str = Field(max_length=100)
    value: str | list[str] | dict[str, str]
    scope: Literal["user", "workspace", "project", "conversation"] = "workspace"
    scope_id: str | None = None
    expected_version: int = Field(default=0, ge=0)
    expires_at: float | None = None


@router.get("")
async def inspect(project_id: UUID | None = None, conversation_id: UUID | None = None,
    user: Principal = Depends(customer), session: AsyncSession = Depends(get_session)):
    enabled()
    conversation = await owned(session, conversation_id, user, hydrate_history=False) if conversation_id else None
    if conversation and project_id and str(project_id) != conversation.project_id:
        raise HTTPException(422, "项目与对话范围不一致")
    if project_id and not conversation:
        from backend.access import accessible_project_or_404, require_project_permission
        project = await accessible_project_or_404(session, str(project_id), user)
        await require_project_permission(session, project, user, "project.view")
    from types import SimpleNamespace
    binding = conversation or SimpleNamespace(id="", project_id=str(project_id) if project_id else None)
    active = {r.id for r in await memory.applicable(session, user, binding)}
    rows = list(await session.scalars(select(MemoryAssertion).where(memory.visible(MemoryAssertion, user))
        .order_by(MemoryAssertion.recorded_at.desc())))
    assertions = []
    for row in rows:
        try:
            await memory.assert_authorized(session, row, user)
        except HTTPException:
            continue
        value = await memory.assertion_view(session, row, user=user)
        value["effective"] = row.id in active and value.get("reference_available", True)
        assertions.append(value)
    live = await memory.live_entities(session, user, project_id=str(project_id) if project_id else None,
        conversation=conversation)
    from backend.chat_repositories import grants
    return {"data": {"assertions": assertions, "live_entities": live,
        "repositories": [{"id": g.id, "name": g.name} for g in grants(user, binding.project_id).values()],
        "self_id": user.user_id,
        "entities": list({(a["entity"]["type"], a["entity"]["id"]): a["entity"] for a in sorted(assertions, key=lambda a: a["effective"])
            if a["field"] in {"contact.name", "organization.name"} and a["status"] == "confirmed"
            and (a["valid_until"] is None or a["valid_until"] > time.time())}.values()),
        "fields": [{"key": key, "label": f.label, "entity_type": f.entity_type,
            "authority": f.authority, "choices": f.choices, "kind": f.kind, "target_types": f.target_types} for key, f in FIELDS.items()]}}


@router.post("/assertions")
async def save_assertion(payload: AssertionInput, user: Principal = Depends(customer),
    session: AsyncSession = Depends(get_session)):
    enabled()
    value = validate_value(payload.field, payload.value)
    spec = FIELDS[payload.field]
    if spec.entity_type != payload.entity_type:
        raise HTTPException(422, "字段与实体类型不匹配")
    reference_id = payload.reference_id or (user.user_id if payload.entity_type == "user" else uid())
    if payload.entity_type in {"local_task", "contact", "organization"}:
        try:
            reference_id = str(UUID(reference_id))
        except ValueError:
            raise HTTPException(422, "个人记录标识无效") from None
    category = "preference" if payload.field.startswith("preference.") else "background"
    tenant_id, scope_id = await authorize_scope(session, user, payload.scope, payload.scope_id, category)
    await memory.require_entity(session, user, payload.entity_type, reference_id, payload.scope, scope_id)
    if payload.entity_type in {"contact", "organization"} and payload.field != payload.entity_type + ".name":
        from backend.entity_memory_links import local_name
        await local_name(session, user, payload.entity_type, reference_id, payload.scope, scope_id)
    if payload.entity_type == "local_task" and payload.field != "task.title":
        from backend.entity_memory_models import MemoryEntity
        if not await session.get(MemoryEntity, memory.entity_identity(user.user_id, tenant_id, "local_task", reference_id)):
            raise HTTPException(422, "请先创建临时任务内容")
    if payload.expires_at is not None and payload.expires_at <= time.time():
        raise HTTPException(422, "到期时间必须在未来")
    # Canonical keys keep legacy and typed APIs on one optimistic lock.
    key = payload.field if payload.entity_type == "user" else "entity." + reference_id + "." + payload.field.split(".", 1)[1]
    if payload.entity_type in {"contact", "organization"}:
        key = "entity." + payload.entity_type + "." + reference_id + "." + payload.field.split(".", 1)[1]
    if len(key) > 100:
        raise HTTPException(422, "实体标识过长")
    item = await session.scalar(select(MemoryItem).where(MemoryItem.user_id == user.user_id,
        MemoryItem.scope == payload.scope, MemoryItem.scope_id == scope_id, MemoryItem.key == key))
    source = {"kind": "user_confirmed", "entity_memory": {"entity_type": payload.entity_type,
        "reference_id": reference_id, "name": payload.name or ("我" if payload.entity_type == "user" else reference_id),
        "field": payload.field, "value": value}}
    content = value if payload.entity_type == "user" else json.dumps(value, ensure_ascii=False)
    if item:
        if payload.expected_version != item.version:
            raise HTTPException(409, "属性已有版本，请刷新并明确修改")
        result = await session.execute(update(MemoryItem).where(MemoryItem.id == item.id,
            MemoryItem.version == payload.expected_version).values(content=content, source=source,
                status="active", version=payload.expected_version + 1, expires_at=payload.expires_at))
        if cast(CursorResult, result).rowcount != 1:
            raise HTTPException(409, "属性已更新，请刷新")
    else:
        if payload.expected_version:
            raise HTTPException(409, "属性版本不一致")
        item = MemoryItem(user_id=user.user_id, tenant_id=tenant_id, scope=payload.scope, scope_id=scope_id,
            category=category, key=key, content=content, source=source, status="active",
            expires_at=payload.expires_at)
        session.add(item)
    await memory.sync_item(session, item, user)
    await commit(session, user)
    assertion = await session.scalar(select(MemoryAssertion).where(MemoryAssertion.memory_item_id == item.id))
    return {"data": await memory.assertion_view(session, assertion, user=user)}


async def authorized_assertion(session, user, identifier):
    row = await session.scalar(select(MemoryAssertion).where(memory.visible(MemoryAssertion, user),
        MemoryAssertion.id == str(identifier)))
    if not row:
        raise HTTPException(404, "属性不存在")
    await memory.assert_authorized(session, row, user)
    return row


@router.get("/assertions/{identifier}/revisions")
async def revisions(identifier: UUID, user: Principal = Depends(customer), session: AsyncSession = Depends(get_session)):
    enabled()
    row = await authorized_assertion(session, user, identifier)
    rows = list(await session.scalars(select(MemoryAssertionRevision).where(
        MemoryAssertionRevision.assertion_id == row.id).order_by(MemoryAssertionRevision.version.desc())))
    result = [{"version": r.version, "recorded_at": r.recorded_at, **r.payload} for r in rows]
    if FIELDS[row.field].kind == "reference":
        from backend.entity_memory_links import readable_source
        for record in result:
            record["source"] = await readable_source(session, user, record["source"], record["value"], row.scope, row.scope_id)
    return {"data": result}


@router.delete("/assertions/{identifier}")
async def forget(identifier: UUID, expected_version: int, user: Principal = Depends(customer),
    session: AsyncSession = Depends(get_session)):
    enabled()
    row = await authorized_assertion(session, user, identifier)
    result = await session.execute(update(MemoryItem).where(MemoryItem.id == row.memory_item_id,
        MemoryItem.version == expected_version, MemoryItem.status == "active")
        .values(status="revoked", version=expected_version + 1))
    if cast(CursorResult, result).rowcount != 1:
        raise HTTPException(409, "属性已更新或撤销，请刷新")
    await memory.sync_item(session, await session.get(MemoryItem, row.memory_item_id), user)
    await commit(session, user)
    return {"data": {"forgotten": True}}


class PromoteInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    conversation_id: UUID
    project_id: UUID
    expected_versions: dict[str, int] = Field(min_length=1, max_length=3)


@router.post("/tasks/{reference_id}/promote")
async def promote(reference_id: UUID, payload: PromoteInput, request: Request,
    user: Principal = Depends(customer), session: AsyncSession = Depends(get_session)):
    enabled()
    conversation = await owned(session, payload.conversation_id, user, hydrate_history=False)
    if conversation.project_id != str(payload.project_id):
        raise HTTPException(422, "请选择当前对话绑定的项目")
    from backend.models import ProjectTask
    from backend.project_task_routes import TaskInput, writable_project
    project, _ = await writable_project(session, payload.project_id, user)
    # Lock backing items before checking versions, serializing promotion and edits.
    entity_id = memory.entity_identity(user.user_id, user.tenant_id, "local_task", str(reference_id))
    items = list(await session.scalars(select(MemoryItem).join(MemoryAssertion,
        MemoryAssertion.memory_item_id == MemoryItem.id).where(MemoryAssertion.entity_id == entity_id,
            MemoryItem.user_id == user.user_id, MemoryItem.scope == "conversation",
            MemoryItem.scope_id == conversation.id, MemoryItem.status == "active").with_for_update()))
    assertions = list(await session.scalars(select(MemoryAssertion).where(MemoryAssertion.entity_id == entity_id,
        MemoryAssertion.status == "confirmed")))
    selected = {a.id: a for a in assertions if a.memory_item_id in {i.id for i in items}}
    if not selected or len(selected) != len(items) or {k: a.version for k, a in selected.items()} != payload.expected_versions:
        raise HTTPException(409, "临时任务已变更、撤销或已转入项目")
    if any(a.valid_until is not None and a.valid_until <= time.time() for a in selected.values()):
        raise HTTPException(409, "临时任务已到期")
    values = {a.field: a.value for a in selected.values()}
    if "task.title" not in values or values.get("task.status") == "done":
        raise HTTPException(422, "请填写未完成的临时任务内容")
    task_input = TaskInput(title=values["task.title"], due_date=values.get("task.due_date"))
    task = ProjectTask(project_id=project.id, tenant_id=project.tenant_id, created_by=user.user_id,
        **task_input.model_dump(mode="json"))
    session.add(task)
    await session.flush()
    for item in items:
        result = await session.execute(update(MemoryItem).where(MemoryItem.id == item.id,
            MemoryItem.version == item.version, MemoryItem.status == "active")
            .values(status="revoked", version=item.version + 1))
        if cast(CursorResult, result).rowcount != 1:
            raise HTTPException(409, "临时任务已变更")
        item.source = {**item.source, "promoted_task_id": task.id}
        await memory.sync_item(session, item, user)
    from backend.audit import audit_event
    session.add(audit_event(request, user, "project.task_created", task.id,
        {"project_id": project.id, "source": "entity_memory", "local_task_id": str(reference_id)}))
    await commit(session, user)
    return {"data": {"id": task.id, "project_id": project.id, "status": task.status}}
