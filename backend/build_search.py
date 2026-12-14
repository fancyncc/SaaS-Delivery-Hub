"""Versioned BM25 publication helpers; SQL supplies the allowed build pairs."""

from collections import defaultdict


def build_filter(source_ids, builds, field):
    if builds is None:
        return {"terms": {field: source_ids}}
    grouped = defaultdict(list)
    for identifier in source_ids:
        grouped[builds.get(identifier, "")].append(identifier)
    choices = []
    for build_id, identifiers in grouped.items():
        clause = {"bool": {"filter": [{"terms": {field: identifiers}}]}}
        if build_id:
            clause["bool"]["filter"].append({"term": {"build_id": build_id}})
        else:
            clause["bool"]["must_not"] = [{"exists": {"field": "build_id"}}]
        choices.append(clause)
    return {"bool": {"should": choices, "minimum_should_match": 1}}


def physical_id(build_id, chunk_id):
    return f"{build_id}:{chunk_id}" if build_id else chunk_id


def logical_id(hit):
    return hit.get("_source", {}).get("chunk_id") or hit["_id"]


def validate_bulk(payload, expected_ids):
    from fastapi import HTTPException

    items = payload.get("items", [])
    if (payload.get("errors", True) or len(items) != len(expected_ids)
            or any(item.get("index", {}).get("_id") != identifier
                or item.get("index", {}).get("status") not in {200, 201}
                for item, identifier in zip(items, expected_ids, strict=True))):
        raise HTTPException(503, {"code": "INDEX_PUBLISH_INCOMPLETE"})


async def cleanup(session, tenant_id, namespace, source_id, index):
    from sqlalchemy import select

    from backend.chunk_build_models import IndexBuild
    from backend.knowledge_index_models import IndexedDocument
    from backend.lexical_index import client, delete_entries
    from backend.retrieval_sources_models import RetrievalSource

    if namespace not in {"source", "unit"}:
        return
    model = RetrievalSource if namespace == "source" else IndexedDocument
    source = await session.scalar(select(model).where(model.id == source_id, model.tenant_id == tenant_id)
        .with_for_update())
    protected = list(await session.scalars(select(IndexBuild.id).where(IndexBuild.namespace == namespace,
        IndexBuild.source_id == source_id, IndexBuild.tenant_id == tenant_id,
        IndexBuild.status.in_(["pending", "parsing", "embedding", "publishing", "retry_wait"]))))
    if source:
        protected.extend(value for value in (source.active_build_id, source.text_build_id) if value)
    keep = [{"terms": {"build_id": protected}}] if protected else []
    if source and not source.active_build_id and source.phase not in {"inactive", "superseded", "blocked", "review_required"}:
        keep.append({"bool": {"must_not": [{"exists": {"field": "build_id"}}]}})
    field = "source_id" if namespace == "source" else "document_id"
    query = {"bool": {"filter": [{"term": {"tenant_id": tenant_id}}, {"term": {field: source_id}}]}}
    if keep:
        query["bool"]["must_not"] = [{"bool": {"should": keep, "minimum_should_match": 1}}]
    async with client() as http:
        await delete_entries(http, index + ("-sources" if namespace == "source" else "-v3"), query)
