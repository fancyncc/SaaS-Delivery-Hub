"""Preview or repair one tenant's derived indexes without re-embedding originals."""

import argparse
import asyncio
import json
from contextlib import asynccontextmanager

from sqlalchemy import or_, select

from backend.config import get_settings
from backend.db import SessionLocal, engine
from backend.knowledge_index import deactivate_document, index_state
from backend.knowledge_index_models import IndexedDocument, RetrievalUnit
from backend.models import KnowledgeDocument, Tenant
from backend.retrieval_sources import retire_source
from backend.retrieval_sources_models import RetrievalSource


@asynccontextmanager
async def scoped_session(tenant_id):
    async with SessionLocal() as session:
        session.info["rls_context"] = {"app.current_tenant_id": tenant_id, "app.current_company_role": "company_admin"}
        yield session


async def reconcile(tenant_id, *, apply=False, batch_size=50):
    if batch_size < 1:
        raise ValueError("batch_size must be positive")
    if apply and not get_settings().opensearch_url:
        raise ValueError("Repair requires a configured OPENSEARCH_URL")
    async with scoped_session(tenant_id) as session:
        tenant = await session.get(Tenant, tenant_id)
        if not tenant or tenant.deleted_at is not None or tenant.status != "active":
            raise ValueError("active tenant not found")
    report = {"apply": apply, "ready_documents": 0, "inactive_documents": 0, "inactive_sources": 0}
    for model in (KnowledgeDocument, RetrievalSource):
        cursor = ""
        while True:
            async with scoped_session(tenant_id) as session:
                query = select(model.id).where(model.tenant_id == tenant_id, model.id > cursor)
                if model is RetrievalSource:
                    query = query.where(or_(RetrievalSource.active.is_(False), RetrievalSource.phase == "inactive"))
                identifiers = list(await session.scalars(query.order_by(model.id).limit(batch_size)))
            if not identifiers:
                break
            for identifier in identifiers:
                async with scoped_session(tenant_id) as session:
                    # Each repair is independently committed; retrying the command is safe.
                    query = select(model).where(model.id == identifier, model.tenant_id == tenant_id)
                    if model is RetrievalSource and apply:
                        query = query.with_for_update()
                    item = await session.scalar(query)
                    if item is None:
                        continue
                    if model is RetrievalSource:
                        if item.active and item.phase != "inactive":
                            continue
                        report["inactive_sources"] += 1
                        if apply:
                            await retire_source(session, item)
                    elif not item.active:
                        report["inactive_documents"] += 1
                        if apply:
                            await deactivate_document(session, item)
                    else:
                        query = select(IndexedDocument).where(
                            IndexedDocument.origin_id == item.id, IndexedDocument.tenant_id == tenant_id)
                        if apply:
                            query = query.with_for_update()
                        source = await session.scalar(query)
                        # Match the worker's source-before-origin lock order.
                        await session.refresh(item)
                        if source and item.active and index_state(source) == "ready":
                            report["ready_documents"] += 1
                            if apply:
                                from backend.knowledge_search import publish

                                units = list(await session.scalars(select(RetrievalUnit).where(
                                    RetrievalUnit.document_id == source.id).order_by(RetrievalUnit.ordinal)))
                                await publish(source, units)
                                if units:
                                    from backend.build_search import cleanup

                                    # Retain the SQL-visible build and in-flight candidates,
                                    # then remove stale physical entries after full acknowledgement.
                                    await cleanup(session, tenant_id, "unit", source.id, get_settings().opensearch_index)
                                if not units:
                                    source.phase = "pending"
                    if apply:
                        await session.commit()
            cursor = identifiers[-1]
    return report


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant-id", required=True)
    parser.add_argument("--apply", action="store_true", help="Apply repairs; default is a read-only preview")
    parser.add_argument("--batch-size", type=int, default=50)
    args = parser.parse_args()
    try:
        print(json.dumps(await reconcile(args.tenant_id, apply=args.apply, batch_size=args.batch_size)))
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
