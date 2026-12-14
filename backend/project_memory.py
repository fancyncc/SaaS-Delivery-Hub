"""Shared knowledge lifecycle and deterministic authorization before retrieval."""
from __future__ import annotations

import logging
import re
import time
from contextvars import ContextVar
from copy import deepcopy

import httpx
from fastapi import HTTPException
from sqlalchemy import or_, select, update

from backend.access import accessible_project_or_404, require_project_permission
from backend.config import get_settings
from backend.models import KnowledgeDocument, Project, Tenant
from backend.project_memory_models import (
    MemoryRecallEvent,
    ProjectMemoryCandidate,
    ProjectMemoryItem,
    ProjectMemoryRevision,
)
from backend.run_snapshots import checksum

planning_memory: ContextVar[dict | None] = ContextVar("planning_project_memory", default=None)


def enabled():
    if not get_settings().project_memory_enabled:
        raise HTTPException(404, "项目共享知识尚未启用")


def active(item, now=None):
    now = time.time() if now is None else now
    return (item.status == "active" and item.valid_from <= now
        and (item.valid_until is None or item.valid_until > now)
        and (item.review_at is None or item.review_at > now))


def view(item):
    result = {name: getattr(item, name) for name in (
        "id", "project_id", "key", "kind", "title", "content", "audience", "audience_tenant_id",
        "applicability", "source_refs", "evidence_status", "status", "version", "confirmed_by",
        "confirmed_at", "valid_from", "valid_until", "review_at")}
    result["effective"] = active(item)
    return result


def can_see(value, user):
    return value["audience"] == "project" or value.get("audience_tenant_id") == user.tenant_id


async def context(session, project_id, user, permission="memory.view", *, write=False):
    enabled()
    project = await accessible_project_or_404(session, str(project_id), user)
    access = await require_project_permission(session, project, user, permission)
    if write:
        if user.session_context != "customer":
            raise HTTPException(403, "支持访问不能写入项目知识")
        # A common lock for publication, revocation and plan confirmation prevents
        # concurrent writes from accepting an old manifest (also on SQLite).
        await session.execute(update(Project).where(Project.id == project.id).values(version=Project.version))
        await session.refresh(project)
        if project.lifecycle_status in {"completed", "archived", "cancelled"}:
            raise HTTPException(409, "项目已结束，共享知识以只读方式保留")
        await require_project_permission(session, project, user, permission)
    return project, access


async def item_or_404(session, project, identifier, user):
    item = await session.scalar(select(ProjectMemoryItem).where(
        ProjectMemoryItem.id == str(identifier), ProjectMemoryItem.project_id == project.id,
        ProjectMemoryItem.tenant_id == project.tenant_id).execution_options(populate_existing=True))
    if not item or not can_see(view(item), user):
        raise HTTPException(404, "项目知识不存在")
    return item


async def source_refs(session, project, user, source, content):
    """Copy only an explicitly submitted excerpt; never expose private chat ids."""
    if source is None:
        return [{"kind": "authorized_statement", "quote": content, "submitted_by": user.user_id}]
    if source.kind == "conversation":
        from backend.chat_routes import owned
        from backend.conversation_state import message_id
        row = await owned(session, source.id, user)
        if row.project_id != project.id:
            raise HTTPException(422, "来源对话必须属于当前项目")
        message = next((m for i, m in enumerate(row.messages)
            if message_id(m, i) == source.message_id), None)
        if not message or source.quote not in message["question"]:
            raise HTTPException(409, "候选原文与用户消息不一致")
        # Detached excerpt is deliberately published by the owner; deleting the
        # private conversation cannot grant anybody access to the whole transcript.
        return [{"kind": "published_excerpt", "quote": source.quote,
            "submitted_by": user.user_id, "source_hash": checksum(source.quote)}]
    document = await session.get(KnowledgeDocument, source.id, populate_existing=True)
    if (not document or document.project_id != project.id or document.tenant_id != project.tenant_id
            or not document.active or document.version != source.version or source.quote not in document.body):
        raise HTTPException(409, "来源资料不可用或版本已变化")
    return [{"kind": "document", "id": document.id, "version": document.version,
        "hash": checksum(document.body), "quote": source.quote, "title": document.title}]


async def sources_current(session, refs):
    for ref in refs:
        if ref["kind"] != "document":
            continue
        doc = await session.get(KnowledgeDocument, ref["id"], populate_existing=True)
        if not doc or not doc.active or doc.version != ref["version"] or checksum(doc.body) != ref["hash"]:
            return False
        newer = await session.scalar(select(KnowledgeDocument.id).where(
            KnowledgeDocument.project_id == doc.project_id, KnowledgeDocument.title == doc.title,
            KnowledgeDocument.tenant_id == doc.tenant_id, KnowledgeDocument.active.is_(True),
            KnowledgeDocument.version > doc.version).limit(1))
        if newer:
            return False
    return True


async def propose(session, project, user, payload, *, expected_item_version=0):
    proposal = payload.model_dump(exclude={"source"}, mode="json")
    proposal["audience_tenant_id"] = user.tenant_id if payload.audience == "company" else None
    refs = await source_refs(session, project, user, payload.source, payload.content)
    # Rejected content is suppressed per proposer, scope and source. A different
    # proposal or source can still be explicitly submitted with a different hash.
    fingerprint = checksum([proposal, refs, expected_item_version])
    existing = await session.scalar(select(ProjectMemoryCandidate).where(
        ProjectMemoryCandidate.project_id == project.id, ProjectMemoryCandidate.proposed_by == user.user_id,
        ProjectMemoryCandidate.fingerprint == fingerprint))
    if existing:
        return existing
    item = await session.scalar(select(ProjectMemoryItem).where(
        ProjectMemoryItem.project_id == project.id, ProjectMemoryItem.key == payload.key))
    if item and not can_see(view(item), user):
        raise HTTPException(409, "此主题已存在，请使用其他主题或联系项目知识维护人员")
    if (item.version if item else 0) != expected_item_version:
        raise HTTPException(409, "主题已有新版本，请刷新并明确提出修订")
    now = time.time()
    candidate = ProjectMemoryCandidate(tenant_id=project.tenant_id, project_id=project.id,
        proposed_by=user.user_id, proposer_tenant_id=user.tenant_id, fingerprint=fingerprint,
        proposal=proposal, source_refs=refs, expected_item_version=expected_item_version,
        status="pending", version=1, created_at=now, expires_at=now + 30 * 86400)
    session.add(candidate)
    await session.flush()
    return candidate


def candidate_view(candidate):
    return {name: getattr(candidate, name) for name in ("id", "project_id", "proposed_by", "proposal",
        "source_refs", "expected_item_version", "status", "version", "created_at", "expires_at",
        "decided_by", "decision_comment", "memory_item_id")}


def candidate_visible(candidate, user, permissions):
    if candidate.status == "draft" or any(ref.get("kind") == "private_user_message" for ref in candidate.source_refs):
        return candidate.proposed_by == user.user_id
    return (candidate.proposed_by == user.user_id or "memory.approve" in permissions) and can_see(candidate.proposal, user)


async def extract_private_drafts(session, conversation, messages, user):
    """Opt-in exact user quotations only. Drafts have no retrieval/shared effect."""
    from backend.chat_models import MemoryPreference
    if not get_settings().project_memory_enabled or not conversation.project_id:
        return
    preference = await session.scalar(select(MemoryPreference).where(MemoryPreference.user_id == user.user_id,
        MemoryPreference.tenant_id == user.tenant_id))
    if not preference or not preference.auto_project_extract:
        return
    try:
        project, _ = await context(session, conversation.project_id, user, "memory.propose")
    except HTTPException as exc:
        if exc.status_code in {403, 404}:
            return
        raise
    from backend.conversation_state import confirmed
    for message in messages:
        for quote in re.split(r"[\n。；]", message["text"]):
            quote = quote.strip()
            if not 4 <= len(quote) <= 1000 or re.search(r"如果|假如|也许|可能|建议|是否|[?？]", quote):
                continue
            if re.search(r"项目|首期|二期|本期|实施|上线", quote) and re.search(r"必须|不得|不要|仅|只覆盖|不包含|不能", quote):
                kind = "constraint"
            elif re.search(r"项目|首期|二期|本期|实施|上线", quote) and confirmed(quote):
                kind = "decision"
            else:
                continue
            fingerprint = checksum(["private_draft", project.id, quote])
            if await session.scalar(select(ProjectMemoryCandidate.id).where(
                    ProjectMemoryCandidate.project_id == project.id, ProjectMemoryCandidate.proposed_by == user.user_id,
                    ProjectMemoryCandidate.fingerprint == fingerprint)):
                continue
            proposal = {"key": "project." + checksum(quote)[:24], "kind": kind, "title": quote[:80], "content": quote,
                "audience": "project", "audience_tenant_id": None, "applicability": {}, "valid_until": None, "review_at": None}
            session.add(ProjectMemoryCandidate(tenant_id=project.tenant_id, project_id=project.id,
                proposed_by=user.user_id, proposer_tenant_id=user.tenant_id, fingerprint=fingerprint,
                proposal=proposal, source_refs=[{"kind": "private_user_message", "conversation_id": conversation.id,
                    "message_id": message["id"], "quote": quote}], expected_item_version=0, status="draft", version=1,
                created_at=time.time(), expires_at=time.time()+30*86400))
    await session.flush()


async def submit_draft(session, project, user, row, expected_version):
    if row.proposed_by != user.user_id or row.status != "draft" or row.version != expected_version or row.expires_at <= time.time():
        raise HTTPException(409, "草稿已变化或过期")
    from backend.chat_routes import owned
    from backend.conversation_state import message_id
    published = []
    for ref in row.source_refs:
        conversation = await owned(session, ref["conversation_id"], user)
        source = next((m for i, m in enumerate(conversation.messages) if message_id(m, i) == ref["message_id"]), None)
        if conversation.project_id != project.id or not source or ref["quote"] not in source["question"]:
            raise HTTPException(409, "草稿来源已失效")
        published.append({"kind": "published_excerpt", "quote": ref["quote"], "submitted_by": user.user_id,
            "source_hash": checksum(ref["quote"])})
    row.source_refs, row.status, row.version = published, "pending", row.version + 1
    await session.flush()
    return row


async def discard_conversation_drafts(session, conversation_id, user_id):
    from sqlalchemy import delete
    rows = list(await session.scalars(select(ProjectMemoryCandidate).where(ProjectMemoryCandidate.proposed_by == user_id)))
    identifiers = [row.id for row in rows if any(ref.get("kind") == "private_user_message"
        and ref.get("conversation_id") == conversation_id for ref in row.source_refs)]
    if identifiers:
        await session.execute(delete(ProjectMemoryCandidate).where(ProjectMemoryCandidate.id.in_(identifiers)))


async def revision(session, item, user, operation, reason):
    session.add(ProjectMemoryRevision(tenant_id=item.tenant_id, project_id=item.project_id,
        item_id=item.id, version=item.version, operation=operation, actor_id=user.user_id,
        created_at=time.time(), reason=reason, payload=view(item)))
    from backend.retrieval_sources import register
    # Registration is SQL-only and shares the publication transaction. The
    # existing source worker owns embeddings, retries and OpenSearch publication.
    await register(session, tenant_id=item.tenant_id, kind="project_memory", origin_id=item.id,
        title=item.title, body=item.content, version=item.version, project_id=item.project_id,
        active=active(item))


async def decide(session, project, user, candidate, payload, decision):
    allowed = {"pending", "draft"} if decision == "reject" and candidate.proposed_by == user.user_id else {"pending"}
    if candidate.status not in allowed or candidate.version != payload.expected_version or candidate.expires_at <= time.time():
        raise HTTPException(409, "候选已处理或过期，请刷新")
    if decision == "approve":
        owner = await session.get(Tenant, project.tenant_id)
        personal = owner and owner.kind == "personal" and owner.personal_owner_id == user.user_id
        if candidate.proposed_by == user.user_id and not personal:
            raise HTTPException(403, "公司项目的申请人不能批准自己的知识候选")
        if not await sources_current(session, candidate.source_refs):
            raise HTTPException(409, "候选来源已更新或撤销，请重新提出")
        item = await session.scalar(select(ProjectMemoryItem).where(
            ProjectMemoryItem.project_id == project.id,
            ProjectMemoryItem.key == candidate.proposal["key"]).execution_options(populate_existing=True))
        current_version = item.version if item else 0
        if current_version != candidate.expected_item_version or current_version != payload.expected_item_version:
            raise HTTPException(409, "知识已变化，请重新提出基于当前版本的修订")
        if item and not can_see(view(item), user):
            raise HTTPException(404, "项目知识不存在")
        if item and (item.audience, item.audience_tenant_id) != (
                candidate.proposal["audience"], candidate.proposal["audience_tenant_id"]):
            raise HTTPException(409, "修订不能扩大或改变可见范围，请另建条目并重新审核发布范围")
        now = time.time()
        if candidate.proposal.get("valid_until") is not None and candidate.proposal["valid_until"] <= now:
            raise HTTPException(409, "知识有效期已结束")
        if candidate.proposal.get("review_at") is not None and candidate.proposal["review_at"] <= now:
            raise HTTPException(409, "复核时间已到，请重新核实后提出")
        if item is None:
            item = ProjectMemoryItem(tenant_id=project.tenant_id, project_id=project.id, version=0)
            session.add(item)
        for name in ("key", "kind", "title", "content", "audience", "audience_tenant_id", "applicability", "valid_until", "review_at"):
            setattr(item, name, deepcopy(candidate.proposal.get(name)))
        item.source_refs = deepcopy(candidate.source_refs)
        item.evidence_status = "authorized_confirmation"
        item.status, item.version = "active", current_version + 1
        item.confirmed_by, item.confirmed_at, item.valid_from = user.user_id, now, now
        await session.flush()
        candidate.memory_item_id = item.id
        await revision(session, item, user, "publish" if current_version == 0 else "replace", payload.comment)
    candidate.status, candidate.version = "accepted" if decision == "approve" else "rejected", candidate.version + 1
    candidate.decided_by, candidate.decision_comment = user.user_id, payload.comment
    await session.flush()
    return candidate


async def eligible(session, project_id, *, tenant_id=None, planning=False):
    now = time.time()
    query = select(ProjectMemoryItem).where(ProjectMemoryItem.project_id == project_id,
        ProjectMemoryItem.status == "active", ProjectMemoryItem.valid_from <= now,
        or_(ProjectMemoryItem.valid_until.is_(None), ProjectMemoryItem.valid_until > now),
        or_(ProjectMemoryItem.review_at.is_(None), ProjectMemoryItem.review_at > now))
    if planning:
        # Plan outputs are project-wide. Company-private knowledge cannot be
        # laundered into a plan or its model logs, even for an owner-company actor.
        query = query.where(ProjectMemoryItem.audience == "project")
    else:
        query = query.where(or_(ProjectMemoryItem.audience == "project",
            ProjectMemoryItem.audience_tenant_id == tenant_id))
    rows = list(await session.scalars(query.order_by(ProjectMemoryItem.key).execution_options(populate_existing=True)))
    return [row for row in rows if await sources_current(session, row.source_refs)]


async def capture_memory(session, project):
    if not get_settings().project_memory_enabled:
        return None
    rows = await eligible(session, project.id, planning=True)
    # Applicability is descriptive metadata. Include all active shared entries;
    # interpretation must never silently drop a constraint.
    items = [view(row) for row in rows]
    manifest = [{"id": row.id, "version": row.version, "hash": checksum(view(row))} for row in rows]
    return {"version": 1, "manifest": manifest, "items": items}


async def validate_manifest(session, run, snapshot, *, lock=True):
    saved = snapshot.payload.get("project_memory")
    if saved is None:
        if get_settings().project_memory_enabled and await eligible(session, run.project_id, planning=True):
            raise HTTPException(409, "本轮计划未固化当前项目知识，请取消本轮并重新编制")
        return
    # Once captured, disabling a feature cannot bypass a frozen input contract.
    if lock:
        await session.execute(update(Project).where(Project.id == run.project_id).values(version=Project.version))
    project = await session.get(Project, run.project_id, populate_existing=True)
    if not project or project.deleted_at:
        raise HTTPException(409, "项目已不可用")
    rows = await eligible(session, run.project_id, planning=True)
    current = [{"id": row.id, "version": row.version, "hash": checksum(view(row))} for row in rows]
    if current != saved["manifest"]:
        raise HTTPException(409, "项目共享知识已新增、更新、撤销、到期或来源失效，请取消本轮并基于最新知识重新编制计划")


def model_source(source):
    value = planning_memory.get()
    return {**source, "project_memory": deepcopy(value)} if value else source


async def chat_evidence(session, conversation, user, query):
    if not get_settings().project_memory_enabled or not conversation.project_id:
        return []
    try:
        await context(session, conversation.project_id, user)
    except HTTPException as exc:
        if exc.status_code == 403:
            return []
        raise
    rows = await eligible(session, conversation.project_id, tenant_id=user.tenant_id)
    from backend.knowledge import lexemes
    terms = set(lexemes(query).split())
    required = [r for r in rows if r.kind in {"constraint", "decision"}]
    other = sorted((r for r in rows if r.kind not in {"constraint", "decision"}),
        key=lambda r: (-len(terms & set(lexemes(r.title + " " + r.content).split())), r.key))
    selected = required + [r for r in other if terms & set(lexemes(r.title + " " + r.content).split())][:6]
    from backend.index_content_policy import projection
    prepared = [(r, projection(r.title, r.content)) for r in selected]
    return [{"id": "memory:" + r.id + ":v" + str(r.version), "title": title,
        "text": body, "source": "已确认项目知识 · " + r.key + " · v" + str(r.version),
        "kind": "project_memory", "memory_id": r.id, "version": r.version,
        "memory_kind": r.kind, "evidence_status": r.evidence_status,
        "content_hash": checksum(view(r)), "required": r.kind in {"constraint", "decision"}}
        for r, (decision, title, body) in prepared if decision.allowed]


async def validate_chat_evidence(session, conversation, user, sources):
    if not any(s.get("kind") == "project_memory" for s in sources):
        return
    if conversation.project_id:
        # Hold until the chat result commits. Publication/revocation use the
        # same lock, so a late answer cannot commit across a revocation gate.
        await session.execute(update(Project).where(Project.id == conversation.project_id).values(version=Project.version))
    rows = {r.id: r for r in await eligible(session, conversation.project_id, tenant_id=user.tenant_id)} if conversation.project_id else {}
    for source in sources:
        if source.get("kind") != "project_memory":
            continue
        row = rows.get(source.get("memory_id"))
        if not row or source.get("version") != row.version or source.get("content_hash") != checksum(view(row)):
            raise HTTPException(409, "回答期间项目知识已变化，本轮结果未保存，请重新提问")


def recall(session, user, *, purpose, selected, conversation=None, run=None, request_id="", query=""):
    session.add(MemoryRecallEvent(tenant_id=user.tenant_id, user_id=user.user_id,
        project_id=conversation.project_id if conversation else run.project_id if run else None,
        conversation_id=conversation.id if conversation else None, run_id=run.id if run else None,
        request_id=request_id, purpose=purpose, query_hash=checksum(query),
        selected=deepcopy(selected), created_at=time.time()))


async def retrieval_with_fallback(call, *args, shared, **kwargs):
    """Use canonical shared knowledge when the search dependency is unavailable."""
    try:
        return await call(*args, **kwargs)
    except (httpx.HTTPError, TimeoutError, HTTPException) as exc:
        if not shared or isinstance(exc, HTTPException) and exc.status_code not in {429, 502, 503, 504}:
            raise
        logging.getLogger(__name__).warning("Retrieval unavailable; using authorized project knowledge (%s)", type(exc).__name__)
        for item in shared:
            item["retrieval_degraded"] = True
        return []
