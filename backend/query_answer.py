"""Request-local retrieval decisions, carried to the final generation boundary."""
import json
from contextlib import contextmanager
from contextvars import ContextVar

_reports: ContextVar[list | None] = ContextVar("query_reports", default=None)


@contextmanager
def query_reports():
    token = _reports.set([])
    try:
        yield
    finally:
        _reports.reset(token)


def record_report(result):
    value = _reports.get()
    if value is not None:
        entry = {k: result[k] for k in ("query_plan", "answer_gate", "evidence_coverage", "retrieval_coverage", "compression_result", "answer_decision", "execution") if k in result}
        if result.get("diagnostics", {}).get("execution"):
            entry["execution"] = result["diagnostics"]["execution"]
        value.append(entry)


def reports():
    return _reports.get() or []


def filter_temporal_sources(sources, observations):
    """Remove other versions from the actual model input, not only coverage scoring."""
    if not observations or not observations[-1].get("query_plan"):
        return sources
    data = observations[-1]["query_plan"]
    if data.get("tasks"):
        versions = {v for t in data["tasks"] if t["execution_path"] == "DOCUMENT_HYBRID"
            and t["temporal_scope"]["mode"] == "source_version" for v in t["temporal_scope"]["versions"]}
        if not versions:
            return sources
        return [h for h in sources if h.get("kind") in {"scope", "runtime"} or (
            h.get("version_selection", {}).get("mode") == "version" and h.get("version") in versions)]
    versions = data["temporal"]["versions"]
    if not versions:
        return sources
    return [h for h in sources if h.get("kind") == "scope" or (
        h.get("version_selection", {}).get("mode") == "version" and h.get("version") in versions)]


def structured_facts(sources):
    """Count SQL/API facts independently at the gate; never rerank or fuse them."""
    output = []
    for h in sources:
        if h.get("kind") != "runtime":
            continue
        try:
            snapshot = json.loads(h["text"])
        except (ValueError, TypeError):
            continue
        if not isinstance(snapshot, dict):
            continue
        tasks = snapshot.get("tasks", {})
        task_rows = tasks.get("items", []) if isinstance(tasks, dict) else []
        rows = [row for row in [*snapshot.get("projects", []), *task_rows] if isinstance(row, dict)]
        requested = snapshot.get("requested_fields", [])
        fields = []
        for field in requested:
            keys = {field, "project_status"} if field == "status" else {field, "assignee"} if field == "owner" else {field}
            if field == "tasks" and isinstance(tasks, dict) and isinstance(tasks.get("count"), int):
                fields.append(field)
            elif any(any(row.get(key) is not None or row.get("brief", {}).get(key) is not None for key in keys) for row in rows):
                fields.append(field)
            elif field == "project_count" and isinstance(snapshot.get("matched_projects"), int):
                fields.append(field)
            elif field == "identity" and snapshot.get("my_name"):
                fields.append(field)
        if fields:
            output.append({**h, "answerability": {"covered_atoms": fields}, "evidence_role": "direct"})
    return output


def display_requirement(key):
    from backend.evidence_coverage import CONCEPTS
    entity, _, attribute = key.rpartition(":")
    labels = {"causal_evidence": "原因", "exceptions": "例外条款", "exclusions": "排除条件",
        "status": "当前状态", "owner": "负责人", "tasks": "任务信息", "fact": "相关事实",
        "task_items": "完整任务明细", "project_items": "完整项目明细", "project_count": "项目数量或清单"}
    for concept in CONCEPTS:
        labels.setdefault(concept.key, next((a for a in concept.aliases if not a.isascii()), concept.key))
    label = labels.get(attribute, attribute)
    return f"{entity} 的{label}" if entity and entity != "*" else label


def generation_gate(question, sources, observations, *, execution=None):
    from backend.query_evidence import answer_gate, coverage
    from backend.query_plan import RetrievalPlan, build_plan
    if not observations or (sources and sources[0].get("kind") == "scope"):
        return {"decision": "answer", "notice": ""}
    plan = RetrievalPlan.model_validate(observations[-1]["query_plan"]) if observations[-1].get("query_plan") else build_plan(question)
    if plan.failure_message:
        return {"decision": "unavailable", "message": plan.failure_message, "notice": "", "missing": []}
    if plan.route == "structured" and not plan.tasks:
        return {"decision": "answer", "notice": ""}
    # Recompute against sources surviving context selection, never against earlier candidates.
    docs = [h for h in sources if h.get("kind") not in {"scope", "tool_result", "retrieval_status"}]
    if not plan.tasks:
        docs.extend(structured_facts(sources))
    docs = filter_temporal_sources(docs, observations)
    if execution:
        from backend.context_compression import validate_extraction
        from backend.rag_result_models import EvidenceSpan
        spans = {s["span_id"]: EvidenceSpan.model_validate(s) for observation in observations
            for s in observation.get("compression_result", {}).get("spans", ())}
        docs = [h for h in docs if not h.get("retained_span_ids") or validate_extraction(list(execution.raw_evidence.values()), [h], spans)]
    if (not docs and plan.intents == ("fact",) and not plan.entities and not plan.attributes
            and plan.temporal.mode == "latest" and not plan.clarification
            and (plan.understanding is None or plan.understanding.status.value != "degraded")
            and all(t.execution_path == "DOCUMENT_HYBRID" and t.status == "READY" for t in plan.tasks)):
        return {"decision": "answer", "notice": ""}
    completeness = "complete_scope" if observations[-1].get("evidence_coverage", {}).get("enumeration_scope") == "complete_scope" else "unknown"
    members = set(observations[-1].get("evidence_coverage", {}).get("enumeration_members", []))
    available_ids = {ref for h in docs for ref in h.get("source_chunk_ids", [h["id"]])}
    if completeness == "complete_scope" and (not members or not members <= available_ids):
        completeness = "incomplete_scope"
    report = coverage(plan, docs, completeness=completeness)
    from backend.semantic_coverage import reuse_support
    assessments = [a for observation in observations for a in observation.get("evidence_coverage", {}).get("support_assessments", ())]
    report = reuse_support(plan, report, assessments)
    for item in report.get("items", ()):
        item["supporting_span_ids"] = [key for h in docs if h["id"] in item.get("evidence_ids", ()) for key in h.get("retained_span_ids", ())]
    known_conflicts = {key for observation in observations for key in observation.get("evidence_coverage", {}).get("conflict_requirements", {})}
    from backend.query_evidence import mark_conflicts
    mark_conflicts(plan, report, known_conflicts)
    gate = answer_gate(plan, docs, report,
        conflict=not known_conflicts and any(r.get("answer_gate", {}).get("decision") == "conflict" for r in observations))
    ambiguity = next((event for r in observations for event in r.get("execution", {}).get("events", [])
        if event.get("status") == "NEEDS_CLARIFICATION"), None)
    if ambiguity and not report["covered"]:
        gate = {"decision": "clarify", "message": ambiguity["message"], "missing": report["missing"]}
    if gate["decision"] == "insufficient" and any(t.status == "CAPABILITY_UNAVAILABLE" for t in plan.tasks):
        gate["message"] = next(t.message for t in plan.tasks if t.status == "CAPABILITY_UNAVAILABLE")
    gate["notice"] = ""
    gate["requirement_statuses"] = report.get("items", [])
    gate["evidence_records"] = report.get("evidence_records", [])
    gate["comparison_checks"] = report.get("comparison_checks", [])
    if gate["decision"] == "partial":
        missing = "、".join(display_requirement(key) for key in gate["missing"])
        gate["notice"] = "以下仅回答有证据的部分。" + (f"缺少证据：{missing}。" if missing else "枚举完整性尚未确认。") + "\n\n"
        if gate.get("unconfirmed_query_needs"):
            gate["notice"] = "查询理解已降级，以下仅提供已核验证据，尚不能确认覆盖了全部查询需求。\n\n"
        if gate.get("blocked_conclusions"):
            gate["notice"] += gate["message"] + "\n\n"
    elif plan.completeness_required and gate["decision"] == "answer":
        gate["notice"] = "以下枚举覆盖已核验的原文列表范围；其他文档范围的完整性尚未确认。\n\n"
    if gate["decision"] == "answer" and any(not c["allow_numeric_order"] for c in gate["comparison_checks"]):
        gate["notice"] += "比较仅并列原文；单位或统计口径未确认，不能据此判断数值高低。\n\n"
    from backend.answer_gate_service import assess_answer
    decision = assess_answer(plan, docs, report, None, observations[-1].get("answer_decision", {}).get("stop_reason", "NO_FEASIBLE_STRATEGY"), gate)
    gate["answer_decision"] = decision.model_dump(mode="json")
    if not report.get("complete") and execution and execution.stop_reasons:
        gate["stop_reason"] = "BUDGET_EXHAUSTED"
        gate["answer_decision"]["stop_reason"] = "BUDGET_EXHAUSTED"
    gate["final_coverage_result"] = report
    gate["valid_evidence_ids"] = [h["id"] for h in docs]
    return gate


def gate_response(gate):
    if gate["decision"] in {"clarify", "insufficient", "conflict", "unavailable"}:
        result = {"answer": gate["message"], "citations": [], "mode": gate["decision"]}
        if gate["decision"] != "clarify":
            from backend.agent_errors import failure, reject
            code = gate.get("stop_reason") or {"insufficient": "EVIDENCE_MISSING", "conflict": "EVIDENCE_CONFLICT",
                "unavailable": "SERVICE_UNAVAILABLE"}[gate["decision"]]
            info = failure(reject(code))
            result.update(failure=info, stop_reason=code)
            result["answer"] = (info["reason"] if code == "BUDGET_EXHAUSTED" else gate["message"]) + "\n\n下一步：" + info["next_step"]
        return result
    return None


def select_source_context(sources, execution):
    """Generation-token budget over intact source dependency packages."""
    from backend.config import get_settings
    from backend.context_budget import count_tokens
    from backend.retrieval_execution import BudgetExhausted
    from backend.retrieval_trace import record_stage
    if get_settings().model_mode != "real":
        record_stage("generation_context_selection", sources, sources, status="skipped",
            parameters={"reason": "non_real_model_mode"})
        return sources
    available = {s["id"]: s for s in sources}
    while True:
        valid = {key: s for key, s in available.items() if set(s.get("required_source_ids", [])) <= set(available)}
        if len(valid) == len(available):
            break
        available = valid
    selected = {}
    for source in sources:
        if source["id"] not in available or source["id"] in selected:
            continue
        group = {source["id"]: source}
        while True:
            required = {key for item in group.values() for key in item.get("required_source_ids", [])}
            additions = {key: available[key] for key in required - set(group) if key in available}
            if not additions:
                break
            group.update(additions)
        new = {key: item for key, item in group.items() if key not in selected}
        from backend.chat import numbered_evidence
        # Count the actual generation payload; validation-only evidence records
        # are kept for provenance but are not submitted to the answer model.
        size = count_tokens(numbered_evidence(list(new.values())))
        if size.tokens <= execution.remaining("context_tokens"):
            try:
                execution.reserve("context_tokens", size.tokens)
            except BudgetExhausted:
                break
            selected.update(new)
        else:
            execution.stop_reasons.add("context_tokens_exhausted")
    execution.trace.append({"stage": "final_context", "selected": len(selected), "omitted": len(sources)-len(selected),
        "token_method": count_tokens("").method})
    record_stage("generation_context_selection", sources, list(selected.values()),
        parameters={"token_method": count_tokens("").method, "remaining_tokens": execution.remaining("context_tokens")},
        reasons={s["id"]: "MISSING_DEPENDENCY" if s["id"] not in available else "FINAL_CONTEXT_BUDGET"
            for s in sources if s["id"] not in selected})
    return list(selected.values())
