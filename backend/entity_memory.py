"""Typed, provenance-bound projections over existing private memory items."""
import json
import re
import time
from uuid import NAMESPACE_URL, uuid5

from fastapi import HTTPException
from sqlalchemy import or_, select

from backend.entity_memory_fields import FIELDS, legacy_value, validate_value
from backend.entity_memory_models import (
    MemoryAssertion,
    MemoryAssertionRevision,
    MemoryAssertionSource,
    MemoryEntity,
    MemoryEntityAlias,
)


def visible(model, user):
    return (model.user_id == user.user_id) & or_(model.tenant_id == user.tenant_id, model.tenant_id.is_(None))


def entity_identity(user_id, tenant_id, entity_type, reference_id):
    return str(uuid5(NAMESPACE_URL, json.dumps(["entity-memory-v1", user_id, tenant_id, entity_type, reference_id])))


async def sync_item(session, item, user=None):
    """All compatibility writes project atomically; unknown text is never guessed."""
    await session.flush()
    old = await session.scalar(select(MemoryAssertion).where(MemoryAssertion.memory_item_id == item.id))
    metadata = (item.source or {}).get("entity_memory")
    if metadata:
        field, kind, ref = metadata["field"], metadata["entity_type"], metadata["reference_id"]
        value = validate_value(field, metadata["value"])
        name = metadata.get("name", ref)
    elif old and FIELDS[old.field].entity_type != "user":
        entity = await session.get(MemoryEntity, old.entity_id)
        field, kind, ref, name = old.field, entity.entity_type, entity.reference_id, entity.name
        try:
            value = validate_value(field, json.loads(item.content))
        except (ValueError, HTTPException):
            value = None
    else:
        field, kind, ref, name = item.key, "user", item.user_id, "我"
        value = legacy_value(field, item.content)
    if old is None and value is None:
        return
    if old:
        expected_entity = entity_identity(item.user_id, item.tenant_id, kind, ref)
        if old.entity_id != expected_entity or old.field != field:
            raise HTTPException(409, "属性所属对象不能改变，请另建条目")
    reference_label = None
    if value is not None and item.status == "active" and FIELDS[field].kind == "reference":
        if user is None:
            raise ValueError("Entity reference writes require an authenticated actor")
        from backend.entity_memory_links import resolve_reference
        reference_label = await resolve_reference(session, user, value, item.scope, item.scope_id)
    if metadata is None and old and kind != "user" and value is not None:
        item.source = {**(item.source or {}), "entity_memory": {"entity_type": kind,
            "reference_id": ref, "name": name, "field": field, "value": value}}
    status = "revoked" if item.status != "active" else "confirmed" if value is not None else "unresolved"
    now = time.time()
    if old is None:
        identifier = entity_identity(item.user_id, item.tenant_id, kind, ref)
        entity = await session.get(MemoryEntity, identifier)
        if entity is None:
            entity = MemoryEntity(id=identifier, user_id=item.user_id, tenant_id=item.tenant_id,
                entity_type=kind, reference_id=ref, name=name)
            session.add(entity)
            await session.flush()
            session.add(MemoryEntityAlias(entity_id=identifier, user_id=item.user_id,
                tenant_id=item.tenant_id, alias=name))
        old = MemoryAssertion(entity_id=identifier, memory_item_id=item.id,
            user_id=item.user_id, tenant_id=item.tenant_id, field=field,
            scope=item.scope, scope_id=item.scope_id, version=item.version,
            value=value, status=status, valid_from=now, valid_until=item.expires_at, recorded_at=now)
        session.add(old)
        await session.flush()
    else:
        if old.version == item.version:
            return
        old.value, old.status, old.version = value, status, item.version
        old.valid_from, old.valid_until, old.recorded_at = now, item.expires_at, now
    if field in {"task.title", "contact.name", "organization.name"} and value is not None and status == "confirmed":
        entity = await session.get(MemoryEntity, old.entity_id)
        entity.name = value
        alias = await session.scalar(select(MemoryEntityAlias.id).where(
            MemoryEntityAlias.entity_id == entity.id, MemoryEntityAlias.alias == value))
        if not alias:
            session.add(MemoryEntityAlias(entity_id=entity.id, user_id=item.user_id,
                tenant_id=item.tenant_id, alias=value))
    automatic = (item.source or {}).get("kind") == "automatic_analysis"
    source = {**(item.source or {}), "quote": item.content, "memory_item_id": item.id,
        "memory_item_version": item.version, "confirmation": "user_statement_extracted" if automatic else "explicit_user_saved"}
    if reference_label is not None:
        source["reference_label"] = reference_label
    session.add(MemoryAssertionSource(assertion_id=old.id, user_id=item.user_id,
        tenant_id=item.tenant_id, version=old.version, reference=source))
    session.add(MemoryAssertionRevision(assertion_id=old.id, user_id=item.user_id,
        tenant_id=item.tenant_id, version=old.version, recorded_at=now,
        payload={"field": old.field, "value": value, "status": status,
            "valid_from": old.valid_from, "valid_until": old.valid_until, "source": source}))
    await session.flush()


async def assertion_view(session, assertion, *, sources=True, user=None):
    entity = await session.get(MemoryEntity, assertion.entity_id)
    value = {key: getattr(assertion, key) for key in (
        "id", "memory_item_id", "field", "value", "scope", "scope_id", "status", "version",
        "valid_from", "valid_until", "recorded_at")}
    value.update(entity={"type": entity.entity_type, "id": entity.reference_id, "name": entity.name},
        label=FIELDS[assertion.field].label, authority="memory", visibility="private")
    if user and entity.entity_type in {"contact", "organization"}:
        from backend.entity_memory_links import local_name
        try:
            value["entity"]["name"] = await local_name(session, user, entity.entity_type,
                entity.reference_id, assertion.scope, assertion.scope_id)
        except HTTPException:
            value["entity"]["name"] = "名称已失效的个人记录"
    if FIELDS[assertion.field].kind == "reference":
        from backend.entity_memory_links import resolve_reference
        try:
            if user is None:
                raise HTTPException(404)
            value["display_value"] = await resolve_reference(session, user, assertion.value, assertion.scope, assertion.scope_id)
            value["reference_available"] = True
        except HTTPException:
            value["display_value"], value["reference_available"] = "关联目标当前不可用", False
    if sources:
        value["sources"] = list(await session.scalars(select(MemoryAssertionSource.reference).where(
            MemoryAssertionSource.assertion_id == assertion.id, MemoryAssertionSource.version == assertion.version)))
        if user and FIELDS[assertion.field].kind == "reference":
            from backend.entity_memory_links import readable_source
            value["sources"] = [await readable_source(session, user, source, assertion.value,
                assertion.scope, assertion.scope_id) for source in value["sources"]]
    return value


async def applicable(session, user, conversation=None):
    from backend.memory_items import authorize_scope
    now = time.time()
    rows = list(await session.scalars(select(MemoryAssertion).where(visible(MemoryAssertion, user),
        MemoryAssertion.status == "confirmed", MemoryAssertion.valid_from <= now,
        or_(MemoryAssertion.valid_until.is_(None), MemoryAssertion.valid_until > now))))
    allowed = {("user", user.user_id), ("workspace", user.tenant_id)}
    if conversation:
        allowed.add(("conversation", conversation.id))
        if conversation.project_id:
            allowed.add(("project", conversation.project_id))
    result = {}
    for row in sorted(rows, key=lambda r: ({"user": 0, "workspace": 1, "project": 2, "conversation": 3}[r.scope], r.id)):
        if (row.scope, row.scope_id) not in allowed:
            continue
        await authorize_scope(session, user, row.scope, row.scope_id,
            "preference" if row.field.startswith("preference.") else "background")
        entity = await session.get(MemoryEntity, row.entity_id)
        if entity.entity_type in {"contact", "organization"}:
            from backend.entity_memory_links import local_name
            try:
                await local_name(session, user, entity.entity_type, entity.reference_id, row.scope, row.scope_id)
            except HTTPException:
                continue
        if FIELDS[row.field].kind == "reference":
            from backend.entity_memory_links import resolve_reference
            try:
                await resolve_reference(session, user, row.value, row.scope, row.scope_id)
                if conversation and getattr(conversation, "id", None):
                    await resolve_reference(session, user, row.value, "conversation", conversation.id)
                elif conversation and conversation.project_id:
                    await resolve_reference(session, user, row.value, "project", conversation.project_id)
            except HTTPException:
                continue
        # User entities partition global/workspace storage but resolve to the same subject.
        result[(entity.entity_type, entity.reference_id, row.field)] = row
    return list(result.values())


async def compact_memory(session, user, conversation, text, question=None):
    """Remove exactly represented prose and supply typed values once, within memory budget."""
    try:
        items = json.loads(text)
    except (ValueError, TypeError):
        return text
    if not isinstance(items, list):
        return text
    represented = {v.get("id") for v in items if isinstance(v, dict)}
    denied = set()
    all_rows = list(await session.scalars(select(MemoryAssertion).where(visible(MemoryAssertion, user),
        MemoryAssertion.memory_item_id.in_(represented))))
    for row in all_rows:
        try:
            await assert_authorized(session, row, user)
        except HTTPException:
            denied.add(row.memory_item_id)
        if question is not None:
            entity = await session.get(MemoryEntity, row.entity_id)
            if entity.entity_type == "local_task" and not re.search(r"任务|待办|事项|下一步|接下来|安排|task|todo", question, re.I):
                denied.add(row.memory_item_id)
            if entity.entity_type == "repository" and (
                (conversation.tool_state or {}).get("repository_id") != entity.reference_id
                or not re.search(r"仓库|构建|编译|分支|技术栈|repository|build|branch|stack", question, re.I)
            ):
                denied.add(row.memory_item_id)
    assertions = await applicable(session, user, conversation)
    effective_ids = {row.memory_item_id for row in assertions}
    # Invalid entity names/targets cannot fall back into context as raw compatibility prose.
    denied.update(row.memory_item_id for row in all_rows if row.memory_item_id not in effective_ids
        and (FIELDS[row.field].kind == "reference" or FIELDS[row.field].entity_type in {"contact", "organization"}))
    replacements = {}
    context_scope = "conversation" if getattr(conversation, "id", None) else "project" if conversation.project_id else "workspace"
    context_id = conversation.id if context_scope == "conversation" else conversation.project_id if context_scope == "project" else user.tenant_id
    private_names = {}
    for row in assertions:
        entity = await session.get(MemoryEntity, row.entity_id)
        if entity.entity_type in {"contact", "organization"} and entity.id not in private_names:
            from backend.entity_memory_links import local_name
            private_names[entity.id] = await local_name(session, user, entity.entity_type,
                entity.reference_id, context_scope, context_id)
    from backend.entity_memory_recall import mentioned_names
    exact_names = mentioned_names(question or "", set(private_names.values()))
    for row in assertions:
        if row.memory_item_id not in represented or row.memory_item_id in denied:
            continue
        entity = await session.get(MemoryEntity, row.entity_id)
        if entity.entity_type == "repository":
            from backend.chat_repositories import grants
            if entity.reference_id not in grants(user, conversation.project_id):
                continue
        entity_name = entity.name
        if entity.entity_type in {"contact", "organization"}:
            from backend.entity_memory_recall import requested_fields
            entity_name = private_names[entity.id]
            if question is not None and exact_names and entity_name not in exact_names:
                denied.add(row.memory_item_id)
                continue
            if question is not None and entity_name not in question and not re.search(
                r"联系人|个人组织|组织记录|公司记录|个人记录|contact|organization", question, re.I):
                denied.add(row.memory_item_id)
                continue
            wanted = requested_fields(question or "", entity.entity_type)
            if question is not None and wanted is not None and row.field not in wanted | {entity.entity_type + ".name"}:
                denied.add(row.memory_item_id)
                continue
        replacements[row.memory_item_id] = {"id": row.memory_item_id, "scope": row.scope,
            "key": row.field, "content": {"entity": {"type": entity.entity_type, "id": entity.reference_id},
                "field": row.field, "value": row.value}, "version": row.version,
            "authority": "user_reported" if next((i.get("source", {}).get("kind") for i in items
                if isinstance(i, dict) and i.get("id") == row.memory_item_id), None) == "automatic_analysis"
                else "user_confirmed_memory", "source_ref": "assertion:" + row.id + ":v" + str(row.version)}
        if entity.entity_type in {"contact", "organization"}:
            replacements[row.memory_item_id]["content"]["entity"]["name"] = entity_name
        if FIELDS[row.field].kind == "reference":
            from backend.entity_memory_links import resolve_reference
            replacements[row.memory_item_id]["content"]["display_value"] = await resolve_reference(
                session, user, row.value, context_scope, context_id)
    return json.dumps([replacements.get(item.get("id"), item) if isinstance(item, dict) else item
        for item in items if not isinstance(item, dict) or item.get("id") not in denied], ensure_ascii=False)


async def live_entities(session, user, *, project_id=None, conversation=None, task_limit=50):
    """Exact bindings only; adapters read authorized live records, never snapshots."""
    from backend.access import accessible_project_or_404, require_project_permission
    from backend.models import ProjectTask, User
    observed = time.time()
    values = []
    project_id = conversation.project_id if conversation else project_id
    if project_id:
        project = await accessible_project_or_404(session, project_id, user)
        await require_project_permission(session, project, user, "project.view")
        owner = await session.get(User, project.owner_user_id) if project.owner_user_id else None
        values.append({"entity": {"type": "project", "id": project.id, "name": project.name},
            "authority": "business", "version": project.version, "observed_at": observed,
            "attributes": {"project.status": project.lifecycle_status,
                "project.owner": {"type": "user", "id": project.owner_user_id,
                    "name": owner.display_name if owner else None} if project.owner_user_id else None},
            "source_ref": "project:" + project.id + ":v" + str(project.version),
            "detail_url": "/app/projects/" + project.id})
        tasks = list(await session.scalars(select(ProjectTask).where(ProjectTask.project_id == project.id)
            .order_by(ProjectTask.id).limit(task_limit + 1)))
        values.append({"entity": {"type": "task_list", "id": project.id, "name": "正式任务"},
            "authority": "business", "observed_at": observed, "complete": len(tasks) <= task_limit,
            "limit": task_limit, "attributes": {"tasks": [{"id": t.id, "title": t.title,
                "status": t.status, "assignee": {"type": "user", "id": t.assignee_id} if t.assignee_id else None,
                "due_date": t.due_date, "version": t.version} for t in tasks[:task_limit]]},
            "detail_url": "/app/projects/" + project.id})
    if conversation:
        from backend.chat_repositories import grants
        identifier = (conversation.tool_state or {}).get("repository_id")
        grant = grants(user, project_id).get(identifier)
        if grant:
            values.append({"entity": {"type": "repository", "id": grant.id, "name": grant.name},
                "authority": "configuration", "observed_at": observed,
                "attributes": {"repository.bound": True}, "source_ref": "repository_grant:" + grant.id})
    return values


async def require_entity(session, user, entity_type, reference_id, scope, scope_id):
    from backend.chat_repositories import grants
    from backend.chat_routes import owned
    if entity_type == "user":
        if reference_id != user.user_id:
            raise HTTPException(404, "实体不存在")
    elif entity_type == "repository":
        project_id = scope_id if scope == "project" else None
        if scope == "conversation":
            project_id = (await owned(session, scope_id, user, hydrate_history=False)).project_id
        if reference_id not in grants(user, project_id):
            raise HTTPException(404, "实体不存在")
        if scope == "user":
            raise HTTPException(422, "仓库信息不能跨空间保存")
    elif entity_type == "local_task":
        if scope != "conversation":
            raise HTTPException(422, "临时任务只在当前对话保存；正式任务请明确转入项目")
        entity = await session.get(MemoryEntity, entity_identity(user.user_id, user.tenant_id, entity_type, reference_id))
        if entity:
            other_scope = await session.scalar(select(MemoryAssertion.id).where(MemoryAssertion.entity_id == entity.id,
                MemoryAssertion.scope_id != scope_id).limit(1))
            if other_scope:
                raise HTTPException(404, "实体不存在")
    elif entity_type in {"contact", "organization"}:
        if scope == "user":
            raise HTTPException(422, "联系人和组织记录不能跨空间保存")
    else:
        raise HTTPException(422, "该实体由业务系统维护")


async def assert_authorized(session, assertion, user):
    from backend.memory_items import authorize_scope
    await authorize_scope(session, user, assertion.scope, assertion.scope_id,
        "preference" if assertion.field.startswith("preference.") else "background")
    entity = await session.get(MemoryEntity, assertion.entity_id)
    await require_entity(session, user, entity.entity_type, entity.reference_id, assertion.scope, assertion.scope_id)
    return entity


async def delete_conversation_memory(session, conversation, user):
    """Explicit deletion also works on SQLite without FK cascading enabled."""
    from sqlalchemy import delete, exists

    entities = list(await session.scalars(select(MemoryAssertion.entity_id).where(
        MemoryAssertion.user_id == user.user_id, MemoryAssertion.scope == "conversation",
        MemoryAssertion.scope_id == conversation.id)))
    selected = select(MemoryAssertion.id).where(MemoryAssertion.user_id == user.user_id,
        MemoryAssertion.scope == "conversation", MemoryAssertion.scope_id == conversation.id)
    for model in (MemoryAssertionSource, MemoryAssertionRevision):
        await session.execute(delete(model).where(model.assertion_id.in_(selected)))
    await session.execute(delete(MemoryAssertion).where(MemoryAssertion.id.in_(selected)))
    await session.execute(delete(MemoryEntityAlias).where(MemoryEntityAlias.entity_id.in_(entities),
        ~exists().where(MemoryAssertion.entity_id == MemoryEntityAlias.entity_id)))
    await session.execute(delete(MemoryEntity).where(MemoryEntity.id.in_(entities),
        ~exists().where(MemoryAssertion.entity_id == MemoryEntity.id)))
