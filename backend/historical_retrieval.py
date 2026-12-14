"""Explicit-version retrieval from authorized immutable builds, never latest projections."""
import math
from collections import Counter
from types import SimpleNamespace

from sqlalchemy import select

from backend.chunk_build_models import BuildChunk, IndexBuild, ParseSnapshot
from backend.knowledge import lexemes
from backend.retrieval_policy import structural_relation


def governed_snapshot(source, document):
    from backend.knowledge_retrieval import governed_document
    if not source or source.phase in {"inactive", "blocked", "review_required"}:
        return False
    if source.text_version != str(document.version) or not source.text_build_id:
        return False
    # Reuse all model/parser/content-policy/origin checks without mutating SQL authority.
    view = SimpleNamespace(**{key: getattr(source, key) for key in (
        "identity", "filename", "parser_profile", "index_policy", "digest", "text_version", "text_build_id")},
        phase="indexing", latest_version=str(document.version), desired_build_id=source.text_build_id,
        vector_version="", active_build_id="")
    return governed_document(view, document)


async def published_build(session, source, document):
    if not governed_snapshot(source, document):
        return None
    build = await session.get(IndexBuild, source.text_build_id, populate_existing=True)
    if not build or (build.tenant_id, build.namespace, build.source_id, build.source_version) != (
        document.tenant_id, "unit", source.id, str(document.version)):
        return None
    if build.project_id != document.project_id:
        return None
    return build if build.snapshot_id and build.status in {"ready", "superseded", "embedding", "retry_wait"} else None


async def materialize(session, documents):
    from backend.knowledge_retrieval import hit
    output = []
    for source, document in documents.values():
        build = await published_build(session, source, document)
        if not build:
            continue
        chunks = list(await session.scalars(select(BuildChunk).where(
            BuildChunk.build_id == build.id, BuildChunk.tenant_id == document.tenant_id)
            .order_by(BuildChunk.ordinal).limit(10001)))
        # Do not silently search a truncated historical corpus.
        if len(chunks) > 10000 or len(chunks) != build.expected_chunks:
            continue
        if len(output) + len(chunks) > 10000:
            return []
        snapshot = await session.get(ParseSnapshot, build.snapshot_id)
        if not snapshot or (snapshot.tenant_id, snapshot.source_id, snapshot.namespace, snapshot.project_id) != (
                document.tenant_id, source.id, "unit", document.project_id):
            continue
        from copy import deepcopy

        from backend.entity_metadata import annotate_entities
        structures = annotate_entities(deepcopy(snapshot.payload.get("structures", [])), source.id)
        nodes = {source.id + ":" + n["id"]: n for n in structures}
        for chunk in chunks:
            p = chunk.payload
            node = nodes.get(p["node_id"], {})
            row = SimpleNamespace(id=chunk.chunk_id, document_id=source.id, node_id=p["node_id"],
                ordinal=chunk.ordinal, previous_id=None, next_id=None, text=chunk.body,
                heading=chunk.heading, kind=p["kind"], parent=p.get("parent"), record=p.get("record"),
                location={**p["location"], "build_id": build.id})
            value = hit(row, document, version_selection={"mode": "version", "version": document.version})
            value["identity_nodes"] = node.get("identity_nodes", [])
            value["identity_context"] = "\n".join(nodes.get(ref, {}).get("text", "") for ref in value["identity_nodes"])
            value["structural_context"] = node.get("index_context", "")
            value["entity_ids"] = node.get("entity_ids", [])
            value["entity_type"] = node.get("entity_type", "")
            value["applicability_declarations"] = node.get("applicability_declarations", [])
            value["shared_rule"] = bool(value["applicability_declarations"]) and not value["entity_ids"]
            value["required_nodes"] = [source.id + ":" + rel["target"] for rel in node.get("relations", []) if rel.get("target")]
            if p["location"].get("parts", 1) > 1:
                value["complete_node_text"] = node.get("text", chunk.body)
            output.append(value)
    return output


def bm25(question, corpus, limit):
    """Standard BM25 over a version-pinned corpus; SQL only materializes the scope."""
    terms = set(lexemes(question).split())
    tokens = [Counter(lexemes(h["title"] + " " + h["heading"] + " " + h["text"]).split()) for h in corpus]
    n = len(tokens)
    avg = sum(sum(row.values()) for row in tokens) / max(1, n)
    df = {term: sum(term in row for row in tokens) for term in terms}
    scores = []
    for h, row in zip(corpus, tokens, strict=True):
        length = sum(row.values())
        score = sum(math.log(1 + (n - df[t] + .5) / (df[t] + .5)) * row[t] * 2.2 /
            (row[t] + 1.2 * (.25 + .75 * length / max(1, avg))) for t in terms if row[t])
        if score > 0:
            scores.append((h, score))
    scores.sort(key=lambda pair: (-pair[1], pair[0]["id"]))
    return [{**h, "score": 1 / (60 + i), "recall_scores": {"bm25": score}}
        for i, (h, score) in enumerate(scores[:limit], 1)]


def expand(selected, corpus, policy):
    output = {}
    selected_ids = {h["id"] for h in selected}
    for anchor in selected:
        for h in corpus:
            relation = structural_relation(anchor, h, enumeration=policy.enumeration)
            if not relation or h["id"] in selected_ids or h["id"] in output:
                continue
            if len(output) >= policy.repair_limit:
                anchor["repair_limited"] = True
                continue
            output[h["id"]] = {**h, "supplemented": True, "supplement_from": anchor["id"],
                "context_anchor": anchor["text"], "score": None, "recall_scores": {}, "repair_relation": relation}
    return list(output.values())
