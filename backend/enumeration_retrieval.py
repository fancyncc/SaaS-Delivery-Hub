"""Traverse a located finite scope, with cursors bound to the authorized build."""
from sqlalchemy import and_, or_, select

from backend.knowledge_index_models import DocumentNode, RetrievalUnit
from backend.retrieval_contracts import EnumerationResult
from backend.retrieval_execution import BudgetExhausted, current_budget


def scope_clause(item):
    location = item.get("location", {})
    if location.get("list_scope"):
        return "list:" + str(location["list_scope"]), RetrievalUnit.location["list_scope"].as_string() == location["list_scope"]
    record = item.get("record") or ""
    if item.get("kind") in {"table_cell", "table_record"}:
        prefix = record.rsplit(":row:", 1)[0] + ":row:" if ":row:" in record else "row:" if record.startswith("row:") else None
        if prefix:
            return "table:" + prefix, RetrievalUnit.record.startswith(prefix, autoescape=True)
    if item.get("kind") == "json_value" and item.get("parent"):
        return "json:" + item["parent"], and_(RetrievalUnit.parent == item["parent"], RetrievalUnit.kind == "json_value")
    if location.get("section_id"):
        return "section:" + location["section_id"], RetrievalUnit.location["section_id"].as_string() == location["section_id"]
    return None


async def traverse(session, selected, documents):
    from backend.knowledge_retrieval import authorized_units, hit
    execution = current_budget()
    scopes, additions, required = {}, {}, set()
    pages, stopped = 0, "scope_exhausted"
    for anchor in selected:
        scope = scope_clause(anchor)
        if scope:
            key, clause = scope
            ids = anchor.get("entity_ids", [])
            if ids and anchor.get("location", {}).get("entity_metadata_schema") == 1 and not anchor.get("shared_rule"):
                clause = and_(clause, RetrievalUnit.node_id.in_(select(DocumentNode.id).where(
                    DocumentNode.document_id == anchor["document_id"],
                    or_(*[DocumentNode.structure["entity_keys"][value.casefold()].as_boolean().is_(True) for value in ids]))))
                key += ":entities:" + ",".join(sorted(ids))
            scopes.setdefault((anchor["document_id"], key), (anchor, clause))
    if not scopes:
        return [], EnumerationResult(), set()
    visited = {h["id"] for h in selected}
    has_more = False
    for (doc_id, _), (anchor, clause) in scopes.items():
        cursor = None
        while True:
            try:
                if execution:
                    execution.reserve("scan_pages")
                statement = select(RetrievalUnit).where(authorized_units(RetrievalUnit, documents),
                    RetrievalUnit.document_id == doc_id, clause)
                if cursor:
                    statement = statement.where(or_(RetrievalUnit.ordinal > cursor[0],
                        and_(RetrievalUnit.ordinal == cursor[0], RetrievalUnit.id > cursor[1])))
                rows = list(await session.scalars(statement.order_by(RetrievalUnit.ordinal, RetrievalUnit.id).limit(33)))
            except BudgetExhausted as exc:
                stopped, has_more = str(exc), True
                break
            pages += 1
            for unit in rows[:32]:
                required.add(unit.id)
                if unit.id not in visited:
                    visited.add(unit.id)
                    additions[unit.id] = hit(unit, documents[doc_id][1], supplemented=True,
                        supplement_from=anchor["id"], repair_relation="enumeration", context_anchor=anchor["text"],
                        score=None, recall_scores={})
            if len(rows) <= 32:
                break
            cursor = (rows[31].ordinal, rows[31].id)
        if has_more:
            break
    result = EnumerationResult(scope_resolved=True,
        scope_ids=tuple(f"{doc}:{key}" for doc, key in scopes), pages_scanned=pages,
        items_found=len(required), expected_items=None if has_more else len(required), has_more=has_more,
        scan_complete=not has_more, completeness="partial", stop_reason=stopped)
    return list(additions.values()), result, required


def finalize(result, required, selected):
    chosen = {key for h in selected for key in (*h.get("source_chunk_ids", [h["id"]]), *h.get("duplicate_source_ids", []))}
    complete = bool(result.scope_resolved and result.scan_complete and required and required <= chosen)
    return result.model_copy(update={"answer_complete": complete,
        "completeness": "complete" if complete else "partial" if result.scope_resolved else "unknown",
        "stop_reason": "scope_exhausted" if complete else "context_omission" if result.scan_complete else result.stop_reason})
