"""Milvus stores derived vectors; SQL owns visibility, evidence and publication refs."""

import asyncio
import hashlib
import json
import math
from uuid import uuid4

from fastapi import HTTPException

from backend.config import get_settings

SCHEMA_VERSION = "milvus-v1"
STRING_FIELDS = {
    "pk": 64, "namespace": 24, "tenant_id": 36, "project_id": 36,
    "owner_id": 36, "conversation_id": 36, "chunk_id": 160,
    "document_id": 36, "source_id": 80, "source_type": 24,
    "revision": 32, "index_version": 200, "embedding_fingerprint": 200,
    "title": 2048, "content": 8192, "metadata_json": 16384,
}


def storage_identity():
    s = get_settings()
    return [SCHEMA_VERSION, s.milvus_database, s.milvus_collection_prefix]


def collection(dimensions, prefix=None):
    return f"{prefix or get_settings().milvus_collection_prefix}_{dimensions}"


def key(namespace, tenant, chunk, revision):
    return hashlib.sha256(json.dumps([namespace, tenant, chunk, revision]).encode()).hexdigest()


def reference(namespace, row):
    return key(namespace, row.tenant_id, row.id, row.vector_revision)


def utf8(value, size):
    return str(value or "").encode("utf-8")[:size].decode("utf-8", errors="ignore")


def expression(field, values):
    if field not in STRING_FIELDS:
        raise ValueError("Unknown Milvus filter field")
    return field + " in " + json.dumps(list(values), ensure_ascii=True)


def _ensure(client, dimensions, *, name=None):
    from pymilvus import DataType

    name = name or collection(dimensions)
    if not client.has_collection(name):
        schema = client.create_schema(auto_id=False, enable_dynamic_field=False)
        for field, length in STRING_FIELDS.items():
            schema.add_field(field, DataType.VARCHAR, max_length=length, is_primary=field == "pk")
        schema.add_field("generation", DataType.INT64)
        schema.add_field("embedding", DataType.FLOAT_VECTOR, dim=dimensions)
        indexes = client.prepare_index_params()
        indexes.add_index("embedding", index_type="AUTOINDEX", metric_type="COSINE")
        # Concurrent API/worker startup may race. Validate the winner's schema below.
        try:
            client.create_collection(name, schema=schema, index_params=indexes,
                                     consistency_level="Strong")
        except Exception:
            if not client.has_collection(name):
                raise
    fields = {f["name"]: f for f in client.describe_collection(name)["fields"]}
    if (set(fields) != {*STRING_FIELDS, "generation", "embedding"}
            or int(fields["embedding"]["params"]["dim"]) != dimensions
            or any(fields[f]["type"] != DataType.VARCHAR
                   or int(fields[f]["params"]["max_length"]) != length
                   for f, length in STRING_FIELDS.items())
            or not fields["pk"].get("is_primary")
            or fields["generation"]["type"] != DataType.INT64
            or fields["embedding"]["type"] != DataType.FLOAT_VECTOR):
        raise ValueError("Milvus collection schema mismatch; use a new collection prefix")
    index = client.describe_index(name, "embedding")
    if index.get("metric_type") != "COSINE":
        raise ValueError("Milvus collection must use COSINE similarity")
    client.load_collection(name)


async def _run(operation, dimensions, *, ensure=True, prefix=None, database=None):
    def run():
        from pymilvus import MilvusClient

        s = get_settings()
        client = MilvusClient(uri=s.milvus_uri, token=s.milvus_token,
                              db_name=database or s.milvus_database, timeout=s.milvus_timeout)
        try:
            if ensure:
                _ensure(client, dimensions, name=collection(dimensions, prefix))
            return operation(client, collection(dimensions, prefix))
        finally:
            client.close()
    try:
        return await asyncio.to_thread(run)
    except Exception as exc:
        raise HTTPException(503, {"code": "VECTOR_STORE_UNAVAILABLE"}) from exc


async def publish(session, namespace, source, rows, *, dimensions, title="", project_id=None,
                  owner_id=None, conversation_id=None, source_id=None, source_type=None,
                  index_version="", generation=0, revision=None):
    """New physical revisions never overwrite the SQL-visible previous publication."""
    revision = revision or uuid4().hex
    data = []
    for row in rows:
        if row.tenant_id != source.tenant_id:
            raise ValueError("Vector tenant does not match its SQL source")
        vector = row.embedding
        if vector is None:
            if namespace != "history":
                raise ValueError("Missing Milvus embedding")
            row.vector_revision = ""
            continue
        if len(vector) != dimensions or not all(math.isfinite(v) for v in vector) or not any(vector):
            raise ValueError("Invalid Milvus embedding")
        row.vector_revision = revision
        content = getattr(row, "text", getattr(row, "body", getattr(row, "index_text", "")))
        metadata = {k: getattr(row, k) for k in ("ordinal", "heading", "location", "structure", "citation_id", "content_hash")
                    if hasattr(row, k)}
        metadata.update({k: row.structure[k] for k in ("embedding_hash", "build_id")
                         if hasattr(row, "structure") and k in row.structure})
        metadata["content_truncated"] = len(content.encode("utf-8")) > STRING_FIELDS["content"]
        encoded = json.dumps(metadata, ensure_ascii=False, separators=(",", ":"))
        if len(encoded.encode("utf-8")) > STRING_FIELDS["metadata_json"]:
            encoded = json.dumps({"metadata_truncated": True, "content_truncated": metadata["content_truncated"],
                                  **{k: metadata[k] for k in ("embedding_hash", "build_id") if k in metadata}})
        entry = dict.fromkeys(STRING_FIELDS, "")
        entry.update(pk=reference(namespace, row), namespace=namespace, tenant_id=row.tenant_id,
                     project_id=project_id or "", owner_id=owner_id or "", conversation_id=conversation_id or "",
                     chunk_id=row.id, document_id=source.id, source_id=source_id or (row.id if namespace == "history" else source.id),
                     source_type=source_type or namespace, revision=revision, index_version=index_version,
                     embedding_fingerprint=getattr(row, "embedding_fingerprint", getattr(row, "embedding_identity", "")),
                     title=utf8(title, STRING_FIELDS["title"]), content=utf8(content, STRING_FIELDS["content"]),
                     metadata_json=encoded, generation=generation, embedding=vector)
        # IDs and fences must never be silently shortened.
        if any(len(entry[f].encode("utf-8")) > size for f, size in STRING_FIELDS.items()):
            raise ValueError("Milvus identity exceeds schema capacity")
        data.append(entry)
    if data:
        def write(client, name):
            for start in range(0, len(data), 64):
                batch = data[start:start + 64]
                result = client.upsert(name, batch)
                if result.get("upsert_count") != len(batch):
                    raise ValueError("Incomplete Milvus publication")
        await _run(write, dimensions)
    if not any(getattr(row, "structure", {}).get("build_id") for row in rows):
        enqueue_cleanup(session, source.tenant_id, namespace, source.id, owner_id=owner_id)


async def hydrate(namespace, rows, *, dimensions):
    """Reuse only vectors addressed by this source's exact committed SQL refs."""
    wanted = {reference(namespace, row): row for row in rows if row.vector_revision}
    if not wanted:
        return
    def read(client, name):
        output = []
        keys = list(wanted)
        for start in range(0, len(keys), 256):
            output.extend(client.get(name, keys[start:start + 256], output_fields=["embedding"]))
        return output
    for item in await _run(read, dimensions):
        if item["pk"] in wanted:
            wanted[item["pk"]].embedding = item["embedding"]


async def search(namespace, references, vector, *, limit=30, minimum=None):
    """Filter exact SQL publication keys BEFORE ANN LIMIT, then merge scoped batches."""
    wanted = {key(namespace, tenant, chunk, revision): chunk
              for tenant, chunk, revision in references if revision}
    if not wanted:
        return []
    def read(client, name):
        output = {}
        keys = list(wanted)
        for start in range(0, len(keys), 256):
            results = client.search(name, [vector], anns_field="embedding",
                filter=expression("pk", keys[start:start + 256]), limit=limit,
                search_params={"metric_type": "COSINE", "params": {}},
                output_fields=["chunk_id"], consistency_level="Strong")
            for item in results[0]:
                pk, score = str(item.get("pk", item.get("id"))), float(item["distance"])
                if pk in wanted and math.isfinite(score) and (minimum is None or score >= minimum):
                    chunk = wanted[pk]
                    output[chunk] = max(output.get(chunk, -math.inf), score)
        return sorted(output.items(), key=lambda pair: (-pair[1], pair[0]))[:limit]
    return await _run(read, len(vector))


def enqueue_cleanup(session, tenant, namespace, document, *, owner_id=None, reconcile_until=0, build_search=False):
    from backend.models import CleanupOutbox

    session.add(CleanupOutbox(tenant_id=tenant, payload={"vector_document": document,
        "vector_namespace": namespace, "vector_owner_id": owner_id or getattr(session, "info", {}).get("rls_context", {}).get("app.current_user_id", ""),
        "milvus_collection_prefix": get_settings().milvus_collection_prefix,
        "milvus_database": get_settings().milvus_database,
        "reconcile_until": reconcile_until, "build_search": build_search,
        "search_index": get_settings().opensearch_index}))


async def cleanup(session, tenant, namespace, document, *, prefix=None, owner_id=None, database=None):
    # Background cleanup runs without a request actor. Private SQL publication refs
    # must be read under their recorded owner, otherwise RLS would hide live rows.
    from sqlalchemy import text

    original = None
    if owner_id and session.bind.dialect.name == "postgresql":
        original = (await session.scalar(text("SELECT current_setting('app.current_user_id', true)"))) or ""
        await session.execute(text("SELECT set_config('app.current_user_id', :owner, true)"), {"owner": owner_id})
    try:
        await _cleanup(session, tenant, namespace, document, prefix=prefix, database=database)
    finally:
        if original is not None:
            await session.execute(text("SELECT set_config('app.current_user_id', :owner, true)"), {"owner": original})


async def _cleanup(session, tenant, namespace, document, *, prefix=None, database=None):
    """Lock the SQL publisher before pruning non-current revisions, including orphans."""
    from sqlalchemy import select

    from backend.chat_models import ChatConversation, ChatMessage
    from backend.knowledge_index_models import IndexedDocument, RetrievalUnit
    from backend.knowledge_models import KnowledgePiece
    from backend.models import KnowledgeDocument, Project
    from backend.retrieval_sources_models import RetrievalChunk, RetrievalSource

    models = {"knowledge": (KnowledgeDocument, KnowledgePiece, KnowledgePiece.document_id),
              "unit": (IndexedDocument, RetrievalUnit, RetrievalUnit.document_id),
              "source": (RetrievalSource, RetrievalChunk, RetrievalChunk.source_id),
              "history": (ChatConversation, ChatMessage, ChatMessage.conversation_id)}
    if namespace == "project":
        if await session.scalar(select(Project.id).where(Project.id == document, Project.tenant_id == tenant).with_for_update()):
            raise ValueError("Project must be physically purged before vector cleanup")
        live = []
    else:
        parent, model, foreign = models[namespace]
        await session.scalar(select(parent).where(parent.id == document, parent.tenant_id == tenant).with_for_update())
        rows = list(await session.scalars(select(model).where(foreign == document, model.tenant_id == tenant)))
        live = [reference(namespace, row) for row in rows if row.vector_revision]
        from backend.chunk_build_models import BuildChunk, IndexBuild
        candidates = list((await session.execute(select(BuildChunk.chunk_id, BuildChunk.vector_revision)
            .join(IndexBuild, BuildChunk.build_id == IndexBuild.id).where(
                IndexBuild.tenant_id == tenant, IndexBuild.namespace == namespace, IndexBuild.source_id == document,
                IndexBuild.status.in_(["pending", "parsing", "embedding", "publishing", "retry_wait"]),
                IndexBuild.storage["prefix"].as_string() == (prefix or get_settings().milvus_collection_prefix),
                IndexBuild.storage["database"].as_string() == (database or get_settings().milvus_database)))).all())
        live.extend(key(namespace, tenant, chunk_id, revision) for chunk_id, revision in candidates)
    def prune(client, _):
        for dimensions in (512, 1024):
            name = collection(dimensions, prefix)
            if not client.has_collection(name):
                continue
            scope = (("tenant_id", tenant), ("project_id", document)) if namespace == "project" else (
                ("namespace", namespace), ("tenant_id", tenant), ("document_id", document))
            clause = " and ".join(expression(f, [v]) for f, v in scope)
            # Avoid an unbounded NOT IN expression: scan keys, then delete bounded batches.
            iterator = client.query_iterator(name, filter=clause, output_fields=["pk"], batch_size=256)
            try:
                keep = set(live)
                while batch := iterator.next():
                    stale = [item["pk"] for item in batch if item["pk"] not in keep]
                    if stale:
                        client.delete(name, ids=stale)
            finally:
                iterator.close()
    await _run(prune, 1024, ensure=False, prefix=prefix, database=database)


async def probe():
    try:
        await _run(lambda client, name: client.get_load_state(name), get_settings().embedding_dimensions)
        return True
    except Exception:
        return False
