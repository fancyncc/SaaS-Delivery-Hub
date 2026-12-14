"""Tenant-scoped, bounded policy inventory; default is a read-only dry run."""
import argparse
import asyncio
import json
from collections import Counter

from sqlalchemy import delete, select

from backend.chat_models import ChatHistoryMigration, ChatMessage
from backend.cleanup import enqueue_index_cleanup
from backend.db import engine
from backend.knowledge import KnowledgePiece
from backend.knowledge_index import remove_units
from backend.knowledge_index_models import IndexedDocument, RetrievalUnit
from backend.models import KnowledgeDocument, Tenant
from backend.retrieval_source_policy import POLICY_VERSION
from backend.retrieval_sources_models import RetrievalChunk, RetrievalSource
from scripts.reconcile_retrieval_indexes import scoped_session

OWNERS = {"knowledge": KnowledgeDocument, "structured": IndexedDocument,
    "source": RetrievalSource, "history": ChatMessage}


async def inventory(tenant_id, *, apply=False, batch_size=50, max_items=200, cursors=None):
    if not 1 <= batch_size <= 200 or not 1 <= max_items <= 10000:
        raise ValueError("batch_size must be 1..200 and max_items 1..10000")
    async with scoped_session(tenant_id) as session:
        tenant = await session.get(Tenant, tenant_id)
        if not tenant or tenant.deleted_at or tenant.status != "active":
            raise ValueError("active tenant not found")
    report = {"apply": apply, "policy": POLICY_VERSION, "owners": {}, "cursors": {}, "complete": {}}
    for name, model in OWNERS.items():
        cursor, counts, remaining = (cursors or {}).get(name, ""), Counter(), max_items
        while remaining:
            async with scoped_session(tenant_id) as session:
                statement = select(model).where(model.tenant_id == tenant_id, model.id > cursor).order_by(model.id).limit(min(batch_size, remaining))
                if apply:
                    statement = statement.with_for_update()
                rows = list(await session.scalars(statement))
                if not rows:
                    break
                for item in rows:
                    value = item.index_policy or {}
                    counts["seen"] += 1
                    state = value.get("state", "missing")
                    state = state if state in {"missing", "pending", "allowed", "blocked", "review_required"} else "invalid"
                    counts["state:" + state] += 1
                    stale = value.get("version") != POLICY_VERSION
                    counts["stale"] += int(stale)
                    if not apply or not stale:
                        continue
                    pending = {"version": POLICY_VERSION, "state": "pending", "reason": "POLICY_REBUILD_REQUIRED"}
                    if name == "source":
                        await session.execute(delete(RetrievalChunk).where(RetrievalChunk.source_id == item.id))
                        enqueue_index_cleanup(session, tenant_id, source_ids=[item.id], source_generation=item.generation, vector_owner_id=item.owner_id,
                            search_required=item.index_identity.startswith("real:"))
                        item.generation += 1
                        item.title = item.body = ""
                        item.phase = "pending" if item.active else "inactive"
                        item.attempts, item.next_attempt, item.error_code = 0, 0, ""
                        item.index_identity, item.indexed_generation = "", 0
                    elif name == "structured":
                        if isinstance(value.get("body_backed"), bool):
                            pending["body_backed"] = value["body_backed"]
                        real = await session.scalar(select(RetrievalUnit.id).where(RetrievalUnit.document_id == item.id,
                            RetrievalUnit.vector_revision != "").limit(1)) is not None
                        await remove_units(session, item.id)
                        enqueue_index_cleanup(session, tenant_id, index_ids=[item.id], search_required=real, preserve_policy=POLICY_VERSION)
                        item.phase, item.attempts, item.next_attempt, item.error = "pending", 0, 0, ""
                        item.identity = ""
                    elif name == "knowledge":
                        await session.execute(delete(KnowledgePiece).where(KnowledgePiece.document_id == item.id))
                        enqueue_index_cleanup(session, tenant_id, knowledge_ids=[item.id], search_required=item.index_version.startswith("real:"), preserve_policy=POLICY_VERSION)
                        item.embedding_model, item.index_version = "", ""
                        if not item.index_status.startswith("indexed_") and item.active:
                            item.index_status, item.index_attempts, item.index_error = "pending", 0, ""
                    else:
                        from backend.vector_store import enqueue_cleanup
                        item.vector_revision, item.embedding_identity, item.index_text = "", "", ""
                        enqueue_cleanup(session, tenant_id, "history", item.conversation_id, owner_id=item.user_id)
                        if item.role == "user":
                            marker = await session.get(ChatHistoryMigration, item.conversation_id)
                            if marker:
                                marker.index_identity, marker.index_status, marker.index_next_attempt = "", "pending", 0
                        else:
                            pending = {"version": POLICY_VERSION, "state": "blocked", "reason": "SOURCE_PURPOSE_DENIED"}
                    item.index_policy = pending
                    counts["scheduled"] += 1
                cursor = rows[-1].id
                remaining -= len(rows)
                if apply:
                    await session.commit()
        report["owners"][name] = dict(counts)
        report["cursors"][name] = cursor
        report["complete"][name] = remaining > 0
    return report


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant-id", required=True)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--batch-size", type=int, default=50)
    parser.add_argument("--max-items", type=int, default=200, help="Maximum per owner per invocation")
    parser.add_argument("--cursors", default="{}", help="JSON cursors from the previous report")
    args = parser.parse_args()
    try:
        print(json.dumps(await inventory(args.tenant_id, apply=args.apply, batch_size=args.batch_size,
            max_items=args.max_items, cursors=json.loads(args.cursors)), ensure_ascii=False))
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
