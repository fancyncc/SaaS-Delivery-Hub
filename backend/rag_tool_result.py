"""Canonical RAG tool output. Legacy HTTP fields are a separate adapter view."""
from copy import deepcopy

from backend.rag_result_models import RagToolResult


def public_coverage(report):
    # Text is serialized once in evidence. Coverage references IDs, not copies.
    return {k: v for k, v in report.items() if k not in {"evidence_records", "support_assessments", "requirements"}}


def final_evidence(rows, report):
    """Project authoritative fields without copying their whole runtime snapshot."""
    records = report.get("evidence_records", ())
    output = []
    for row in rows:
        facts = list({e["evidence_id"]: e for e in records if e["source_type"] == "structured" and e.get("source_id") == row["id"]}.values())
        if row.get("kind") != "runtime" or not facts:
            output.append(row)
            continue
        for fact in facts:
            output.append({"id": fact["evidence_id"], "kind": "runtime", "title": row.get("title", ""),
                "text": fact["content"], "source": row.get("source", "SQL/API"), "source_id": row["id"],
                "location": fact.get("citation_locator", {}), "observed_at": fact.get("observed_at"),
                "record_version": fact.get("record_version"), "authority_scope": fact.get("authority_scope", ())})
    return output


def merge_structured_coverage(plan, original, final):
    """Document compression must not hide independently obtained SQL/API facts."""
    from backend.semantic_coverage import aggregate
    report = deepcopy(original)
    keys = {key for task in plan.tasks if task.execution_path == "STRUCTURED_READ" for key in task.requirement_ids}
    latest = {item["requirement_id"]: item for item in final.get("items", ())}
    report["items"] = [latest.get(item["requirement_id"], item) if item["requirement_id"] in keys else item for item in report.get("items", ())]
    return aggregate(report, plan.requirements)


def build_result(plan, rows, coverage, compression, decision, budget=None, *, final_coverage=None):
    from backend.retrieval_trace import current_trace
    trace_id = current_trace().trace_id if current_trace() else None
    identifier = trace_id or (budget.request_id if budget else plan.plan_id or "rag")
    if current_trace() and budget:
        current_trace().metadata(execution_request_id=budget.request_id)
    rows = final_evidence(rows, final_coverage or coverage)
    fields = {"id", "title", "text", "kind", "source", "source_id", "observed_at", "record_version", "authority_scope", "document_id", "version", "build_id", "location", "retained_span_ids", "original_text_hash", "source_chunk_ids", "duplicate_source_ids", "required_source_ids"}
    return RagToolResult(rag_request_id=identifier, status="FAILED" if plan.failure_message or not plan.validation.valid else "COMPLETED", evidence=tuple({k: v for k, v in row.items() if k in fields} for row in rows),
        citations=tuple({"evidence_id": r["id"], "source_ref": r.get("source_id", r.get("document_id", r["id"])),
            "version": r.get("version"), "build_id": r.get("build_id"), "location": r.get("location", {}),
            "span_ids": r.get("retained_span_ids", ()), "source_chunk_ids": r.get("source_chunk_ids", (r["id"],))} for r in rows),
        coverage_result=public_coverage(coverage), final_coverage_result=public_coverage(final_coverage or coverage), compression_result=compression, answer_decision=decision,
        execution_summary={"total_tasks": budget.used["tasks"] if budget else len(plan.tasks),
            "supplement_rounds": budget.used["supplement_rounds"] if budget else 0,
            "stop_reason": decision.stop_reason, "resources": budget.snapshot() if budget else {}}, trace_id=trace_id or identifier)


def retrieval_stop_reason(plan, report, budget, repair_trace=()):
    if report.get("complete"):
        return "EVIDENCE_SUFFICIENT"
    if budget and (budget.seconds_remaining() <= 0 or any(budget.remaining(k) == 0 for k in (
            "tasks", "supplement_rounds", "retrieval_calls", "read_calls", "rerank_candidates"))):
        return "BUDGET_EXHAUSTED"
    if repair_trace and repair_trace[-1].get("stop") == "duplicate_or_no_progress":
        return "DUPLICATE_TASK"
    if repair_trace and repair_trace[-1].get("stop") == "no_progress":
        return "NO_PROGRESS"
    if any(t.status == "CAPABILITY_UNAVAILABLE" for t in plan.tasks):
        return "NO_FEASIBLE_STRATEGY"
    if budget and any(e.get("status") in {"SOURCE_UNAVAILABLE", "UNAVAILABLE", "FAILED"} for e in budget.trace):
        return "SOURCE_UNAVAILABLE"
    return "NO_FEASIBLE_STRATEGY"
