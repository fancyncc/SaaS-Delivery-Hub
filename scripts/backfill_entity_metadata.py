"""Preview/apply derived metadata to current publications without re-embedding."""
import argparse
import asyncio
import json
from copy import deepcopy

from sqlalchemy import select

from backend.db import SessionLocal
from backend.entity_metadata import annotate_entities
from backend.knowledge_index_models import DocumentNode, IndexedDocument, RetrievalUnit
from backend.knowledge_retrieval import governed_document
from backend.models import KnowledgeDocument


async def backfill(session, source, document, *, apply=False):
    if not governed_document(source, document) or not document.active:
        return {"status": "skipped", "nodes": 0, "chunks": 0}
    build_id = source.text_build_id
    nodes = list(await session.scalars(select(DocumentNode).where(
        DocumentNode.document_id == source.id, DocumentNode.tenant_id == source.tenant_id)))
    units = list(await session.scalars(select(RetrievalUnit).where(RetrievalUnit.document_id == source.id,
        RetrievalUnit.tenant_id == source.tenant_id, RetrievalUnit.location["build_id"].as_string() == build_id)))
    structures = annotate_entities([deepcopy(n.structure) for n in nodes], source.id)
    by_id = {source.id + ":" + n["id"]: n for n in structures}
    if apply:
        await session.scalar(select(IndexedDocument.id).where(IndexedDocument.id == source.id,
            IndexedDocument.tenant_id == source.tenant_id).with_for_update())
        await session.refresh(source)
        await session.refresh(document)
        if source.text_build_id != build_id or not governed_document(source, document) or not document.active:
            return {"status": "changed", "nodes": 0, "chunks": 0}
        for node in nodes:
            node.structure = by_id[node.id]
        for unit in units:
            info = by_id.get(unit.node_id, {})
            unit.location = {**unit.location, **{k: info[k] for k in (
                "entity_metadata_schema", "entity_ids", "entity_type", "applicability_declarations") if k in info}}
        await session.flush()
    return {"status": "applied" if apply else "preview", "nodes": len(nodes), "chunks": len(units)}


async def main(args):
    async with SessionLocal() as session:
        rows = (await session.execute(select(IndexedDocument, KnowledgeDocument).join(KnowledgeDocument,
            (KnowledgeDocument.id == IndexedDocument.origin_id) & (KnowledgeDocument.tenant_id == IndexedDocument.tenant_id))
            .where(IndexedDocument.tenant_id == args.tenant).order_by(IndexedDocument.id).limit(args.limit))).all()
        results = [await backfill(session, source, document, apply=args.apply) for source, document in rows]
        if args.apply:
            await session.commit()
        print(json.dumps({"tenant": args.tenant, "apply": args.apply, "results": results}, ensure_ascii=False))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant", required=True)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--limit", type=int, choices=range(1, 1001), default=100)
    asyncio.run(main(parser.parse_args()))
