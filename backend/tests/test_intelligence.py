import json

import httpx
import pytest
from fastapi import HTTPException

from backend.config import get_settings
from backend.db import SessionLocal
from backend.intelligence import structured
from backend.models import KnowledgeDocument, Tenant
from backend.project_planning.schemas import Routing


async def test_structured_retries_invalid_model_output(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "model_api_style", "responses")
    monkeypatch.setattr(settings, "model_base_url", "https://model.example.test/v1")
    monkeypatch.setattr(settings, "model_name", "test-model")
    monkeypatch.setattr(settings, "model_api_key", "test-only")
    attempts = []
    def handler(request):
        attempts.append(request)
        payload = json.loads(request.content)
        assert payload["store"] is False
        assert "Tool Result" in payload["instructions"]
        assert "Memory" in payload["instructions"]
        return httpx.Response(200, json={"status": "completed", "output": [{"content": [{"type": "output_text", "text": "{}"}]}]})
    with pytest.raises(HTTPException) as error:
        await structured("test", {}, Routing, transport=httpx.MockTransport(handler))
    assert error.value.status_code == 422 and len(attempts) == 3


async def test_model_without_credentials_is_not_silent_fallback(monkeypatch):
    monkeypatch.setattr(get_settings(), "model_api_key", "")
    with pytest.raises(HTTPException) as error:
        await structured("test", {}, Routing)
    assert error.value.status_code == 503


@pytest.mark.parametrize("style", ["responses", "chat_completions"])
async def test_complete_json_fence_is_unwrapped_and_still_schema_validated(monkeypatch, style):
    settings = get_settings()
    for key, value in {"model_api_style": style, "model_base_url": "https://model.example.test/v1",
            "model_name": "test-model", "model_api_key": "test-only", "llm_mode": "online"}.items():
        monkeypatch.setattr(settings, key, value)
    calls = []
    payload = '```json\n' + json.dumps({"roles": ["business", "resources"], "reason": "仅选择已注册的专业角色。"}) + '\n```'
    def handler(request):
        calls.append(request)
        body = {"choices": [{"finish_reason": "stop", "message": {"content": payload}}]} if style == "chat_completions" else {
            "status": "completed", "output": [{"content": [{"type": "output_text", "text": payload}]}]}
        return httpx.Response(200, json=body)
    result = await structured("test", {}, Routing, transport=httpx.MockTransport(handler))
    assert result.roles == ["business", "resources"] and len(calls) == 1


@pytest.mark.parametrize("payload", ['prefix\n```json\n{}\n```', '```json\n{}\n```\nsuffix', '```python\n{}\n```'])
def test_model_prose_or_non_json_fence_is_not_extracted(payload):
    from backend.intelligence import json_output
    assert json_output(payload) == payload


async def test_knowledge_list_tenant_and_version_boundaries(client):
    base = {"title": "成员导入", "version": 1, "module": "import", "source": "内部原创", "license": "本项目授权测试资料", "body": "成员导入需要校验部门、角色和邮箱，审批通过后才允许创建成员。"}
    first = await client.post("/api/knowledge", json=base)
    assert first.status_code == 200
    second = await client.post("/api/knowledge", json={**base, "version": 2, "body": "成员导入需要有效的 CSV 文件和独立审批，完成后核对实际成员数量。"})
    assert second.status_code == 200
    assert (await client.post("/api/knowledge", json=base)).status_code == 409
    async with SessionLocal() as session:
        other = Tenant(name="其他公司", slug="knowledge-other")
        session.add(other)
        await session.flush()
        session.add(KnowledgeDocument(tenant_id=other.id, **{**base, "body": "跨公司秘密：成员导入资料绝不能泄露给其他租户读取。"}))
        await session.commit()
    listed = (await client.get("/api/knowledge")).json()["data"]
    assert {item["id"] for item in listed} == {
        first.json()["data"]["id"], second.json()["data"]["id"]
    }
    await client.post(f"/api/knowledge/{second.json()['data']['id']}/deactivate")
    listed = (await client.get("/api/knowledge")).json()["data"]
    assert next(item for item in listed if item["id"] == second.json()["data"]["id"])["active"] is False
