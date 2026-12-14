"""Resolve explicit references within the source record's authority and scope."""
import time

from fastapi import HTTPException
from sqlalchemy import or_, select

from backend.entity_memory_models import MemoryAssertion, MemoryEntity

PRIORITY = {"user": 0, "workspace": 1, "project": 2, "conversation": 3}
PRIVATE_TYPES = {"contact", "organization"}


async def context_scopes(session, user, scope, scope_id):
    from backend.chat_routes import owned
    from backend.memory_items import authorize_scope
    await authorize_scope(session, user, scope, scope_id, "background")
    allowed = {("workspace", user.tenant_id)}
    if scope == "project":
        allowed.add(("project", scope_id))
    if scope == "conversation":
        row = await owned(session, scope_id, user, hydrate_history=False)
        allowed.add(("conversation", scope_id))
        if row.project_id:
            allowed.add(("project", row.project_id))
    return allowed


async def local_name(session, user, kind, reference_id, scope, scope_id):
    from backend.entity_memory import entity_identity
    if kind not in PRIVATE_TYPES:
        raise HTTPException(404, "关联对象不可用")
    entity = await session.get(MemoryEntity, entity_identity(user.user_id, user.tenant_id, kind, reference_id))
    if not entity or entity.user_id != user.user_id or entity.tenant_id != user.tenant_id:
        raise HTTPException(404, "关联对象不可用")
    allowed = await context_scopes(session, user, scope, scope_id)
    now = time.time()
    rows = list(await session.scalars(select(MemoryAssertion).where(MemoryAssertion.entity_id == entity.id,
        MemoryAssertion.user_id == user.user_id, MemoryAssertion.tenant_id == user.tenant_id,
        MemoryAssertion.field == kind + ".name", MemoryAssertion.status == "confirmed",
        MemoryAssertion.valid_from <= now,
        or_(MemoryAssertion.valid_until.is_(None), MemoryAssertion.valid_until > now))))
    rows = [r for r in rows if (r.scope, r.scope_id) in allowed]
    if not rows:
        raise HTTPException(404, "关联对象在该范围内不可用，请先保存名称")
    return max(rows, key=lambda r: PRIORITY[r.scope]).value


async def resolve_reference(session, user, value, scope, scope_id):
    if not isinstance(value, dict) or set(value) != {"type", "id"}:
        raise HTTPException(404, "关联对象不可用")
    if value["type"] == "project":
        from backend.access import accessible_project_or_404, require_project_permission
        from backend.chat_routes import owned
        project_scope = scope_id if scope == "project" else None
        if scope == "conversation":
            project_scope = (await owned(session, scope_id, user, hydrate_history=False)).project_id
        if project_scope and project_scope != value["id"]:
            raise HTTPException(404, "关联对象不在当前项目范围内")
        project = await accessible_project_or_404(session, value["id"], user)
        await require_project_permission(session, project, user, "project.view")
        # Source scope controls applicability; this link never proves project membership.
        return project.name
    return await local_name(session, user, value["type"], value["id"], scope, scope_id)


async def readable_source(session, user, source, value, scope, scope_id):
    result = dict(source)
    if isinstance(value, dict) and value.get("type") == "project":
        try:
            await resolve_reference(session, user, value, scope, scope_id)
        except HTTPException:
            result.pop("reference_label", None)
    return result
