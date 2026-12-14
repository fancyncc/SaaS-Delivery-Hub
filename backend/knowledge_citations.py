"""Translate selected evidence into the citation shape used by chat and Agent."""

from fastapi import HTTPException

from backend.knowledge_retrieval import inspect, needs_retrieval


async def retrieve_knowledge(session, tenant_id, query, *, project_ids=(), limit=5):
    if not query.strip() or not needs_retrieval(query):
        return []
    result = await inspect(session, tenant_id, query, list(project_ids),
                           1200 if limit <= 3 else 1800)
    from backend.query_answer import record_report
    record_report(result)
    if (result["status"] == "index_unavailable" and result["pending_documents"]
            and result.get("answer_gate", {}).get("decision") != "clarify"):
        reason = result.get("unavailable_reason", "index_pending")
        raise HTTPException(503, {"code": "INDEX_POLICY_UNAVAILABLE" if reason.startswith("policy_") else "INDEX_NOT_READY",
            "reason": reason, "states": result.get("index_availability", {}).get("states", {})})
    # Only the assembler's selected evidence is eligible for an answer. In
    # particular, diagnostics.candidates are never citation sources.
    gate = result.get("answer_gate", {})
    if gate.get("decision", "answer") not in {"answer", "partial"}:
        return []
    from backend.retrieval_versions import assert_evidence_current
    await assert_evidence_current(session, [{**item, "kind": "customer_document"} for item in result["chunks"]])
    return [{"id": item["id"], "document_id": item["origin_id"],
             "title": item["title"], "text": item["text"],
             "version": item["version"], "source": item["source"],
             "build_id": item.get("build_id", ""), "heading": item.get("heading", ""), "kind": "customer_document",
             "location": item.get("location", {}),
             "entity_ids": item.get("entity_ids", []),
             "entity_type": item.get("entity_type", ""),
             "project_id": item.get("project_id"), "scope_entity_ids": item.get("scope_entity_ids", []),
             "shared_rule": item.get("shared_rule", False),
             "shared_targets": item.get("shared_targets", []),
             "applicability_declarations": item.get("applicability_declarations", []),
             "retrieval_task_ids": item.get("retrieval_task_ids", []),
             "retained_span_ids": item.get("retained_span_ids", []),
             "original_text_hash": item.get("original_text_hash"),
             "evidence_role": item.get("evidence_role", "direct"),
             "optional_context": item.get("optional_context", False),
             "supports": item.get("supports", []),
             "required_source_ids": item.get("required_source_ids", []),
             "answer_gate": gate,
             **({"version_selection": item["version_selection"]} if item.get("version_selection") else {}),
             "source_chunk_ids": item["source_chunk_ids"]}
            for item in result["chunks"]]
