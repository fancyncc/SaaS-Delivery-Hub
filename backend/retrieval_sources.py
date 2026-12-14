"""Transactional source registration, bounded indexing and current-source validation."""
import asyncio
import hashlib
import json
import time

from fastapi import HTTPException
from sqlalchemy import and_, delete, or_, select

from backend.chat_models import ChatConversation
from backend.chunk_identity import (
    bounded_index_text,
    embedding_fingerprint,
    index_text,
)
from backend.config import get_settings
from backend.document_profiles import profile
from backend.index_content_policy import prepare_query, projection
from backend.knowledge import expand_query, index_identity, lexemes
from backend.models import KnowledgeDocument, Project, ProjectArtifact, ProjectDocument
from backend.project_data import SEMANTIC_VERSION, semantic_body
from backend.retrieval_source_policy import (
    POLICY_VERSION,
    PolicyDenied,
    SourceScope,
    authorize_origin,
    current_receipt,
    purpose_for,
    receipt,
)
from backend.retrieval_sources_models import RetrievalChunk, RetrievalSource


def policy_scope(source):
    return SourceScope(source.tenant_id, source.project_id, source.owner_id, source.conversation_id)


def policy_current(source):
    return current_receipt(source.index_policy, source_type=source.kind, purpose=purpose_for(source.kind),
        scope=policy_scope(source), source_digest=source.digest, prepared_digest=digest(source.title, source.body))


async def origin_text(session, source):
    """Rebuild from the authoritative original, never a previously redacted copy."""
    if source.kind == "knowledge":
        item = await session.get(KnowledgeDocument, source.origin_id, populate_existing=True)
        return item.title, item.body
    if source.kind == "artifact":
        item = await session.get(ProjectArtifact, source.origin_id, populate_existing=True)
        return item.title, item.content
    if source.kind == "project_memory":
        from backend.project_memory_models import ProjectMemoryItem
        item = await session.get(ProjectMemoryItem, source.origin_id, populate_existing=True)
        return item.title, item.content
    if source.kind == "conversation":
        item = await session.get(ChatConversation, source.conversation_id, populate_existing=True)
        doc = next(d for d in item.documents if d["id"] == source.origin_id)
        return doc["name"], doc["text"]
    item = await session.get(Project, source.origin_id, populate_existing=True)
    material = await session.scalar(select(ProjectDocument).where(ProjectDocument.project_id == item.id)
        .execution_options(populate_existing=True))
    if source.version == "1":
        # Legacy project registrations used the whole form. Only their existing
        # worker compatibility path can reach this branch before projection upgrade.
        body = item.requirements_text
        if material:
            body += "\n\n实施材料\n" + json.dumps(material.content, ensure_ascii=False, sort_keys=True)
        return item.name + " · 需求与实施材料", body
    from backend.project_data import semantic_body as project_semantic_body
    return item.name + " · 需求与实施材料", project_semantic_body(item, material.content if material else {})


async def invalidate_policy_index(session, source, state, reason):
    from backend.chunk_builds import discard_source
    from backend.cleanup import enqueue_index_cleanup
    await discard_source(session, "source", source.id, source.tenant_id)
    source.active_build_id = source.desired_build_id = ""
    source.text_build_id = ""
    source.text_version = source.vector_version = ""
    await session.execute(delete(RetrievalChunk).where(RetrievalChunk.source_id == source.id))
    enqueue_index_cleanup(session, source.tenant_id, source_ids=[source.id], source_generation=source.generation, vector_owner_id=source.owner_id,
        search_required=source.index_identity.startswith("real:"))
    source.nodes, source.warnings = [], []
    source.phase, source.error_code = state, reason
    source.index_identity, source.indexed_generation = "", 0


def digest(title, body):
    return hashlib.sha256((title + "\n" + body).encode()).hexdigest()


def status(source):
    phase = "policy_stale" if source.phase == "ready" and not policy_current(source) else source.phase
    if phase == 'ready' and source.parser_profile != profile(source.filename):
        phase = 'stale'
    from backend.retrieval_versions import text_current, vectors_current
    if (text_current(source) and not vectors_current(source) and policy_current(source)
            and source.index_identity == index_identity() and source.parser_profile == profile(source.filename)):
        phase = "bm25_ready"
    return {"source_id": source.id, "latest_version": source.latest_version,
            "text_version": source.text_version, "vector_version": source.vector_version, "index_status": phase, "index_generation": source.generation,
            "index_progress": {"done": source.chunks_done, "total": source.chunks_total},
            "index_error": source.error_code, "retryable": source.active and source.phase == "failed",
            'parser_profile': source.parser_profile, 'parse_status': source.parse_status, 'warnings': source.warnings}


async def live_status(source):
    from backend.retrieval_progress import read

    result = status(source)
    progress = await read(source)
    if progress and progress.get("phase") in {"parsing", "indexing"}:
        result.update(index_status=progress["phase"],
                      index_progress={"done": progress["done"], "total": progress["total"]},
                      retryable=False, index_error="")
    return result


async def register(session, *, tenant_id, kind, origin_id, title, body, version="1",
                   project_id=None, conversation_id=None, owner_id=None, active=True):
    scope = SourceScope(tenant_id, project_id, owner_id, conversation_id)
    authorize_origin(kind, purpose_for(kind), scope)
    prepared, safe_title, safe_body = projection(title, body)
    source = await session.scalar(select(RetrievalSource).where(RetrievalSource.tenant_id == tenant_id,
        RetrievalSource.kind == kind, RetrievalSource.origin_id == origin_id).with_for_update())
    fingerprint = digest(title, body)
    if source is None:
        source = RetrievalSource(tenant_id=tenant_id, kind=kind, origin_id=origin_id,
            title=safe_title, body=safe_body, version=str(version), digest=fingerprint,
            project_id=project_id, conversation_id=conversation_id, owner_id=owner_id, active=active)
        session.add(source)
    elif (source.digest, source.version, source.active, source.project_id, source.conversation_id, source.owner_id) != (
            fingerprint, str(version), active, project_id, conversation_id, owner_id):
        from sqlalchemy import update

        from backend.chunk_build_models import IndexBuild
        await session.execute(update(IndexBuild).where(IndexBuild.namespace == "source",
            IndexBuild.source_id == source.id, IndexBuild.tenant_id == tenant_id,
            IndexBuild.status.in_(["pending", "parsing", "embedding", "publishing", "retry_wait"]))
            .values(status="superseded", lease_token="", lease_expires_at=0))
        source.desired_build_id = ""
        from backend.retrieval_versions import clear_readiness
        clear_readiness(source)
        if (source.project_id, source.owner_id, source.conversation_id) != (project_id, owner_id, conversation_id):
            from backend.chunk_builds import discard_source
            await discard_source(session, "source", source.id, source.tenant_id)
            await session.execute(delete(RetrievalChunk).where(RetrievalChunk.source_id == source.id))
            source.active_build_id = ""
        source.title, source.body, source.digest, source.version = safe_title, safe_body, fingerprint, str(version)
        source.project_id, source.conversation_id, source.owner_id = project_id, conversation_id, owner_id
        source.active = active
        source.generation += 1
        source.phase, source.attempts, source.error_code, source.next_attempt = "pending", 0, "", 0
        source.chunks_done, source.chunks_total = 0, 0
    elif source.phase == 'ready' and source.index_identity and (source.index_identity != index_identity() or source.parser_profile != profile(source.filename)):
        source.phase, source.attempts, source.next_attempt = "pending", 0, 0
        source.generation += 1
    if not policy_current(source) and source.phase == "ready":
        source.phase = "pending"
        source.generation += 1
    source.index_policy = receipt(kind, purpose_for(kind), scope, fingerprint, digest(safe_title, safe_body),
        state=prepared.state, reason=prepared.reason, redactions=prepared.redactions)
    if not prepared.allowed:
        await invalidate_policy_index(session, source, prepared.state, prepared.reason)
    if not source.lineage_id:
        if kind == "knowledge":
            first = await session.scalar(select(KnowledgeDocument.id).where(KnowledgeDocument.tenant_id == tenant_id,
                KnowledgeDocument.title == title, KnowledgeDocument.project_id == project_id)
                .order_by(KnowledgeDocument.version, KnowledgeDocument.created_at).limit(1))
            source.lineage_id = first or origin_id
        else:
            source.lineage_id = origin_id
    await session.flush()
    from backend.retrieval_versions import record_latest
    document = await session.get(KnowledgeDocument, source.origin_id) if kind == "knowledge" else None
    await record_latest(session, source, document)
    return source


async def sync_knowledge(session, document):
    if document.index_status.startswith('indexed_'):
        return None
    return await register(session, tenant_id=document.tenant_id, kind="knowledge", origin_id=document.id,
        title=document.title, body=document.body, version=document.version,
        project_id=document.project_id, active=document.active)


async def sync_project(session, project):
    material = await session.scalar(select(ProjectDocument).where(ProjectDocument.project_id == project.id))
    return await register(session, tenant_id=project.tenant_id, kind="project", origin_id=project.id,
        title=project.name + " · 需求与实施材料", body=semantic_body(project, material.content if material else {}),
        version=SEMANTIC_VERSION, project_id=project.id,
        active=project.deleted_at is None)


async def refresh_project_source(session, source):
    """Reconcile existing project indexes through the normal atomic worker path."""
    if source.kind != "project" or not source.active or source.origin_id != source.project_id:
        return
    project = await session.get(Project, source.origin_id)
    if project and project.tenant_id == source.tenant_id:
        await sync_project(session, project)


async def sync_artifact(session, artifact):
    return await register(session, tenant_id=artifact.tenant_id, kind="artifact", origin_id=artifact.id,
        title=artifact.title, body=artifact.content, version=artifact.version, project_id=artifact.project_id)


async def sync_conversation(session, conversation, documents=None, *, index_new=True):
    documents = conversation.documents if documents is None else documents
    identifiers = {doc["id"] for doc in documents}
    previous = (await session.scalars(select(RetrievalSource).where(
        RetrievalSource.tenant_id == conversation.tenant_id,
        RetrievalSource.conversation_id == conversation.id).with_for_update())).all()
    for source in previous:
        if source.origin_id not in identifiers and (source.phase != "inactive" or source.body or source.title):
            await retire_source(session, source)
    if not index_new:
        return
    for doc in documents:
        await register(session, tenant_id=conversation.tenant_id, kind="conversation", origin_id=doc["id"],
            title=doc["name"], body=doc["text"], conversation_id=conversation.id,
            project_id=conversation.project_id, owner_id=conversation.user_id)


async def backfill(session, tenant_id):
    """Explicit, idempotent backfill of database-owned sources only."""
    count = 0
    for model, sync in ((KnowledgeDocument, sync_knowledge), (Project, sync_project),
                        (ProjectArtifact, sync_artifact), (ChatConversation, sync_conversation)):
        for item in await session.scalars(select(model).where(model.tenant_id == tenant_id)):
            await sync(session, item)
            count += 1
    return count


async def current(session, source):
    """Revalidate origin existence/content/version even if hooks or search are stale."""
    if source.kind == "project_memory":
        from backend.project_memory import active, sources_current
        from backend.project_memory_models import ProjectMemoryItem
        item = await session.get(ProjectMemoryItem, source.origin_id, populate_existing=True)
        project = await session.get(Project, source.project_id, populate_existing=True)
        return bool(project and not project.deleted_at and item and active(item)
            and (item.tenant_id, item.project_id) == (source.tenant_id, source.project_id)
            and str(item.version) == source.version and source.digest == digest(item.title, item.content)
            and await sources_current(session, item.source_refs))
    if source.kind == "knowledge":
        document = await session.get(KnowledgeDocument, source.origin_id, populate_existing=True)
        if not document or document.tenant_id != source.tenant_id or not document.active or document.project_id != source.project_id:
            return False
        if document.index_status.startswith('indexed_'):
            return False
        newer = await session.scalar(select(KnowledgeDocument.id).where(
            KnowledgeDocument.tenant_id == source.tenant_id, KnowledgeDocument.title == document.title,
            KnowledgeDocument.index_status.not_like('indexed_%'),
            KnowledgeDocument.version > document.version).limit(1))
        return not newer and source.version == str(document.version) and source.digest == digest(document.title, document.body)
    if source.kind == "conversation":
        conversation = await session.get(ChatConversation, source.conversation_id, populate_existing=True)
        if not conversation or (conversation.tenant_id, conversation.user_id, conversation.project_id) != (
                source.tenant_id, source.owner_id, source.project_id):
            return False
        from backend.file_service import read_original
        original_raw = await read_original(session, source)
        return any(doc["id"] == source.origin_id and source.digest == digest(doc["name"], doc["text"])
                   and (not doc.get('raw_sha256') or (original_raw is not None and
                        hashlib.sha256(original_raw).hexdigest() == doc['raw_sha256']))
                   for doc in conversation.documents)
    project = await session.get(Project, source.project_id, populate_existing=True)
    if not project or project.tenant_id != source.tenant_id or project.deleted_at:
        return False
    if source.kind == "project":
        material = await session.scalar(select(ProjectDocument).where(ProjectDocument.project_id == project.id))
        return (source.version == SEMANTIC_VERSION and source.origin_id == project.id
            and source.digest == digest(project.name + " · 需求与实施材料",
                semantic_body(project, material.content if material else {})))
    if source.kind == "artifact":
        artifact = await session.get(ProjectArtifact, source.origin_id, populate_existing=True)
        if not artifact or artifact.project_id != project.id:
            return False
        from backend.artifacts import artifact_visible
        if not await artifact_visible(session, artifact):
            return False
        latest = await session.scalar(select(ProjectArtifact.id).where(ProjectArtifact.project_id == project.id,
            ProjectArtifact.kind == artifact.kind).order_by(ProjectArtifact.created_at.desc(), ProjectArtifact.id.desc()).limit(1))
        return latest == artifact.id and source.digest == digest(artifact.title, artifact.content)
    return False


async def authorized_sources(session, tenant_id, *, project_ids=(), user_id=None,
                             conversation_id=None, artifact_project_ids=()):
    scopes = [and_(RetrievalSource.kind == "knowledge", or_((RetrievalSource.tenant_id == tenant_id) & RetrievalSource.project_id.is_(None),
               RetrievalSource.project_id.in_(project_ids))),
              and_(RetrievalSource.kind == "project", RetrievalSource.project_id.in_(project_ids)),
              and_(RetrievalSource.kind == "artifact", RetrievalSource.project_id.in_(artifact_project_ids))]
    if user_id and conversation_id:
        scopes.append(and_(RetrievalSource.tenant_id == tenant_id, RetrievalSource.kind == "conversation", RetrievalSource.owner_id == user_id,
            RetrievalSource.conversation_id == conversation_id,
            or_(RetrievalSource.project_id.is_(None), RetrievalSource.project_id.in_(project_ids))))
    from backend.config import get_settings
    if get_settings().project_memory_enabled and project_ids and user_id:
        from types import SimpleNamespace

        from backend.project_memory import context as memory_context
        from backend.project_memory_models import ProjectMemoryItem
        from backend.worker import actor_context
        memory_projects = []
        try:
            principal = await actor_context(session, SimpleNamespace(actor_id=user_id, tenant_id=tenant_id))
            for identifier in project_ids:
                try:
                    await memory_context(session, identifier, principal)
                    memory_projects.append(identifier)
                except HTTPException as exc:
                    if exc.status_code not in {403, 404}:
                        raise
        except HTTPException as exc:
            if exc.status_code not in {403, 404}:
                raise
        visible_memory = select(ProjectMemoryItem.id).where(ProjectMemoryItem.project_id.in_(memory_projects),
            or_(ProjectMemoryItem.audience == "project", ProjectMemoryItem.audience_tenant_id == tenant_id))
        scopes.append(and_(RetrievalSource.kind == "project_memory", RetrievalSource.project_id.in_(project_ids),
            RetrievalSource.origin_id.in_(visible_memory)))
    rows = (await session.scalars(select(RetrievalSource).where(
        RetrievalSource.active.is_(True), or_(*scopes)).execution_options(populate_existing=True))).all()
    return [source for source in rows if await current(session, source)]


async def retire_source(session, source):
    """Keep metadata only; deleted/revoked text must not survive in a tombstone."""
    from backend.chunk_builds import discard_source
    from backend.cleanup import enqueue_index_cleanup
    await discard_source(session, "source", source.id, source.tenant_id)
    source.active_build_id = source.desired_build_id = ""
    source.text_build_id = ""
    source.text_version = source.vector_version = ""
    await session.execute(delete(RetrievalChunk).where(RetrievalChunk.source_id == source.id))
    enqueue_index_cleanup(session, source.tenant_id, source_ids=[source.id], source_generation=source.generation, vector_owner_id=source.owner_id,
                          search_required=source.index_identity.startswith("real:"))
    source.active, source.phase = False, "inactive"
    source.title, source.body, source.digest = "", "", digest("", "")
    from backend.file_service import retire_original
    await retire_original(session, source)
    source.raw, source.nodes, source.warnings = None, [], []
    source.chunks_done = source.chunks_total = source.indexed_generation = 0
    source.index_identity = source.error_code = ""
    source.attempts, source.next_attempt = 0, 0


async def index_source(session, source):
    from backend.retrieval_models import embeddings
    from backend.retrieval_progress import report
    from backend.source_search import publish
    s = get_settings()
    try:
        authorize_origin(source.kind, purpose_for(source.kind), policy_scope(source))
    except PolicyDenied as exc:
        source.index_policy = {"version": POLICY_VERSION, "state": "blocked", "reason": exc.reason}
        source.title = source.body = ""
        await invalidate_policy_index(session, source, "blocked", exc.reason)
        return
    await refresh_project_source(session, source)
    if not source.active or not await current(session, source):
        await retire_source(session, source)
        return
    raw_title, raw_body = await origin_text(session, source)
    prepared, title, body = projection(raw_title, raw_body)
    source.title, source.body = title, body
    source.index_policy = receipt(source.kind, purpose_for(source.kind), policy_scope(source), source.digest,
        digest(title, body), state=prepared.state, reason=prepared.reason, redactions=prepared.redactions)
    if not prepared.allowed:
        await invalidate_policy_index(session, source, prepared.state, prepared.reason)
        return
    from backend.chunk_builds import acquire
    from backend.chunk_identity import CHUNK_SCHEMA
    from backend.file_service import read_original
    from backend.retrieval_source_policy import fingerprint
    original_raw = await read_original(session, source)

    def source_fence():
        return {"generation": source.generation, "lineage_id": source.lineage_id or source.id, "digest": source.digest, "version": source.version,
            "scope": fingerprint(policy_scope(source).__dict__), "filename": source.filename,
            "raw": fingerprint(original_raw) if source.file_version_id else fingerprint(source.raw) if source.raw is not None else None,
            "options": fingerprint(source.parser_options or {})}

    from backend.retrieval_versions import record_latest
    document = await session.get(KnowledgeDocument, source.origin_id) if source.kind == "knowledge" else None
    await record_latest(session, source, document)
    fence = source_fence()
    previous = list(await session.scalars(select(RetrievalChunk).where(
        RetrievalChunk.source_id == source.id, RetrievalChunk.tenant_id == source.tenant_id)
        .order_by(RetrievalChunk.ordinal)))
    predecessor = None
    if not previous and source.kind == "knowledge" and source.lineage_id:
        predecessor = await session.scalar(select(RetrievalSource).join(KnowledgeDocument,
            KnowledgeDocument.id == RetrievalSource.origin_id).where(
            RetrievalSource.tenant_id == source.tenant_id, RetrievalSource.kind == "knowledge",
            RetrievalSource.lineage_id == source.lineage_id, RetrievalSource.id != source.id,
            select(RetrievalChunk.id).where(RetrievalChunk.source_id == RetrievalSource.id).exists(),
            KnowledgeDocument.version < int(source.version))
            .order_by(KnowledgeDocument.version.desc()).limit(1))
        if predecessor:
            previous = list(await session.scalars(select(RetrievalChunk).where(
                RetrievalChunk.source_id == predecessor.id, RetrievalChunk.tenant_id == source.tenant_id)
                .order_by(RetrievalChunk.ordinal)))
    old_rows = [{"id": row.id, "heading": row.heading, "body": row.body,
        "payload": {"kind": row.structure.get("kind", "paragraph"),
                    "node_id": row.structure.get("id")}} for row in previous]
    old_citations = {row.id: row.citation_id for row in previous}
    async def validate(*, lock=False):
        await session.refresh(source)
        if lock:
            model = {"knowledge": KnowledgeDocument, "project": Project, "artifact": ProjectArtifact,
                "conversation": ChatConversation}.get(source.kind)
            if source.kind == "project_memory":
                from backend.project_memory_models import ProjectMemoryItem
                model = ProjectMemoryItem
            identifier = source.conversation_id if source.kind == "conversation" else source.origin_id
            await session.scalar(select(model).where(model.id == identifier).with_for_update()
                .execution_options(populate_existing=True))
        if (source_fence() != fence or not source.active or not await current(session, source)
                or source.latest_version != str(source.version if source.kind == "knowledge" else source.generation)):
            raise HTTPException(409, {"code": "INDEX_SOURCE_CHANGED"})


    work = await acquire(session, source, "source", fence, index_identity(), embedding_fingerprint(s), s.embedding_dimensions, validate=validate)
    try:
        if (work.build.status == "ready" and source.active_build_id == work.build.id
                and source.phase == "ready" and policy_current(source) and previous):
            work.build.lease_token, work.build.lease_expires_at = "", 0
            await session.commit()
            return
        source.phase = "parsing"
        await report(source)
        parse_key = fingerprint([original_raw if original_raw is not None else source.body,
            source.filename, source.parser_options, profile(source.filename), CHUNK_SCHEMA,
            s.chunk_size, s.chunk_overlap, POLICY_VERSION, fence["scope"]]) if original_raw is None else fingerprint([
                fingerprint(original_raw), source.filename, source.parser_options, profile(source.filename),
                CHUNK_SCHEMA, s.chunk_size, s.chunk_overlap, POLICY_VERSION, fence["scope"]])

        async def planner():
            from backend.source_chunk_builder import build_source_chunks
            chunks, structures, parsed = await build_source_chunks(source, original_raw) if source.file_version_id else await build_source_chunks(source)
            return {"rows": [{"heading": heading, "body": value, "parent_id": node.get("parent"),
                "path": source.filename, "payload": {"kind": node["kind"], "node_id": node["id"], "structure": node}}
                for heading, value, node in chunks], "structures": structures,
                "parser_profile": parsed.parser_version, "warnings": parsed.warnings, "parse_status": parsed.parse_status}

        async def indexer(row):
            structure = row["payload"]["structure"]
            heading = row["heading"] + ("\n" + structure["index_context"] if structure.get("index_context") else "")
            if s.rag_mode == "real":
                from backend.retrieval_models import token_counts
                return await bounded_index_text(title, heading, row["body"], token_counts, s.embedding_max_length)
            return index_text(title, heading, row["body"])

        payload, chunks = await work.prepare(parse_key, planner, old_rows, indexer)
        source.phase, source.chunks_total = "indexing", len(chunks)
        source.chunks_done = sum(c.status == "completed" for c in chunks)
        await session.commit()
        await report(source)
        if s.rag_mode == "real":
            from backend.vector_store import hydrate
            await hydrate("source", previous, dimensions=s.embedding_dimensions)
        pieces = [RetrievalChunk(id=c.chunk_id, tenant_id=source.tenant_id, source_id=source.id,
            generation=source.generation, ordinal=c.ordinal,
            citation_id=old_citations.get(c.chunk_id, f"{source.origin_id}:{c.chunk_id}"),
            heading=c.heading, page=c.payload["structure"].get("location", {}).get("page"),
            structure={**c.payload["structure"], "build_id": work.build.id}, body=c.body,
            index_text=c.index_text, content_hash=c.content_hash,
            embedding_fingerprint=work.build.embedding_fingerprint, vector_revision="",
            lexemes=lexemes(title + " " + c.heading + " " + c.body)) for c in chunks]
        # Candidate search documents have versioned physical IDs and do not erase
        # the SQL-visible previous publication while this request is in flight.
        if s.rag_mode == "real":
            await publish(source, pieces)
        await work.publish_text(validate)
        await session.execute(delete(RetrievalChunk).where(RetrievalChunk.source_id == source.id))
        if predecessor:
            await session.execute(delete(RetrievalChunk).where(RetrievalChunk.source_id == predecessor.id))
            predecessor.active_build_id = predecessor.desired_build_id = ""
            predecessor.phase = "superseded"
            from backend.vector_store import enqueue_cleanup as enqueue_previous_cleanup
            enqueue_previous_cleanup(session, source.tenant_id, "source", predecessor.id)
        session.add_all(pieces)
        source.nodes, source.parser_profile = payload["structures"], payload["parser_profile"]
        source.warnings, source.parse_status = payload["warnings"], payload["parse_status"]
        source.phase, source.index_identity = "indexing", index_identity()
        source.chunks_total = len(pieces)
        if source.kind == "knowledge":
            document = await session.get(KnowledgeDocument, source.origin_id)
            document.index_status, document.index_version, document.index_error = "bm25_ready", index_identity(), ""
        await session.commit()
        await work.process(chunks, embeddings, previous, real=s.rag_mode == "real", vector_options={
            "title": title, "project_id": source.project_id, "owner_id": source.owner_id,
            "conversation_id": source.conversation_id, "source_id": source.origin_id,
            "source_type": source.kind, "index_version": index_identity(), "generation": source.generation})
        chunks = await work.before_publish(validate, real=s.rag_mode == "real")
        await work.publish(validate)
        from sqlalchemy import update
        for chunk in chunks:
            await session.execute(update(RetrievalChunk).where(RetrievalChunk.id == chunk.chunk_id,
                RetrievalChunk.source_id == source.id, RetrievalChunk.tenant_id == source.tenant_id)
                .values(vector_revision=chunk.vector_revision if s.rag_mode == "real" else ""))
        source.phase, source.indexed_generation, source.error_code = "ready", source.generation, ""
        source.chunks_done = source.chunks_total = len(pieces)
        if source.kind == "knowledge":
            document = await session.get(KnowledgeDocument, source.origin_id)
            document.index_status, document.index_version, document.index_error = "ready", index_identity(), ""
        from backend.vector_store import enqueue_cleanup
        enqueue_cleanup(session, source.tenant_id, "source", source.id, owner_id=source.owner_id)
        await session.commit()
    except BaseException as exc:
        await work.release(exc)
        if isinstance(exc, HTTPException) and isinstance(exc.detail, dict) and exc.detail.get("code") == "INDEX_CONTENT_DENIED":
            await invalidate_policy_index(session, source, exc.detail["state"], exc.detail["reason"])
            return
        raise


async def process_sources(session, tenant_id, limit=10):
    from backend.chunk_builds import recoverable

    # Rotate through published sources so deletion/revocation is also cleaned
    # when an older business path did not register an explicit indexing task.
    from backend.models import utcnow

    published = (await session.scalars(select(RetrievalSource).where(
        RetrievalSource.tenant_id == tenant_id,
        or_(RetrievalSource.phase == "ready", and_(RetrievalSource.kind == "project",
            RetrievalSource.active.is_(True), RetrievalSource.version != SEMANTIC_VERSION),
            and_(RetrievalSource.active.is_(False), RetrievalSource.phase != "inactive"),
            and_(RetrievalSource.phase == "inactive", or_(RetrievalSource.body != "", RetrievalSource.title != ""))))
        .order_by(RetrievalSource.updated_at).limit(limit).with_for_update(skip_locked=True))).all()
    for source in published:
        await refresh_project_source(session, source)
        if not source.active or not await current(session, source):
            source.phase, source.active, source.attempts, source.next_attempt = "pending", False, 0, 0
        elif source.phase == 'ready' and (source.index_identity != index_identity() or source.parser_profile != profile(source.filename) or not policy_current(source)):
            # Deployment/model changes must not leave ready-but-unsearchable
            # sources stranded forever. Rebuild through the normal atomic path.
            source.phase, source.attempts, source.error_code = "pending", 0, ""
            source.generation += 1
            source.chunks_done, source.chunks_total = 0, 0
        source.updated_at = utcnow()
    rows = (await session.scalars(select(RetrievalSource).where(RetrievalSource.tenant_id == tenant_id,
        recoverable(RetrievalSource), RetrievalSource.attempts < 3,
        RetrievalSource.next_attempt <= time.time())
        .order_by(RetrievalSource.updated_at).limit(limit).with_for_update(skip_locked=True))).all()
    for source in rows:
        try:
            async with asyncio.timeout(810 if source.filename.lower().endswith('.pdf') else 180):
                await index_source(session, source)
        except Exception as exc:
            await session.refresh(source)
            if isinstance(exc, HTTPException) and isinstance(exc.detail, dict) and exc.detail.get("code") in {
                    "INDEX_BUILD_BUSY", "INDEX_CHUNK_BUSY", "INDEX_BUILD_LEASE_LOST", "INDEX_CHUNK_LEASE_LOST"}:
                continue
            source.attempts += 1
            source.phase = "failed"
            source.next_attempt = time.time() + min(3600, 30 * 2 ** source.attempts)
            source.error_code = "MODEL_BUSY" if isinstance(exc, HTTPException) and isinstance(exc.detail, dict) and exc.detail.get("code") == "MODEL_BUSY" else "INDEX_DEPENDENCY_FAILED"
            if isinstance(exc, HTTPException) and exc.status_code in {413, 415, 422}:
                source.attempts = 3
    await session.flush()
    return len(rows)


async def retrieve(session, tenant_id, query, limit=5, *, knowledge_only=False,
                   include_knowledge=True, inspection_candidates=False, **scope):
    from backend.retrieval_models import embeddings, rank
    from backend.retrieval_trace import current_trace, record_stage
    from backend.source_search import search
    query = prepare_query(query)
    if not query.strip():
        return []
    s = get_settings()
    sources = await authorized_sources(session, tenant_id, **scope)
    if knowledge_only:
        sources = [source for source in sources if source.kind == "knowledge"]
    elif not include_knowledge:
        sources = [source for source in sources if source.kind != "knowledge"]
    from backend.retrieval_versions import text_current, vectors_current
    ready = {source.id: source for source in sources if text_current(source)
             and policy_current(source) and source.index_identity == index_identity()
             and source.parser_profile == profile(source.filename)}
    record_stage("source_scope", unit="document", parameters={"query": query, "scope": scope,
        "source_versions": {key: {"version": source.version, "build_id": source.text_build_id,
            "index_identity": source.index_identity} for key, source in ready.items()}},
        aggregate_counts={"input": len(sources), "output": len(ready), "added": 0, "removed": len(sources)-len(ready)})
    if not ready:
        return []
    base = select(RetrievalChunk).join(RetrievalSource).where(RetrievalChunk.tenant_id == RetrievalSource.tenant_id,
        RetrievalChunk.source_id.in_(ready), RetrievalChunk.generation == RetrievalSource.generation,
        RetrievalChunk.structure["build_id"].as_string() == RetrievalSource.text_build_id,
        RetrievalSource.text_version == RetrievalSource.latest_version)
    expanded = expand_query(query)
    rows, rankings = {}, []
    raw_scores, raw_ranks = {}, {}
    if s.rag_mode == "real":
        if session.bind.dialect.name != "postgresql":
            raise HTTPException(503, "真实检索需要 PostgreSQL + Milvus")
        identifiers = await search(sorted({source.tenant_id for source in ready.values()}), list(ready), lexemes(expanded),
            build_ids={identifier: source.text_build_id for identifier, source in ready.items()})
        raw_scores["bm25"] = getattr(identifiers, "scores", {})
        raw_ranks["bm25"] = {key: position for position, key in enumerate(identifiers, 1)}
        lexical = (await session.scalars(base.where(RetrievalChunk.id.in_(identifiers)))).all()
        rows.update({chunk.id: chunk for chunk in lexical})
        rankings.append([identifier for identifier in identifiers if identifier in rows])
        vector_ids = [identifier for identifier, source in ready.items() if vectors_current(source)]
        if vector_ids:
            vector = (await embeddings([expanded], query=True))[0]
            from backend.vector_store import search as vector_search
            references = (await session.execute(base.where(RetrievalChunk.source_id.in_(vector_ids)).with_only_columns(
                RetrievalChunk.tenant_id, RetrievalChunk.id, RetrievalChunk.vector_revision))).all()
            matches = await vector_search("source", references, vector, limit=30, minimum=s.knowledge_min_similarity)
            raw_scores["vector"] = dict(matches)
            raw_ranks["vector"] = {key: position for position, (key, _) in enumerate(matches, 1)}
            semantic_rows = {chunk.id: chunk for chunk in await session.scalars(
                base.where(RetrievalChunk.id.in_([identifier for identifier, _ in matches])))}
            semantic = [semantic_rows[identifier] for identifier, _ in matches if identifier in semantic_rows]
            rows.update({chunk.id: chunk for chunk in semantic})
            rankings.append([chunk.id for chunk in semantic])
    else:
        tokens = set(lexemes(expanded).split())
        lexical = [chunk for chunk in await session.scalars(base) if tokens & set(chunk.lexemes.split())]
        lexical.sort(key=lambda chunk: (-len(tokens & set(chunk.lexemes.split())), chunk.id))
        rows = {chunk.id: chunk for chunk in lexical[:30]}
        rankings = [list(rows)]
        raw_scores["bm25"] = {key: len(tokens & set(chunk.lexemes.split())) for key, chunk in rows.items()}
    scores = {}
    for ranking in rankings:
        for position, identifier in enumerate(ranking, 1):
            scores[identifier] = scores.get(identifier, 0) + 1 / (60 + position)
    hits = []
    for identifier in sorted(scores, key=lambda value: (-scores[value], value))[:min(s.reranker_max_candidates, s.reranker_max_windows)]:
        chunk = rows[identifier]
        source = ready[chunk.source_id]
        hits.append({"id": chunk.citation_id, "source_id": source.id, "document_id": source.origin_id, "project_id": source.project_id,
            "title": source.title, "text": chunk.body, "heading": chunk.heading, "page": chunk.page,
            "version": source.version, "source": {"knowledge": "企业知识库", "conversation": "私有会话附件",
            "project": "项目材料", "artifact": "项目交付物", "project_memory": "已确认项目知识"}[source.kind], "kind": "customer_document",
            "score": scores[identifier], "index_version": source.index_identity,
            "chunk_id": chunk.id, "structure": chunk.structure, "generation": chunk.generation, "build_id": source.text_build_id})
        if source.kind == "project_memory":
            from backend.project_memory import view
            from backend.project_memory_models import ProjectMemoryItem
            from backend.run_snapshots import checksum
            item = await session.get(ProjectMemoryItem, source.origin_id, populate_existing=True)
            if not item:
                hits.pop()
                continue
            hits[-1].update(kind="project_memory", memory_id=item.id, version=item.version,
                memory_kind=item.kind, evidence_status=item.evidence_status, content_hash=checksum(view(item)))
        if inspection_candidates:
            hits[-1].update(chunk_id=chunk.id, ordinal=chunk.ordinal, generation=chunk.generation)
    if current_trace():
        recalled = [{"id": chunk.citation_id, "chunk_id": chunk.id, "source_id": chunk.source_id,
            "document_id": ready[chunk.source_id].origin_id, "project_id": ready[chunk.source_id].project_id,
            "title": ready[chunk.source_id].title, "text": chunk.body,
            "version": ready[chunk.source_id].version, "build_id": ready[chunk.source_id].text_build_id,
            "source": ready[chunk.source_id].kind, "score": scores[chunk.id]} for chunk in rows.values()]
        by_chunk = {h["chunk_id"]: h for h in recalled}
        for n, ranking in enumerate(rankings):
            route = "bm25" if n == 0 else "vector"
            record_stage("source_" + route + "_recall", outputs=[{**by_chunk[key], route + "_rank": raw_ranks.get(route, {}).get(key, position),
                route + "_score": raw_scores.get(route, {}).get(key)} for position, key in enumerate(ranking, 1)], parameters={
                    "query": expanded, "backend": "rules_lexical_overlap" if s.rag_mode != "real" else "opensearch" if n == 0 else "milvus",
                    "raw_scores": "available" if raw_scores.get(route) else "not_reported_by_adapter", "scope": scope})
        record_stage("source_fusion", recalled, [{**h, "fusion_id": h["chunk_id"]} for h in hits], replay="rrf",
            parameters={"method": "RRF", "k": 60, "limit": min(s.reranker_max_candidates, s.reranker_max_windows),
                "routes": {"bm25" if n == 0 else "vector": [[key, raw_scores.get("bm25" if n == 0 else "vector", {}).get(key)]
                    for key in ranking] for n, ranking in enumerate(rankings)},
                "authorized_ids": sorted(h["chunk_id"] for h in hits), "tie_break": "score_desc_physical_chunk_id_asc"},
            reasons={h["id"]: "FUSION_LIMIT_OR_SOURCE_INVALID" for h in recalled if h["id"] not in {r["id"] for r in hits}})
    ordered = await rank(query, hits, with_scores=True) if inspection_candidates else (
        await rank(query, hits) if s.rag_mode == "real" else hits)
    # Fence after remote reranking as well as before search.
    await session.flush()
    valid = {source.id: source for source in await authorized_sources(session, tenant_id, **scope)
        if text_current(source) and policy_current(source) and source.index_identity == index_identity()
        and source.parser_profile == profile(source.filename)}
    before_fence = list(ordered)
    ordered = [h for h in ordered if h["source_id"] in valid
        and h["generation"] == valid[h["source_id"]].generation
        and h["build_id"] == valid[h["source_id"]].text_build_id]
    record_stage("source_version_revalidation", before_fence, ordered,
        reasons={h["id"]: "VERSION_REVALIDATION_FAILED" for h in before_fence if h not in ordered})
    from backend.source_evidence import complete_hits

    before_completion = list(ordered)
    ordered = await complete_hits(session, ordered, {k: v for k, v in ready.items() if k in valid})
    record_stage("source_dependency_completion", before_completion, ordered,
        reasons={h["id"]: "INCOMPLETE_SOURCE_DEPENDENCY" for h in before_completion if h["id"] not in {r["id"] for r in ordered}})
    if inspection_candidates:
        return ordered
    output, seen, selection_reasons = [], {}, {}
    for hit in ordered:
        if hit["text"] not in seen:
            seen[hit["text"]] = hit["id"]
            output.append(hit)
        else:
            selection_reasons[hit["id"]] = {"action": "merged", "reason": "DEDUP_MERGED", "merged_into": seen[hit["text"]]}
        if len(output) >= min(limit, 5):
            break
    record_stage("source_context_selection", ordered, output, parameters={"limit": min(limit, 5)},
        reasons={h["id"]: selection_reasons.get(h["id"], "SOURCE_TOP_K") for h in ordered if h not in output})
    return output
