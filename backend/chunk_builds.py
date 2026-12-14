"""SQL-owned checkpoints. External writes may repeat; publication never goes partial."""

import json
import math
import time
from types import SimpleNamespace
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import and_, case, delete, exists, or_, select, update

from backend.chunk_build_models import BuildChunk, ChunkIdentity, IndexBuild, ParseSnapshot
from backend.chunk_identity import text_hash
from backend.chunk_matching import match_chunks
from backend.models import utcnow
from backend.retrieval_source_policy import fingerprint

LEASE_SECONDS = 1100


def error(code, status=409):
    return HTTPException(status, {"code": code})


def scope(source, namespace):
    return dict(tenant_id=source.tenant_id, namespace=namespace, source_id=source.id,
        project_id=getattr(source, "project_id", None), owner_id=getattr(source, "owner_id", None),
        conversation_id=getattr(source, "conversation_id", None))


def recoverable(model):
    """A process death cannot strand a source in parsing/indexing forever."""
    return or_(model.phase.in_(["pending", "failed"]), and_(
        model.phase.in_(["parsing", "indexing"]), exists(select(IndexBuild.id).where(
            IndexBuild.id == model.desired_build_id, IndexBuild.tenant_id == model.tenant_id,
            IndexBuild.lease_expires_at <= time.time(),
            IndexBuild.status.in_(["pending", "parsing", "embedding", "publishing", "retry_wait"])))))


async def acquire(session, source, namespace, fence, identity, model_fingerprint, dimensions, *, project_id=None, validate=None):
    """Serialize creation on the source, then release all DB locks before I/O.

    Indexing is a transaction boundary: callers must not wrap it in a savepoint.
    Every checkpoint below commits independently of later model failures.
    """
    from backend.config import get_settings

    await session.flush()
    await session.scalar(select(type(source)).where(type(source).id == source.id).with_for_update()
        .execution_options(populate_existing=True))
    if validate:
        await validate()
    settings = get_settings()
    storage = {"prefix": settings.milvus_collection_prefix, "database": settings.milvus_database,
               "search_index": settings.opensearch_index}
    request_hash = fingerprint([fence, identity, model_fingerprint, dimensions, storage, settings.rag_mode])
    build = await session.scalar(select(IndexBuild).where(IndexBuild.tenant_id == source.tenant_id,
        IndexBuild.namespace == namespace, IndexBuild.source_id == source.id,
        IndexBuild.request_hash == request_hash).with_for_update())
    if build and build.status in {"cancelled", "superseded", "blocked"}:
        raise error("INDEX_BUILD_SUPERSEDED")
    if build and build.lease_token and build.lease_expires_at > time.time():
        raise error("INDEX_BUILD_BUSY")
    if build is None:
        owned = scope(source, namespace)
        owned["project_id"] = project_id or owned["project_id"]
        build = IndexBuild(**owned, request_hash=request_hash, source_version=str(fence.get("version", "1")),
            source_fence=fence, index_identity=identity, embedding_fingerprint=model_fingerprint,
            dimensions=dimensions, storage=storage)
        session.add(build)
        await session.flush()
    token = str(uuid4())
    build.lease_token, build.lease_expires_at = token, time.time() + LEASE_SECONDS
    source.desired_build_id = build.id
    # Only the new desired build can publish. Prior partial builds retain their
    # checkpoints for diagnosis but no longer qualify for publication.
    await session.execute(update(IndexBuild).where(IndexBuild.tenant_id == source.tenant_id,
        IndexBuild.namespace == namespace, IndexBuild.source_id == source.id, IndexBuild.id != build.id,
        IndexBuild.status.in_(["pending", "parsing", "embedding", "publishing", "retry_wait"]))
        .values(status="superseded", lease_token="", lease_expires_at=0))
    if settings.rag_mode == "real":
        from backend.vector_store import enqueue_cleanup
        # Register reconciliation BEFORE any external write, including writes
        # from an expired/deleted worker that arrive after the first cleanup.
        enqueue_cleanup(session, source.tenant_id, namespace, source.id,
            owner_id=getattr(source, "owner_id", None),
            reconcile_until=time.time() + LEASE_SECONDS + 60, build_search=True)
    await session.commit()
    return BuildWork(session, source, build, token)


class BuildWork:
    def __init__(self, session, source, build, token):
        self.session, self.source, self.build, self.token = session, source, build, token
        self.build_id = build.id
        self.source_id = source.id

    async def guard(self, status=None):
        # All paths lock source -> build -> chunk, including source updates and
        # cleanup, so a progress commit cannot deadlock a source registration.
        model = type(self.source)
        desired = await self.session.scalar(select(model.desired_build_id).where(
            model.id == self.source_id, model.tenant_id == self.build.tenant_id).with_for_update())
        if desired != self.build_id:
            raise error("INDEX_BUILD_LEASE_LOST")
        values = {"lease_expires_at": time.time() + LEASE_SECONDS}
        if status:
            values["status"] = status
        result = await self.session.execute(update(IndexBuild).where(IndexBuild.id == self.build.id,
            IndexBuild.tenant_id == self.build.tenant_id, IndexBuild.lease_token == self.token,
            IndexBuild.lease_expires_at > time.time(),
            IndexBuild.status.not_in(["superseded", "cancelled", "blocked"]))
            .values(**values).execution_options(synchronize_session=False))
        if result.rowcount != 1:
            raise error("INDEX_BUILD_LEASE_LOST")

    async def prepare(self, parse_key, planner, previous, indexer):
        """Commit the entire parse/matching manifest before any embedding call."""
        snapshot = await self.session.scalar(select(ParseSnapshot).where(
            ParseSnapshot.tenant_id == self.build.tenant_id, ParseSnapshot.namespace == self.build.namespace,
            ParseSnapshot.source_id == self.build.source_id, ParseSnapshot.fingerprint == parse_key))
        if snapshot is None:
            await self.guard("parsing")
            await self.session.commit()
            payload = await planner()
            rows = payload["rows"]
            if not rows:
                raise error("INDEX_EMPTY", 422)
            identifiers = match_chunks(rows, previous)
            inherited = set(identifiers) & {row["id"] for row in previous}
            for row, identifier in zip(rows, identifiers, strict=True):
                row["id"] = identifier
                if identifier not in inherited:
                    node = row["payload"].get("node_id")
                    origins = [old["id"] for old in previous if node and old["id"] not in inherited
                        and old.get("payload", {}).get("node_id") == node]
                    if origins:
                        row["payload"]["derived_from"] = origins
                existing = await self.session.get(ChunkIdentity, identifier)
                if existing is None:
                    owned = {k: getattr(self.build, k) for k in (
                        "tenant_id", "namespace", "source_id", "project_id", "owner_id", "conversation_id")}
                    owned["source_id"] = self.build.source_fence.get("lineage_id", self.build.source_id)
                    self.session.add(ChunkIdentity(id=identifier, **owned))
                elif (existing.tenant_id, existing.namespace, existing.source_id) != (
                        self.build.tenant_id, self.build.namespace,
                        self.build.source_fence.get("lineage_id", self.build.source_id)):
                    raise error("INDEX_CHUNK_SCOPE_MISMATCH")
            await self.guard()
            snapshot = ParseSnapshot(**{k: getattr(self.build, k) for k in (
                "tenant_id", "namespace", "source_id", "project_id", "owner_id", "conversation_id")},
                fingerprint=parse_key, payload=payload)
            self.session.add(snapshot)
            await self.session.flush()
        self.build.snapshot_id = snapshot.id
        existing = list(await self.session.scalars(select(BuildChunk).where(BuildChunk.build_id == self.build.id)
            .order_by(BuildChunk.ordinal)))
        if not existing:
            revision = self.build.id.replace("-", "")
            from backend.vector_store import key
            for ordinal, row in enumerate(snapshot.payload["rows"]):
                value = await indexer(row)
                self.session.add(BuildChunk(build_id=self.build.id, chunk_id=row["id"],
                    tenant_id=self.build.tenant_id, ordinal=ordinal, parent_id=row.get("parent_id"),
                    path=row.get("path", ""), heading=row.get("heading", ""), body=row["body"],
                    content_hash=text_hash(row["body"]), index_text=value,
                    embedding_hash=fingerprint([value, self.build.embedding_fingerprint]), payload=row["payload"],
                    vector_revision=revision, vector_pk=key(self.build.namespace, self.build.tenant_id, row["id"], revision)))
            self.build.expected_chunks = len(snapshot.payload["rows"])
        await self.guard("embedding")
        await self.session.commit()
        chunks = list(await self.session.scalars(select(BuildChunk).where(BuildChunk.build_id == self.build.id)
            .order_by(BuildChunk.ordinal)))
        if len(chunks) != self.build.expected_chunks or [c.ordinal for c in chunks] != list(range(len(chunks))):
            raise error("INDEX_MANIFEST_INVALID")
        return snapshot.payload, chunks

    def vector_row(self, chunk, vector):
        return SimpleNamespace(id=chunk.chunk_id, tenant_id=chunk.tenant_id, body=chunk.body,
            text=chunk.body, index_text=chunk.index_text, embedding=vector,
            embedding_fingerprint=self.build.embedding_fingerprint, vector_revision=chunk.vector_revision,
            ordinal=chunk.ordinal, heading=chunk.heading, content_hash=chunk.content_hash,
            structure={**chunk.payload, "embedding_hash": chunk.embedding_hash, "build_id": self.build.id})

    async def process(self, chunks, embed, previous, *, real, vector_options):
        """One durable acknowledgement per chunk; batch size does not define identity."""
        from backend import vector_store

        reused, computed = 0, 0
        cache = {}
        for row in previous:
            if row.embedding is not None and row.embedding_fingerprint == self.build.embedding_fingerprint:
                cache[fingerprint([row.index_text, row.embedding_fingerprint])] = row.embedding
        for chunk in chunks:
            build_id, chunk_id = chunk.build_id, chunk.chunk_id
            if chunk.status == "completed":
                if not real or await self.read_vector(chunk):
                    continue
                # Repair a missing external record without advertising partial data.
                chunk.status = "pending"
            if chunk.status == "failed":
                raise error("INDEX_CHUNK_FAILED", 422)
            now, token = time.time(), str(uuid4())
            await self.guard()
            await self.session.flush()
            claimed = await self.session.execute(update(BuildChunk).where(
                BuildChunk.build_id == chunk.build_id, BuildChunk.chunk_id == chunk.chunk_id,
                BuildChunk.next_attempt_at <= now,
                or_(BuildChunk.status.in_(["pending", "retry_wait"]),
                    (BuildChunk.status == "processing") & (BuildChunk.lease_expires_at <= now)))
                .values(status="processing", lease_token=token, lease_expires_at=now + LEASE_SECONDS,
                    attempts=BuildChunk.attempts + 1).execution_options(synchronize_session=False))
            if claimed.rowcount != 1:
                raise error("INDEX_CHUNK_BUSY")
            await self.session.commit()
            try:
                found = await self.read_vector(chunk) if real else None
                if not found:
                    vector = cache.get(chunk.embedding_hash)
                    if vector is None and real:
                        values = await embed([chunk.index_text])
                        if len(values) != 1:
                            raise ValueError("Embedding batch length mismatch")
                        vector = values[0]
                        computed += 1
                    elif vector is not None:
                        reused += 1
                    if real:
                        await self.guard()
                        await self.session.commit()
                        await vector_store.publish(self.session, self.build.namespace, self.source,
                            [self.vector_row(chunk, vector)], dimensions=self.build.dimensions,
                            revision=chunk.vector_revision, **vector_options)
                        if not await self.read_vector(chunk):
                            raise error("INDEX_VECTOR_INCOMPLETE", 503)
                        cache[chunk.embedding_hash] = vector
                await self.guard()
                result = await self.session.execute(update(BuildChunk).where(
                    BuildChunk.build_id == chunk.build_id, BuildChunk.chunk_id == chunk.chunk_id,
                    BuildChunk.lease_token == token, BuildChunk.status == "processing",
                    BuildChunk.lease_expires_at > time.time()).values(status="completed",
                        lease_token="", lease_expires_at=0, next_attempt_at=0, last_error="", completed_at=utcnow())
                    .execution_options(synchronize_session=False))
                if result.rowcount != 1:
                    raise error("INDEX_CHUNK_LEASE_LOST")
                chunk.status = "completed"
                if hasattr(self.source, "chunks_done"):
                    self.source.chunks_done = sum(c.status == "completed" for c in chunks)
                await self.session.commit()
            except BaseException as exc:
                await self.session.rollback()
                # Never persist provider messages, document text or credentials.
                code = "INDEX_CHUNK_INTERRUPTED" if not isinstance(exc, Exception) else "INDEX_CHUNK_DEPENDENCY_FAILED"
                await self.session.execute(update(BuildChunk).where(BuildChunk.build_id == build_id,
                    BuildChunk.chunk_id == chunk_id, BuildChunk.lease_token == token)
                    .values(status=case((BuildChunk.attempts >= 3, "failed"), else_="retry_wait"), next_attempt_at=time.time() + 30,
                        lease_token="", lease_expires_at=0, last_error=code))
                await self.session.commit()
                await self.refresh()
                raise
        return {"embeddings_reused": reused, "embeddings_computed": computed}

    async def read_vector(self, chunk):
        from backend.vector_store import _run

        def read(client, name):
            return client.get(name, [chunk.vector_pk], output_fields=["pk", "embedding", "embedding_fingerprint", "metadata_json"])
        entries = await _run(read, self.build.dimensions, prefix=self.build.storage["prefix"], database=self.build.storage["database"])
        if not entries:
            return None
        entry = entries[0]
        vector = entry.get("embedding", [])
        try:
            metadata = json.loads(entry["metadata_json"])
        except (KeyError, TypeError, ValueError):
            return None
        if (entry.get("pk") != chunk.vector_pk or len(vector) != self.build.dimensions
                or not all(math.isfinite(v) for v in vector) or not any(vector)
                or entry.get("embedding_fingerprint") != self.build.embedding_fingerprint
                or metadata.get("embedding_hash") != chunk.embedding_hash):
            return None
        return vector

    async def before_publish(self, validate, *, real):
        await self.guard("publishing")
        await self.session.commit()
        chunks = list(await self.session.scalars(select(BuildChunk).where(BuildChunk.build_id == self.build.id)
            .order_by(BuildChunk.ordinal).execution_options(populate_existing=True)))
        if len(chunks) != self.build.expected_chunks or any(c.status != "completed" for c in chunks):
            raise error("INDEX_BUILD_INCOMPLETE")
        if real:
            for chunk in chunks:
                if not await self.read_vector(chunk):
                    raise error("INDEX_VECTOR_INCOMPLETE", 503)
        await validate()
        return chunks

    async def publish(self, validate):
        """Call after search refresh, in the same transaction as SQL projections."""
        await self.session.scalar(select(type(self.source)).where(type(self.source).id == self.source.id)
            .with_for_update().execution_options(populate_existing=True))
        await self.guard()
        await validate(lock=True)
        if self.source.desired_build_id != self.build.id:
            raise error("INDEX_BUILD_SUPERSEDED")
        self.source.active_build_id = self.build.id
        from backend.config import get_settings
        self.source.vector_version = self.source.latest_version if get_settings().rag_mode == "real" else ""
        self.build.status, self.build.published_at = "ready", utcnow()
        self.build.lease_token, self.build.lease_expires_at = "", 0
        await self.session.flush()

    async def publish_text(self, validate):
        """Publish the complete lexical projection independently of embeddings.

        The caller has refreshed OpenSearch already. The version and the SQL
        projection commit together; a failed vector batch cannot roll them back.
        """
        await self.guard()
        await validate(lock=True)
        if self.source.desired_build_id != self.build_id:
            raise error("INDEX_BUILD_SUPERSEDED")
        self.source.text_build_id = self.build_id
        self.source.text_version = self.source.latest_version
        await self.session.flush()

    async def release(self, exc):
        # Roll back uncommitted projections, never previously saved checkpoints.
        build_id, token = self.build_id, self.token
        await self.session.rollback()
        await self.session.execute(update(IndexBuild).where(IndexBuild.id == build_id,
            IndexBuild.lease_token == token).values(status="retry_wait", lease_token="", lease_expires_at=0,
                last_error="INDEX_BUILD_INTERRUPTED" if not isinstance(exc, Exception) else "INDEX_BUILD_FAILED"))
        await self.session.commit()
        await self.refresh()

    async def refresh(self):
        build = await self.session.get(IndexBuild, self.build_id, populate_existing=True)
        source = await self.session.get(type(self.source), self.source_id, populate_existing=True)
        if build is not None:
            self.build = build
        if source is not None:
            self.source = source


async def discard_source(session, namespace, source_id, tenant_id):
    """Removal/revocation deletes persisted candidate evidence as well as live rows."""
    conditions = (IndexBuild.namespace == namespace, IndexBuild.source_id == source_id, IndexBuild.tenant_id == tenant_id)
    identities = list(await session.scalars(select(BuildChunk.chunk_id).where(
        BuildChunk.build_id.in_(select(IndexBuild.id).where(*conditions)))))
    await session.execute(delete(BuildChunk).where(BuildChunk.build_id.in_(select(IndexBuild.id).where(*conditions))))
    await session.execute(delete(IndexBuild).where(*conditions))
    await session.execute(delete(ParseSnapshot).where(ParseSnapshot.namespace == namespace,
        ParseSnapshot.source_id == source_id, ParseSnapshot.tenant_id == tenant_id))
    await session.execute(delete(ChunkIdentity).where(ChunkIdentity.id.in_(identities),
        ChunkIdentity.tenant_id == tenant_id, ~ChunkIdentity.id.in_(select(BuildChunk.chunk_id))))


async def retry_build(session, source, *, rebuild=False):
    """Manual retry retains identities/progress; explicit rebuild starts a new epoch."""
    build = await session.get(IndexBuild, source.desired_build_id) if source.desired_build_id else None
    if build and build.lease_token and build.lease_expires_at > time.time():
        raise error("INDEX_BUILD_BUSY")
    if rebuild:
        source.build_generation += 1
        if hasattr(source, "generation"):
            source.generation += 1
        source.desired_build_id = ""
    elif build:
        await session.execute(update(BuildChunk).where(BuildChunk.build_id == build.id,
            BuildChunk.status != "completed").values(status="pending", attempts=0,
                next_attempt_at=0, lease_token="", lease_expires_at=0, last_error=""))
        if build.status not in {"ready", "cancelled", "superseded", "blocked"}:
            build.status, build.last_error = "retry_wait", ""
