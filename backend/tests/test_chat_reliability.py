"""Behavioral acceptance for routing, publication, access and durable receipts."""
import asyncio
import json
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import func, select

from backend.agent_errors import failure
from backend.answer_verification import AnswerVerification, ClaimCheck, Quote, verify_answer
from backend.chat_repositories import RepositoryGrant, read_source
from backend.chat_routing import capability_route
from backend.config import get_settings
from backend.db import SessionLocal
from backend.models import AgentRun
from backend.tests.test_api import project, role_client
from backend.tests.test_chat import new_chat, send
from backend.tests.test_chat_streaming import frames

SOURCE = {"id": "sla", "title": "SLA", "source": "原始资料", "text": "首次响应时间为15分钟。必须审批后才能导入。"}


@pytest.mark.parametrize("answer", ["首次响应时间为30分钟。[1]", "首次响应时间为15分钟。", "首次响应时间为15分钟。[2]"])
async def test_unsupported_quantities_missing_and_invalid_citations_are_rejected(answer, monkeypatch):
    async def no_model(*args, **kwargs):
        pytest.fail("Deterministic contradiction must stop before another model call")
    monkeypatch.setattr("backend.intelligence.structured", no_model)
    with pytest.raises(HTTPException) as error:
        await verify_answer("首次响应多久", answer, [SOURCE])
    assert error.value.agent_code == "ANSWER_UNSUPPORTED"


@pytest.mark.parametrize("damage", ["negative", "forged_quote", "wrong_source", "missing_claim"])
async def test_independent_verifier_cannot_omit_claims_or_fabricate_witnesses(monkeypatch, damage):
    async def judge(task, payload, schema):
        assert schema is AnswerVerification
        if damage == "missing_claim":
            return AnswerVerification(claims=[])
        return AnswerVerification(claims=[ClaimCheck(claim_id=1, supported=damage != "negative",
            quotes=[Quote(number=2 if damage == "wrong_source" else 1,
                text="未审批也能导入" if damage == "forged_quote" else "必须审批后才能导入。")], reason="test verdict")])
    monkeypatch.setattr("backend.intelligence.structured", judge)
    with pytest.raises(HTTPException):
        await verify_answer("导入条件", "无需审批也能导入。[1]", [SOURCE])


async def test_supported_paraphrase_records_exact_original_witness(monkeypatch):
    async def judge(task, payload, schema):
        return AnswerVerification(claims=[ClaimCheck(claim_id=1, supported=True,
            quotes=[Quote(number=1, text="必须审批后才能导入。")], reason="approval prerequisite preserved")])
    monkeypatch.setattr("backend.intelligence.structured", judge)
    report = await verify_answer("导入条件", "导入的前置条件是完成审批。[1]", [SOURCE])
    assert report["status"] == "verified" and report["claims"][0]["quotes"][0]["text"] in SOURCE["text"]


@pytest.mark.parametrize("invalid", [False, True])
async def test_verifier_span_ids_resolve_to_exact_original_offsets(monkeypatch, invalid):
    async def judge(task, payload, schema):
        span = payload["spans"][0]
        assert SOURCE["text"][span["start"]:span["end"]] == span["text"]
        return AnswerVerification(claims=[ClaimCheck(claim_id=1, supported=True,
            span_ids=["invented" if invalid else span["span_id"]], reason="审批是导入前置条件")])
    monkeypatch.setattr("backend.intelligence.structured", judge)
    if invalid:
        with pytest.raises(HTTPException) as error:
            await verify_answer("导入条件", "导入前必须先审批。[1]", [SOURCE])
        assert error.value.validation_reason == "invalid_support_span_reference"
    else:
        report = await verify_answer("导入条件", "导入前必须先审批。[1]", [SOURCE])
        assert report["claims"][0]["quotes"][0]["text"] in SOURCE["text"]
        assert report["claims"][0]["supporting_spans"][0]["source_id"] == "sla"


async def test_repair_feedback_includes_every_unsupported_claim(monkeypatch):
    async def judge(task, payload, schema):
        return AnswerVerification(claims=[ClaimCheck(claim_id=c["claim_id"], supported=False,
            reason=f"unsupported claim {c['claim_id']}") for c in payload["claims"]])
    monkeypatch.setattr("backend.intelligence.structured", judge)
    with pytest.raises(HTTPException) as error:
        await verify_answer("导入条件", "导入永远无需审批。[1]\n\n导入会自动删除成员。[1]", [SOURCE])
    assert error.value.validation_reason == "claim_not_supported_by_original"
    assert [c["claim_id"] for c in error.value.validation_details["claims"]] == [1, 2]


async def test_bad_generation_has_one_bounded_evidence_repair(monkeypatch):
    from backend.chat import answer_question
    monkeypatch.setattr(get_settings(), "model_mode", "real")
    calls = []
    async def generate(task, payload, schema):
        calls.append(payload.copy())
        return schema(answer="首次响应时间为30分钟。[1]" if len(calls) == 1 else "首次响应时间为15分钟。[1]", citation_ids=["evidence-1"])
    monkeypatch.setattr("backend.intelligence.structured", generate)
    result = await answer_question("首次响应多久", [], "", [SOURCE])
    assert len(calls) == 2 and calls[1]["validation_feedback"]["reason"] == "quantity_not_in_cited_sources"
    assert result["verification"]["status"] == "verified" and "30分钟" not in result["answer"]


async def test_repeated_bad_generation_stops_after_bounded_repair(monkeypatch):
    from backend.chat import answer_question
    monkeypatch.setattr(get_settings(), "model_mode", "real")
    calls = []
    async def generate(task, payload, schema):
        calls.append(payload)
        return schema(answer="首次响应时间为30分钟。[1]", citation_ids=["evidence-1"])
    monkeypatch.setattr("backend.intelligence.structured", generate)
    with pytest.raises(HTTPException) as error:
        await answer_question("首次响应多久", [], "", [SOURCE])
    assert len(calls) == 2 and error.value.agent_code == "ANSWER_UNSUPPORTED"


async def test_no_evidence_does_not_allow_factual_generation():
    with pytest.raises(HTTPException) as error:
        await verify_answer("项目负责人是谁", "负责人是张三。", [])
    assert error.value.agent_code == "EVIDENCE_MISSING"


async def test_uncited_paragraph_gets_citation_only_after_exact_original_support(monkeypatch):
    async def no_model(*args, **kwargs):
        pytest.fail("Original sentences already provide deterministic witnesses")
    monkeypatch.setattr("backend.intelligence.structured", no_model)
    report = await verify_answer("响应与导入条件", "首次响应时间为15分钟。\n\n必须审批后才能导入。[1]", [SOURCE])
    assert report["citation_repairs"] == [{"paragraph": 0, "numbers": [1]}]
    assert report["answer"].startswith("首次响应时间为15分钟。 [1]")


async def test_uncited_paragraph_cannot_borrow_an_unrelated_citation(monkeypatch):
    async def judge(task, payload, schema):
        return AnswerVerification(claims=[ClaimCheck(claim_id=c["claim_id"], supported=False,
            quotes=[], reason="not supported") for c in payload["claims"]])
    monkeypatch.setattr("backend.intelligence.structured", judge)
    with pytest.raises(HTTPException) as error:
        await verify_answer("导入条件", "不需要审批也能导入。\n\n首次响应时间为15分钟。[1]", [SOURCE])
    assert error.value.validation_details["reason"] == "not supported"


async def test_stream_does_not_publish_or_save_unverified_tokens(client, monkeypatch):
    from backend.chat_planning import QueryPlan
    from backend.query_plan import build_plan
    chat = await new_chat(client)
    monkeypatch.setattr(get_settings(), "model_mode", "real")
    async def plan(*args, **kwargs):
        return QueryPlan(action="keep", query="响应时限", clarification="", retrieval_plan=build_plan("响应时限"))
    async def tool(*args, **kwargs):
        yield {"sources": [SOURCE], "round": 1}
    async def stream(*args, **kwargs):
        yield "首次响应时间为30分钟。[1]"
    monkeypatch.setattr("backend.chat_pipeline.plan_query", plan)
    monkeypatch.setattr("backend.chat_tools.tool_context", tool)
    monkeypatch.setattr("backend.llm_stream.stream_text", stream)
    events = frames(await send(client, chat, "响应时限", stream=True))
    assert not any(kind == "delta" for kind, _ in events)
    assert events[-1][0] == "error" and events[-1][1]["code"] == "ANSWER_UNSUPPORTED"
    saved = (await client.get(f"/api/chat/conversations/{chat['id']}")).json()["data"]
    assert not saved["messages"]
    execution = next(data["execution_id"] for kind, data in events if kind == "execution")
    history = (await client.get(f"/api/executions/{execution}/events")).json()["data"]
    assert history["events"][-1]["detail"]["error_code"] == "ANSWER_UNSUPPORTED"


async def test_memory_coverage_direct_answer_skips_tools(client, monkeypatch):
    await client.put("/api/chat/memory", json={"content": "请使用中文回答。", "expected_version": 0})
    async def no_tool(*args, **kwargs):
        pytest.fail("Covered memory must not invoke a tool")
    monkeypatch.setattr("backend.chat_progress.tracked_tool", no_tool)
    response = await send(client, await new_chat(client), "我之前设置的语言是什么？")
    assert response.status_code == 200, response.text
    message = response.json()["data"]["messages"][-1]
    assert message["mode"] == "memory" and "中文" in message["answer"]
    assert any(s.get("action") == "direct" for s in message["steps"])
    trace = (await client.get(f"/api/knowledge/traces/{message['retrieval_trace_id']}")).json()["data"]
    assert trace["tool_calls"] == [] and trace["metadata"]["stop_reason"] == "MEMORY_COVERED"


async def test_missing_memory_uses_dedicated_tool_and_explains_gap(client):
    response = await send(client, await new_chat(client), "我之前说过的交付日期是什么？")
    assert response.status_code == 200, response.text
    message = response.json()["data"]["messages"][-1]
    assert message["failure"]["code"] == "EVIDENCE_MISSING"
    assert "下一步" in message["answer"]
    trace = (await client.get(f"/api/knowledge/traces/{message['retrieval_trace_id']}")).json()["data"]
    assert [c["tool"] for c in trace["tool_calls"]] == ["recall_conversation_memory"]
    assert trace["tool_calls"][0]["observation"]["sources"] == []


@pytest.mark.parametrize("question,route", [("请解释 backend/chat.py 的代码实现", "repository"),
    ("请检查源码里的写入意图校验", "repository"), ("请删除项目", "write"),
    ("帮我修改 backend/chat.py", "write"), ("请制定实施计划", "workflow"),
    ("如何制定实施计划？", "retrieval"), ("我之前设置的语言是什么", "memory")])
def test_capability_routes_are_distinct(question, route):
    assert capability_route(question) == route


def test_cross_domain_decision_enters_workflow_and_questions_do_not_count_as_memory():
    from backend.chat_routing import memory_coverage
    assert capability_route("请评估业务流程、数据迁移和资源排期方案") == "workflow"
    report = memory_coverage("我之前设置的交付日期是什么", [{"id": "q", "text": "我之前设置的交付日期是什么？"}])
    assert not report["complete"]


def test_generation_budget_counts_submitted_payload_without_private_validation_metadata(monkeypatch):
    from backend.chat import numbered_evidence
    from backend.context_budget import count_tokens
    from backend.query_answer import select_source_context
    from backend.retrieval_contracts import ExecutionLimits
    from backend.retrieval_execution import ExecutionBudget
    monkeypatch.setattr(get_settings(), "model_mode", "real")
    source = {**SOURCE, "evidence_records": [{"large_validation_record": "x " * 5000}]}
    actual = count_tokens(numbered_evidence([source])).tokens
    budget = ExecutionBudget(ExecutionLimits(max_context_tokens=actual + 1))
    assert select_source_context([source], budget) == [source]
    assert budget.used["context_tokens"] == actual


def test_budget_gate_returns_actual_stop_reason_and_next_step():
    from backend.query_answer import gate_response
    result = gate_response({"decision": "insufficient", "message": "资料不足", "stop_reason": "BUDGET_EXHAUSTED"})
    assert result["failure"]["code"] == "BUDGET_EXHAUSTED" and "预算" in result["answer"] and "下一步" in result["answer"]


def test_verification_model_input_is_captured_separately_from_answer_generation():
    from backend.retrieval_trace import (
        TraceRecorder,
        generation_scope,
        record_provider_request,
        record_provider_response,
        trace_scope,
    )
    recorder = TraceRecorder("q")
    with trace_scope(recorder), generation_scope([SOURCE], purpose="verification"):
        record_provider_request({"model": "test", "input": "proof check"}, "verification-1")
        record_provider_response("verification-1", {"choices": [{"message": {"content": "public proof verdict",
            "reasoning_content": "private-reasoning-canary"}}]}, 200)
        record_provider_response("malformed", {"choices": [None, {"message": None}], "output": None}, 502)
    assert recorder.data["manifests"][0]["kind"] == "verification_context"
    assert "public proof verdict" in str(recorder.data["texts"]) and "private-reasoning-canary" not in str(recorder.data)


async def test_unavailable_tool_output_is_not_a_success_receipt():
    from backend.agent_audit import audited_call
    from backend.retrieval_trace import TraceRecorder, trace_scope
    recorder = TraceRecorder("q")
    user = SimpleNamespace(tenant_id="t", user_id="u")
    async def unavailable():
        return {"result": {"status": "unavailable"}, "sources": []}
    with trace_scope(recorder):
        await audited_call(user, "web", {}, unavailable)
    assert recorder.data["tool_calls"][0]["status"] == "failed"


async def test_pending_sse_delta_is_withheld_if_final_authorization_fails(monkeypatch):
    from backend.chat_pipeline import reply
    async def rejected(*args, **kwargs):
        yield "delta", {"text": "must-not-be-published"}
        raise HTTPException(403, "access revoked")
    monkeypatch.setattr("backend.chat_pipeline._reply", rejected)
    observed = []
    with pytest.raises(HTTPException):
        async for kind, value in reply(None, SimpleNamespace(id="c", project_id=None), SimpleNamespace(tenant_id="t", user_id="u"),
                SimpleNamespace(question="q", request_id=uuid4()), {}, ""):
            observed.append((kind, value))
    assert not observed


async def configure_repository(client, tmp_path, monkeypatch, project_id=None):
    user = (await client.get("/api/auth/me")).json()["data"]
    root = tmp_path / "repo"
    root.mkdir()
    (root / "handler.py").write_text("# 首次响应时间为15分钟。\nTIMEOUT = 15\n", encoding="utf-8")
    grant = {"id": "repo-a", "name": "A 仓库", "root": str(root), "tenant_ids": [user["tenant_id"]],
        "user_ids": [user["id"]], "project_ids": [project_id] if project_id else []}
    monkeypatch.setattr(get_settings(), "chat_repositories", [grant])
    response = await client.post("/api/chat/conversations", json={"project_id": project_id, "repository_id": "repo-a"})
    assert response.status_code == 200, response.text
    return response.json()["data"], grant


async def test_repository_binding_cannot_be_overridden_and_revocation_hides_trace(client, tmp_path, monkeypatch):
    chat, grant = await configure_repository(client, tmp_path, monkeypatch)
    response = await send(client, chat, "请读取 handler.py 的源码")
    assert response.status_code == 200, response.text
    message = response.json()["data"]["messages"][-1]
    assert message["citations"][0]["repository_id"] == "repo-a"
    trace_url = f"/api/knowledge/traces/{message['retrieval_trace_id']}"
    trace = (await client.get(trace_url)).json()["data"]
    assert trace["tool_calls"][0]["arguments"]["path"] == "handler.py"
    assert "TIMEOUT" in str(trace["tool_calls"][0]["observation"])
    invalid = await client.post('/api/mcp', json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "read_repository_source", "arguments": {"conversation_id": chat["id"], "query": "read", "repository_id": "other"}}})
    assert invalid.json()["error"]["code"] == -32602
    monkeypatch.setattr(get_settings(), "chat_repositories", [])
    assert (await client.get(trace_url)).status_code == 403


@pytest.mark.parametrize("path", ["../outside.py", ".env", "C:/private.py", "/etc/test.py", "settings.private.json", ".git/config"])
async def test_repository_path_sandbox_denies_private_and_escaped_paths(client, tmp_path, monkeypatch, path):
    chat, grant = await configure_repository(client, tmp_path, monkeypatch)
    with pytest.raises(HTTPException):
        read_source(RepositoryGrant.model_validate(grant), path)


async def test_other_project_and_user_cannot_bind_repository(client, tmp_path, monkeypatch):
    p, other = await project(client), await project(client)
    chat, grant = await configure_repository(client, tmp_path, monkeypatch, p["id"])
    denied = await client.post("/api/chat/conversations", json={"project_id": other["id"], "repository_id": "repo-a"})
    assert denied.status_code == 403
    viewer = await role_client(client, p["id"], "viewer", "repo-viewer@example.com")
    try:
        assert (await viewer.get('/api/chat/repositories', params={"project_id": p["id"]})).json()["data"] == []
        assert (await viewer.post('/api/chat/conversations', json={"project_id": p["id"], "repository_id": "repo-a"})).status_code == 403
    finally:
        await viewer.aclose()


async def test_chinese_source_question_reads_matching_code_without_known_path(client, tmp_path, monkeypatch):
    from backend.chat_repositories import read_repository
    chat, grant = await configure_repository(client, tmp_path, monkeypatch)
    user = (await client.get("/api/auth/me")).json()["data"]
    result = read_repository(SimpleNamespace(tool_state={"repository_id": "repo-a"}, project_id=None),
        SimpleNamespace(user_id=user["id"], tenant_id=user["tenant_id"]), "查看响应时间的源码")
    assert result and result[0]["location"]["path"] == "handler.py"


@pytest.mark.parametrize("body", ['{"password":"short"}', '{"MODEL_API_KEY":"short"}', 'access_token = "short"'])
async def test_repository_does_not_publish_short_or_json_embedded_credentials(client, tmp_path, monkeypatch, body):
    from pathlib import Path
    chat, grant = await configure_repository(client, tmp_path, monkeypatch)
    Path(grant["root"], "settings.json").write_text(body, encoding="utf-8")
    with pytest.raises(HTTPException) as error:
        read_source(RepositoryGrant.model_validate(grant), "settings.json")
    assert error.value.agent_code == "ACCESS_DENIED"


async def test_repository_file_change_during_generation_is_fenced(client, tmp_path, monkeypatch):
    chat, grant = await configure_repository(client, tmp_path, monkeypatch)
    async def answer(*args, **kwargs):
        from pathlib import Path
        Path(grant["root"], "handler.py").write_text("CHANGED=True", encoding="utf-8")
        return {"answer": "旧内容", "citations": [], "mode": "llm"}
    monkeypatch.setattr("backend.chat_pipeline.answer_question", answer)
    response = await send(client, chat, "请读取 handler.py 源码")
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "STATE_CHANGED"


async def test_write_gate_does_not_execute_unsupported_mutations(client):
    response = await send(client, await new_chat(client), "请删除所有项目")
    message = response.json()["data"]["messages"][-1]
    assert message["failure"]["code"] == "WRITE_NOT_ALLOWED" and not message.get("action")


async def test_planning_confirmation_is_scoped_versioned_and_idempotent(client):
    p = await project(client)
    response = await send(client, await new_chat(client, p["id"]), "请为这个项目制定实施计划")
    assert response.status_code == 200, response.text
    chat = response.json()["data"]
    action = chat["messages"][-1]["action"]
    endpoint = f"/api/chat/conversations/{chat['id']}/actions/confirm"
    payload = {"proposal": action["proposal"], "token": action["token"]}
    tampered = {**payload, "proposal": {**payload["proposal"], "project_id": str(uuid4())}}
    assert (await client.post(endpoint, json=tampered)).status_code == 403
    first = await client.post(endpoint, json=payload)
    assert first.status_code == 200, first.text
    second = await client.post(endpoint, json=payload)
    assert second.status_code == 200 and second.json()["data"]["run_id"] == first.json()["data"]["run_id"]
    async with SessionLocal() as session:
        assert await session.scalar(select(func.count()).select_from(AgentRun).where(AgentRun.project_id == p["id"])) == 1


async def test_confirmation_rejects_changed_conversation(client):
    p = await project(client)
    response = await send(client, await new_chat(client, p["id"]), "请制定实施计划")
    chat = response.json()["data"]
    action = chat["messages"][-1]["action"]
    await client.patch(f"/api/chat/conversations/{chat['id']}", json={"title": "已变更", "expected_version": chat["version"]})
    response = await client.post(f"/api/chat/conversations/{chat['id']}/actions/confirm", json={"proposal": action["proposal"], "token": action["token"]})
    assert response.status_code == 409


@pytest.mark.parametrize("exc,code", [(TimeoutError(), "TIMEOUT"), (httpx.ReadTimeout("provider-secret"), "TIMEOUT"),
    (HTTPException(403, "private text"), "ACCESS_DENIED"), (HTTPException(429, "额度已耗尽"), "BUDGET_EXHAUSTED")])
def test_failures_are_actionable_without_provider_secrets(exc, code):
    result = failure(exc)
    assert result["code"] == code and result["next_step"] and "secret" not in json.dumps(result)


async def test_tool_receipt_survives_failure_and_cancellation(tmp_path, monkeypatch):
    from backend.agent_audit import audited_call
    from backend.retrieval_trace_store import read_artifact, traced_request
    user = SimpleNamespace(tenant_id="tenant", user_id="user")
    for cancelled in (False, True):
        async def broken(cancelled=cancelled):
            if cancelled:
                raise asyncio.CancelledError()
            raise httpx.ReadTimeout("private-provider-token")
        with pytest.raises(asyncio.CancelledError if cancelled else httpx.ReadTimeout):
            async with traced_request(user, "audit") as recorder:
                await audited_call(user, "read", {"query": "scope", "api_key": "must-not-leak"}, broken)
        data = read_artifact(user, recorder.trace_id)
        receipt = data["tool_calls"][0]
        assert receipt["status"] == ("cancelled" if cancelled else "failed")
        assert receipt["failure"]["code"] == ("CANCELLED" if cancelled else "TIMEOUT")
        assert "must-not-leak" not in json.dumps(data) and "private-provider-token" not in json.dumps(data)


async def test_mcp_budget_exhaustion_is_not_misreported_as_invalid_arguments(client, monkeypatch):
    from backend.agent_budget import BudgetExceeded
    async def exhausted(*args, **kwargs):
        raise BudgetExceeded("budget exhausted")
    monkeypatch.setattr("backend.chat_mcp.call_tool", exhausted)
    response = await client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "search_authorized_context", "arguments": {}}})
    assert response.json()["result"]["failure"]["code"] == "BUDGET_EXHAUSTED"
