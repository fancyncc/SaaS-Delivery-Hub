"""Structural slicing, scoped vector reuse and budget-safe parent expansion."""

import io
import json
from dataclasses import asdict
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from openpyxl import Workbook
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
from sqlalchemy import select

from backend import knowledge_retrieval as pipeline
from backend.chunk_identity import bounded_index_text, reuse_embeddings, stable_keys
from backend.chunk_structure import pack_json, pack_paragraphs, parent_contexts, stabilize_nodes
from backend.chunking import chunk_text
from backend.config import get_settings
from backend.db import SessionLocal
from backend.document_parser import Node, parse
from backend.knowledge_index import index_document, register
from backend.knowledge_index_models import DocumentNode, RetrievalUnit
from backend.models import KnowledgeDocument, Tenant
from backend.retrieval_policy import object_identifiers, structural_relation


async def counts(texts):
    return [len(text) for text in texts]


def test_window_heading_path_and_code_comments_keep_their_scope():
    chunks = chunk_text("# Auth\n\n## Refresh\n\n" + "word " * 250 + "\n\n```python\n\n# Internal comment\n\npass\n```\n\n## Logout\n\nDone.")
    assert any(heading == "Auth / Refresh" for heading, _ in chunks)
    assert not any("Internal comment" in heading for heading, _ in chunks)
    assert chunks[-1][0] == "Auth / Logout"


async def test_bounded_embedding_text_preserves_all_evidence():
    body = "不得超过 80，例外需要审批。" * 8
    text = await bounded_index_text("标题" * 100, "章节" * 100, body, counts, 256)
    assert text.endswith(body) and len(text) <= 248
    with pytest.raises(HTTPException, match="422"):
        await bounded_index_text("", "", "x" * 300, counts, 256)


def test_node_and_unit_identity_survives_insertion_and_distinguishes_duplicates():
    before = parse("a.md", b"# A\n\nOriginal.\n\nLast.").nodes
    stabilize_nodes(before, [])
    after = parse("a.md", b"# A\n\nInserted.\n\nOriginal.\n\nLast.").nodes
    stabilize_nodes(after, [asdict(n) for n in before])
    assert {n.text: n.id for n in after}["Last."] == before[-1].id
    old = [("A", "same", "first"), ("A", "same", "second")]
    keys = stable_keys([("A", "new"), ("A", "same"), ("A", "same")], old,
                       key=lambda row: row[:2], identifier=lambda row: row[2])
    assert keys[1:] == ["first", "second"] and len(set(keys)) == 3
    repeated = [Node("first", "paragraph", "Same.", {}), Node("second", "paragraph", "Same.", {})]
    previous = [{**asdict(n), "source_ordinal": i} for i, n in enumerate(repeated)]
    incoming = [Node("0", "paragraph", "Same.", {}), Node("1", "paragraph", "Same.", {})]
    stabilize_nodes(incoming, list(reversed(previous)))
    assert [n.id for n in incoming] == ["first", "second"]


async def test_json_records_keep_nested_fields_paths_and_governed_values():
    nodes = parse("users.json", b'{"users":[{"id":"SKU-204","name":"Tom","profile":{"limit":17}}]}').nodes
    packed, skipped = await pack_json(nodes, counts)
    assert len(packed) == 1 and len(skipped) == 3
    record = next(iter(packed.values()))
    assert json.loads(record.text)["profile"]["limit"] == 17
    assert '$["users"][0]["profile"]["limit"]' in record.location["field_paths"]
    assert object_identifiers({"kind": record.kind, "text": record.context + "\n" + record.text}) == ("sku-204",)
    # Redaction is performed before grouping; original secret leaves cannot
    # reappear when the object representation is built.
    next(n for n in nodes if n.text == '"Tom"').text = "[REDACTED]"
    packed, _ = await pack_json(nodes, counts)
    assert "Tom" not in next(iter(packed.values())).text


async def test_long_json_falls_back_to_bounded_subobjects():
    data = {"a": {"value": "a" * 220}, "b": {"value": "b" * 220}}
    packed, _ = await pack_json(parse("a.json", json.dumps(data).encode()).nodes, counts)
    assert len(packed) == 2
    assert all(len(n.context + "\n" + n.text) <= 384 for n in packed.values())


async def test_json_wrapper_preserves_object_path_and_avoids_false_conflicts():
    packed, _ = await pack_json(parse("items.json", b'{"SKU-204":{"id":"SKU-204","limit":17}}').nodes, counts)
    record = next(iter(packed.values()))
    assert record.location["path"] == '$["SKU-204"]'
    assert object_identifiers({"kind": record.kind, "location": record.location,
                               "text": record.context + "\n" + record.text}) == ("sku-204",)


async def test_parent_bounds_and_prose_groups_preserve_positions():
    nodes = [Node(str(i), "paragraph", "sentence " * 8, {"page": 1 if i < 2 else 2, "block": i},
                  parent="section", heading="Section") for i in range(4)]
    planned, parents = await parent_contexts(nodes, counts)
    assert len(parents) == 1 and len(parents[0].text) <= 1536
    grouped = await pack_paragraphs(planned, counts)
    assert len(grouped) == 2 and all(n.kind == "paragraph_group" for n in grouped)
    assert grouped[0].location["segments"][-1]["block"] == 1
    assert grouped[1].location["page"] == 2
    assert grouped[0].location["context_id"] == grouped[1].location["context_id"]
    barriers = parse("a.md", b"# A\n\nid: SKU-204\n\nlimit: 17\n\n# B\n\nOther.").nodes
    _, parents = await parent_contexts(barriers, counts)
    assert not parents


async def test_optional_parent_context_never_evicts_core_or_answers_alone():
    from backend.evidence_assembly import assemble_evidence

    core = dict(id="core", source_chunk_ids=["core"], document_id="d", heading="A",
                kind="paragraph", text="Required rule.", location={"context_id": "p"}, evidence_role="direct")
    neighbour = {**core, "id": "context", "source_chunk_ids": ["context"], "text": "x" * 500,
                 "evidence_role": "supporting", "optional_context": True, "supports": ["core"]}
    def serialize(h):
        return h["text"]
    chosen, text, total, *_ = await assemble_evidence([core, neighbour], 100, counts, serialize)
    assert [h["id"] for h in chosen] == ["core"] and total <= 100 and text == core["text"]
    chosen, *_ = await assemble_evidence([neighbour], 1000, counts, serialize)
    assert not chosen
    assert structural_relation(core, neighbour) == "parent_context"
    assert structural_relation(core, {**neighbour, "document_id": "other"}) is None
    incomplete = {**neighbour, "node_id": "long", "location": {"requires_all_parts": True, "parts": 2}}
    chosen, *_ = await assemble_evidence([core, incomplete], 1000, counts, serialize)
    assert [h["id"] for h in chosen] == ["core"]


async def test_vector_reuse_requires_exact_input_and_model_fingerprint():
    calls = []

    async def embed(texts):
        calls.extend(texts)
        return [[1.0, 0.0] for _ in texts]

    def row(text, fp="model-a", vector=None):
        return SimpleNamespace(index_text=text, text=text, embedding_fingerprint=fp, embedding=vector)

    old = [row("A", vector=[0.0, 1.0])]
    items = [row("A"), row("B"), row("B")]
    metrics = await reuse_embeddings(items, old, "model-a", embed)
    assert calls == ["B"] and items[0].embedding == [0.0, 1.0]
    assert metrics == {"embeddings_reused": 1, "embeddings_computed": 1}
    await reuse_embeddings([row("A")], old, "model-b", embed)
    assert calls[-1] == "A"


async def test_index_reuses_vectors_after_insertion_and_reembeds_title_changes(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "rag_mode", "real")
    monkeypatch.setattr(s, "retrieval_model_profile", "")
    monkeypatch.setattr("backend.knowledge_index.model_counts", counts)
    calls = []

    async def embed(texts):
        calls.extend(texts)
        return [[1.0] + [0.0] * (s.embedding_dimensions - 1) for _ in texts]

    async def publish(*args):
        return None

    monkeypatch.setattr("backend.knowledge_index.embeddings", embed)
    monkeypatch.setattr("backend.knowledge_search.publish", publish)
    async with SessionLocal() as session:
        tenant = await session.scalar(select(Tenant).where(Tenant.slug == "legacy-demo"))
        doc = KnowledgeDocument(tenant_id=tenant.id, title="Policy", version=1, module="test",
                                source="policy.md", license="test", body="# A\n\nlimit: 17\n\nowner: Tom")
        session.add(doc)
        await session.flush()
        source = await register(session, doc)
        await index_document(session, source)
        old = {u.text: u.id for u in await session.scalars(select(RetrievalUnit).where(RetrievalUnit.document_id == source.id))}
        assert len(calls) == 2 and all("Policy\nA\n" in text for text in calls)
        doc.body = "# A\n\nstatus: active\n\nlimit: 17\n\nowner: Tom"
        await index_document(session, source)
        units = list(await session.scalars(select(RetrievalUnit).where(RetrievalUnit.document_id == source.id)))
        assert len(calls) == 3 and source.metrics["embeddings_reused"] == 2
        assert next(u.id for u in units if u.text == "limit: 17") == old["limit: 17"]
        doc.title = "New policy"
        await index_document(session, source)
        assert len(calls) == 6 and source.metrics["embeddings_reused"] == 0
        assert all("New policy" not in u.text for u in units)


async def test_parent_supplement_is_source_scoped_and_bounded(monkeypatch):
    monkeypatch.setattr("backend.knowledge_index.model_counts", counts)
    async with SessionLocal() as session:
        tenant = await session.scalar(select(Tenant).where(Tenant.slug == "legacy-demo"))
        doc = KnowledgeDocument(tenant_id=tenant.id, title="Policy", version=1, module="test", source="policy.md",
                                license="test", body="# A\n\n" + "First rule. " * 12 + "\n\n" + "Related context. " * 12 + "\n\n# B\n\nOther scope.")
        session.add(doc)
        await session.flush()
        source = await register(session, doc)
        await index_document(session, source)
        units = list(await session.scalars(select(RetrievalUnit).where(RetrievalUnit.document_id == source.id).order_by(RetrievalUnit.ordinal)))
        additions = await pipeline.supplement(session, tenant.id, [pipeline.hit(units[0], doc)], {source.id: (source, doc)})
        assert len(additions) == 1 and additions[0]["repair_relation"] == "parent_context"
        assert "Other scope" not in additions[0]["text"]
        assert not await pipeline.supplement(session, tenant.id, [pipeline.hit(units[0], doc)], {})
        parents = [n for n in await session.scalars(select(DocumentNode).where(DocumentNode.document_id == source.id))
                   if n.structure["kind"] == "context"]
        assert parents and parents[0].structure["location"]["source_nodes"]


def test_csv_entity_and_xlsx_header_options_are_explicit():
    parsed = parse("orders.csv", b"user_id,amount\n101,5000\n101,100\n102,200\n", csv_entity_key="user_id")
    assert parsed.nodes[0].location["entity_id"] == "101"
    assert parsed.nodes[0].location["data_row"] == 1
    with pytest.raises(HTTPException):
        parse("a.csv", b"id,id\na,b", csv_entity_key="id")
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["user_id", "amount"])
    sheet.append([101, 5000])
    stream = io.BytesIO()
    workbook.save(stream)
    plain = parse("a.xlsx", stream.getvalue(), xlsx_header_row=0)
    configured = parse("a.xlsx", stream.getvalue(), xlsx_header_row=1)
    assert plain.nodes[-1].context == "列 2" and configured.nodes[-1].context == "amount"


def test_pdf_geometry_recovers_heading_table_and_cross_page_parent():
    from backend.pdf_layout import heading_level

    assert heading_level("80 % coverage is required.") is None
    assert heading_level("2 seconds maximum response time.") is None
    writer = PdfWriter()
    for stream_text in (
        "BT /F1 20 Tf 40 740 Td (1. Policy) Tj ET\n"
        "BT /F1 12 Tf 40 700 Td (Verify before transfer.) Tj ET\n"
        "BT /F1 12 Tf 40 650 Td (Field) Tj 180 0 Td (Value) Tj ET\n"
        "BT /F1 12 Tf 40 630 Td (id) Tj 180 0 Td (SKU-204) Tj ET\n"
        "BT /F1 12 Tf 40 610 Td (limit) Tj 180 0 Td (17) Tj ET\n"
        "BT /F1 12 Tf 40 590 Td (owner) Tj 180 0 Td (Tom) Tj ET",
        "BT /F1 12 Tf 40 740 Td (Continued rule requires approval.) Tj ET",
    ):
        page = writer.add_blank_page(width=600, height=800)
        font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"), NameObject("/BaseFont"): NameObject("/Helvetica")})
        page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"):
            DictionaryObject({NameObject("/F1"): writer._add_object(font)})})
        stream = DecodedStreamObject()
        stream.set_data(stream_text.encode())
        page[NameObject("/Contents")] = writer._add_object(stream)
    output = io.BytesIO()
    writer.write(output)
    parsed = parse("policy.pdf", output.getvalue())
    heading = next(n for n in parsed.nodes if n.kind == "heading")
    cells = [n for n in parsed.nodes if n.kind == "table_cell"]
    assert len(cells) == 8
    assert next(n for n in cells if n.text == "17").context == "Value"
    assert parsed.nodes[-1].parent == heading.id and parsed.nodes[-1].location["page"] == 2
    assert all(len(n.location["bbox"]) == 4 for n in parsed.nodes)


async def test_window_sources_reuse_vectors_and_keep_citation_ids(monkeypatch):
    from backend.retrieval_sources import index_source, sync_knowledge
    from backend.retrieval_sources_models import RetrievalChunk

    s = get_settings()
    monkeypatch.setattr(s, "rag_mode", "real")
    calls = []

    async def embed(texts):
        calls.extend(texts)
        return [[1.0] + [0.0] * 1023 for _ in texts]

    async def publish(*args):
        pass

    # The shared planner uses the real token counter, not the old window service.
    monkeypatch.setattr("backend.retrieval_models.embeddings", embed)
    monkeypatch.setattr("backend.retrieval_models.token_counts", counts)
    monkeypatch.setattr("backend.source_search.publish", publish)
    async with SessionLocal() as session:
        tenant = await session.scalar(select(Tenant).where(Tenant.slug == "legacy-demo"))
        doc = KnowledgeDocument(tenant_id=tenant.id, title="Policy", version=1, module="test",
                                source="original.md", license="test", body="rule: First.\n\nrule: Second.")
        session.add(doc)
        await session.flush()
        source = await sync_knowledge(session, doc)
        await index_source(session, source)
        before = {u.body: (u.id, u.citation_id) for u in await session.scalars(select(RetrievalChunk))}
        assert len(calls) == 2
        doc.body = "rule: Inserted.\n\nrule: First.\n\nrule: Second."
        await sync_knowledge(session, doc)
        await index_source(session, source)
        units = list(await session.scalars(select(RetrievalChunk).order_by(RetrievalChunk.ordinal)))
        assert len(calls) == 3
        assert (units[2].id, units[2].citation_id) == before["rule: Second."]
        assert units[2].generation == source.generation == source.indexed_generation == 2


async def test_grouped_json_remains_retrievable_by_exact_object_and_field(monkeypatch):
    monkeypatch.setattr("backend.knowledge_index.model_counts", counts)
    monkeypatch.setattr(pipeline, "token_counts", counts)

    async def rerank(question, hits):
        return [{**hit, "rerank_score": .95} for hit in hits]

    monkeypatch.setattr(pipeline, "rerank", rerank)
    async with SessionLocal() as session:
        tenant = await session.scalar(select(Tenant).where(Tenant.slug == "legacy-demo"))
        doc = KnowledgeDocument(tenant_id=tenant.id, title="Inventory", version=1, module="test",
                                source="items.json", license="test", body="")
        session.add(doc)
        await session.flush()
        raw = b'{"data":{"items":[{"id":"SKU-204","limit":17},{"id":"SKU-999","limit":999}]}}'
        source = await register(session, doc, "items.json", raw)
        await index_document(session, source)
        # Document fields now use the BM25/vector route, never SQL text recall.
        async def lexical(tenants, document_ids, query, **kwargs):
            assert tenants == [tenant.id] and document_ids == [source.id]
            assert kwargs["build_ids"] == {source.id: source.text_build_id}
            rows = list(await session.scalars(select(RetrievalUnit).where(RetrievalUnit.document_id == source.id)))
            return [(row.id, 1.0) for row in rows]
        monkeypatch.setattr("backend.knowledge_search.search", lexical)
        result = await pipeline.run(session, tenant.id, "编号 SKU-204 的上限是多少？", [], 1800,
                                    {"relevance_mode": "rules", "min_rerank_score": .5})
        assert result["chunks"] and '"limit":17' in result["evidence_text"]
        assert "SKU-999" not in result["evidence_text"]
        assert '"limit":999' not in result["evidence_text"]
