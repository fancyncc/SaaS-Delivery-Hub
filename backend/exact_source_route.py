"""Resolve explicit business object IDs within SQL-authorized documents only."""
import re

from sqlalchemy import or_, select

from backend.knowledge_index_models import DocumentNode
from backend.retrieval_policy import query_identifiers


def explicit_ids(question):
    codes = query_identifiers(question)
    explicit = re.search(r"编号|标识|\b(?:id|identifier)\b", question, re.I)
    return tuple(c for c in codes if explicit or re.fullmatch(
        r"(?i)(?:PRJ|PROJ|TASK|PLAN|DOC|ART|REQ|ISSUE|PR)-[A-Z0-9-]*\d[A-Z0-9-]*", c))


async def resolve(session, question, documents, authorized):
    wanted = explicit_ids(question)
    if not wanted:
        return None
    metadata_documents = set(await session.scalars(select(DocumentNode.document_id).where(
        authorized(DocumentNode, documents), DocumentNode.structure["entity_metadata_schema"].as_integer() == 1).distinct()))
    if metadata_documents != set(documents):
        # Legacy sources remain eligible for BM25; only already-located hits can
        # acquire verified associations from their original structural anchors.
        return None
    nodes = list(await session.scalars(select(DocumentNode).where(
        authorized(DocumentNode, documents),
        or_(*[DocumentNode.structure["entity_keys"][code.casefold()].as_boolean().is_(True) for code in wanted]))
        .order_by(DocumentNode.id)))
    matches = {code.casefold(): set() for code in wanted}
    for node in nodes:
        value = node.structure
        identifiers = value.get("entity_ids", [])
        for identifier in identifiers:
            if identifier in matches:
                matches[identifier].add(node.document_id)
    # A missing or invisible requested ID cannot be replaced by a similar object.
    return set.union(*matches.values()) if all(matches.values()) else set()
