"""Authenticated local checks using temporary conversation-scoped attributes."""
import argparse
import asyncio
import json
from pathlib import Path
from uuid import uuid4

import httpx

ROOT = Path(__file__).resolve().parents[1]


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--credentials", type=Path, default=ROOT / ".data/runtime/demo_workspace/credentials.json")
    parser.add_argument("--real-model", action="store_true")
    args = parser.parse_args()
    account = json.loads(args.credentials.read_text(encoding="utf-8"))["admin"]
    report = {"checks": [], "complete": False}
    chat = None

    def record(name):
        report["checks"].append(name)
        print(json.dumps({"check": name}), flush=True)

    async with httpx.AsyncClient(base_url="http://localhost:8080", timeout=240, trust_env=False) as client:
        async def request(method, path, **kwargs):
            response = await client.request(method, path, **kwargs)
            response.raise_for_status()
            return response.json()["data"]

        async def ask(question, use_memory=True):
            nonlocal chat
            chat = await request("POST", f"/api/chat/conversations/{chat['id']}/messages", json={
                "question": question, "expected_version": chat["version"], "request_id": str(uuid4()),
                "use_memory": use_memory})
            return chat["messages"][-1]

        try:
            ready = (await client.get("/ready")).json()
            assert ready["status"] == "ready" and ready["schema_revision"] == "0050_entity_memory"
            await request("POST", "/api/auth/login", json={"username": account["username"], "password": account["password"]})
            client.headers["X-CSRF-Token"] = client.cookies["saas_csrf"]
            projects = await request("GET", "/api/projects")
            project_id = projects[0]["id"] if projects else None
            repositories = await request("GET", "/api/chat/repositories", params={"project_id": project_id} if project_id else {})
            chat = await request("POST", "/api/chat/conversations", json={"project_id": project_id,
                "repository_id": repositories[0]["id"] if repositories else None})
            root = "/api/chat/entity-memory"
            payload = {"field": "preference.language", "value": "en", "scope": "conversation", "scope_id": chat["id"]}
            saved = await request("POST", root + "/assertions", json=payload)
            assert saved["value"] == "en" and saved["visibility"] == "private"
            saved = await request("POST", root + "/assertions", json={**payload, "value": "zh-CN", "expected_version": 1})
            assert saved["version"] == 2
            stale = await client.post(root + "/assertions", json={**payload, "expected_version": 1})
            assert stale.status_code == 409
            history = await request("GET", root + f"/assertions/{saved['id']}/revisions")
            assert [r["value"] for r in history] == ["zh-CN", "en"]
            record("typed_values_versions_sources")
            message = await ask("你记得我设置的回答语言是什么？")
            assert message["mode"] == "memory" and "中文" in message["answer"] and message["citations"]
            message = await ask("你记得我设置的回答语言是什么？", use_memory=False)
            assert message["mode"] == "blocked"
            record("typed_recall_and_memory_opt_out")
            task = await request("POST", root + "/assertions", json={"entity_type": "local_task", "field": "task.title",
                "value": "实体记忆发布验收临时事项", "scope": "conversation", "scope_id": chat["id"]})
            assert task["entity"]["type"] == "local_task"
            inspected = await request("GET", root, params={"conversation_id": chat["id"]})
            assert next(a for a in inspected["assertions"] if a["id"] == task["id"])["effective"]
            if project_id:
                assert any(v["entity"]["type"] == "project" and v["authority"] == "business" for v in inspected["live_entities"])
            denied = await client.post(root + "/assertions", json={"field": "project.status", "value": "completed"})
            assert denied.status_code == 422
            record("temporary_task_and_authority_boundary")
            async def personal(kind, field, value, reference_id=None):
                return await request("POST", root + "/assertions", json={"entity_type": kind,
                    "reference_id": reference_id, "field": field, "value": value,
                    "scope": "conversation", "scope_id": chat["id"]})
            organization = await personal("organization", "organization.name", "验收临时组织")
            contact = await personal("contact", "contact.name", "验收联系人")
            await personal("contact", "contact.communication", "先用邮件确认时间", contact["entity"]["id"])
            relation = await personal("contact", "contact.organization", {"type": "organization", "id": organization["entity"]["id"]}, contact["entity"]["id"])
            assert relation["display_value"] == "验收临时组织"
            message = await ask("验收联系人的沟通偏好是什么？")
            assert message["mode"] == "memory" and "先用邮件确认时间" in message["answer"]
            await request("DELETE", root + f"/assertions/{organization['id']}?expected_version=1")
            inspected = await request("GET", root, params={"conversation_id": chat["id"]})
            edge = next(a for a in inspected["assertions"] if a["id"] == relation["id"])
            assert not edge["reference_available"] and not edge["effective"]
            message = await ask("验收联系人属于哪个组织？")
            assert message["mode"] == "blocked"
            record("personal_entities_relations_and_target_invalidation")
            if args.real_model:
                if not repositories:
                    raise RuntimeError("Acceptance account has no authorized source repository")
                source = ROOT / "backend/entity_memory_fields.py"
                line = next(i for i, text in enumerate(source.read_text(encoding="utf-8").splitlines(), 1)
                    if text.strip().startswith('"preference.language": EntityField('))
                message = await ask(f"请逐字引用 backend/entity_memory_fields.py:{line} 中注册 preference.language 的完整源码行，保留枚举字面量，并使用来源引用编号。不补充解释。")
                assert message.get("verification", {}).get("status") == "verified" and message["citations"]
                assert all(value in message["answer"] for value in ("zh-CN", "en", "zh-TW"))
                record("real_model_source_answer_verified")
            await request("DELETE", root + f"/assertions/{saved['id']}?expected_version=2")
            inspected = await request("GET", root, params={"conversation_id": chat["id"]})
            assert next(a for a in inspected["assertions"] if a["id"] == saved["id"])["status"] == "revoked"
            record("explicit_forgetting")
            report["complete"] = True
        finally:
            if chat:
                await request("DELETE", "/api/chat/conversations/" + chat["id"])
                remaining = await request("GET", "/api/chat/entity-memory")
                assert not any(a["scope"] == "conversation" and a["scope_id"] == chat["id"] for a in remaining["assertions"])
                record("temporary_conversation_cleaned")
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(json.dumps(report, indent=2), encoding="utf-8")


if __name__ == "__main__":
    asyncio.run(main())
