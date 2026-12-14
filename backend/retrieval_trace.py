"""Bounded, request-local evidence ledger. Observing never changes retrieval decisions."""
from __future__ import annotations

import hashlib
import json
import math
import time
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError

TRACE_SCHEMA = 1
_active: ContextVar[TraceRecorder | None] = ContextVar("retrieval_trace", default=None)
_attempt: ContextVar[dict | None] = ContextVar("retrieval_trace_attempt", default=None)
_generation: ContextVar[list | None] = ContextVar("retrieval_generation_sources", default=None)
_generation_purpose: ContextVar[str] = ContextVar("retrieval_generation_purpose", default="answer")


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


@lru_cache(maxsize=1)
def code_fingerprint():
    root = Path(__file__).parent
    return {name: hashlib.sha256((root / name).read_bytes()).hexdigest() for name in (
        "retrieval_trace.py", "knowledge_retrieval.py", "query_answer.py", "query_plan.py",
        "retrieval_diversity.py", "context_compression.py", "answer_gate_service.py", "retrieval_models.py",
        "retrieval_runtime.py", "retrieval_sources.py", "source_search.py", "chat.py", "chat_pipeline.py",
        "intelligence.py", "llm_stream.py", "retrieval_trace_store.py", "retrieval_trace_routes.py",
        "agent_errors.py", "agent_audit.py", "answer_verification.py", "chat_routing.py", "chat_repositories.py", "chat_actions.py")}


def clean(value):
    if isinstance(value, BaseModel):
        return clean(value.model_dump(mode="json"))
    if isinstance(value, dict):
        return {str(k): clean(v) for k, v in value.items()}
    if isinstance(value, (tuple, list, set)):
        return [clean(v) for v in value]
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


class StageExecution(BaseModel):
    model_config = ConfigDict(extra="forbid")
    stage_id: str
    sequence: int
    stage: str
    status: str = "completed"
    unit: str = "candidate"
    started_ms: float
    duration_ms: float | None = None
    attempt: dict | None = None
    input_refs: list[str] = Field(default_factory=list)
    output_refs: list[str] = Field(default_factory=list)
    counts: dict = Field(default_factory=dict)
    parameters: dict = Field(default_factory=dict)
    decisions: list[dict] = Field(default_factory=list)
    replay: str = "recorded"
    upstream_stage_ids: list[str] = Field(default_factory=list)


class CandidateEvent(BaseModel):
    model_config = ConfigDict(extra="allow")
    candidate_id: str
    chunk_id: str
    action: str
    reason: str | None = None
    input_position: int | None = None
    output_position: int | None = None


class ContextManifest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    stage_id: str
    kind: str
    evidence_refs: list[str]
    gate: dict
    submitted: bool
    generation_id: str | None = None


class TraceRun(BaseModel):
    model_config = ConfigDict(extra="allow")
    trace_schema_version: int
    trace_id: str
    question: str
    created_at: str
    status: str
    complete: bool
    incomplete_reasons: list[str]
    scope: dict
    metadata: dict
    stages: list[StageExecution]
    snapshots: dict[str, dict]
    texts: dict[str, str]
    candidates: dict[str, dict]
    manifests: list[ContextManifest]
    storage: str
    tool_calls: list[dict] = Field(default_factory=list)


def candidate_key(row):
    return digest([row.get("document_id", row.get("source_id", "")),
                   row.get("build_id") or row.get("location", {}).get("build_id", ""), row["id"]])[:32]


class TraceRecorder:
    def __init__(self, question, *, scope=None, max_events=20000, max_bytes=8_000_000):
        self.started = time.perf_counter()
        self.max_events, self.max_bytes = max_events, max_bytes
        self.bytes_used = 0
        self.data = {"trace_schema_version": TRACE_SCHEMA, "trace_id": str(uuid4()),
            "created_at": datetime.now(UTC).isoformat(), "status": "running",
            "complete": True, "incomplete_reasons": [], "question": question,
            "scope": clean(scope or {}), "metadata": {}, "stages": [], "snapshots": {},
            "texts": {}, "candidates": {}, "manifests": [], "tool_calls": [], "storage": "memory"}

    @property
    def trace_id(self):
        return self.data["trace_id"]

    def incomplete(self, reason):
        self.data["complete"] = False
        if reason not in self.data["incomplete_reasons"]:
            self.data["incomplete_reasons"].append(reason)

    def _fits(self, value):
        size = len(canonical(value).encode())
        if self.bytes_used + size > self.max_bytes:
            self.incomplete("capture_byte_limit")
            return False
        self.bytes_used += size
        return True

    def metadata(self, **values):
        values = clean(values)
        if self._fits(values):
            self.data["metadata"].update(values)

    def snapshot(self, row):
        row = clean(row)
        # All source text is content-addressed; repeated stage snapshots share it.
        for key in ("text", "complete_node_text", "identity_context", "context_anchor"):
            text = row.pop(key, None)
            if text is not None:
                ref = digest(text)
                if ref not in self.data["texts"]:
                    if not self._fits(text):
                        return None
                    self.data["texts"][ref] = text
                row[key + "_ref"] = ref
        ref = digest(row)
        if ref not in self.data["snapshots"]:
            if not self._fits(row):
                return None
            self.data["snapshots"][ref] = row
        return ref

    def stage(self, name, inputs=(), outputs=(), *, parameters=None, reasons=None,
              status="completed", unit="candidate", started=None, ended=None, replay="recorded", aggregate_counts=None):
        if self.data["status"] != "running":
            raise ValueError("trace_already_sealed")
        if len(self.data["stages"]) >= self.max_events:
            self.incomplete("capture_event_limit")
            return None
        inputs, outputs = list(inputs), list(outputs)
        reasons = reasons or {}
        in_by_key = {candidate_key(r): r for r in inputs}
        out_by_key = {candidate_key(r): r for r in outputs}
        removed = in_by_key.keys() - out_by_key.keys()
        added = out_by_key.keys() - in_by_key.keys()
        decisions = []
        input_positions = {candidate_key(row): n for n, row in enumerate(inputs, 1)}
        output_positions = {candidate_key(row): n for n, row in enumerate(outputs, 1)}
        for key, row in {**in_by_key, **out_by_key}.items():
            detail = clean(reasons.get(row["id"], {}))
            if isinstance(detail, str):
                detail = {"reason": detail}
            action = detail.pop("action", "removed" if key in removed else "added" if key in added else "retained")
            decisions.append(CandidateEvent(candidate_id=key, chunk_id=row["id"], action=action,
                input_position=input_positions.get(key), output_position=output_positions.get(key), **detail).model_dump(mode="json"))
        seq = len(self.data["stages"]) + 1
        refs_in = [self.snapshot(r) for r in inputs]
        refs_out = [self.snapshot(r) for r in outputs]
        now = time.perf_counter()
        event = StageExecution(stage_id=f"{self.trace_id}:{seq}", sequence=seq, stage=name,
            status=status, unit=unit, started_ms=round(((started or now)-self.started)*1000, 3),
            duration_ms=round(((ended or now)-started)*1000, 3) if started is not None else None,
            attempt=deepcopy(_attempt.get()), input_refs=[r for r in refs_in if r],
            output_refs=[r for r in refs_out if r],
            counts=({**aggregate_counts, "aggregate_only": True} if aggregate_counts is not None else {
                "input": len(in_by_key), "output": len(out_by_key), "added": len(added),
                "removed": len(removed), "merged": sum(d["action"] == "merged" for d in decisions),
                "input_occurrences": len(inputs), "output_occurrences": len(outputs)}),
            parameters=clean(parameters or {}), decisions=decisions, replay=replay,
            upstream_stage_ids=list(dict.fromkeys(self.data["candidates"][key]["last_processed_stage"]
                for key in in_by_key if key in self.data["candidates"]))).model_dump(mode="json")
        if not self._fits(event):
            return None
        self.data["stages"].append(event)
        for decision in decisions:
            key = decision["candidate_id"]
            row = out_by_key.get(key, in_by_key.get(key))
            summary = self.data["candidates"].setdefault(key, {
                "candidate_id": key, "chunk_id": row["id"], "title": row.get("title", ""),
                "document_id": row.get("document_id"), "origin_id": row.get("origin_id"),
                "build_id": row.get("build_id") or row.get("location", {}).get("build_id"), "version": row.get("version"),
                "first_seen_stage": event["stage_id"], "events": [], "terminal_state": "in_flight",
                "selected_for_retrieval_context": False, "included_in_generation_request": None,
                "rerank_score": None})
            summary["events"].append(event["stage_id"])
            summary["last_processed_stage"] = event["stage_id"]
            already_excluded = summary["terminal_state"] == "excluded"
            summary["terminal_state"] = "excluded" if decision["action"] in {"removed", "merged"} else "in_flight"
            if not already_excluded or summary["terminal_state"] != "excluded":
                summary["terminal_reason"] = decision.get("reason")
                summary["decision_stage"] = event["stage_id"]
            if "merged_into" in decision:
                summary["merged_into"] = decision["merged_into"]
            if name.endswith("_recall"):
                route = "vector" if "vector" in name else "bm25" if "bm25" in name else name
                summary["sources"] = sorted(set(summary.get("sources", [])) | {route})
            for field in ("rerank_score", "rerank_model", "rerank_revision", "rerank_mode", "repair_relation", "supplement_from"):
                if field in row:
                    summary[field] = row[field]
        return event

    def manifest(self, kind, rows, *, gate=None, submitted=False, generation_id=None, parameters=None, replay="recorded"):
        rows = list(rows)
        event = self.stage(kind, outputs=rows, unit="evidence", replay=replay, parameters={
            "gate": gate or {}, "submitted": submitted, "generation_id": generation_id, **(parameters or {})})
        if not event:
            return
        self.data["manifests"].append(ContextManifest(stage_id=event["stage_id"], kind=kind,
            evidence_refs=event["output_refs"], gate=clean(gate or {}),
            submitted=submitted, generation_id=generation_id).model_dump(mode="json"))
        def selected(summary):
            for row in rows:
                aliases = [row["id"], row.get("source_id"), *row.get("source_chunk_ids", ()), *row.get("duplicate_source_ids", ())]
                if summary["chunk_id"] not in aliases:
                    continue
                build = row.get("build_id") or row.get("location", {}).get("build_id")
                if build and summary.get("build_id") and build != summary["build_id"]:
                    continue
                if row.get("version") is not None and summary.get("version") is not None and str(row["version"]) != str(summary["version"]):
                    continue
                if row.get("document_id") and summary.get("document_id") and row["document_id"] not in {
                        summary["document_id"], summary.get("origin_id")} and not (
                            row.get("origin_id") and row["origin_id"] == summary.get("origin_id")):
                    continue
                return True
            return False
        for summary in self.data["candidates"].values():
            if kind == "retrieval_context":
                # A later retrieval call must not clear selections from earlier tools.
                summary["selected_for_retrieval_context"] |= selected(summary)
            else:
                summary["included_in_generation_request"] = submitted and selected(summary)

    def finish(self, status="completed", reason=None):
        if self.data["status"] != "running":
            return
        if reason:
            self.incomplete(reason)
        self.data["status"] = status
        self.data["duration_ms"] = round((time.perf_counter()-self.started)*1000, 3)
        for summary in self.data["candidates"].values():
            if summary["included_in_generation_request"]:
                summary["terminal_state"] = "generation_context"
            elif summary["selected_for_retrieval_context"]:
                summary["terminal_state"] = "retrieval_context"
            elif summary["terminal_state"] == "in_flight":
                summary["terminal_state"] = "unresolved"
                self.incomplete("candidate_disposition_missing")
        self.data["captured_bytes"] = self.bytes_used

    def summary(self):
        return {k: deepcopy(self.data[k]) for k in ("trace_schema_version", "trace_id", "status",
            "complete", "incomplete_reasons", "storage", "stages", "candidates", "manifests", "metadata", "tool_calls")}


def current_trace():
    return _active.get()


@contextmanager
def generation_scope(sources, *, purpose="answer"):
    token = _generation.set(sources)
    purpose_token = _generation_purpose.set(purpose)
    try:
        yield
    finally:
        _generation.reset(token)
        _generation_purpose.reset(purpose_token)


def record_provider_request(payload, request_id, *, sources=None):
    recorder = current_trace()
    sources = _generation.get() if sources is None else sources
    if recorder is None or sources is None:
        return
    try:
        payload_ref = recorder.snapshot({"id": request_id, "text": canonical(clean(payload))})
        recorder.manifest("verification_context" if _generation_purpose.get() == "verification" else "generation_context", sources, submitted=True, generation_id=request_id,
            replay="provider_payload", parameters={"provider_payload_ref": payload_ref,
                "provider_payload_hash": digest(clean(payload)), "model": payload.get("model"),
                "citation_aliases": [{"number": i, "alias": f"evidence-{i}", "evidence_id": row["id"]}
                    for i, row in enumerate(sources, 1)]})
    except Exception:
        recorder.incomplete("generation_capture_error")


def record_provider_response(request_id, receipt, status_code):
    if _generation.get() is not None:
        from backend.agent_audit import redact
        recorder = current_trace()
        # Capture candidate answers, never provider-private reasoning fields.
        choices = receipt.get("choices") if isinstance(receipt.get("choices"), list) else []
        output = receipt.get("output") if isinstance(receipt.get("output"), list) else []
        visible = {"choices": [{"index": c.get("index"), "finish_reason": c.get("finish_reason"),
            "message": {"content": c["message"].get("content") if isinstance(c.get("message"), dict) else None}}
                for c in choices if isinstance(c, dict)],
            "output": [{"type": item.get("type"), "content": [{"type": p.get("type"), "text": p.get("text")}
                for p in (item.get("content") or []) if isinstance(p, dict) and p.get("type") == "output_text"]}
                for item in output if isinstance(item, dict) and item.get("type") == "message"], "status": receipt.get("status")}
        output_ref = recorder.snapshot({"id": request_id, "text": canonical(redact(clean(visible)))}) if recorder else None
        record_stage("generation_response", parameters={"generation_id": request_id,
            "provider_response_id": receipt.get("id"), "provider_model": receipt.get("model"),
            "usage": receipt.get("usage"), "http_status": status_code, "output_ref": output_ref},
            status="completed" if status_code < 400 else "failed")


@contextmanager
def trace_scope(recorder):
    token = _active.set(recorder)
    try:
        yield recorder
    finally:
        _active.reset(token)


@contextmanager
def trace_attempt(**values):
    token = _attempt.set({"attempt_id": str(uuid4()), **clean(values)})
    try:
        yield
    finally:
        _attempt.reset(token)


def record_stage(name, inputs=(), outputs=(), **kwargs):
    recorder = current_trace()
    if recorder:
        try:
            return recorder.stage(name, inputs, outputs, **kwargs)
        except Exception:
            recorder.incomplete("capture_error")
    return None


def restore_row(data, ref):
    row = deepcopy(data["snapshots"][ref])
    for key in ("text", "complete_node_text", "identity_context", "context_anchor"):
        if key + "_ref" in row:
            row[key] = data["texts"][row.pop(key + "_ref")]
    return row


def validate_trace(data):
    errors = []
    try:
        TraceRun.model_validate(data)
    except ValidationError:
        return ["invalid_trace_contract"]
    if data.get("seal_hash") and digest({k: v for k, v in data.items() if k != "seal_hash"}) != data["seal_hash"]:
        errors.append("seal_hash_mismatch")
    if data.get("trace_schema_version") != TRACE_SCHEMA:
        errors.append("unsupported_schema")
    for ref, value in data.get("texts", {}).items():
        if digest(value) != ref:
            errors.append("text_hash_mismatch:" + ref)
    for ref, value in data.get("snapshots", {}).items():
        if digest(value) != ref:
            errors.append("snapshot_hash_mismatch:" + ref)
        for key in ("text_ref", "complete_node_text_ref", "identity_context_ref", "context_anchor_ref"):
            if key in value and value[key] not in data.get("texts", {}):
                errors.append("missing_text:" + value[key])
    prior_stages = set()
    for n, stage in enumerate(data.get("stages", []), 1):
        if stage["sequence"] != n:
            errors.append("sequence_gap")
        if stage["stage_id"] != f"{data['trace_id']}:{n}" or not set(stage.get("upstream_stage_ids", [])) <= prior_stages:
            errors.append("invalid_stage_link")
        prior_stages.add(stage["stage_id"])
        counts = stage["counts"]
        if any(type(counts.get(key)) is not int or counts[key] < 0 for key in ("input", "output", "added", "removed")):
            errors.append("invalid_count:" + stage["stage_id"])
        if counts["input"] + counts["added"] != counts["output"] + counts["removed"]:
            errors.append("count_mismatch:" + stage["stage_id"])
        for side in ("input", "output"):
            refs = stage[side + "_refs"]
            if any(ref not in data.get("snapshots", {}) for ref in refs):
                errors.append("missing_snapshot:" + stage["stage_id"])
            elif not counts.get("aggregate_only") and len({candidate_key(restore_row(data, ref)) for ref in refs}) != counts[side]:
                errors.append("snapshot_count_mismatch:" + stage["stage_id"])
    return errors


def replay_trace(data):
    """No network/model calls. Recompute supported operations; identify recorded-only ones."""
    errors = validate_trace(data)
    checks = []
    if errors:
        return {"valid": False, "complete": False, "errors": errors, "checks": checks}
    for stage in data["stages"]:
        inputs = [restore_row(data, r) for r in stage["input_refs"]]
        outputs = [restore_row(data, r) for r in stage["output_refs"]]
        params = stage["parameters"]
        mode, passed = stage["replay"], None
        try:
            if mode == "rrf":
                scores = {}
                for route in params["routes"].values():
                    for rank, entry in enumerate(route, 1):
                        scores[entry[0]] = scores.get(entry[0], 0) + 1 / (params["k"] + rank)
                expected = sorted(scores, key=lambda key: (-scores[key], key))[:params["limit"]]
                expected = [key for key in expected if key in params["authorized_ids"]]
                passed = expected == [r.get("fusion_id", r["id"]) for r in outputs] and all(
                    math.isclose(scores[r.get("fusion_id", r["id"])], r["score"], rel_tol=1e-12) for r in outputs)
            elif mode == "deduplication":
                from backend.retrieval_diversity import deduplicate_candidates
                passed = clean(deduplicate_candidates(inputs)) == clean(outputs)
            elif mode == "mmr":
                from backend.query_plan import RetrievalPlan
                from backend.retrieval_diversity import task_mmr
                chosen, _ = task_mmr(RetrievalPlan.model_validate(params["plan"]), inputs, weight=params["weight"])
                chosen_ids = {r["id"] for r in chosen} | set(params.get("witness_ids", []))
                passed = [r["id"] for r in inputs if r["id"] in chosen_ids] == [r["id"] for r in outputs]
            elif mode == "relevance":
                from backend.knowledge_retrieval import classify_relevance
                accepted = [r["id"] for r in inputs if classify_relevance(r["features"], params["config"])[0]
                    or r.get("rule_relevance")]
                passed = accepted == [r["id"] for r in outputs]
            elif mode == "span_validation":
                from backend.context_compression import validate_extraction
                from backend.rag_result_models import EvidenceSpan
                spans = {s["span_id"]: EvidenceSpan.model_validate(s) for s in params["spans"]}
                passed = validate_extraction(inputs, outputs, spans)
            elif mode == "provider_payload":
                payload = json.loads(restore_row(data, params["provider_payload_ref"])["text"])
                passed = digest(payload) == params["provider_payload_hash"]
            elif mode != "recorded":
                passed = False
        except (KeyError, ValueError, TypeError, RuntimeError):
            passed = False
        checks.append({"stage_id": stage["stage_id"], "stage": stage["stage"],
            "mode": "recorded_only" if mode == "recorded" else "validated" if mode in {"span_validation", "provider_payload"} else "recomputed",
            "passed": passed})
    failed = [c["stage_id"] for c in checks if c["passed"] is False]
    return {"valid": not failed, "complete": data["complete"], "errors": failed, "checks": checks,
        "fully_recomputed": all(c["mode"] == "recomputed" for c in checks),
        "code_version_match": data.get("metadata", {}).get("code_fingerprint") == code_fingerprint(),
        "external_calls": 0, "scope": "recorded_outputs_and_supported_deterministic_stages",
        "limitations": ["External indexes and models are not called; their recorded outputs are historical facts.",
            "Supported rules run with the current code and are compared with the recorded results."]}


def compare_traces(left, right):
    def outcomes(data):
        groups = {}
        for row in data["candidates"].values():
            key = (row.get("origin_id") or row.get("document_id") or "", row["chunk_id"])
            groups.setdefault(key, []).append(row)
        return groups
    def history(data, candidates):
        by_id = {r["candidate_id"]: r for r in candidates}
        return [{"stage": s["stage"], "action": d["action"], "reason": d.get("reason"),
            "build_id": by_id[d["candidate_id"]].get("build_id"), "version": by_id[d["candidate_id"]].get("version"),
            "output_position": d.get("output_position"), "round": (s.get("attempt") or {}).get("round")}
            for s in data["stages"] for d in s["decisions"] if d["candidate_id"] in by_id]
    a, b = outcomes(left), outcomes(right)
    changes = []
    for key in sorted(a.keys() | b.keys()):
        before, after = history(left, a.get(key, [])), history(right, b.get(key, []))
        if before != after:
            position = next((i for i in range(max(len(before), len(after)))
                if (before[i] if i < len(before) else None) != (after[i] if i < len(after) else None)), 0)
            changes.append({"document_id": key[0], "chunk_id": key[1], "first_difference_position": position + 1,
                "before": before[position] if position < len(before) else None,
                "after": after[position] if position < len(after) else None,
                "before_states": [r["terminal_state"] for r in a.get(key, [])], "after_states": [r["terminal_state"] for r in b.get(key, [])]})
    def selected(rows):
        return {key for key, group in rows.items() if any(row["selected_for_retrieval_context"] for row in group)}
    config_keys = ("pipeline_schema", "code_fingerprint", "models", "index_identity", "relevance_config", "index_policy_version")
    return {"left": left["trace_id"], "right": right["trace_id"], "same_question": left["question"] == right["question"],
        "same_scope": left["scope"] == right["scope"],
        "configuration_changes": [k for k in config_keys if left["metadata"].get(k) != right["metadata"].get(k)],
        "context_added": [{"document_id": key[0], "chunk_id": key[1]} for key in sorted(selected(b)-selected(a))],
        "context_removed": [{"document_id": key[0], "chunk_id": key[1]} for key in sorted(selected(a)-selected(b))],
        "candidate_changes": changes, "complete": left["complete"] and right["complete"]}
