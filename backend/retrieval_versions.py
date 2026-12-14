"""PostgreSQL is the version authority for both retrieval branches."""

from sqlalchemy import func, select, update

from backend.models import KnowledgeDocument


def text_current(source):
    """Version plus exact SQL publication, never agreement between search hits."""
    return bool(source and source.latest_version and source.text_version == source.latest_version
        and source.text_build_id and source.text_build_id == source.desired_build_id
        and source.phase not in {"inactive", "superseded", "blocked", "review_required"})


def vectors_current(source):
    return bool(text_current(source) and source.vector_version == source.latest_version
        and source.active_build_id == source.desired_build_id)


def clear_readiness(source):
    source.text_version = source.vector_version = ""


async def record_latest(session, source, document=None):
    """Called inside upload/registration transactions, never by external indexes.

    Knowledge business versions are separate rows. Updating every row in the
    server-owned lineage also makes stale per-version sources fail closed.
    """
    if document is not None:
        latest = await session.scalar(select(func.max(KnowledgeDocument.version)).where(
            KnowledgeDocument.tenant_id == document.tenant_id,
            KnowledgeDocument.title == document.title, KnowledgeDocument.project_id == document.project_id))
        version = str(latest or document.version)
    else:
        await session.flush()
        await session.refresh(source, attribute_names=["version", "generation"])
        version = str(source.version if source.kind == "knowledge" else source.generation)
    source.latest_version = version
    await session.flush()
    model = type(source)
    if source.lineage_id:
        # Source kind is part of ownership; a conversation attachment and a
        # business document cannot form a lineage merely by sharing an ID.
        conditions = [model.tenant_id == source.tenant_id, model.lineage_id == source.lineage_id]
        if hasattr(model, "kind"):
            conditions.append(model.kind == source.kind)
        await session.execute(update(model).where(*conditions).values(latest_version=version))
    return version


async def assert_evidence_current(session, evidence):
    """Fence immediately before generation, after any context/tool awaits."""
    from fastapi import HTTPException

    from backend.chunk_build_models import IndexBuild
    from backend.knowledge_index_models import IndexedDocument
    from backend.knowledge_retrieval import governed_document
    from backend.retrieval_sources import current, policy_current
    from backend.retrieval_sources_models import RetrievalSource

    for item in evidence:
        if item.get("kind") != "customer_document":
            continue
        build_id = item.get("build_id")
        valid = True
        if build_id:
            build = await session.get(IndexBuild, build_id, populate_existing=True)
            if not build:
                valid = False
            elif build.namespace == "unit":
                source = await session.get(IndexedDocument, build.source_id, populate_existing=True)
                document = await session.get(KnowledgeDocument, source.origin_id, populate_existing=True) if source else None
                newest = await session.scalar(select(func.max(KnowledgeDocument.version)).where(
                    KnowledgeDocument.tenant_id == document.tenant_id, KnowledgeDocument.title == document.title)) if document else None
                if item.get("version_selection", {}).get("mode") == "version":
                    from backend.historical_retrieval import published_build
                    historical = await published_build(session, source, document) if document and document.active else None
                    valid = bool(historical and historical.id == build_id
                        and str(document.version) == str(item.get("version"))
                        and str(document.version) == str(item["version_selection"].get("version")))
                else:
                    valid = bool(document and document.active and document.version == newest
                        and governed_document(source, document) and source.text_build_id == build_id)
            else:
                source = await session.get(RetrievalSource, build.source_id, populate_existing=True)
                valid = bool(source and text_current(source) and policy_current(source)
                    and source.text_build_id == build_id and await current(session, source))
        elif item.get("document_id") and item.get("version"):
            document = await session.get(KnowledgeDocument, item["document_id"], populate_existing=True)
            if document:
                newest = await session.scalar(select(func.max(KnowledgeDocument.version)).where(
                    KnowledgeDocument.tenant_id == document.tenant_id, KnowledgeDocument.title == document.title))
                valid = document.active and str(document.version) == str(item["version"]) and document.version == newest
        if not valid:
            raise HTTPException(409, {"code": "EVIDENCE_VERSION_CHANGED", "reason": "document_processing"})
