"""Version-filtered chunk retrieval shared by HTTP and workflow consumers."""
import asyncio
import hashlib
import json
import re
from uuid import uuid4

import httpx
from sqlalchemy import delete, exists, or_, select, text
from sqlalchemy.orm import aliased

from backend.chunking import chunk_text as chunk_text
from backend.config import get_settings
from backend.index_content_policy import prepare_query, prepare_text, projection
from backend.intelligence import embed
from backend.knowledge_models import KnowledgePiece
from backend.models import KnowledgeDocument
from backend.rag import search
from backend.retrieval_source_policy import (
    KNOWLEDGE,
    POLICY_VERSION,
    SourceScope,
    allowed_clause,
    current_receipt,
    fingerprint,
    origin_fingerprint,
    receipt,
    stamp_origin,
)


def lexemes(value: str) -> str:
    # Chinese overlapping words avoid treating an entire unspaced sentence as one
    # PostgreSQL 'simple' token. Latin identifiers/error codes remain intact.
    words = re.findall(r"[a-z0-9_]+(?:[-.][a-z0-9_]+)*|[\u4e00-\u9fff]+", value.lower())
    tokens: list[str] = []
    for word in words:
        if re.fullmatch(r"[\u4e00-\u9fff]+", word):
            tokens.extend(word[i:i + 2] for i in range(max(1, len(word) - 1)))
        else:
            tokens.append(word)
    return " ".join(tokens)


def expand_query(query: str) -> str:
    if not get_settings().knowledge_query_expansion:
        return query
    groups = (("单点登录", "SSO"), ("组织架构", "部门层级"),
              ("字段映射", "列映射"), ("上线验收", "验收标准"))
    additions: list[str] = []
    for group in groups:
        if any(re.search(r"(?<![a-z0-9_])" + re.escape(term) + r"(?![a-z0-9_])", query, re.I)
               if term.isascii() else term in query for term in group):
            additions.extend(term for term in group if term.lower() not in query.lower())
    return query + ("\n相关术语：" + "、".join(additions) if additions else "")


async def document_chunks(body):
    s = get_settings()
    if s.rag_mode == "real":
        from backend.retrieval_models import chunks
        return await chunks(body, s.chunk_size, s.chunk_overlap)
    return chunk_text(body, s.chunk_size, s.chunk_overlap)


def index_identity() -> str:
    s = get_settings()
    if s.rag_mode == "real":
        from backend.vector_store import storage_identity
        model = s.embedding_local_model if s.embedding_mode == "local" else s.embedding_model
        signature = hashlib.sha256(json.dumps([model, s.embedding_mode, s.embedding_revision,
            s.embedding_dimensions, s.embedding_query_instruction,
            storage_identity(), "l2-normalized", s.embedding_query_style, s.embedding_max_length,
            s.chunk_size, s.chunk_overlap, "structure-v5-classified",
            s.knowledge_index_version, POLICY_VERSION]).encode()).hexdigest()[:24]
        return f"real:{s.knowledge_index_version}:{signature}"
    signature = hashlib.sha256(f"{s.embedding_model}|{s.embedding_dimensions}|{s.embedding_base_url or s.model_base_url}|{s.chunk_size}|{s.chunk_overlap}|characters|context-3|{POLICY_VERSION}".encode()).hexdigest()[:16]
    return f"{s.knowledge_index_version}:{signature}"


async def index_document(session, document: KnowledgeDocument) -> None:
    from backend.cleanup import enqueue_index_cleanup
    prepared, safe_title, safe_body = projection(document.title, document.body)
    scope = SourceScope(document.tenant_id, document.project_id)
    raw_digest = fingerprint([document.title, document.body, document.version, document.project_id])
    structured_receipt = (document.index_policy or {}).get("structured")
    document.index_policy = receipt("knowledge", KNOWLEDGE, scope, raw_digest, fingerprint([safe_title, safe_body]),
        state=prepared.state, reason=prepared.reason, redactions=prepared.redactions)
    if structured_receipt and structured_receipt.get("origin_digest") == origin_fingerprint(document):
        document.index_policy = {**document.index_policy, "structured": structured_receipt}
    document.index_policy = stamp_origin(document, document.index_policy)
    if not prepared.allowed:
        await session.execute(delete(KnowledgePiece).where(KnowledgePiece.document_id == document.id))
        enqueue_index_cleanup(session, document.tenant_id, knowledge_ids=[document.id],
            search_required=document.index_version.startswith("real:"))
        document.index_status = "review_required" if prepared.state == "review_required" else "blocked"
        document.index_error = prepared.reason
        return
    await session.flush()
    identity = index_identity()
    s = get_settings()
    model_name = s.embedding_local_model if s.rag_mode == "real" and s.embedding_mode == "local" else s.embedding_model
    pieces = []
    chunks = await document_chunks(safe_body)
    vectors: list[list[float] | None]
    if s.rag_mode == "real":
        from backend.retrieval_models import embeddings
        # Yield between batches so interactive queries can acquire the model lock.
        vectors = []
        for start in range(0, len(chunks), s.embedding_batch_size):
            vectors.extend(await embeddings([body for _, body in chunks[start:start + s.embedding_batch_size]]))
    else:
        vectors = [await embed(body) for _, body in chunks]
    for ordinal, ((heading, body), vector) in enumerate(zip(chunks, vectors, strict=True)):
        pieces.append(KnowledgePiece(tenant_id=document.tenant_id, document_id=document.id,
            ordinal=ordinal, heading=heading, body=body, lexemes=lexemes(safe_title + " " + heading + " " + body),
            index_version=identity, embedding_model=model_name, embedding=vector))
    await session.scalar(select(KnowledgeDocument).where(KnowledgeDocument.id == document.id)
        .with_for_update().execution_options(populate_existing=True))
    if not document.active or raw_digest != fingerprint([document.title, document.body, document.version, document.project_id]):
        from fastapi import HTTPException
        raise HTTPException(409, {"code": "INDEX_SOURCE_CHANGED"})
    # Publish the new index atomically only when every embedding succeeded.
    await session.execute(delete(KnowledgePiece).where(KnowledgePiece.document_id == document.id, KnowledgePiece.index_version == identity))
    session.add_all(pieces)
    await session.flush()
    if get_settings().rag_mode == "real":
        from backend.lexical_index import publish
        from backend.vector_store import publish as publish_vectors
        await publish_vectors(session, "knowledge", document, pieces, dimensions=s.embedding_dimensions,
            title=safe_title, project_id=document.project_id, source_type="knowledge", index_version=identity)
        await publish(document, pieces)
    document.index_version, document.index_status, document.index_error = identity, "ready", ""
    await session.flush()


async def process_pending(session, tenant_id: str, limit: int = 10) -> int:
    stale = list(await session.scalars(select(KnowledgeDocument).where(
        KnowledgeDocument.tenant_id == tenant_id, KnowledgeDocument.active.is_(True),
        KnowledgeDocument.index_status == "ready", or_(KnowledgeDocument.index_version != index_identity(),
            KnowledgeDocument.index_policy["version"].as_string().is_distinct_from(POLICY_VERSION),
            KnowledgeDocument.index_policy["state"].as_string().is_distinct_from("allowed")))
        .order_by(KnowledgeDocument.id).limit(limit).with_for_update(skip_locked=True)))
    for document in stale:
        document.index_status, document.index_attempts = "pending", 0
    docs = (await session.scalars(select(KnowledgeDocument).where(
        KnowledgeDocument.tenant_id == tenant_id, KnowledgeDocument.active.is_(True),
        KnowledgeDocument.index_status.in_(["pending", "failed"]), KnowledgeDocument.index_attempts < 3,
    ).limit(limit).with_for_update(skip_locked=True))).all()
    for doc in docs:
        try:
            async with session.begin_nested():
                async with asyncio.timeout(180):
                    await index_document(session, doc)
        except (httpx.HTTPError, TimeoutError, ValueError, KeyError, TypeError) as exc:
            await session.refresh(doc)
            doc.index_attempts += 1
            doc.index_status, doc.index_error = "failed", type(exc).__name__
        except Exception as exc:
            from fastapi import HTTPException
            if not isinstance(exc, HTTPException):
                raise
            await session.refresh(doc)
            doc.index_attempts += 1
            doc.index_status, doc.index_error = "failed", f"HTTP{exc.status_code}"
    await session.flush()
    return len(docs)


async def rerank(query: str, hits: list[dict]) -> list[dict]:
    if get_settings().rag_mode != "real":
        return hits
    from backend.retrieval_models import rank
    return await rank(query, hits)


async def retrieve(session, tenant_id: str, query: str, limit: int = 5, *, project_ids: list[str] | None = None, knowledge_only: bool = False) -> list[dict]:
    query = prepare_query(query)
    from backend.observability import span
    from backend.run_snapshots import record
    with span("retrieval.knowledge"):
        hits = await _retrieve(session, tenant_id, query, limit, project_ids=project_ids, knowledge_only=knowledge_only)
        await record("retrieval", {"query": query, "project_ids": project_ids or [], "evidence": hits})
        return hits


async def _retrieve(session, tenant_id: str, query: str, limit: int = 5, *, project_ids: list[str] | None = None, knowledge_only: bool = False) -> list[dict]:
    query = prepare_query(query)
    if get_settings().rag_mode == "real":
        from backend.knowledge_citations import retrieve_knowledge
        return await retrieve_knowledge(session, tenant_id, query, project_ids=project_ids or [], limit=limit)
    if not query.strip():
        return []
    limit = min(max(limit, 1), 5)
    latest = aliased(KnowledgeDocument)
    valid = [KnowledgeDocument.active.is_(True), allowed_clause(KnowledgeDocument.index_policy, purpose=KNOWLEDGE),
        or_((KnowledgeDocument.tenant_id == tenant_id) & KnowledgeDocument.project_id.is_(None),
            KnowledgeDocument.project_id.in_(project_ids or [])),
        KnowledgeDocument.index_status == "ready", KnowledgeDocument.index_version == index_identity(),
        ~exists(select(latest.id).where(latest.tenant_id == KnowledgeDocument.tenant_id,
            latest.index_status.not_like('indexed_%'),
            latest.title == KnowledgeDocument.title, latest.version > KnowledgeDocument.version)),
        KnowledgePiece.tenant_id == KnowledgeDocument.tenant_id, KnowledgePiece.index_version == KnowledgeDocument.index_version]
    base = select(KnowledgePiece, KnowledgeDocument).join(KnowledgeDocument, KnowledgePiece.document_id == KnowledgeDocument.id).where(*valid)
    rankings: list[list[str]] = []
    rows = {}
    retrieval_query = expand_query(query)
    terms = lexemes(retrieval_query).split()
    if not terms:
        return []
    if session.bind.dialect.name == "postgresql":
        # SQL visibility and version constraints apply before either LIMIT.
        lexical = base.where(text("to_tsvector('simple', knowledge_chunks.lexemes) @@ to_tsquery('simple', :terms)")).order_by(
            text("ts_rank(to_tsvector('simple', knowledge_chunks.lexemes), to_tsquery('simple', :terms)) DESC"), KnowledgePiece.id).limit(30)
        if get_settings().rag_mode == "real":
            from backend.lexical_index import search as bm25
            identifiers = await bm25(tenant_id, project_ids, index_identity(), " ".join(terms))
            authorized = (await session.execute(base.where(KnowledgePiece.id.in_(identifiers)))).all()
            by_id = {c.id: (c, d) for c, d in authorized}
            found = [by_id[i] for i in identifiers if i in by_id]
        else:
            found = (await session.execute(lexical, {"terms": " | ".join("'" + t.replace("'", "") + "'" for t in terms)})).all()
        rows.update({c.id: (c, d) for c, d in found})
        rankings.append([c.id for c, _ in found])
    else:
        found = (await session.execute(base)).all()
        tokens = set(terms)
        found = [(c, d) for c, d in found if tokens & set(c.lexemes.split())]
        found.sort(key=lambda pair: (-len(tokens & set(pair[0].lexemes.split())), pair[0].id))
        rows = {c.id: (c, d) for c, d in found[:30]}
        rankings.append(list(rows))
    if not rows:
        any_doc = await session.scalar(select(KnowledgeDocument.id).where(KnowledgeDocument.tenant_id == tenant_id).limit(1))
        return search(query, limit=limit) if not knowledge_only and not any_doc and get_settings().model_mode == "deterministic" else []
    scores: dict[str, float] = {}
    for ranking in rankings:
        for rank, identifier in enumerate(ranking, 1):
            scores[identifier] = scores.get(identifier, 0) + 1 / (60 + rank)
    trace_id = str(uuid4())
    hits = []
    s = get_settings()
    candidates = min(s.reranker_max_candidates, s.reranker_max_windows)
    for identifier in sorted(scores, key=lambda key: (-scores[key], key))[:candidates]:
        c, d = rows[identifier]
        if not current_receipt(d.index_policy, source_type="knowledge", purpose=KNOWLEDGE,
            scope=SourceScope(d.tenant_id, d.project_id),
            source_digest=fingerprint([d.title, d.body, d.version, d.project_id])):
            continue
        hits.append({"id": c.id, "document_id": d.id, "origin_id": d.id, "title": prepare_text(d.title).text, "module": prepare_text(d.module).text,
            "text": c.body, "version": d.version, "source": prepare_text(d.source).text, "heading": c.heading,
            "ordinal": c.ordinal, "score": scores[identifier], "index_version": c.index_version, "trace_id": trace_id})
    ordered = await rerank(query, hits)
    allowed_ids = set(await session.scalars(base.with_only_columns(KnowledgePiece.id)
        .execution_options(populate_existing=True)))
    ordered = [h for h in ordered if h["id"] in allowed_ids]
    selected, seen = [], set()
    for hit in ordered:
        key = re.sub(r"\s+", "", hit["text"])
        if key not in seen:
            seen.add(key)
            selected.append(hit)
        if len(selected) >= limit:
            break
    return selected
