"""Versioned side-index lifecycle and bounded structure-preserving units."""

import asyncio
import hashlib
import json
import re
import time
from dataclasses import asdict

from fastapi import HTTPException
from sqlalchemy import delete, select

from backend.chunk_identity import (
    CHUNK_SCHEMA,
    bounded_index_text,
    embedding_fingerprint,
)
from backend.chunk_structure import stabilize_nodes
from backend.config import get_settings
from backend.document_parse_process import parse_isolated
from backend.document_parser import Node, parse
from backend.document_profiles import profile, profile_expression
from backend.index_content_policy import prepare_nodes, prepare_text
from backend.knowledge import lexemes
from backend.knowledge_index_models import DocumentNode, IndexedDocument, RetrievalUnit
from backend.models import KnowledgeDocument
from backend.retrieval_runtime import embeddings
from backend.retrieval_runtime import token_counts as model_counts
from backend.retrieval_source_policy import (
    KNOWLEDGE,
    POLICY_VERSION,
    SourceScope,
    authorize_origin,
    current_receipt,
    fingerprint,
    receipt,
    stamp_origin,
)


async def token_counts(texts):
    values = []
    for start in range(0, len(texts), 64):
        values.extend(await model_counts(texts[start : start + 64]))
    return values


def identity():
    from backend.retrieval_release import model_identity
    from backend.retrieval_runtime import settings

    s = settings()
    from backend.vector_store import storage_identity
    spec = {
        "rag_mode": get_settings().rag_mode,
        "checkpoint_schema": 1,
        "vector_store": storage_identity(),
        "source_policy": POLICY_VERSION,
        "chunk_schema": CHUNK_SCHEMA,
        **model_identity(),
        "query_style": s.embedding_query_style,
        "instruction": s.embedding_query_instruction,
        "max_length": s.embedding_max_length,
        "chunk_size": s.chunk_size,
        "chunk_overlap": s.chunk_overlap,
        "chunk_unit": "characters",
    }
    return (
        # Stored format identity remains stable across module-name changes.
        "v3-structure-1:"
        + hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()[:32]
    )


def index_state(source, *, current_identity=None):
    """Report the same readiness barrier used by retrieval, not just stored phase."""
    if source is None:
        return "missing"
    from backend.retrieval_versions import text_current, vectors_current
    published = text_current(source)
    if (source.phase == "ready" or published) and source.identity != (current_identity or identity()):
        return "stale"
    if (source.phase == "ready" or published) and source.parser_profile != profile(source.filename):
        return "stale"
    if (source.phase == "ready" or published) and not current_receipt(source.index_policy, source_type="knowledge", purpose=KNOWLEDGE):
        return "policy_stale"
    if published and (source.phase != "ready" or (get_settings().rag_mode == "real" and not vectors_current(source))):
        return "bm25_ready"
    if source.phase == "ready" and source.latest_version and not published:
        return "superseded" if source.text_version else "pending"
    return source.phase


def exact_terms(text):
    return sorted(set(re.findall(r"\$\[[^\n]+|[A-Za-z_][\w./:-]*|\d+(?:[.-]\d+)+", text)))


async def register(session, document, filename=None, raw=None, options=None):
    authorize_origin("knowledge", KNOWLEDGE, SourceScope(document.tenant_id, document.project_id))
    source = await session.scalar(
        select(IndexedDocument).where(
            IndexedDocument.origin_id == document.id, IndexedDocument.tenant_id == document.tenant_id
        )
    )
    if source:
        from backend.retrieval_versions import record_latest
        await record_latest(session, source, document)
        return source
    if (filename or document.source or "").lower().endswith((".doc", ".ppt", ".xls")):
        return None
    body_backed = raw is None and not document.index_status.startswith("indexed_")
    raw = raw if raw is not None else document.body.encode("utf-8")
    source = IndexedDocument(
        tenant_id=document.tenant_id,
        origin_id=document.id,
        filename=filename or "document.md",
        parser_profile=profile(filename or "document.md"),
        raw=raw,
        digest=hashlib.sha256(raw).hexdigest(),
        options=options or {},
        index_policy={"version": POLICY_VERSION, "state": "pending", "body_backed": body_backed},
    )
    first = await session.scalar(select(KnowledgeDocument.id).where(
        KnowledgeDocument.tenant_id == document.tenant_id, KnowledgeDocument.title == document.title,
        KnowledgeDocument.project_id == document.project_id).order_by(KnowledgeDocument.version, KnowledgeDocument.created_at).limit(1))
    source.lineage_id = first or document.id
    session.add(source)
    await session.flush()
    from backend.retrieval_versions import record_latest
    await record_latest(session, source, document)
    return source


async def split_node(node):
    from backend.chunk_builder import split_node as split

    return await split(node, token_counts)

async def remove_units(session, source_id):
    await session.execute(delete(RetrievalUnit).where(RetrievalUnit.document_id == source_id))
    await session.execute(delete(DocumentNode).where(DocumentNode.document_id == source_id))


async def deactivate_document(session, document):
    """Retain the business original, remove every derived representation."""
    from backend.cleanup import enqueue_index_cleanup
    from backend.knowledge_models import KnowledgePiece
    from backend.retrieval_sources import retire_source
    from backend.retrieval_sources_models import RetrievalSource

    source = await session.scalar(select(IndexedDocument).where(
        IndexedDocument.origin_id == document.id, IndexedDocument.tenant_id == document.tenant_id
    ).with_for_update())
    search_required = document.index_version.startswith("real:")
    if source:
        search_required = search_required or await session.scalar(select(RetrievalUnit.id).where(
            RetrievalUnit.document_id == source.id, RetrievalUnit.vector_revision != "").limit(1)) is not None
        await remove_units(session, source.id)
        from backend.chunk_builds import discard_source
        await discard_source(session, "unit", source.id, source.tenant_id)
        source.active_build_id = source.desired_build_id = ""
        source.text_build_id = ""
        source.text_version = source.vector_version = ""
        source.phase, source.error, source.metrics, source.warnings = "inactive", "", {}, []
    sources = list(await session.scalars(select(RetrievalSource).where(
        RetrievalSource.kind == "knowledge", RetrievalSource.origin_id == document.id,
        RetrievalSource.tenant_id == document.tenant_id).with_for_update()))
    for legacy_source in sources:
        await retire_source(session, legacy_source)
    await session.execute(delete(KnowledgePiece).where(KnowledgePiece.document_id == document.id))
    enqueue_index_cleanup(session, document.tenant_id, knowledge_ids=[document.id],
                          index_ids=[source.id] if source else [], search_required=search_required)
    document.active = False
    # Presence of a side-index does not change ownership of legacy text uploads.
    # Keep their version barrier visible to the deterministic retriever too.
    document.index_status = "indexed_inactive" if document.index_status.startswith("indexed_") else "inactive"
    document.index_error = ""


async def index_document(session, source):
    from backend.knowledge_search import publish

    origin = await session.get(KnowledgeDocument, source.origin_id, populate_existing=True)
    if not origin or not origin.active:
        await remove_units(session, source.id)
        from backend.cleanup import enqueue_index_cleanup

        enqueue_index_cleanup(session, source.tenant_id, index_ids=[source.id])
        source.phase = "inactive"
        return
    scope = SourceScope(origin.tenant_id, origin.project_id)
    authorize_origin("knowledge", KNOWLEDGE, scope)
    if source.tenant_id != origin.tenant_id:
        raise HTTPException(409, {"code": "INDEX_SCOPE_CHANGED"})
    newer = await session.scalar(select(KnowledgeDocument.id).where(
        KnowledgeDocument.tenant_id == origin.tenant_id, KnowledgeDocument.title == origin.title,
        KnowledgeDocument.version > origin.version).limit(1))
    if newer:
        # Old-version reindex requests must never take globally stable IDs back
        # from a newer publication. Keep history available for lineage matching.
        source.phase, source.desired_build_id = "superseded", ""
        return
    from backend.file_service import read_original
    original_raw = await read_original(session, source)
    body_backed = (source.index_policy or {}).get("body_backed",
        source.filename == "document.md" and not origin.index_status.startswith("indexed_"))
    if body_backed and source.raw != origin.body.encode("utf-8"):
        source.raw = origin.body.encode("utf-8")
        source.digest = hashlib.sha256(source.raw).hexdigest()
        original_raw = source.raw
    from backend.chunk_builds import acquire
    from backend.retrieval_runtime import settings as model_settings
    embedding_settings = model_settings()
    safe_title = prepare_text(origin.title).text
    started = time.perf_counter()

    def source_fence():
        return {"version": origin.version, "generation": source.build_generation,
            "lineage_id": source.lineage_id or source.id, "digest": source.digest,
            "raw": fingerprint(original_raw if source.file_version_id else source.raw), "options": fingerprint(source.options),
            "filename": source.filename, "title": fingerprint(origin.title), "project_id": origin.project_id,
            "body": fingerprint(origin.body) if body_backed else None, "policy": POLICY_VERSION}

    from backend.retrieval_versions import record_latest
    await record_latest(session, source, origin)
    fence = source_fence()
    previous_nodes = list(await session.scalars(select(DocumentNode).where(
        DocumentNode.document_id == source.id, DocumentNode.tenant_id == source.tenant_id)))
    previous_units = list(await session.scalars(select(RetrievalUnit).where(
        RetrievalUnit.document_id == source.id, RetrievalUnit.tenant_id == source.tenant_id).order_by(RetrievalUnit.ordinal)))
    predecessor = None
    if not previous_units and source.lineage_id:
        predecessor = await session.scalar(select(IndexedDocument).join(KnowledgeDocument,
            KnowledgeDocument.id == IndexedDocument.origin_id).where(
            IndexedDocument.tenant_id == source.tenant_id, IndexedDocument.lineage_id == source.lineage_id,
            IndexedDocument.id != source.id,
            select(RetrievalUnit.id).where(RetrievalUnit.document_id == IndexedDocument.id).exists(),
            KnowledgeDocument.version < origin.version).order_by(KnowledgeDocument.version.desc()).limit(1))
        if predecessor:
            previous_nodes = list(await session.scalars(select(DocumentNode).where(
                DocumentNode.document_id == predecessor.id, DocumentNode.tenant_id == source.tenant_id)))
            previous_units = list(await session.scalars(select(RetrievalUnit).where(
                RetrievalUnit.document_id == predecessor.id, RetrievalUnit.tenant_id == source.tenant_id)
                .order_by(RetrievalUnit.ordinal)))
    old_rows = [{"id": u.id, "heading": u.heading, "body": u.text,
        "payload": {"kind": u.kind, "node_id": u.node_id}} for u in previous_units]
    async def validate(*, lock=False):
        await session.refresh(source)
        await session.refresh(origin)
        if lock:
            await session.scalar(select(KnowledgeDocument).where(KnowledgeDocument.id == origin.id)
                .with_for_update().execution_options(populate_existing=True))
        if (not origin.active or source.tenant_id != origin.tenant_id or source_fence() != fence
                or source.latest_version != str(origin.version)):
            raise HTTPException(409, {"code": "INDEX_SOURCE_CHANGED"})


    work = await acquire(session, source, "unit", fence, identity(), embedding_fingerprint(embedding_settings),
        embedding_settings.embedding_dimensions, project_id=origin.project_id, validate=validate)
    try:
        if (work.build.status == "ready" and source.active_build_id == work.build.id
                and index_state(source) == "ready" and previous_units):
            work.build.lease_token, work.build.lease_expires_at = "", 0
            await session.commit()
            return
        source.phase = "parsing"
        parse_key = fingerprint([fingerprint(original_raw), source.filename, source.options,
            profile(source.filename), CHUNK_SCHEMA, embedding_settings.chunk_size, embedding_settings.chunk_overlap,
            POLICY_VERSION, origin.tenant_id, origin.project_id, "entity-metadata-1"])

        async def planner():
            parser = parse_isolated if source.filename.lower().endswith((".pdf", ".docx", ".pptx", ".xlsx", ".html", ".htm", ".py", ".ts", ".log", ".jsonl")) else parse
            parsed = await asyncio.to_thread(parser, source.filename, original_raw, **source.options)
            original_nodes = [asdict(node) for node in parsed.nodes]
            if origin.index_status.startswith("indexed_"):
                # The business display is an original-data projection. Keep it
                # with the original, never in the governed checkpoint payload.
                displayed, last_location = [], None
                for node in parsed.nodes:
                    if not node.text:
                        continue
                    marker = next(((key, node.location[key]) for key in ("page", "slide", "sheet") if key in node.location), None)
                    if marker and marker != last_location:
                        label = f"第 {marker[1]} 页" if marker[0] == "page" else f"第 {marker[1]} 张" if marker[0] == "slide" else f"工作表 {marker[1]}"
                        displayed.append("## " + label)
                        last_location = marker
                    displayed.append((node.context + "\n" if node.context else "") + node.text)
                origin.body = "\n\n".join(displayed)
            decision = prepare_text(origin.title + "\n" + json.dumps(original_nodes, ensure_ascii=False))
            if not decision.allowed:
                raise HTTPException(422, {"code": "INDEX_CONTENT_DENIED", "state": decision.state, "reason": decision.reason})
            safe_nodes, field_redactions = prepare_nodes(original_nodes)
            parsed.nodes = [Node(**value) for value in safe_nodes]
            stabilize_nodes(parsed.nodes, [n.structure for n in previous_nodes])
            from backend.chunk_builder import plan_nodes
            index_nodes, structures, parents = await plan_nodes(parsed.nodes, token_counts)
            from backend.evidence_context import identity_contexts
            contexts = identity_contexts(index_nodes, parsed.nodes)
            for structure in structures:
                refs = contexts.get(structure["id"])
                if refs:
                    structure["identity_nodes"] = [source.id + ":" + ref for ref in refs]
            from backend.entity_metadata import annotate_entities
            structures = annotate_entities(structures, source.id)
            entity_metadata = {n["id"]: {key: n[key] for key in ("entity_metadata_schema", "entity_ids", "entity_type", "applicability_declarations")} for n in structures}
            rows = []
            for node in index_nodes:
                pieces = await split_node(node)
                for part, text in enumerate(pieces):
                    rows.append({"heading": node.heading, "body": text, "parent_id": node.parent,
                        "path": source.filename, "payload": {"node_id": source.id + ":" + node.id,
                            "kind": node.kind, "index_context": node.index_context,
                            "location": {**node.location, **entity_metadata.get(node.id, {}), "source_spans": node.source_spans,
                                "relations": node.relations, "part": part, "parts": len(pieces), "node": node.id},
                            "parent": node.parent, "record": node.record, "tokens": (await token_counts([text]))[0],
                            "identifiers": exact_terms(text)}})
            return {"rows": rows, "structures": structures, "safe_nodes": safe_nodes,
                "redactions": {**decision.redactions, **({"structured_credential": field_redactions} if field_redactions else {})},
                "warnings": parsed.warnings, "format": parsed.format, "ocr_pages": parsed.ocr_pages,
                "parse_status": parsed.parse_status, "quality": parsed.quality, "parents": len(parents)}

        async def indexer(row):
            heading = row["heading"] + ("\n" + row["payload"]["index_context"] if row["payload"].get("index_context") else "")
            return await bounded_index_text(safe_title, heading, row["body"], token_counts, embedding_settings.embedding_max_length)

        payload, chunks = await work.prepare(parse_key, planner, old_rows, indexer)
        source.phase = "indexing"
        source.index_policy = receipt("knowledge", KNOWLEDGE, scope,
            fingerprint([source.digest, origin.title, origin.version, origin.project_id, origin.body]),
            fingerprint(payload["safe_nodes"]), redactions=payload["redactions"])
        source.index_policy = stamp_origin(origin, {**source.index_policy, "raw_digest": source.digest, "body_backed": body_backed})
        origin.index_policy = stamp_origin(origin, {**(source.index_policy if origin.index_status.startswith("indexed_")
            else origin.index_policy or {}), "version": POLICY_VERSION, "structured": source.index_policy})
        await session.commit()
        if get_settings().rag_mode == "real":
            from backend.vector_store import hydrate
            await hydrate("unit", previous_units, dimensions=embedding_settings.embedding_dimensions)
        nodes = [DocumentNode(id=source.id + ":" + n["id"], tenant_id=source.tenant_id,
            document_id=source.id, structure=n) for n in payload["structures"]]
        units = [RetrievalUnit(id=c.chunk_id, tenant_id=source.tenant_id, document_id=source.id,
            node_id=c.payload["node_id"], ordinal=c.ordinal, text=c.body, index_text=c.index_text,
            content_hash=c.content_hash, embedding_fingerprint=work.build.embedding_fingerprint,
            vector_revision="",
            heading=c.heading, kind=c.payload["kind"], location={**c.payload["location"], "build_id": work.build.id},
            parent=c.payload["parent"], record=c.payload["record"], tokens=c.payload["tokens"],
            lexemes=lexemes(safe_title + " " + c.heading + " " + c.body), identifiers=c.payload["identifiers"])
            for c in chunks]
        def same_position(left, right):
            return all(left.location.get(key) == right.location.get(key) for key in ("page", "slide", "sheet"))
        for i, unit in enumerate(units):
            unit.previous_id = units[i - 1].id if i and same_position(units[i - 1], unit) else None
            unit.next_id = units[i + 1].id if i + 1 < len(units) and same_position(unit, units[i + 1]) else None
        if get_settings().rag_mode == "real":
            await publish(source, units)
        await work.publish_text(validate)
        await remove_units(session, source.id)
        if predecessor:
            # Active projections have globally unique IDs. The new business
            # version takes their place atomically; historical text stays in builds.
            await remove_units(session, predecessor.id)
            predecessor.active_build_id = predecessor.desired_build_id = ""
            predecessor.phase = "superseded"
            from backend.vector_store import enqueue_cleanup as enqueue_previous_cleanup
            enqueue_previous_cleanup(session, source.tenant_id, "unit", predecessor.id)
        session.add_all(nodes)
        session.add_all(units)
        source.phase, source.identity, source.parser_profile = "indexing", identity(), profile(source.filename)
        source.warnings, source.error = payload["warnings"], ""
        source.metrics = {"index_ms": round((time.perf_counter() - started) * 1000, 2),
            "nodes": len(nodes), "units": len(units), "format": payload["format"], "ocr_pages": payload["ocr_pages"],
            "chunk_schema": CHUNK_SCHEMA, "parents": payload["parents"], "parser_profile": source.parser_profile,
            "parse_status": payload["parse_status"], "parse_quality": payload["quality"]}
        if origin.index_status.startswith("indexed_"):
            source.index_policy = {**source.index_policy, "source_digest": fingerprint(
                [source.digest, origin.title, origin.version, origin.project_id, origin.body])}
            source.index_policy = stamp_origin(origin, source.index_policy)
            origin.index_policy = stamp_origin(origin, {**source.index_policy, "structured": source.index_policy})
            origin.index_status, origin.index_error = "indexed_bm25_ready", ""
        # Text and its authoritative version become visible together. Only
        # vector progress can fail after this commit.
        await session.commit()
        metrics = await work.process(chunks, embeddings, previous_units, real=get_settings().rag_mode == "real", vector_options={
            "title": safe_title, "project_id": origin.project_id, "source_id": origin.id,
            "source_type": "knowledge", "index_version": identity()})

        chunks = await work.before_publish(validate, real=get_settings().rag_mode == "real")
        await work.publish(validate)
        from sqlalchemy import update
        for chunk in chunks:
            await session.execute(update(RetrievalUnit).where(RetrievalUnit.id == chunk.chunk_id,
                RetrievalUnit.document_id == source.id, RetrievalUnit.tenant_id == source.tenant_id)
                .values(vector_revision=chunk.vector_revision if get_settings().rag_mode == "real" else ""))
        source.phase = "ready"
        source.metrics = {**source.metrics, **metrics}
        if origin.index_status.startswith("indexed_"):
            origin.index_status, origin.index_error = "indexed_ready", ""
        from backend.vector_store import enqueue_cleanup
        enqueue_cleanup(session, source.tenant_id, "unit", source.id)
        await session.commit()
    except BaseException as exc:
        await work.release(exc)
        if isinstance(exc, HTTPException) and isinstance(exc.detail, dict) and exc.detail.get("code") == "INDEX_CONTENT_DENIED":
            await remove_units(session, source.id)
            from backend.chunk_builds import discard_source
            from backend.cleanup import enqueue_index_cleanup
            await discard_source(session, "unit", source.id, source.tenant_id)
            enqueue_index_cleanup(session, source.tenant_id, index_ids=[source.id])
            source.active_build_id = source.desired_build_id = ""
            source.text_build_id = ""
            source.text_version = source.vector_version = ""
            await session.refresh(origin)
            source.phase, source.error = exc.detail["state"], exc.detail["reason"]
            source.index_policy = stamp_origin(origin, {**receipt("knowledge", KNOWLEDGE, scope,
                fingerprint([source.digest, origin.title, origin.version, origin.project_id, origin.body]),
                state=source.phase, reason=source.error), "raw_digest": source.digest, "body_backed": body_backed})
            origin.index_policy = stamp_origin(origin, {**source.index_policy, "structured": source.index_policy})
            origin.index_status = "indexed_" + ("review" if source.phase == "review_required" else "blocked") if origin.index_status.startswith("indexed_") else origin.index_status
            origin.index_error = source.error
            return
        raise


async def process(session, tenant_id, limit=4):
    from backend.chunk_builds import recoverable

    # Reconcile historical deactivations that predate transactional cleanup.
    inactive = list(await session.scalars(select(KnowledgeDocument).where(
        KnowledgeDocument.tenant_id == tenant_id, KnowledgeDocument.active.is_(False),
        KnowledgeDocument.index_status.not_in(("inactive", "indexed_inactive"))
    ).order_by(KnowledgeDocument.id).limit(limit)))
    for document in inactive:
        await deactivate_document(session, document)
    # Bootstrap historical uploads, not just documents uploaded after Knowledge enabled.
    missing = list(
        await session.scalars(
            select(KnowledgeDocument)
            .where(
                KnowledgeDocument.tenant_id == tenant_id,
                KnowledgeDocument.active.is_(True),
                ~select(IndexedDocument.id)
                .where(
                    IndexedDocument.origin_id == KnowledgeDocument.id, IndexedDocument.tenant_id == tenant_id
                )
                .exists(),
                KnowledgeDocument.body != "",
                ~KnowledgeDocument.source.ilike("%.pdf"),
                ~KnowledgeDocument.source.ilike("%.pptx"),
                ~KnowledgeDocument.source.ilike("%.xlsx"),
                ~KnowledgeDocument.source.ilike("%.doc"),
                ~KnowledgeDocument.source.ilike("%.ppt"),
                ~KnowledgeDocument.source.ilike("%.xls"),
            )
            .order_by(KnowledgeDocument.created_at)
            .limit(4)
            .with_for_update(skip_locked=True)
        )
    )
    for document in missing:
        await register(session, document)
    stale = list(
        await session.scalars(
            select(IndexedDocument).join(KnowledgeDocument, KnowledgeDocument.id == IndexedDocument.origin_id)
            .where(
                IndexedDocument.tenant_id == tenant_id,
                IndexedDocument.phase == "ready",
                ((IndexedDocument.identity != identity()) |
                 (IndexedDocument.parser_profile != profile_expression(IndexedDocument.filename)) |
                 (IndexedDocument.index_policy["version"].as_string().is_distinct_from(POLICY_VERSION)) |
                 (KnowledgeDocument.index_policy["structured"]["source_digest"].as_string().is_distinct_from(
                     IndexedDocument.index_policy["source_digest"].as_string()))),
            )
            .limit(4)
            .with_for_update(skip_locked=True)
        )
    )
    for source in stale:
        source.phase, source.attempts, source.error = "pending", 0, ""
    await session.flush()
    rows = list(
        await session.scalars(
            select(IndexedDocument)
            .where(
                IndexedDocument.tenant_id == tenant_id,
                recoverable(IndexedDocument),
                IndexedDocument.attempts < 3,
                IndexedDocument.next_attempt <= time.time(),
            )
            .order_by(IndexedDocument.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
    )
    for source in rows:
        try:
            async with asyncio.timeout(810 if source.filename.lower().endswith(".pdf") else 180):
                await index_document(session, source)
        except Exception as exc:
            await session.refresh(source)
            if isinstance(exc, HTTPException) and isinstance(exc.detail, dict) and exc.detail.get("code") in {
                    "INDEX_BUILD_BUSY", "INDEX_CHUNK_BUSY", "INDEX_BUILD_LEASE_LOST", "INDEX_CHUNK_LEASE_LOST"}:
                continue
            source.attempts += 3 if isinstance(exc, HTTPException) and exc.status_code in (413, 415, 422) else 1
            source.phase = "failed"
            source.next_attempt = time.time() + min(3600, 30 * 2 ** source.attempts)
            source.error = (
                exc.detail[:300]
                if isinstance(exc, HTTPException) and isinstance(exc.detail, str)
                else type(exc).__name__
            )
            origin = await session.get(KnowledgeDocument, source.origin_id)
            if origin and origin.index_status.startswith("indexed_"):
                origin.index_status = "indexed_failed"
                origin.index_error = source.error
