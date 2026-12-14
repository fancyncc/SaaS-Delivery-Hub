"""Authenticated local smoke checks; leave user settings and projects unchanged."""
import argparse
import asyncio
import json
import sys
import time
from pathlib import Path
from uuid import uuid4

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.release_chat_reliability import SERVICES, application_release_lock, inspect


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--release", type=Path, required=True)
    parser.add_argument("--credentials", type=Path, default=ROOT / ".data/runtime/demo_workspace/credentials.json")
    parser.add_argument("--recreate-api", action="store_true")
    args = parser.parse_args()
    release = json.loads(args.release.read_text(encoding="utf-8-sig"))
    containers = inspect(["saas_agent-" + service + "-1" for service in SERVICES])
    if any(release["services"][service]["image"] != container["Config"]["Image"]
            for service, container in zip(SERVICES, containers, strict=True)):
        raise RuntimeError("Live release changed; select its latest override before verifying or recreating API")
    account = json.loads(args.credentials.read_text(encoding="utf-8"))["admin"]
    report = {"checks": [], "started_at": time.time(), "complete": False}
    chats = []

    def check(name, **values):
        report["checks"].append({"name": name, **values})
        print(json.dumps({"check": name, **values}), flush=True)

    def save():
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, indent=2), encoding="utf-8")

    async with httpx.AsyncClient(base_url="http://localhost:8080", timeout=240, trust_env=False) as client:
        async def rpc(name, arguments):
            response = await client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1,
                "method": "tools/call", "params": {"name": name, "arguments": arguments}})
            response.raise_for_status()
            return response.json()

        async def ask(chat, question):
            response = await client.post(f"/api/chat/conversations/{chat['id']}/messages", json={
                "question": question, "expected_version": chat["version"], "request_id": str(uuid4())})
            if not response.is_success:
                detail = response.json().get("detail", {})
                report["failure"] = {"http_status": response.status_code,
                    "code": detail.get("code") if isinstance(detail, dict) else "request_failed"}
                save()
            response.raise_for_status()
            return response.json()["data"]

        try:
            login = await client.post("/api/auth/login", json={"username": account["username"], "password": account["password"]})
            login.raise_for_status()
            client.headers["X-CSRF-Token"] = client.cookies["saas_csrf"]
            repositories = (await client.get("/api/chat/repositories")).json()["data"]
            assert any(r["id"] == "platform-source" for r in repositories), "No platform source grant for acceptance account"
            chat = (await client.post("/api/chat/conversations", json={"repository_id": "platform-source"})).json()["data"]
            chats.append(chat["id"])
            read = await rpc("read_repository_source", {"conversation_id": chat["id"], "query": "read capability_route", "path": "backend/chat_routing.py"})
            result = json.loads(read["result"]["content"][0]["text"])
            assert not read["result"].get("isError") and result["sources"][0]["repository_id"] == "platform-source"
            trace_id = result["trace_id"]
            trace = (await client.get(f"/api/knowledge/traces/{trace_id}")).json()["data"]
            assert trace["tool_calls"][0]["arguments"]["path"] == "backend/chat_routing.py"
            assert trace["tool_calls"][0]["observation"]["sources"]
            check("repository_and_tool_receipt", trace_id=trace_id)
            invalid = await rpc("read_repository_source", {"conversation_id": chat["id"], "query": "read", "path": "../outside.py"})
            assert invalid["result"]["isError"] and invalid["result"]["failure"]["code"] == "ACCESS_DENIED"
            unknown = await rpc("delete_repository", {"conversation_id": chat["id"]})
            assert unknown["error"]["code"] == -32602
            check("path_and_tool_allowlist")
            chat = await ask(chat, "请阅读 backend/chat_routing.py，只说明 capability_route 函数可能返回的路由名称，逐项引用本轮源码，不要推断其他文件。")
            message = chat["messages"][-1]
            assert message["verification"]["status"] == "verified" and message["citations"]
            assert all(s.get("repository_id") == "platform-source" for s in message["citations"])
            check("real_model_answer_verified", claims=len(message["verification"]["claims"]), citations=len(message["citations"]))
            chat = await ask(chat, "请记住我叫发布验收探针")
            assert chat["messages"][-1]["failure"]["code"] == "WRITE_NOT_ALLOWED"
            chat = await ask(chat, "我之前说过我的名字是什么？")
            message = chat["messages"][-1]
            assert message["mode"] == "memory" and "发布验收探针" in message["answer"]
            memory_trace = (await client.get(f"/api/knowledge/traces/{message['retrieval_trace_id']}")).json()["data"]
            assert not memory_trace["tool_calls"]
            check("write_gate_and_memory_direct")
            projects = (await client.get("/api/projects")).json()["data"]
            if projects:
                scoped = (await client.post("/api/chat/conversations", json={"project_id": projects[0]["id"]})).json()["data"]
                chats.append(scoped["id"])
                scoped = await ask(scoped, "请为这个项目制定实施计划")
                message = scoped["messages"][-1]
                assert message["mode"] == "workflow"
                if message.get("action"):
                    action = message["action"]
                    tampered = {"proposal": {**action["proposal"], "project_id": str(uuid4())}, "token": action["token"]}
                    denied = await client.post(f"/api/chat/conversations/{scoped['id']}/actions/confirm", json=tampered)
                    assert denied.status_code == 403
                check("workflow_safe_handoff", confirmation_required=bool(message.get("action")))
            if args.recreate_api:
                command = ["docker", "compose", "--project-name", "saas_agent", "--profile", "agent", "-f", str(ROOT / "docker-compose.yml"),
                    "-f", str(args.release.resolve()), "up", "-d", "--no-deps", "--no-build", "--force-recreate", "api"]
                process = await asyncio.create_subprocess_exec(*command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
                await process.communicate()
                assert process.returncode == 0, "API recreation failed"
                for _ in range(60):
                    try:
                        if (await client.get("/ready", timeout=5)).is_success:
                            break
                    except httpx.HTTPError:
                        pass
                    await asyncio.sleep(2)
                fetched = await client.get(f"/api/knowledge/traces/{trace_id}")
                fetched.raise_for_status()
                restored = fetched.json()["data"]
                assert restored["tool_calls"] == trace["tool_calls"] and restored["seal_hash"] == trace["seal_hash"]
                check("trace_survives_container_recreation")
            report["complete"] = True
        except BaseException as exc:
            report.setdefault("failure", {"type": type(exc).__name__})
            raise
        finally:
            for identifier in chats:
                response = await client.delete(f"/api/chat/conversations/{identifier}")
                if not response.is_success:
                    report.setdefault("cleanup_failures", []).append(identifier)
            await client.post("/api/auth/logout")
            report["finished_at"] = time.time()
            save()


if __name__ == "__main__":
    with application_release_lock():
        asyncio.run(main())
