"""Evidence-ledger contracts, fault injection and authenticated history."""
import asyncio
from copy import deepcopy
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from backend.config import get_settings
from backend.db import SessionLocal
from backend.models import KnowledgeDocument, Tenant, User
from backend.retrieval_trace import (
    TraceRecorder,
    current_trace,
    record_stage,
    replay_trace,
    restore_row,
    trace_attempt,
    trace_scope,
    validate_trace,
)
from backend.retrieval_trace_store import (
    authorize_trace,
    read_artifact,
    traced_request,
    write_artifact,
)


def row(key="a", **extra):
    return {"id": key, "document_id": "d", "build_id": "b", "version": 1,
        "title": "Policy", "text": "条件：审批后生效。", "location": {}, "source_chunk_ids": [key], **extra}


def test_history_is_immutable_and_repeated_attempts_keep_independent_ranks():
    trace = TraceRecorder("问题")
    a = row()
    with trace_scope(trace):
        for task, rank in (("T1", 3), ("T2", 1)):
            with trace_attempt(task_id=task, round=0):
                record_stage("vector_recall", outputs=[{**a, "vector_rank": rank}])
        record_stage("mmr", [a], [], reasons={"a": "MMR_NOT_SELECTED"})
        with trace_attempt(task_id="repair", round=1):
            record_stage("bm25_recall", outputs=[{**a, "bm25_rank": 1}])
        trace.manifest("retrieval_context", [a])
    a["text"] = "changed later"
    trace.finish()
    assert trace.data["complete"]
    stages = trace.data["stages"]
    assert [restore_row(trace.data, s["output_refs"][0])["vector_rank"] for s in stages[:2]] == [3, 1]
    assert stages[0]["attempt"]["attempt_id"] != stages[1]["attempt"]["attempt_id"]
    assert restore_row(trace.data, stages[0]["output_refs"][0])["text"] != a["text"]
    assert len(trace.data["texts"]) == 1
    assert list(trace.data["candidates"].values())[0]["terminal_state"] == "retrieval_context"
    assert not validate_trace(trace.data)


def test_dedup_is_lineage_and_final_generation_selection_is_separate():
    trace = TraceRecorder("问题")
    a, b = row(), row("b")
    merged = {**a, "source_chunk_ids": ["a", "b"], "duplicate_source_ids": ["b"]}
    trace.stage("deduplication", [a, b], [merged], reasons={"b": {
        "action": "merged", "reason": "DEDUP_MERGED", "merged_into": "a"}})
    trace.manifest("retrieval_context", [merged])
    trace.manifest("generation_context", [], gate={"decision": "insufficient"}, submitted=False)
    trace.finish()
    candidates = {r["chunk_id"]: r for r in trace.data["candidates"].values()}
    assert candidates["b"]["merged_into"] == "a"
    assert all(r["selected_for_retrieval_context"] for r in candidates.values())
    assert all(r["included_in_generation_request"] is False for r in candidates.values())
    assert trace.data["complete"]


@pytest.mark.parametrize("limit", ["events", "bytes"])
def test_capture_limits_and_missing_decisions_never_claim_completeness(limit):
    trace = TraceRecorder("q", max_events=1 if limit == "events" else 100,
        max_bytes=100 if limit == "bytes" else 100000)
    trace.stage("recall", outputs=[row()])
    trace.stage("rerank", [row()], [row(rerank_score=.8)])
    trace.finish()
    assert not trace.data["complete"]
    assert "capture_" in " ".join(trace.data["incomplete_reasons"])


@pytest.mark.parametrize("damage", ["text", "snapshot", "count", "missing"])
def test_integrity_checker_detects_corruption(damage):
    trace = TraceRecorder("q")
    trace.manifest("retrieval_context", [row()])
    trace.finish()
    data = deepcopy(trace.data)
    if damage == "text":
        data["texts"][next(iter(data["texts"]))] = "forged"
    elif damage == "snapshot":
        data["snapshots"][next(iter(data["snapshots"]))]["version"] = 9
    elif damage == "count":
        data["stages"][0]["counts"]["output"] += 1
    else:
        data["snapshots"].clear()
    assert validate_trace(data)
    assert not replay_trace(data)["valid"]


def test_rrf_replay_recomputes_scores_and_detects_changed_parameters():
    a, b = row(), row("b")
    trace = TraceRecorder("q")
    trace.stage("fusion", [a, b], [{**a, "score": 1/61 + 1/62}, {**b, "score": 1/62 + 1/61}],
        replay="rrf", parameters={"k": 60, "limit": 2, "routes": {
            "vector": [["a", .5], ["b", .4]], "bm25": [["b", 7], ["a", 2]]}, "authorized_ids": ["a", "b"]})
    trace.manifest("retrieval_context", [a, b])
    trace.finish()
    assert replay_trace(trace.data)["valid"]
    trace.data["stages"][0]["parameters"]["k"] = 30
    assert not replay_trace(trace.data)["valid"]


def test_same_chunk_id_from_another_build_is_not_marked_selected():
    old, new = row(build_id="old"), row(build_id="new")
    trace = TraceRecorder("q")
    trace.stage("version_filter", [old, new], [new], reasons={"a": "VERSION_REVALIDATION_FAILED"})
    trace.manifest("retrieval_context", [new])
    trace.finish()
    by_build = {r["build_id"]: r for r in trace.data["candidates"].values()}
    assert not by_build["old"]["selected_for_retrieval_context"]
    assert by_build["new"]["selected_for_retrieval_context"]


async def test_dedup_and_mmr_replay_recompute_real_rules():
    from backend.query_plan import understand_query
    from backend.retrieval_diversity import deduplicate_candidates, task_mmr
    a, duplicate, other = row(), row("duplicate"), row("other", text="条件：需要额外签字。")
    plan = await understand_query("条件是什么？")
    inputs = [{**r, "rerank_score": .9} for r in (a, duplicate, other)]
    before = deepcopy(inputs)
    deduped = deduplicate_candidates(inputs)
    trace = TraceRecorder("q")
    trace.stage("deduplication", before, deduped, replay="deduplication",
        reasons={"duplicate": {"action": "merged", "reason": "DEDUP_MERGED", "merged_into": "a"}})
    selected, _ = task_mmr(plan, deduped)
    trace.stage("mmr", deduped, selected, replay="mmr", parameters={"plan": plan.model_dump(mode="json"), "weight": .7})
    trace.manifest("retrieval_context", selected)
    trace.finish()
    assert replay_trace(trace.data)["valid"], replay_trace(trace.data)


async def test_provider_boundary_records_actual_aliases_payload_and_receipt(monkeypatch):
    import json

    import httpx

    from backend import intelligence
    from backend.chat import ChatAnswer, numbered_evidence
    from backend.retrieval_trace import generation_scope
    settings = get_settings()
    for key, value in {"model_mode": "real", "llm_mode": "online", "model_base_url": "http://model.test/v1",
            "model_name": "test-model", "model_api_key": "test-key", "model_api_style": "responses"}.items():
        monkeypatch.setattr(settings, key, value)
    received = []
    def handler(request):
        received.append(json.loads(request.content))
        return httpx.Response(200, json={"id": "response-1", "model": "test-model", "status": "completed",
            "usage": {"input_tokens": 10, "output_tokens": 8}, "output": [{"content": [{"type": "output_text",
                "text": json.dumps({"answer": "审批后生效。[1]", "citation_ids": ["evidence-1"]})}]}]})
    trace = TraceRecorder("q")
    sources = [row()]
    with trace_scope(trace), generation_scope(sources):
        await intelligence.structured("根据证据回答", {"question": "q", "evidence": numbered_evidence(sources)},
            ChatAnswer, transport=httpx.MockTransport(handler))
    trace.finish()
    manifest = trace.data["manifests"][0]
    assert manifest["submitted"] and manifest["generation_id"]
    stage = next(s for s in trace.data["stages"] if s["stage_id"] == manifest["stage_id"])
    recorded = json.loads(restore_row(trace.data, stage["parameters"]["provider_payload_ref"])["text"])
    assert recorded == received[0]
    assert stage["parameters"]["citation_aliases"] == [{"number": 1, "alias": "evidence-1", "evidence_id": "a"}]
    assert trace.data["stages"][-1]["parameters"]["provider_response_id"] == "response-1"
    assert replay_trace(trace.data)["valid"]


async def test_contextvars_do_not_mix_concurrent_requests():
    async def request(key):
        trace = TraceRecorder(key)
        with trace_scope(trace), trace_attempt(task_id=key):
            await asyncio.sleep(0)
            record_stage("recall", outputs=[row(key)])
            await asyncio.sleep(0)
            trace.manifest("retrieval_context", [row(key)])
        trace.finish()
        return trace
    traces = await asyncio.gather(request("a"), request("b"))
    assert current_trace() is None
    assert [{c["chunk_id"] for c in t.data["candidates"].values()} for t in traces] == [{"a"}, {"b"}]


async def test_span_replay_validates_original_offsets_and_compression_ratio():
    from backend.context_compression import compress_context
    a = row(evidence_role="direct")
    selected, result = await compress_context([a], {"items": []}, (), 6000)
    trace = TraceRecorder("q")
    trace.stage("compression", [a], selected, replay="span_validation", parameters=result.model_dump(mode="json"))
    trace.manifest("retrieval_context", selected)
    trace.finish()
    assert replay_trace(trace.data)["valid"]
    assert result.token_usage["body_retained_ratio"] == 1
    assert "serialized" in result.token_usage["compression_ratio_definition"]


async def test_final_context_budget_reports_missing_dependency_and_not_selected(monkeypatch):
    from backend.query_answer import select_source_context
    from backend.retrieval_contracts import ExecutionLimits
    from backend.retrieval_execution import ExecutionBudget
    monkeypatch.setattr(get_settings(), "model_mode", "real")
    trace = TraceRecorder("q")
    a, b = row(required_source_ids=["missing"]), row("b", text="x"*5000)
    with trace_scope(trace):
        result = select_source_context([a, b], ExecutionBudget(ExecutionLimits(max_context_tokens=512)))
        trace.manifest("generation_context", result, submitted=True)
    trace.finish()
    reasons = {d["chunk_id"]: d["reason"] for d in trace.data["stages"][0]["decisions"]}
    assert reasons == {"a": "MISSING_DEPENDENCY", "b": "FINAL_CONTEXT_BUDGET"}
    assert not result


async def test_store_survives_failure_is_owner_scoped_and_sealed(tmp_path):
    user = SimpleNamespace(tenant_id="t", user_id="u")
    with pytest.raises(RuntimeError):
        async with traced_request(user, "q") as trace:
            record_stage("recall", outputs=[row()])
            raise RuntimeError("backend unavailable")
    loaded = read_artifact(user, trace.trace_id)
    assert loaded["status"] == "failed" and not loaded["complete"]
    assert loaded["stages"]
    with pytest.raises(FileExistsError):
        write_artifact(user, loaded)
    with pytest.raises(HTTPException) as error:
        read_artifact(SimpleNamespace(tenant_id="other", user_id="u"), trace.trace_id)
    assert error.value.status_code == 404


async def test_storage_failure_does_not_break_retrieval(monkeypatch):
    def fail(*args, **kwargs):
        raise OSError("disk full")
    monkeypatch.setattr("backend.retrieval_trace_store.write_artifact", fail)
    async with traced_request(SimpleNamespace(tenant_id="t", user_id="u"), "q") as trace:
        trace.manifest("retrieval_context", [row()])
    assert trace.data["storage"] == "failed"
    assert "persistence_failed" in trace.data["incomplete_reasons"]


@pytest.mark.parametrize("source", ["conversation", "对话附件"])
async def test_rejected_private_candidates_cannot_bypass_attachment_revocation(monkeypatch, source):
    async def owned(*args):
        return SimpleNamespace(project_id=None, documents=[])
    monkeypatch.setattr("backend.chat_routes.owned", owned)
    trace = TraceRecorder("q", scope={"conversation_id": "private-chat"})
    trace.stage("recall", outputs=[row(document_id="removed-attachment", source=source)])
    trace.stage("filter", [row(document_id="removed-attachment", source=source)], [], reasons={"a": "SOURCE_TOP_K"})
    trace.finish()
    with pytest.raises(HTTPException) as error:
        await authorize_trace(None, SimpleNamespace(tenant_id="t", user_id="u"), trace.data)
    assert error.value.status_code == 403


async def test_cancelled_request_preserves_collected_events():
    user = SimpleNamespace(tenant_id="t", user_id="u")
    with pytest.raises(asyncio.CancelledError):
        async with traced_request(user, "q") as trace:
            record_stage("recall", outputs=[row()])
            raise asyncio.CancelledError()
    # The shielded writer can complete after task cancellation.
    await asyncio.sleep(.05)
    assert read_artifact(user, trace.trace_id)["status"] == "cancelled"


async def seed_document(session):
    tenant = await session.scalar(select(Tenant).where(Tenant.slug == "legacy-demo"))
    user = await session.scalar(select(User).where(User.email == "company-admin@example.com"))
    doc = KnowledgeDocument(tenant_id=tenant.id, title="Trace policy", version=1, module="test",
        source="policy.md", license="test", body="条件：审批后生效。")
    session.add(doc)
    await session.flush()
    return tenant, user, doc


async def test_authenticated_history_export_replay_and_revoked_source(client, monkeypatch):
    async with SessionLocal() as session:
        tenant, user, doc = await seed_document(session)
        document_id = doc.id
        await session.commit()
    async def inspect(*args):
        trace = current_trace()
        trace.manifest("retrieval_context", [row(origin_id=document_id)])
        return {"pipeline": "retrieval", "chunks": [], "status": "insufficient", "evidence_text": ""}
    monkeypatch.setattr("backend.knowledge_retrieval.inspect", inspect)
    response = await client.post("/api/knowledge/inspect", json={"question": "条件是什么？"})
    assert response.status_code == 200, response.text
    value = response.json()["data"]
    identifier = value["trace_id"]
    assert value["diagnostics"]["trace"]["storage"] == "durable"
    assert (await client.get(f"/api/knowledge/traces/{identifier}")).status_code == 200
    history = (await client.get("/api/knowledge/traces")).json()["data"]
    assert history[0]["trace_id"] == identifier
    replay = await client.post(f"/api/knowledge/traces/{identifier}/replay")
    assert replay.status_code == 200 and replay.json()["data"]["valid"]
    missing = (await client.get(f"/api/knowledge/traces/{identifier}/candidates", params={"chunk_id": "missing"})).json()["data"]
    assert missing["conclusion"] == "not_observed_in_recorded_results"
    async with SessionLocal() as session:
        doc = await session.get(KnowledgeDocument, document_id)
        doc.active = False
        await session.commit()
    assert (await client.get(f"/api/knowledge/traces/{identifier}")).status_code == 403
    assert (await client.post(f"/api/knowledge/traces/{identifier}/replay")).status_code == 403


async def test_pipeline_trace_switch_does_not_change_evidence_and_replays_rules(monkeypatch):
    from backend import knowledge_retrieval as pipeline
    from backend.knowledge_index import index_document, register
    from backend.knowledge_index_models import RetrievalUnit
    async def tokens(values):
        return [max(1, len(v)//4) for v in values]
    async def ranking(question, hits):
        return [{**h, "rerank_score": .9, "rerank_model": "test", "rerank_revision": "1"} for h in hits]
    monkeypatch.setattr("backend.knowledge_index.model_counts", tokens)
    monkeypatch.setattr(pipeline, "token_counts", tokens)
    monkeypatch.setattr(pipeline, "rerank", ranking)
    async with SessionLocal() as session:
        tenant, _, doc = await seed_document(session)
        source = await register(session, doc)
        await index_document(session, source)
        units = list(await session.scalars(select(RetrievalUnit).where(RetrievalUnit.document_id == source.id)))
        async def lexical(*args, **kwargs):
            return [(u.id, 3.0) for u in units]
        monkeypatch.setattr("backend.knowledge_search.search", lexical)
        config = {"relevance_mode": "rules", "min_rerank_score": .5}
        monkeypatch.setattr(get_settings(), "retrieval_trace_enabled", False)
        without = await pipeline.run(session, tenant.id, "条件是什么？", [], 6000, config)
        monkeypatch.setattr(get_settings(), "retrieval_trace_enabled", True)
        trace = TraceRecorder("条件是什么？")
        with trace_scope(trace):
            with_trace = await pipeline.run(session, tenant.id, "条件是什么？", [], 6000, config)
        trace.finish()
        for key in ("chunks", "evidence_text", "answer_gate", "status"):
            assert with_trace[key] == without[key]
        assert trace.data["complete"], trace.data["incomplete_reasons"]
        assert replay_trace(trace.data)["valid"], replay_trace(trace.data)
        assert any(s["stage"] == "fusion" for s in trace.data["stages"])


async def test_independent_source_fusion_retains_physical_ids_and_replays():
    from backend.retrieval_sources import index_source, retrieve, sync_knowledge
    async with SessionLocal() as session:
        tenant, _, doc = await seed_document(session)
        source = await sync_knowledge(session, doc)
        await index_source(session, source)
        trace = TraceRecorder("审批条件")
        with trace_scope(trace):
            selected = await retrieve(session, tenant.id, "审批条件")
            trace.manifest("retrieval_context", selected)
        trace.finish()
        assert selected
        stage = next(s for s in trace.data["stages"] if s["stage"] == "source_fusion")
        assert restore_row(trace.data, stage["output_refs"][0])["fusion_id"]
        assert trace.data["complete"], trace.data["incomplete_reasons"]
        assert replay_trace(trace.data)["valid"], replay_trace(trace.data)


def test_source_search_adapter_preserves_list_contract_and_raw_scores():
    from backend.source_search import SearchResults
    result = SearchResults([{"_id": "a", "_score": 3.5}, {"_id": "a", "_score": 3}, {"_id": "b", "_score": 2}])
    assert result == ["a", "b"] and isinstance(result, list)
    assert result.scores == {"a": 3.5, "b": 2}
