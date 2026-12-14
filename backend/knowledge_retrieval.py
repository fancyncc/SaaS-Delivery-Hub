"""Knowledge retrieval and evidence assembly for inspection, chat, and Agent."""

import asyncio
import json
import re
import time
from copy import deepcopy

from sqlalchemy import and_, exists, func, or_, select, tuple_
from sqlalchemy.orm import aliased, load_only

from backend.config import get_settings
from backend.evidence_context import ranking_text
from backend.evidence_coverage import (
    CONTRADICT,
    TOPIC_ONLY,
    assess_candidate,
    coverage_matrix,
    decompose_question,
    evidence_score,
)
from backend.index_content_policy import prepare_query, prepare_text
from backend.knowledge import lexemes
from backend.knowledge_index import identity, index_state
from backend.knowledge_index_models import DocumentNode, IndexedDocument, RetrievalUnit
from backend.models import KnowledgeDocument, Project
from backend.retrieval_policy import (
    PIPELINE_SCHEMA,
    document_object_identifiers,
    explicit_priority_match,
    explicit_structure_match,
    identifier_documents,
    identifier_matches,
    literal_cross_language_match,
    object_identifiers,
    query_identifiers,
    query_policy,
    structural_relation,
)
from backend.retrieval_release import classify, features, release
from backend.retrieval_runtime import embeddings, rank, token_counts
from backend.retrieval_source_policy import (
    KNOWLEDGE,
    SourceScope,
    allowed_clause,
    current_receipt,
    fingerprint,
)
from backend.retrieval_trace import (
    TraceRecorder,
    code_fingerprint,
    current_trace,
    digest,
    record_stage,
    trace_attempt,
    trace_scope,
)
from backend.retrieval_versions import vectors_current


def governed_document(source, document):
    origin_receipt = (document.index_policy or {}).get("structured", {})
    from backend.retrieval_versions import text_current
    return bool(source and text_current(source) and source.latest_version == str(document.version)
        and index_state(source) in {"ready", "bm25_ready"} and current_receipt(origin_receipt,
        source_type="knowledge", purpose=KNOWLEDGE, scope=SourceScope(document.tenant_id, document.project_id))
        and source.index_policy.get("raw_digest") == source.digest
        and source.index_policy.get("origin_title_digest") == fingerprint(document.title)
        and source.index_policy.get("origin_version") == document.version
        and current_receipt(source.index_policy,
        source_type="knowledge", purpose=KNOWLEDGE, scope=SourceScope(document.tenant_id, document.project_id),
        source_digest=origin_receipt.get("source_digest")))


def needs_retrieval(question):
    # A small positive allowlist, never a domain or question-prefix denylist.
    return not bool(
        re.fullmatch(
            r"(?:你好|您好|嗨|谢谢|再见|hello|hi|thanks|thank you|bye)[!！。.\s]*",
            question.strip(),
            re.I,
        )
    )


def visible_documents(tenant, projects, *, include_unindexed=False, versions=(), filenames=()):
    newer = aliased(KnowledgeDocument)
    enabled = []
    if not get_settings().rag_pdf_enabled:
        enabled.append(~KnowledgeDocument.source.ilike("%.pdf"))
    if not get_settings().rag_office_enabled:
        enabled.extend((~KnowledgeDocument.source.ilike("%.pptx"),
                        ~KnowledgeDocument.source.ilike("%.xlsx")))
    statement = (
        select(IndexedDocument, KnowledgeDocument)
        .options(
            load_only(IndexedDocument.id, IndexedDocument.phase, IndexedDocument.identity, IndexedDocument.filename, IndexedDocument.parser_profile,
                IndexedDocument.index_policy, IndexedDocument.digest, IndexedDocument.active_build_id,
                IndexedDocument.latest_version, IndexedDocument.text_version, IndexedDocument.vector_version,
                IndexedDocument.text_build_id, IndexedDocument.desired_build_id, raiseload=True),
            load_only(
                KnowledgeDocument.id,
                KnowledgeDocument.title,
                KnowledgeDocument.version,
                KnowledgeDocument.source,
                KnowledgeDocument.tenant_id,
                KnowledgeDocument.project_id,
                KnowledgeDocument.index_policy,
                raiseload=True,
            ),
        )
        .select_from(KnowledgeDocument)
        .join(IndexedDocument, (IndexedDocument.origin_id == KnowledgeDocument.id)
              & (IndexedDocument.tenant_id == KnowledgeDocument.tenant_id), isouter=include_unindexed)
        .where(
            KnowledgeDocument.active.is_(True),
            *enabled,
            or_((KnowledgeDocument.tenant_id == tenant) & KnowledgeDocument.project_id.is_(None),
                KnowledgeDocument.project_id.in_(projects) & exists(select(Project.id).where(
                    Project.id == KnowledgeDocument.project_id, Project.deleted_at.is_(None)))),
            KnowledgeDocument.version.in_(versions) if versions else ~exists(
                select(newer.id).where(
                    newer.tenant_id == KnowledgeDocument.tenant_id,
                    newer.title == KnowledgeDocument.title,
                    newer.version > KnowledgeDocument.version,
                )
            ),
        )
    )
    if filenames:
        statement = statement.where(func.lower(IndexedDocument.filename).in_(filenames))
    return statement if include_unindexed else statement.where(or_(IndexedDocument.phase != "ready",
        allowed_clause(IndexedDocument.index_policy, purpose=KNOWLEDGE)))


def serialize(hit):
    position = json.dumps(
        {k: v for k, v in hit.get("location", {}).items() if k not in {"source_spans", "relations"}}, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    refs = ", ".join(hit.get("source_chunk_ids", [hit["id"]]))
    return f"[{refs}] {hit['title']} · v{hit['version']}\n{hit.get('heading', '')} · {hit.get('kind', '')} · {position}\n{hit['text']}"


async def counts(texts):
    result = []
    for start in range(0, len(texts), 64):
        result.extend(await token_counts(texts[start : start + 64]))
    return result


async def rerank(question, hits):
    from backend.retrieval_execution import current_budget
    execution = current_budget()
    incoming = list(hits)
    if execution:
        remaining = execution.remaining("rerank_candidates")
        hits = hits[:remaining]
        execution.reserve("rerank_candidates", len(hits))
    record_stage("rerank_budget", incoming, hits,
        reasons={h["id"]: "RERANK_BUDGET" for h in incoming if h not in hits})
    phase_started = time.perf_counter()
    output = []
    for start in range(0, len(hits), 8):
        batch = hits[start : start + 8]
        originals = {h["id"]: h for h in batch}
        scored = await rank(
            question,
            [
                {
                    **h,
                    "text": ranking_text(h),
                }
                for h in batch
            ],
            with_scores=True,
        )
        output.extend(
            {
                **originals[h["id"]],
                **{k: h[k] for k in ("rerank_score", "rerank_model", "rerank_revision")},
                "rerank_mode": h.get("rerank_mode", "heuristic" if h.get("rerank_degraded") else "unreported"),
                "rerank_fallback_reason": h.get("rerank_fallback_reason"),
            }
            for h in scored
        )
    output = sorted(output, key=lambda h: (-h["rerank_score"], h["id"]))
    runtime = get_settings()
    record_stage("rerank", hits, output, started=phase_started, parameters={
        "configured_mode": runtime.reranker_mode, "query_hash": digest(question),
        "ranking_text_hashes": {h["id"]: digest(ranking_text(h)) for h in hits},
        "batch_size": 8, "tie_break": "score_desc_chunk_id_asc"})
    return output


def authorized_units(model, documents):
    # Bind document and tenant together; independent IN lists create a Cartesian scope.
    authorized = tuple_(model.document_id, model.tenant_id).in_(
        [(identifier, document.tenant_id) for identifier, (_, document) in documents.items()])
    if hasattr(model, "location"):
        authorized &= or_(*[and_(model.document_id == identifier,
            model.location["build_id"].as_string() == source.text_build_id)
            for identifier, (source, _) in documents.items()]) if documents else False
    return authorized


async def recall(session, tenant, question, documents, policy=None):
    record_stage("recall_attempt", status="running", parameters={"query": question,
        "document_ids": sorted(documents), "recall_limit": policy.recall_limit if policy else None})
    from backend.knowledge_search import search

    ids = list(documents)
    if not ids:
        return [], {"bm25": 0, "vector": 0}
    newer = aliased(KnowledgeDocument)
    heads = list(await session.scalars(select(IndexedDocument).join(KnowledgeDocument,
        KnowledgeDocument.id == IndexedDocument.origin_id).options(load_only(
            IndexedDocument.id, IndexedDocument.phase, IndexedDocument.identity, IndexedDocument.filename,
            IndexedDocument.parser_profile, IndexedDocument.index_policy, IndexedDocument.digest,
            IndexedDocument.latest_version, IndexedDocument.text_version, IndexedDocument.vector_version,
            IndexedDocument.text_build_id, IndexedDocument.active_build_id, IndexedDocument.desired_build_id,
            raiseload=True)).where(
        tuple_(IndexedDocument.id, IndexedDocument.tenant_id).in_([
            (identifier, document.tenant_id) for identifier, (_, document) in documents.items()]),
        IndexedDocument.id.in_(ids), KnowledgeDocument.active.is_(True),
        ~exists(select(newer.id).where(newer.tenant_id == KnowledgeDocument.tenant_id,
            newer.title == KnowledgeDocument.title, newer.version > KnowledgeDocument.version)))
        .execution_options(populate_existing=True)))
    documents = {source.id: (source, documents[source.id][1]) for source in heads
        if governed_document(source, documents[source.id][1])}
    ids = list(documents)
    if not ids:
        return [], {"bm25": 0, "vector": 0}
    policy = policy or query_policy(question)
    limit = policy.recall_limit
    from backend.retrieval_execution import current_budget
    execution = current_budget()
    dense_enabled = policy.dense_enabled and (not execution or execution.remaining("retrieval_calls") >= 2)
    if execution:
        execution.reserve("retrieval_calls", 2 if dense_enabled and any(vectors_current(s) for s, _ in documents.values()) else 1)
    base = select(RetrievalUnit).where(authorized_units(RetrievalUnit, documents), RetrievalUnit.document_id.in_(ids))
    # Exact identifiers restrict authorized metadata; they are not a scored SQL route.
    from backend.exact_source_route import resolve
    from backend.retrieval_execution import current_plan
    plan = current_plan()
    project_query = bool(plan and any(t.entity.entity_type == "project" and t.entity.value in question for t in plan.tasks))
    resolved = None if project_query else await resolve(session, question, documents, authorized_units)
    if resolved is not None:
        if not resolved:
            return [], {"bm25": 0, "vector": 0, "identifier_missing": 1}
        documents = {key: value for key, value in documents.items() if key in resolved}
        ids = list(documents)
        base = select(RetrievalUnit).where(authorized_units(RetrievalUnit, documents), RetrievalUnit.document_id.in_(ids))
    vector_ids = [identifier for identifier, (source, _) in documents.items() if dense_enabled and vectors_current(source)]
    lexical_started = lexical_ended = None
    async def lexical_call():
        nonlocal lexical_started, lexical_ended
        lexical_started = time.perf_counter()
        try:
            return await search(sorted({doc.tenant_id for _, doc in documents.values()}), ids, lexemes(question), limit=limit,
                build_ids={identifier: source.text_build_id for identifier, (source, _) in documents.items()})
        except BaseException as exc:
            record_stage("bm25_recall", status="failed", started=lexical_started,
                parameters={"query": question, "backend": "opensearch", "error_type": type(exc).__name__})
            raise
        finally:
            lexical_ended = time.perf_counter()
    search_call = lexical_call()
    vector = []
    vector_started = time.perf_counter() if vector_ids else None
    if vector_ids:
        lexical, vectors = await asyncio.gather(search_call, embeddings([question], query=True))
        from backend.vector_store import search as vector_search
        references = (await session.execute(base.where(RetrievalUnit.document_id.in_(vector_ids))
            .with_only_columns(RetrievalUnit.tenant_id, RetrievalUnit.id, RetrievalUnit.vector_revision))).all()
        vector = await vector_search("unit", references, vectors[0], limit=limit)
    else:
        # Latest text can answer while embeddings fail or are still running.
        # Do not call the query embedding service in this branch either.
        lexical = await search_call
    vector_ended = time.perf_counter()
    routes = {"bm25": lexical, "vector": vector}
    fusion = {}
    scores = {}
    for route, entries in routes.items():
        for n, (key, value) in enumerate(entries, 1):
            fusion[key] = fusion.get(key, 0) + 1 / (60 + n)
            scores.setdefault(key, {})[route] = value
    ordered = sorted(fusion, key=lambda k: (-fusion[k], k))[: limit * 2]
    # Recheck OpenSearch IDs against SQL authority before returning any content.
    units = {u.id: u for u in await session.scalars(base.where(RetrievalUnit.id.in_(ordered)))}
    from backend.retrieval_diagnostics import capture, enabled

    if enabled():
        route_ids = {key for entries in routes.values() for key, _ in entries}
        route_units = {u.id: u for u in await session.scalars(base.where(RetrievalUnit.id.in_(route_ids)))}
        for route in ("bm25", "vector"):
            capture(route, [hit(route_units[key], documents[route_units[key].document_id][1])
                            for key, _ in routes[route] if key in route_units])
    hits = []
    for key in ordered:
        if key not in units:
            continue
        u = units[key]
        source, doc = documents[u.document_id]
        hits.append(hit(u, doc, score=fusion[key], recall_scores=scores[key]))
    if current_trace():
        from backend.knowledge_search import index as lexical_index_name
        route_rows = []
        safe_routes = {}
        for route, entries in routes.items():
            recalled = [hit(units[key], documents[units[key].document_id][1],
                **{route + "_rank": n, route + "_score": value})
                for n, (key, value) in enumerate(entries, 1) if key in units]
            route_rows.extend(recalled)
            # Untrusted side-index IDs must not leak through the diagnostics channel.
            safe_routes[route] = [[key if key in units else "opaque:" + digest([current_trace().trace_id, key]), value]
                for key, value in entries]
            record_stage(route + "_recall", outputs=recalled,
                started=lexical_started if route == "bm25" else vector_started,
                ended=lexical_ended if route == "bm25" else vector_ended,
                status="skipped" if route == "vector" and not vector_ids else "completed", parameters={
                    "query": question, "limit": limit, "raw_hit_count": len(entries),
                    "authorized_hit_count": len(recalled), "sql_rejected_count": len(entries)-len(recalled),
                    "backend": "opensearch" if route == "bm25" else "milvus",
                    "index": lexical_index_name() if route == "bm25" else "unit",
                    "score_kind": "bm25" if route == "bm25" else "cosine_similarity",
                    "skip_reason": None if route != "vector" or vector_ids else "policy_disabled" if not policy.dense_enabled
                        else "retrieval_call_budget" if not dense_enabled else "vector_versions_unavailable",
                    "build_ids": {key: source.text_build_id for key, (source, _) in documents.items()}})
        record_stage("fusion", route_rows, hits, parameters={"method": "RRF", "k": 60,
            "routes": safe_routes, "limit": limit*2, "authorized_ids": sorted(units),
            "tie_break": "score_desc_chunk_id_asc"}, replay="rrf")
    return hits, {key: len(value) for key, value in routes.items()}


def hit(unit, doc, **extra):
    return {
        "id": unit.id,
        "source_chunk_ids": [unit.id],
        "build_id": unit.location.get("build_id", ""),
        "document_id": unit.document_id,
        "origin_id": doc.id,
        "project_id": getattr(doc, "project_id", None),
        "title": prepare_text(doc.title).text,
        "version": doc.version,
        "heading": unit.heading,
        "kind": unit.kind,
        "location": unit.location,
        "text": unit.text,
        "record": unit.record,
        "parent": unit.parent,
        "node_id": unit.node_id,
        "ordinal": unit.ordinal,
        "previous_id": unit.previous_id,
        "next_id": unit.next_id,
        "source": prepare_text(doc.source).text,
        "supplemented": False,
        **extra,
    }


async def supplement(session, tenant, selected, documents, policy=None):
    policy = policy or query_policy("")
    output = []
    seen = {h["id"] for h in selected}
    for item in selected:
        if item["document_id"] not in documents:
            continue
        relations = [RetrievalUnit.node_id == item["node_id"]]
        if item.get("required_nodes"):
            relations.append(RetrievalUnit.node_id.in_(item["required_nodes"]))
        if item.get("identity_nodes"):
            relations.append(RetrievalUnit.node_id.in_(item["identity_nodes"]))
        if item.get("record"):
            relations.append(RetrievalUnit.record == item["record"])
        context = item.get("location", {}).get("context_id")
        if context:
            relations.append(RetrievalUnit.location["context_id"].as_string() == context)
        # Only explicit references; parent titles are already included in each unit.
        references = re.findall(
            r'(?:参见|见章节|see section)\s*[“「"]([^”」"\n]+)[”」"]', item["text"], re.I
        )
        relations.extend(RetrievalUnit.heading == r for r in references)
        if item.get("heading"):
            relations.extend(
                RetrievalUnit.text.contains(prefix + item["heading"] + end, autoescape=True)
                for prefix, end in [
                    ("参见“", "”"),
                    ("见章节“", "”"),
                    ('see section "', '"'),
                    ("参见「", "」"),
                ]
            )
        if policy.enumeration:
            location = item.get("location", {})
            if location.get("list_scope"):
                relations.append(
                    RetrievalUnit.location["list_scope"].as_string() == location["list_scope"]
                )
            record = item.get("record") or ""
            if item["kind"] in {"table_cell", "table_record"}:
                prefix = (
                    record.rsplit(":row:", 1)[0] + ":row:"
                    if ":row:" in record
                    else "row:"
                    if record.startswith("row:")
                    else None
                )
                if prefix:
                    relations.append(RetrievalUnit.record.startswith(prefix, autoescape=True))
            if item["kind"] == "json_value" and item.get("parent") is not None:
                relations.append((RetrievalUnit.parent == item["parent"]) & (RetrievalUnit.kind == "json_value"))
        rows = await session.scalars(
            select(RetrievalUnit)
            .where(
                authorized_units(RetrievalUnit, documents),
                RetrievalUnit.document_id == item["document_id"],
                or_(*relations),
                RetrievalUnit.id.not_in(seen),
            )
            .order_by(RetrievalUnit.ordinal)
            .limit(policy.repair_limit - len(output) + 1)
        )
        rows = list(rows)
        room = policy.repair_limit - len(output)
        if len(rows) > room:
            item["repair_limited"] = True
        for unit in rows[:room]:
            seen.add(unit.id)
            output.append(
                hit(
                    unit,
                    documents[unit.document_id][1],
                    supplemented=True,
                    supplement_from=item["id"],
                    context_anchor=item["text"],
                    score=None,
                    recall_scores={},
                    repair_relation=structural_relation(
                        item,
                        hit(unit, documents[unit.document_id][1]),
                        enumeration=policy.enumeration,
                    ),
                )
            )
    return output


async def assemble(relevant, budget, policy=None, *, prepare_only=False):
    from backend.evidence_assembly import assemble_evidence

    return await assemble_evidence(relevant, budget, counts, serialize, policy, prepare_only=prepare_only)


async def enumeration_completeness(session, plan, selected, documents, allowed):
    """Prove only explicit, finite list scopes; never infer corpus completeness."""
    if not plan.completeness_required or not selected:
        return "unknown"
    direct = [h for h in selected if h.get("evidence_role") == "direct"]
    if any(h.get("repair_limited") for h in direct):
        return "incomplete_scope"
    scopes = {(h["document_id"], h.get("location", {}).get("list_scope")) for h in direct}
    if not scopes or any(not scope for _, scope in scopes):
        return "unknown"
    required = set()
    for doc_id, scope in scopes:
        if doc_id not in allowed:
            return "unknown"
        # This is post-hit scope traversal, not another search/scoring channel.
        rows = list(await session.scalars(select(RetrievalUnit.id).where(
            authorized_units(RetrievalUnit, documents), RetrievalUnit.document_id == doc_id,
            RetrievalUnit.location["list_scope"].as_string() == scope).limit(1001)))
        if len(rows) > 1000:
            return "incomplete_scope"
        required.update(rows)
    chosen = {key for h in selected for key in h.get("source_chunk_ids", [h["id"]])}
    return "complete_scope" if required and required <= chosen else "incomplete_scope"


async def attach_identity_context(session, tenant, candidates, documents):
    if not candidates:
        return
    nodes = list(await session.scalars(select(DocumentNode).where(
        authorized_units(DocumentNode, documents), DocumentNode.document_id.in_(documents),
        DocumentNode.id.in_([h["node_id"] for h in candidates]),
    )))
    by_id = {n.id: n for n in nodes}
    for h in candidates:
        node = by_id.get(h["node_id"])
        if node and node.document_id == h["document_id"]:
            h["entity_ids"] = node.structure.get("entity_ids", [])
            h["entity_type"] = node.structure.get("entity_type", "")
            h["applicability_declarations"] = node.structure.get("applicability_declarations", [])
            h["shared_rule"] = bool(h["applicability_declarations"]) and not h["entity_ids"]
            h["required_nodes"] = [node.document_id + ":" + r["target"]
                for r in node.structure.get("relations", [])
                if r.get("kind") in {"signature", "footnote", "explicit_reference", "merged_cell", "caption", "object_identity", "log_continuation"} and r.get("target")]
            h["required_nodes"].extend(d["basis_node"] for d in h["applicability_declarations"]
                if d.get("basis_node") and d["basis_node"] != h["node_id"])
            h["structural_context"] = node.structure.get("index_context", "")[:1000]
    refs = {ref for n in nodes for ref in n.structure.get("identity_nodes", [])}
    if not refs:
        return
    anchors = {n.id: n for n in await session.scalars(select(DocumentNode).where(
        authorized_units(DocumentNode, documents), DocumentNode.document_id.in_(documents), DocumentNode.id.in_(refs),
    ))}
    for h in candidates:
        node = by_id.get(h["node_id"])
        if not node or node.document_id != h["document_id"]:
            continue
        allowed = [anchors[ref] for ref in node.structure.get("identity_nodes", [])
                   if ref in anchors and anchors[ref].document_id == h["document_id"]
                   and len(anchors[ref].structure["text"]) <= 240]
        h["identity_nodes"] = [n.id for n in allowed]
        h["identity_context"] = "\n".join(n.structure["text"] for n in allowed)


async def inspect(session, tenant, question, projects, budget):
    from backend.config import get_settings

    settings = get_settings()
    config = (
        release()
        if settings.retrieval_relevance_mode == "calibrated"
        else {
            "relevance_mode": "rules",
            "min_rerank_score": settings.retrieval_min_rerank_score,
            "same_language_min_evidence_score": settings.retrieval_same_language_min_evidence_score,
            "en_to_zh_min_evidence_score": settings.retrieval_en_to_zh_min_evidence_score,
            "zh_to_en_min_evidence_score": settings.retrieval_zh_to_en_min_evidence_score,
            "mixed_language_min_evidence_score": settings.retrieval_mixed_language_min_evidence_score,
        }
    )
    result = await run(session, tenant, question, projects, budget, config)
    result["relevance_mode"] = settings.retrieval_relevance_mode
    result["quality_calibrated"] = settings.retrieval_relevance_mode == "calibrated"
    return result


def classify_relevance(features, config):
    if config.get("relevance_mode") == "rules":
        # Ungated questions retain the legacy fallback. Attribute-bearing
        # questions use an independent, language-pair-aware answerability score.
        if not features.get("answerability_gated"):
            score = features["rerank"]
            return score >= config["min_rerank_score"], score
        score = evidence_score(features)
        if features.get("topic_only") or features.get("attribute_coverage", 0) <= 0:
            return False, score
        if features.get("en_to_zh"):
            threshold = config.get("en_to_zh_min_evidence_score", 0.35)
        elif features.get("zh_to_en"):
            threshold = config.get("zh_to_en_min_evidence_score", 0.35)
        elif features.get("language_bridge"):
            threshold = config.get("mixed_language_min_evidence_score", 0.45)
        else:
            threshold = config.get("same_language_min_evidence_score", 0.5)
        return score >= threshold, score
    return classify(features, config["classifier"])


async def run(session, tenant, question, projects, budget, config):
    existing = current_trace()
    recorder = existing
    if recorder is None and get_settings().retrieval_trace_enabled:
        s = get_settings()
        recorder = TraceRecorder(question, scope={"tenant_id": tenant, "project_ids": projects},
            max_events=s.retrieval_trace_max_events, max_bytes=s.retrieval_trace_max_bytes)
    with trace_scope(recorder):
        try:
            result = await _execute_run(session, tenant, question, projects, budget, config)
            if recorder:
                if result.get("budget_limited") and not result.get("chunks"):
                    recorder.incomplete("retrieval_stopped_before_evidence")
                if not existing:
                    recorder.finish()
                result.setdefault("diagnostics", {})["trace"] = recorder.summary()
                result["trace_id"] = recorder.trace_id
            return result
        except BaseException as exc:
            if recorder:
                record_stage("retrieval_failure", status="failed", parameters={"error_type": type(exc).__name__})
                recorder.incomplete(type(exc).__name__)
                if not existing:
                    recorder.finish("failed")
            raise


async def _execute_run(session, tenant, question, projects, budget, config):
    from backend.query_plan import understand_query
    from backend.retrieval_execution import BudgetExhausted, BudgetSession, execution_scope
    plan = await understand_query(prepare_query(question), context_budget=budget)
    recorder = current_trace()
    if recorder:
        from backend.retrieval_runtime import settings as runtime_settings
        s = runtime_settings()
        from backend.retrieval_source_policy import POLICY_VERSION
        recorder.metadata(pipeline_schema=PIPELINE_SCHEMA, code_fingerprint=code_fingerprint(), plan=plan.model_dump(mode="json"),
            relevance_config=config, index_policy_version=POLICY_VERSION,
            models={key: getattr(s, key) for key in ("embedding_mode", "embedding_model", "embedding_local_model",
                "embedding_revision", "embedding_dimensions", "reranker_mode", "reranker_model", "reranker_local_model",
                "reranker_revision", "reranker_max_length", "reranker_max_windows")})
    record_stage("query_understanding", parameters={"plan": plan.model_dump(mode="json")})
    with execution_scope(plan) as execution:
        try:
            return await execution.bounded(lambda: _run(BudgetSession(session), tenant, question, projects, budget, config))
        except BudgetExhausted as exc:
            return {"pipeline": "retrieval", "pipeline_schema": PIPELINE_SCHEMA,
                "status": "budget_limited", "result_status": "insufficient", "chunks": [], "evidence_text": "",
                "query_plan": plan.model_dump(mode="json"), "query_types": list(plan.intents),
                "answer_gate": {"decision": "insufficient", "message": "本次检索达到预算或时间上限，尚未取得足够证据。", "missing": list(plan.evidence_requirements)},
                "evidence_coverage": {}, "budget_limited": True, "conflict": False, "completeness": "unknown",
                "pending_documents": 0, "retrieval_executed": True,
                "diagnostics": {"execution": execution.snapshot(), "stop_reason": str(exc), "candidates": []}}


async def _run(session, tenant, question, projects, budget, config):
    """Internal offline evaluator entry. The HTTP route always uses inspect/release."""
    started = time.perf_counter()
    question = prepare_query(question)
    from backend.query_evidence import answer_gate, coverage, rerank_comparison
    from backend.query_plan import understand_query
    plan = await understand_query(question, context_budget=budget)
    if plan.failure_message or not plan.validation.valid or plan.understanding and plan.understanding.status.value in {"clarification_required", "failed"}:
        return {"pipeline": "retrieval", "pipeline_schema": PIPELINE_SCHEMA, "status": "insufficient_relevance",
            "chunks": [], "evidence_text": "", "query_types": list(plan.intents), "query_plan": plan.model_dump(mode="json"),
            "answer_gate": {"decision": "unavailable" if plan.failure_message else "clarify", "message": plan.failure_message or plan.clarification, "missing": []},
            "evidence_coverage": coverage(plan, []), "pending_documents": 0, "retrieval_executed": False,
            "result_status": "insufficient", "budget_limited": False, "conflict": False, "completeness": "unknown",
            "diagnostics": {"retrieval_trace": [{"stage": "understanding", **plan.understanding.trace.model_dump(mode="json")}], "candidates": []}}
    # This endpoint has a knowledge scope, not a live business-query principal.
    # Chat dispatches structured plans to its authorized ORM/API tool before RAG.
    if plan.route == "structured":
        plan = plan.model_copy(update={"clarification": "这类问题需要查询当前业务记录，请在对应项目对话中查询。"})
    question = plan.original_query if plan.resolved_query == plan.original_query else plan.original_query + "\n" + plan.resolved_query
    if plan.understanding:
        # Only actual document targets constrain retrieval; background, excluded,
        # and structured entities must not become document identity filters.
        question = "\n".join(t.query for t in plan.tasks if t.execution_path == "DOCUMENT_HYBRID") or plan.resolved_query
    policy = query_policy(question, plan)
    budget = min(budget, plan.budget.context_tokens)
    trace = [*plan.planning_trace, {"stage": "query_understanding", "plan": plan.model_dump(mode="json")},
             {"stage": "route", "route": plan.route, "fusion_channels": ["bm25", "vector"]}]
    phase_started = started
    timings = {"query_understanding_ms": round((time.perf_counter() - started) * 1000, 2)}
    versions = tuple(dict.fromkeys(v for t in plan.tasks if t.execution_path == "DOCUMENT_HYBRID"
        and t.temporal_scope.mode == "source_version" for v in t.temporal_scope.versions)) if plan.tasks else plan.temporal.versions
    filenames = tuple(term.replace("\\", "/").rsplit("/", 1)[-1].casefold()
        for term in plan.scope_terms if "." in term)
    from backend.historical_retrieval import governed_snapshot
    eligible = governed_snapshot if versions else governed_document
    rows = (await session.execute(visible_documents(tenant, projects, include_unindexed=True, versions=versions, filenames=filenames))).all()
    deadline = time.monotonic() + get_settings().retrieval_text_wait_seconds
    while (not plan.clarification and get_settings().retrieval_indexing_enabled and rows
            and not any(eligible(source, document) for source, document in rows)
            and any(source and source.phase in {"pending", "parsing", "indexing"} for source, _ in rows)
            and time.monotonic() < deadline):
        await asyncio.sleep(min(0.1, max(0, deadline - time.monotonic())))
        rows = (await session.execute(visible_documents(tenant, projects, include_unindexed=True, versions=versions, filenames=filenames)
            .execution_options(populate_existing=True))).all()
    timings["authorization_ms"] = round((time.perf_counter() - phase_started) * 1000, 2)
    current_identity = identity()
    if current_trace():
        current_trace().metadata(index_identity=current_identity)
    states = {}
    for source, document in rows:
        state = index_state(source, current_identity=current_identity)
        if state in {"ready", "bm25_ready"} and not eligible(source, document):
            state = "policy_stale"
        states[state] = states.get(state, 0) + 1
    documents = {s.id: (s, d) for s, d in rows if eligible(s, d)}
    record_stage("authorization_and_versions", unit="document", parameters={
        "tenant_id": tenant, "project_ids": projects, "versions": versions, "filenames": filenames,
        "visible_documents": len(rows), "ready_documents": len(documents), "states": states,
        "document_versions": {s.id: {"origin_id": d.id, "version": d.version,
            "build_id": s.text_build_id, "digest": s.digest} for s, d in documents.values()}},
        aggregate_counts={"input": len(rows), "output": len(documents), "added": 0, "removed": len(rows)-len(documents)})
    historical_corpus = None
    recall_fn, supplement_fn = recall, supplement
    if versions and not plan.clarification:
        from backend.historical_retrieval import bm25, expand, materialize
        historical_corpus = await materialize(session, documents)
        documents = {key: pair for key, pair in documents.items() if any(h["document_id"] == key for h in historical_corpus)}
        async def recall_archive(_session, _tenant, query, _documents, _policy):
            values = bm25(query, [h for h in historical_corpus if h["document_id"] in _documents], _policy.recall_limit)
            record_stage("historical_bm25_recall", outputs=values, parameters={"query": query,
                "backend": "historical_snapshot_bm25", "limit": _policy.recall_limit})
            return values, {"bm25": len(values), "vector": 0}
        async def supplement_archive(_session, _tenant, selected, _documents, _policy):
            return expand(selected, historical_corpus, policy)
        recall_fn, supplement_fn = recall_archive, supplement_archive
    pending = len(rows) - len(documents)
    availability = {"visible_documents": len(rows), "ready_documents": len(documents),
                    "states": states, "indexing_enabled": get_settings().retrieval_indexing_enabled,
                    "bm25_only_documents": sum(not vectors_current(s) for s, _ in documents.values())}
    trace.append({"stage": "authorization_and_versions", "version_mode": plan.temporal.mode,
        "ready_documents": len(documents), "pending_documents": pending,
        "bm25_only_documents": availability["bm25_only_documents"]})
    if not documents:
        unavailable_reason = (
            "no_documents" if not rows else
            "policy_blocked" if states.get("blocked") else
            "policy_review_required" if states.get("review_required") else
            "policy_stale" if states.get("policy_stale") else
            "indexing_disabled" if not get_settings().retrieval_indexing_enabled else
            "index_failed" if states.get("failed") else
            "stale_index" if states.get("stale") else "index_pending"
        )
        reasons = {
            "policy_blocked": "资料被索引内容策略拦截，请在知识库查看原因。业务原件仍保留。",
            "policy_review_required": "资料需要敏感内容审核，审核前不参与检索。",
            "policy_stale": "资料尚未通过当前来源及内容策略，需要后台重新治理并建立索引。",
            "no_documents": "当前检索范围内没有可用文档，请确认项目范围或上传资料。",
            "indexing_disabled": "文档尚不可检索，后台索引处理未开启，请联系管理员开启索引任务。",
            "index_failed": "文档解析或索引失败，请在知识库查看失败原因并重试。",
            "stale_index": "文档索引与当前模型或解析版本不兼容，需要后台重建后才能检索。",
            "index_pending": "文档尚未完成索引，请在知识库查看处理状态。",
        }
        return {
            "pipeline": "retrieval",
            "pipeline_schema": PIPELINE_SCHEMA,
            "status": "index_unavailable",
            "chunks": [],
            "evidence_text": "",
            "query_types": list(policy.types),
            "query_plan": plan.model_dump(mode="json"),
            "answer_gate": {"decision": "clarify" if plan.clarification else "insufficient", "message": plan.clarification or reasons[unavailable_reason], "missing": list(plan.evidence_requirements)},
            "evidence_coverage": coverage(plan, []),
            "result_status": "insufficient",
            "budget_limited": False,
            "conflict": False,
            "completeness": "unknown",
            "coverage": "unknown",
            "reason": reasons[unavailable_reason],
            "unavailable_reason": unavailable_reason,
            "retrieval_executed": False,
            "index_availability": availability,
            "pending_documents": pending,
            "diagnostics": {
                "retrieval_trace": trace,
                "candidate_count": 0, "supplement_count": 0, "relevant_count": 0,
                "selected_count": 0, "rerank_count": 0, "routes": {}, "candidates": [],
                "original_tokens": 0, "final_tokens": 0, "dedup_saved_tokens": 0,
                "budget": budget, "tokenizer": "Embedding 检索 tokenizer token",
                "timings_ms": {**timings, "total": round((time.perf_counter() - started) * 1000, 2)},
            },
        }
    frame = decompose_question("\n".join(t.query for t in plan.tasks if t.execution_path == "DOCUMENT_HYBRID") or question)
    from backend.retrieval_diagnostics import capture, snapshot
    candidates_by_id, routes, branches = {}, {}, []
    phase_started = time.perf_counter()
    from backend.retrieval_execution import BudgetExhausted, current_budget
    from backend.retrieval_router import admit_task
    execution = current_budget()
    document_tasks = [t for t in plan.tasks if t.execution_path == "DOCUMENT_HYBRID"]
    from backend.retrieval_scheduler import scheduled_tasks, task_finished
    task_pool_sizes = {}
    def branch_specs():
        if not plan.tasks:
            yield from ((None, q) for q in policy.queries)
        for task in scheduled_tasks(plan, "DOCUMENT_HYBRID", execution):
            if not plan.clarification and admit_task(task, execution):
                yield from ((task, q) for q in (task.query, *task.query_variants))
    for branch, (task, query) in enumerate(() if plan.clarification else branch_specs()):
        from dataclasses import replace
        task_policy = replace(policy, recall_limit=min(policy.recall_limit, task.allocation.recall)) if task and task.allocation else policy
        if task and task.strategy == "DOCUMENT_BM25":
            task_policy = replace(task_policy, dense_enabled=False)
        task_documents = documents
        if task and task.input_bindings and execution:
            doc_parents = {t.task_id for t in plan.tasks if t.execution_path == "DOCUMENT_HYBRID"}
            input_ids = {key for parent, keys in execution.task_inputs.get(task.task_id, {}).items() if parent in doc_parents for key in keys}
            if any(binding.from_task_id in doc_parents for binding in task.input_bindings):
                bound_docs = set(await session.scalars(select(RetrievalUnit.document_id).where(
                    authorized_units(RetrievalUnit, documents), RetrievalUnit.id.in_(input_ids))))
                task_documents = {key: pair for key, pair in documents.items() if key in bound_docs}
        with trace_attempt(task_id=task.task_id if task else None, branch=branch, round=0):
            hits, route_counts = await recall_fn(session, tenant, query, task_documents, task_policy)
        if task:
            if task.allocation:
                used = task_pool_sizes.get(task.task_id, 0)
                before_task_limit = list(hits)
                hits = hits[:max(0, task.allocation.rerank - used)]
                record_stage("task_candidate_limit", before_task_limit, hits,
                    reasons={h["id"]: "TASK_CANDIDATE_LIMIT" for h in before_task_limit if h not in hits},
                    parameters={"task_id": task.task_id, "limit": task.allocation.rerank, "used": used})
                task_pool_sizes[task.task_id] = used + len(hits)
            for candidate in hits:
                candidate.setdefault("retrieval_task_ids", []).append(task.task_id)
            task_finished(task, hits, execution)
            if execution:
                execution.trace.append({"stage": "task_execution", "task_id": task.task_id,
                    "execution_path": "DOCUMENT_HYBRID", "status": "RETRIEVED", "counts": route_counts})
        trace.append({"stage": "recall", "branch": branch, "query": query, "counts": route_counts})
        branches.append(hits)
        for name, value in route_counts.items():
            routes[name] = routes.get(name, 0) + value
        for h in hits:
            candidate = candidates_by_id.setdefault(h["id"], h)
            candidate["retrieval_task_ids"] = list(dict.fromkeys([*candidate.get("retrieval_task_ids", ()), *h.get("retrieval_task_ids", ())]))
            candidate.setdefault("query_branches", []).append(branch)
    timings["recall_ms"] = round((time.perf_counter() - phase_started) * 1000, 2)
    capture("rrf", list(candidates_by_id.values()))
    trace.append({"stage": "fusion", "method": "RRF", "k": 60, "channels": ["bm25", "vector"],
        "candidate_count": len(candidates_by_id)})
    # Interleave comparison branches before the bounded reranker input.
    candidates, visited = [], set()
    for index in range(max(map(len, branches), default=0)):
        for branch in branches:
            if index < len(branch) and branch[index]["id"] not in visited:
                visited.add(branch[index]["id"])
                candidates.append(candidates_by_id[branch[index]["id"]])
    # Expansion improves recall, but appended glossary terms change the
    # CrossEncoder's relevance task and can suppress directly answering text.
    # Score every original and supplemented candidate against the user's intent,
    # i.e. the original resolved question — not the per-branch recall variants.
    ranking_question = question
    await attach_identity_context(session, tenant, candidates, documents)
    from backend.chat_runtime_query import project_codes
    from backend.evidence_validation import direct_identity, identity_type, shared_applicability
    project_labels = {row.id: sorted(project_codes(row.name)) for row in await session.scalars(
        select(Project).where(Project.id.in_(projects), Project.deleted_at.is_(None)))}
    for h in candidates:
        h["scope_entity_ids"] = project_labels.get(h.get("project_id"), [])
    shared_seen = set()
    for task in document_tasks:
        if not task.include_shared_rules:
            continue
        bindings = [h for h in candidates if identity_type(task.entity.value, h)]
        for entity_type in sorted({identity_type(task.entity.value, h) for h in bindings}):
            query = f"适用于所有 {entity_type} 上限 条件 限制 例外 " + " ".join(task.attributes)
            if query in shared_seen:
                continue
            shared_seen.add(query)
            if execution:
                try:
                    execution.reserve("tasks", key="shared:" + query)
                except BudgetExhausted:
                    break
            with trace_attempt(task_id="S-" + task.task_id, round=0, purpose="shared_rules"):
                pool, counts_by_route = await recall_fn(session, tenant, query, documents, policy)
            await attach_identity_context(session, tenant, pool, documents)
            added_shared = []
            for h in pool:
                if not h.get("shared_rule"):
                    continue
                targets = [t.entity.value for t in document_tasks if t.include_shared_rules
                    and shared_applicability(t.entity.value, h, candidates)[0] == "VERIFIED"]
                if targets and h["id"] not in visited:
                    h["shared_targets"] = targets
                    h["retrieval_task_ids"] = [t.task_id for t in document_tasks if t.entity.value in targets]
                    visited.add(h["id"])
                    candidates.append(h)
                    added_shared.append(h)
            record_stage("shared_applicability", pool, added_shared,
                reasons={h["id"]: "SHARED_RULE_NOT_ADDED" for h in pool if h not in added_shared})
            for key, value in counts_by_route.items():
                routes[key] = routes.get(key, 0) + value
            if execution:
                execution.trace.append({"stage": "shared_rules", "task_id": "S-" + task.task_id,
                    "execution_path": "DOCUMENT_HYBRID", "status": "RETRIEVED", "candidate_count": len(pool)})
    identifiers_by_document = document_object_identifiers(candidates)
    scoped_documents = identifier_documents(question, candidates)
    before_identity = list(candidates)
    if scoped_documents:
        candidates = [h for h in candidates if h["document_id"] in scoped_documents or h.get("shared_targets")]
    # Hard identity constraint precedes reranking; a high score cannot waive it.
    from backend.exact_source_route import explicit_ids
    enforce_identity = bool(explicit_ids(question) or any(identifiers_by_document.values()))
    if query_identifiers(question) and enforce_identity:
        candidates = [h for h in candidates if h.get("shared_targets") or identifier_matches(question, h, identifiers_by_document)
            or any(t.entity.entity_type == "project" and direct_identity(t.entity.value, h) for t in document_tasks)]
    identifiers_by_document = document_object_identifiers(candidates)
    record_stage("identity_filter", before_identity, candidates,
        reasons={h["id"]: "IDENTITY_MISMATCH" for h in before_identity if h not in candidates})
    # Preserve bounded candidates with explicit requested-attribute coverage
    # before the reranker limit. This is a deterministic quota, not relevance.
    for candidate in candidates:
        candidate["answerability"] = assess_candidate(frame, candidate)
    from backend.retrieval_diversity import deduplicate_candidates, task_mmr
    before_dedup = len(candidates)
    dedup_input = deepcopy(candidates) if current_trace() else ()
    candidates = deduplicate_candidates(candidates)
    representatives = {key: h["id"] for h in candidates for key in h.get("duplicate_source_ids", ())}
    record_stage("deduplication", dedup_input, candidates, replay="deduplication", reasons={
        key: {"action": "merged", "reason": "DEDUP_MERGED", "merged_into": value} for key, value in representatives.items()})
    trace.append({"stage": "deduplication", "input": before_dedup, "output": len(candidates)})
    candidates.sort(
        key=lambda h: (
            h["answerability"]["label"] == TOPIC_ONLY,
            -h["answerability"]["attribute_coverage"],
        )
    )
    phase_started = time.perf_counter()
    ranked = await rerank_comparison(ranking_question, candidates, plan, rerank)
    record_stage("rerank_selection", candidates, ranked,
        reasons={h["id"]: "RERANK_LIMIT_OR_TASK_ALLOCATION" for h in candidates if h["id"] not in {r["id"] for r in ranked}},
        parameters={"plan": plan.model_dump(mode="json")})
    timings["rerank_ms"] = round((time.perf_counter() - phase_started) * 1000, 2)
    capture("rerank", ranked)
    trace.append({"stage": "rerank", "count": len(ranked),
        "independent_entities": list(plan.entities) if "comparison" in plan.intents else []})
    best = max((h["rerank_score"] for h in ranked), default=0)
    direct, relevant = [], []
    phase_started = time.perf_counter()
    for h in ranked:
        h["answerability"] = assess_candidate(frame, h)
        h["features"] = features(question, h, best)
        accepted, h["relevance_value"] = classify_relevance(h["features"], config)
        h["evidence_score"] = evidence_score(h["features"])
        if (
            not accepted
            and config.get("relevance_mode") == "rules"
            and scoped_documents
            and h["answerability"]["label"] != TOPIC_ONLY
            and explicit_structure_match(question, h, policy)
            and identifier_matches(question, h, identifiers_by_document)
        ):
            accepted = True
            h["rule_relevance"] = "explicit_identifier_and_field_label"
        if not accepted and config.get("relevance_mode") == "rules":
            if h["answerability"]["label"] != TOPIC_ONLY and literal_cross_language_match(question, h):
                accepted = True
                h["rule_relevance"] = "literal_cross_language_terms"
            elif h["answerability"]["label"] != TOPIC_ONLY and explicit_priority_match(question, h):
                accepted = True
                h["rule_relevance"] = "explicit_priority_order"
        h["evidence_role"] = "direct" if accepted else "irrelevant"
        h["disposition"] = h["evidence_role"]
        if accepted:
            direct.append(h)
            relevant.append(h)
    timings["answerability_ms"] = round((time.perf_counter() - phase_started) * 1000, 2)
    record_stage("relevance", ranked, direct, started=phase_started, replay="relevance", parameters={"config": config}, reasons={
        h["id"]: {"reason": "RELEVANCE_BELOW_THRESHOLD", "value": h.get("relevance_value"),
            "features": h.get("features"), "answerability": h.get("answerability")} for h in ranked if h not in direct})
    from backend.evidence_validation import coverage_items
    full_items, _ = coverage_items(plan, direct)
    mmr_conflicts = {item.requirement_id: list(item.evidence_ids) for item in full_items if item.status == "CONFLICT"}
    witnesses = {key for ids in mmr_conflicts.values() for key in ids}
    chosen_direct, mmr_trace = task_mmr(plan, direct, weight=get_settings().retrieval_mmr_lambda)
    chosen_ids = {h["id"] for h in chosen_direct} | witnesses
    before_mmr = list(direct)
    direct = [h for h in direct if h["id"] in chosen_ids]
    record_stage("mmr", before_mmr, direct, replay="mmr", parameters={"plan": plan.model_dump(mode="json"),
        "weight": get_settings().retrieval_mmr_lambda, "witness_ids": sorted(witnesses), "tasks": mmr_trace},
        reasons={h["id"]: "MMR_NOT_SELECTED" for h in before_mmr if h not in direct})
    relevant = list(direct)
    trace.append({"stage": "mmr", "method": "lexical_jaccard", "tasks": mmr_trace,
        "protected_conflict_witnesses": len(witnesses)})
    # Supporting requires a concrete direct anchor, never just a lower score.
    for core in list(direct):
        if core.get("shared_targets"):
            for h in candidates:
                if not h.get("shared_rule") and h.get("entity_type") and any(direct_identity(target, h) for target in core["shared_targets"]):
                    h["supports"] = list(set(h.get("supports", [])) | {core["id"]})
                    if h not in relevant:
                        h["evidence_role"] = h["disposition"] = "supporting"
                        h["optional_context"] = False
                        relevant.append(h)
    for h in ranked:
        anchors = [core["id"] for core in direct if structural_relation(core, h)]
        if anchors:
            h["supports"] = anchors
            if h["evidence_role"] == "irrelevant":
                h["evidence_role"] = h["disposition"] = "supporting"
                h["optional_context"] = all(
                    structural_relation(core, h) == "parent_context"
                    for core in direct if structural_relation(core, h)
                )
                relevant.append(h)
    phase_started = time.perf_counter()
    additions = await supplement_fn(session, tenant, direct, documents, policy)
    from backend.retrieval_contracts import EnumerationResult
    enumeration, enum_required = EnumerationResult(), set()
    if plan.completeness_required and historical_corpus is None:
        from backend.enumeration_retrieval import traverse
        anchors = [h for h in direct if not plan.understanding or any(t.require_exhaustive and
            (t.entity.value == "*" or direct_identity(t.entity.value, h)) for t in document_tasks)]
        enumerated, enumeration, enum_required = await traverse(session, anchors, documents)
        additions_by_id = {h["id"]: h for h in additions}
        additions_by_id.update({h["id"]: h for h in enumerated})
        additions = list(additions_by_id.values())
    record_stage("structural_recall", outputs=additions, parameters={"limit": policy.repair_limit},
        reasons={h["id"]: {"expanded_from": h.get("supplement_from"), "relation": h.get("repair_relation")} for h in additions})
    await attach_identity_context(session, tenant, additions, documents)
    wanted_ids = {value.casefold() for value in query_identifiers(question)}
    before_structure_identity = list(additions)
    if wanted_ids and enforce_identity:
        additions = [h for h in additions if not object_identifiers(h)
            or set(object_identifiers(h)) <= wanted_ids]
    record_stage("structural_identity_filter", before_structure_identity, additions,
        reasons={h["id"]: "IDENTITY_MISMATCH" for h in before_structure_identity if h not in additions})
    # Only explicit structural anchors recurse; optional neighbours do not grow
    # into a document walk. The same repair quota applies to the whole closure.
    seen_repairs = {h['id'] for h in [*direct, *additions]}
    frontier = additions
    while frontier and len(additions) < policy.repair_limit:
        required = {ref for h in frontier for ref in h.get('required_nodes', [])}
        known_nodes = {h['node_id'] for h in [*direct, *additions]}
        missing = required - known_nodes
        if not missing:
            break
        rows = list(await session.scalars(select(RetrievalUnit).where(
            authorized_units(RetrievalUnit, documents), RetrievalUnit.node_id.in_(missing),
            RetrievalUnit.id.not_in(seen_repairs)).order_by(RetrievalUnit.ordinal)
            .limit(policy.repair_limit - len(additions))))
        frontier = []
        for unit in rows:
            anchor = next(h for h in additions if unit.node_id in h.get('required_nodes', []))
            value = hit(unit, documents[unit.document_id][1], supplemented=True,
                supplement_from=anchor['id'], repair_relation='explicit_dependency',
                context_anchor=anchor['text'], score=None, recall_scores={})
            seen_repairs.add(value['id'])
            frontier.append(value)
        await attach_identity_context(session, tenant, frontier, documents)
        record_stage("structural_dependency_recall", outputs=frontier,
            reasons={h["id"]: {"expanded_from": h.get("supplement_from"), "relation": h.get("repair_relation")} for h in frontier})
        additions.extend(frontier)
    before_structure_identity = list(additions)
    if wanted_ids and enforce_identity:
        additions = [h for h in additions if not object_identifiers(h)
            or set(object_identifiers(h)) <= wanted_ids]
    record_stage("structural_closure_identity_filter", before_structure_identity, additions,
        reasons={h["id"]: "IDENTITY_MISMATCH" for h in before_structure_identity if h not in additions})
    record_stage("structural_expansion", direct, [*direct, *additions], parameters={"limit": policy.repair_limit},
        reasons={h["id"]: {"reason": "STRUCTURAL_EXPANSION", "expanded_from": h.get("supplement_from"),
            "relation": h.get("repair_relation")} for h in additions})
    additions = await rerank(ranking_question, additions)
    timings["supplement_ms"] = round((time.perf_counter() - phase_started) * 1000, 2)
    trace.append({"stage": "structural_context", "count": len(additions), "limit": policy.repair_limit})
    known = {h["id"]: h for h in relevant}
    for h in additions:
        h["answerability"] = assess_candidate(frame, h)
        h["features"] = features(question, h, best)
        _, h["relevance_value"] = classify_relevance(h["features"], config)
        h["evidence_score"] = evidence_score(h["features"])
        relation = h.get("repair_relation")
        h["evidence_role"] = (
            "direct" if relation == "enumeration" else "supporting" if relation else "irrelevant"
        )
        h["disposition"] = h["evidence_role"]
        h["supports"] = [] if relation == "enumeration" else [h["supplement_from"]]
        h["optional_context"] = relation == "parent_context"
        if h["id"] in known:
            known[h["id"]]["supports"] = list(
                set(known[h["id"]].get("supports", [])) | set(h["supports"])
            )
        elif h["evidence_role"] != "irrelevant":
            relevant.append(h)
            known[h["id"]] = h
    record_stage("supporting_evidence", [*ranked, *additions], relevant,
        reasons={h["id"]: "NO_SELECTED_DIRECT_OR_STRUCTURAL_ANCHOR" for h in [*ranked, *additions]
            if h["id"] not in {r["id"] for r in relevant}})
    # Supplement only missing evidence; each round inherits the original SQL authority,
    # identifier constraints and version snapshot. An untried alternative may
    # run after a no-progress round; the request budget never resets.
    repair_trace = []
    from backend.semantic_coverage import evaluate_support, reuse_support
    before = await evaluate_support(plan, relevant, coverage(plan, relevant), execution)
    seen_candidates = {h["id"] for h in candidates}
    for round_number in range(1, plan.budget.repair_rounds + 1):
        from backend.retrieval_replanning import apply_patch, incremental_plan
        patch = incremental_plan(plan, before, execution)
        if not patch.added_tasks or plan.clarification:
            repair_trace.append({"round": round_number, "stop": patch.stop_reason or "clarification"})
            break
        plan = apply_patch(plan, patch, execution)
        queries = [t.query for t in patch.added_tasks]
        extra = []
        repair_recalled = []
        for repair_task in patch.added_tasks:
            if not admit_task(repair_task, execution):
                continue
            query = repair_task.query
            repair_policy = policy
            if repair_task.strategy == "DOCUMENT_BM25":
                from dataclasses import replace
                repair_policy = replace(policy, dense_enabled=False)
            with trace_attempt(task_id=repair_task.task_id, round=round_number, purpose="supplement"):
                rows, route_counts = await recall_fn(session, tenant, query, documents, repair_policy)
            for h in rows:
                h.setdefault("retrieval_task_ids", []).append(repair_task.task_id)
            repair_recalled.extend(rows)
            task_finished(repair_task, rows, execution)
            for name, value in route_counts.items():
                routes[name] = routes.get(name, 0) + value
            for h in rows:
                if h["id"] not in seen_candidates:
                    seen_candidates.add(h["id"])
                    extra.append(h)
        record_stage("supplement_novelty", repair_recalled, extra, parameters={"round": round_number}, reasons={
            h["id"]: {"action": "merged", "reason": "ALREADY_OBSERVED", "merged_into": h["id"]}
            for h in repair_recalled if h["id"] not in {r["id"] for r in extra}})
        await attach_identity_context(session, tenant, extra, documents)
        identities = document_object_identifiers([*candidates, *extra])
        before_extra_identity = list(extra)
        if query_identifiers(question) and enforce_identity:
            extra = [h for h in extra if identifier_matches(question, h, identities)]
        record_stage("supplement_identity_filter", before_extra_identity, extra,
            reasons={h["id"]: "IDENTITY_MISMATCH" for h in before_extra_identity if h not in extra})
        extra_ranked = await rerank_comparison(question, extra, plan, rerank)
        record_stage("supplement_rerank_selection", extra, extra_ranked,
            reasons={h["id"]: "RERANK_LIMIT_OR_TASK_ALLOCATION" for h in extra if h not in extra_ranked})
        accepted_extra = []
        for h in extra_ranked:
            h["answerability"] = assess_candidate(frame, h)
            h["features"] = features(question, h, best)
            accepted, h["relevance_value"] = classify_relevance(h["features"], config)
            h["evidence_score"] = evidence_score(h["features"])
            h["evidence_role"] = h["disposition"] = "direct" if accepted else "irrelevant"
            if accepted:
                accepted_extra.append(h)
        record_stage("supplement_relevance", extra_ranked, accepted_extra, parameters={"config": config},
            reasons={h["id"]: "RELEVANCE_BELOW_THRESHOLD" for h in extra_ranked if h not in accepted_extra})
        before_extra_mmr = list(accepted_extra)
        accepted_extra, extra_mmr = task_mmr(plan, accepted_extra, weight=get_settings().retrieval_mmr_lambda)
        record_stage("supplement_mmr", before_extra_mmr, accepted_extra,
            parameters={"tasks": extra_mmr, "round": round_number},
            reasons={h["id"]: "MMR_NOT_SELECTED" for h in before_extra_mmr if h not in accepted_extra})
        trace.append({"stage": "supplement_mmr", "tasks": extra_mmr})
        direct.extend(accepted_extra)
        relevant.extend(accepted_extra)
        from dataclasses import replace
        room = max(0, policy.repair_limit - len(additions))
        new_direct = accepted_extra
        if room and new_direct:
            context_rows = await supplement_fn(session, tenant, new_direct, documents, replace(policy, repair_limit=room))
            record_stage("supplement_structural_recall", outputs=context_rows, parameters={"round": round_number})
            await attach_identity_context(session, tenant, context_rows, documents)
            added_context, context_reasons = [], {}
            for h in context_rows:
                if wanted_ids and enforce_identity and object_identifiers(h) and not set(object_identifiers(h)) <= wanted_ids:
                    context_reasons[h["id"]] = "IDENTITY_MISMATCH"
                    continue
                if h["id"] in {item["id"] for item in relevant}:
                    context_reasons[h["id"]] = {"action": "merged", "reason": "ALREADY_OBSERVED", "merged_into": h["id"]}
                    continue
                relation = h.get("repair_relation")
                if not relation:
                    context_reasons[h["id"]] = "NO_STRUCTURAL_ANCHOR"
                    continue
                h["evidence_role"] = "direct" if relation == "enumeration" else "supporting"
                h["supports"] = [] if relation == "enumeration" else [h["supplement_from"]]
                h["optional_context"] = relation == "parent_context"
                h["disposition"] = h["evidence_role"]
                relevant.append(h)
                additions.append(h)
                added_context.append(h)
            record_stage("supplement_structural_selection", context_rows, added_context, reasons=context_reasons)
        candidates.extend(extra)
        ranked.extend(extra_ranked)
        after = await evaluate_support(plan, relevant, coverage(plan, relevant), execution)
        repair_trace.append({"round": round_number, "queries": queries, "new_candidates": len(extra),
            "plan_revision": plan.revision, "gap_ids": list(patch.gap_ids),
            "missing_before": before["missing"], "missing_after": after["missing"],
            "stop": "no_progress" if set(after["covered"]) <= set(before["covered"]) else "coverage_progress"})
        before = after
    trace.append({"stage": "supplementary_retrieval", "rounds": repair_trace})
    # Retain independently answerable parts. The final gate runs AFTER assembly,
    # so omitted/oversized/revoked evidence never counts towards answer coverage.
    # Shared repairs must stay attached to every applicable core, even when
    # fetched once. Enumeration peers are distinct facts, not one giant package.
    for h in relevant:
        anchors = [
            core["id"]
            for core in relevant
            if core['id'] != h['id']
            and structural_relation(core, h, enumeration=policy.enumeration)
            in {"record", "node_parts", "explicit_reference", "object_identity", "explicit_dependency"}
        ]
        h["supports"] = list(set(h.get("supports", [])) | set(anchors))
    node_ids = {h["node_id"] for h in relevant if h.get("location", {}).get("requires_all_parts")}
    if node_ids:
        nodes = await session.scalars(
            select(DocumentNode).where(
                authorized_units(DocumentNode, documents),
                DocumentNode.document_id.in_(documents),
                DocumentNode.id.in_(node_ids),
            )
        )
        originals = {
            n.id: (n.structure.get("context", "") + "\n" if n.structure.get("context") else "")
            + n.structure["text"]
            for n in nodes
        }
        for h in relevant:
            if h["node_id"] in originals:
                h["complete_node_text"] = originals[h["node_id"]]
    # Recheck the SQL authority before assembly, including diagnostic content.
    current = (
        await session.execute(
            visible_documents(tenant, projects, versions=versions, filenames=filenames).execution_options(populate_existing=True)
        )
    ).all()
    allowed = {s.id: s.text_build_id for s, d in current if eligible(s, d)}
    before_revalidation = list(relevant)
    def still_published(h):
        return h["document_id"] in allowed and h.get("build_id", "") == allowed[h["document_id"]]
    relevant = [h for h in relevant if still_published(h)]
    for h in relevant:
        h["entity_ids"] = list(h.get("entity_ids") or object_identifiers(h))
    ranked = [h for h in ranked if still_published(h)]
    additions = [h for h in additions if still_published(h)]
    candidates = [h for h in candidates if still_published(h)]
    record_stage("version_revalidation", before_revalidation, relevant,
        reasons={h["id"]: "VERSION_REVALIDATION_FAILED" for h in before_revalidation if h not in relevant})
    capture("relevance", relevant)
    from backend.evidence_validation import coverage_items
    pre_items, _ = coverage_items(plan, relevant)
    published_ids = {h["id"] for h in candidates}
    mmr_conflicts = {key: ids for key, ids in mmr_conflicts.items() if set(ids) <= published_ids}
    pre_conflicts = {**mmr_conflicts, **{item.requirement_id: list(item.evidence_ids) for item in pre_items if item.status == "CONFLICT"}}
    phase_started = time.perf_counter()
    preparation_input = deepcopy(relevant) if current_trace() else ()
    prepared, _, _, saved, omitted, conflicts = await assemble(relevant, budget, policy, prepare_only=True)
    record_stage("context_preparation", preparation_input, prepared, reasons={h["id"]: {
        "reason": h.get("disposition", "INCOMPLETE_STRUCTURE"), "source_chunk_ids": h.get("source_chunk_ids", [])}
        for h in relevant if h["id"] not in {r["id"] for r in prepared}})
    from backend.enumeration_retrieval import finalize
    raw_enumeration = finalize(enumeration, enum_required, prepared)
    raw_scope = "complete_scope" if raw_enumeration.completeness == "complete" else "unknown"
    retrieval_coverage = await evaluate_support(plan, prepared, coverage(plan, prepared, completeness=raw_scope), execution,
        stage="coverage_and_gate", enabled=get_settings().retrieval_coverage_llm_enabled or get_settings().retrieval_gate_llm_enabled)
    from backend.query_evidence import mark_conflicts
    mark_conflicts(plan, retrieval_coverage, pre_conflicts)
    from backend.context_compression import compress_context
    context_limit = min(budget, execution.remaining("context_tokens")) if execution else budget
    selected, compression = await compress_context(prepared, retrieval_coverage, plan.requirements, context_limit, execution)
    compression_data = compression.model_dump(mode="json")
    gap_reasons = {g.evidence_id: g.reason for g in compression.compression_gaps}
    record_stage("context_compression", prepared, selected, replay="span_validation", parameters=compression_data,
        reasons={h["id"]: gap_reasons.get(h["id"], "COMPRESSION_DEDUP_OR_EXTRACTION")
            for h in prepared if h["id"] not in {r["id"] for r in selected}})
    omitted = list(dict.fromkeys([*omitted, *(g.evidence_id for g in compression.compression_gaps)]))
    evidence = "\n\n".join(serialize(h) for h in selected)
    total = compression.token_usage["compressed_tokens"]
    conflicts.extend(ids[:2] for ids in pre_conflicts.values() if len(ids) > 1 and ids[:2] not in conflicts)
    timings["assembly_ms"] = round((time.perf_counter() - phase_started) * 1000, 2)
    trace.append({"stage": "context_assembly", "selected": len(selected), "omitted": len(omitted),
        "tokens": total, "budget": budget, "conflict_count": len(conflicts)})
    conflict_ids = {identifier for pair in conflicts for identifier in pair}
    for h in selected:
        if h["id"] in conflict_ids:
            h["answerability"] = {**h.get("answerability", {}), "label": CONTRADICT}
    from backend.enumeration_retrieval import finalize
    enumeration = finalize(enumeration, enum_required, selected)
    completeness = "complete_scope" if enumeration.completeness == "complete" else "incomplete_scope" if enumeration.completeness == "partial" else "unknown"
    if historical_corpus is not None and plan.completeness_required:
        completeness = "unknown"
    report = reuse_support(plan, coverage(plan, selected, completeness=completeness), retrieval_coverage.get("support_assessments", ()))
    for item in report.get("items", ()):
        item["supporting_span_ids"] = [key for h in selected if h["id"] in item.get("evidence_ids", ()) for key in h.get("retained_span_ids", ())]
    report["conflict_requirements"] = pre_conflicts
    from backend.query_evidence import mark_conflicts
    mark_conflicts(plan, report, pre_conflicts)
    report["enumeration_members"] = sorted(enum_required) if completeness == "complete_scope" else []
    report["enumeration"] = enumeration.model_dump(mode="json")
    gate = answer_gate(plan, selected, report, conflict=bool(conflicts))
    from backend.answer_gate_service import assess_answer
    from backend.rag_tool_result import retrieval_stop_reason
    stop_reason = retrieval_stop_reason(plan, retrieval_coverage, execution, repair_trace)
    decision = assess_answer(plan, selected, report, compression, stop_reason, gate)
    from backend.rag_tool_result import public_coverage
    record_stage("answer_gate", selected, selected, unit="evidence", parameters={"decision": decision.model_dump(mode="json"),
        "retrieval_coverage": public_coverage(retrieval_coverage), "final_coverage": public_coverage(report)})
    if current_trace():
        current_trace().manifest("retrieval_context", selected, gate=decision.model_dump(mode="json"),
            parameters={"token_usage": compression.token_usage, "context_budget": context_limit})
    trace.append({"stage": "context_compression", **compression.model_dump(mode="json")})
    trace.extend([{"stage": "evidence_coverage", **report}, {"stage": "answer_gate", **gate}])
    original = sum(await counts([serialize(h) for h in candidates]))
    repair_limited = any(h.get("repair_limited") for h in relevant)
    budget_limited = bool(compression.compression_gaps) or repair_limited or any(
        h["id"] in omitted and h.get("disposition") in {"token_budget", "unit_limit"}
        for h in relevant
    )
    # Keep legacy status values for existing consumers; flags are independent.
    status = (
        "source_conflict"
        if conflicts
        else "budget_limited"
        if budget_limited
        else "evidence_found"
        if selected and gate["decision"] in {"answer", "partial"}
        else "insufficient_relevance"
    )
    omission_details = [
        {"source_id": h["id"], "reason": h.get("disposition", "incomplete_structure")}
        for h in relevant
        if h["id"] in omitted
    ]
    omission_details.extend(
        {"source_id": h["id"], "reason": "repair_limit"}
        for h in relevant
        if h.get("repair_limited")
    )
    return {
        "pipeline": "retrieval",
        "pipeline_schema": PIPELINE_SCHEMA,
        "retrieval_executed": True,
        "index_availability": availability,
        "status": status,
        "query_types": list(policy.types),
        "query_plan": plan.model_dump(mode="json"),
        "answer_gate": gate,
        "evidence_coverage": report,
        "retrieval_coverage": retrieval_coverage,
        "compression_result": compression.model_dump(mode="json"),
        "answer_decision": decision.model_dump(mode="json"),
        "result_status": "evidence_found" if selected and gate["decision"] in {"answer", "partial"} else "insufficient",
        "budget_limited": budget_limited,
        "conflict": bool(conflicts),
        "chunks": selected,
        "evidence_text": evidence,
        "coverage": "complete" if report["complete"] else "partial" if report["covered"] else "missing",
        "completeness": completeness,
        "enumeration": enumeration.model_dump(mode="json"),
        "pending_documents": pending,
        "answerability": {**coverage_matrix(frame, [h for h in selected if h.get("evidence_role") == "direct"]), "plan_coverage": report},
        "conflicts": conflicts,
        "omitted": omitted,
        "omission_details": omission_details,
        "diagnostics": {
            **({"evaluation_stages": snapshot(allowed)} if snapshot(allowed) else {}),
            "retrieval_trace": trace,
            "execution": execution.snapshot() if execution else {},
            "repair_rounds": len(repair_trace),
            "candidate_count": len(candidates),
            "routes": routes,
            "rerank_count": len(ranked),
            "supplement_count": len(additions),
            "relevant_count": len(relevant),
            "selected_count": len(selected),
            "selected_unit_count": sum(len(h["source_chunk_ids"]) for h in selected),
            "original_tokens": original,
            "final_tokens": total,
            "dedup_saved_tokens": saved,
            "budget": budget,
            "unit_limit": policy.unit_limit,
            "repair_limit": policy.repair_limit,
            "query_identifiers": list(query_identifiers(question)),
            "identifier_scoped_documents": len(scoped_documents or ()),
            "tokenizer": compression.token_usage["token_method"],
            "timings_ms": {
                **timings,
                "total": round((time.perf_counter() - started) * 1000, 2),
            },
            "candidates": ranked
            + additions
            + [{**h, "disposition": "未进入重排上限"} for h in candidates[policy.rerank_limit :]],
        },
    }
