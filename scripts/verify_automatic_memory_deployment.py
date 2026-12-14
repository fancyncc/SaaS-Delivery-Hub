"""Real backend learning + cross-chat recall, using temporary data and no manual memory API writes."""
import argparse
import asyncio
import json
import subprocess
from pathlib import Path
from uuid import uuid4

import httpx

ROOT = Path(__file__).resolve().parents[1]
PROBE = r'''
import asyncio,json,sys
from sqlalchemy import delete,exists,select
from backend.db import SessionLocal
from backend.automatic_memory_models import AutomaticMemoryTask,LearnedMemory,LearnedMemoryRevision
from backend.chat_models import MemoryItem
from backend.entity_memory_models import MemoryAssertion,MemoryEntity,MemoryEntityAlias
async def main():
    owner,tenant,identifiers,cleanup=json.loads(sys.argv[1])
    async with SessionLocal() as session:
        session.info['rls_context']={'app.current_user_id':owner,'app.current_tenant_id':tenant}
        learned=[r for r in await session.scalars(select(LearnedMemory).where(LearnedMemory.user_id==owner,LearnedMemory.tenant_id==tenant)) if r.source.get('conversation_id') in identifiers]
        items=[r for r in await session.scalars(select(MemoryItem).where(MemoryItem.user_id==owner,MemoryItem.tenant_id==tenant)) if r.source.get('kind')=='automatic_analysis' and r.source.get('conversation_id') in identifiers]
        tasks=list(await session.scalars(select(AutomaticMemoryTask).where(AutomaticMemoryTask.conversation_id.in_(identifiers))))
        result={'knowledge_count':len(learned),'entity_count':len(items),'task_statuses':[r.status for r in tasks],
            'error_codes':[r.error_code for r in tasks], 'categories':[r.category for r in learned],
            'fields':[r.source['entity_memory']['field'] for r in items],
            'all_user_reported':all(r.source.get('evidence_class')=='user_reported' for r in [*learned,*items])}
        if cleanup:
            ids=[r.id for r in learned]
            await session.execute(delete(LearnedMemoryRevision).where(LearnedMemoryRevision.memory_id.in_(ids)))
            await session.execute(delete(LearnedMemory).where(LearnedMemory.id.in_(ids)))
            item_ids=[r.id for r in items]
            entities=list(await session.scalars(select(MemoryAssertion.entity_id).where(MemoryAssertion.memory_item_id.in_(item_ids))))
            await session.execute(delete(MemoryItem).where(MemoryItem.id.in_(item_ids)))
            for model in [MemoryEntityAlias,MemoryEntity]:
                column=model.entity_id if model==MemoryEntityAlias else model.id
                await session.execute(delete(model).where(column.in_(entities),~exists().where(MemoryAssertion.entity_id==column)))
            await session.commit()
        print(json.dumps(result))
asyncio.run(main())
'''


def inspect_memory(owner, tenant, identifiers, *, cleanup=False):
    result = subprocess.run(["docker", "exec", "saas_agent-api-1", "python", "-c", PROBE,
        json.dumps([owner, tenant, identifiers, cleanup])], capture_output=True, text=True, encoding="utf-8", check=True)
    return json.loads(result.stdout.strip().splitlines()[-1])


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--credentials", type=Path, default=ROOT / ".data/runtime/demo_workspace/credentials.json")
    args = parser.parse_args()
    account = json.loads(args.credentials.read_text(encoding="utf-8"))["admin"]
    identifiers, owner, tenant = [], None, None
    report = {"complete": False, "checks": []}
    marker = "蓝桥" + uuid4().hex[:8]
    contact = "林顾问" + uuid4().hex[:8]
    async with httpx.AsyncClient(base_url="http://localhost:8080", timeout=240, trust_env=False) as client:
        async def request(method, path, **kwargs):
            response = await client.request(method, path, **kwargs)
            response.raise_for_status()
            return response.json()["data"]
        async def create():
            row = await request("POST", "/api/chat/conversations", json={})
            identifiers.append(row["id"])
            return row
        async def ask(chat, question):
            return await request("POST", f"/api/chat/conversations/{chat['id']}/messages", json={
                "question": question, "expected_version": chat["version"], "request_id": str(uuid4())})
        try:
            ready = (await client.get("/ready")).json()
            assert ready["status"] == "ready" and ready["schema_revision"] == "0051_automatic_memory"
            await request("POST", "/api/auth/login", json={"username": account["username"], "password": account["password"]})
            client.headers["X-CSRF-Token"] = client.cookies.get("saas_csrf")
            me = await request("GET", "/api/auth/me")
            owner, tenant = me["id"], me["tenant_id"]
            chat = await create()
            chat = await ask(chat, f"我们团队长期采用的{marker}发布方法是先备份数据库，再做迁移演练。我们的联系人{contact}担任实施顾问。")
            print(json.dumps({"step": "ordinary_conversation_saved"}), flush=True)
            for _ in range(90):
                state = await asyncio.to_thread(inspect_memory, owner, tenant, identifiers)
                if state["knowledge_count"] and state["entity_count"] and state["task_statuses"] == ["done"]:
                    break
                if "failed" in state["task_statuses"]:
                    raise RuntimeError("Automatic learning failed: " + json.dumps(state))
                if state["task_statuses"] == ["done"]:
                    raise RuntimeError("Completed learning missed an expected memory type: " + json.dumps(state))
                await asyncio.sleep(2)
            else:
                raise RuntimeError("Automatic learning did not complete: " + json.dumps(state))
            assert state["all_user_reported"] and set(state["fields"]) == {"contact.name", "contact.role"}, state
            report["checks"].append("real_model_background_learns_long_term_and_entity_without_manual_api")
            report["background"] = state
            other = await create()
            other = await ask(other, f"你记得我们团队的{marker}发布方法吗？")
            message = other["messages"][-1]
            assert "迁移演练" in message["answer"] and message["citations"], message["mode"]
            report["checks"].append("cross_conversation_long_term_recall_with_sources")
            other = await ask(other, f"{contact}的职务是什么？")
            assert "实施顾问" in other["messages"][-1]["answer"]
            report["checks"].append("cross_conversation_structured_entity_recall")
            from playwright.async_api import async_playwright, expect
            async with async_playwright() as playwright:
                browser = await playwright.chromium.launch(channel="msedge")
                page = await browser.new_page()
                await page.goto("http://localhost:8080/login")
                await page.get_by_label("账号", exact=True).fill(account["username"])
                await page.get_by_label("密码", exact=True).fill(account["password"])
                await page.get_by_role("button", name="登录", exact=True).click()
                await page.wait_for_url("**/app")
                await page.goto("http://localhost:8080/app/chat")
                await expect(page.get_by_label("输入问题", exact=True)).to_be_visible()
                assert await page.locator(".entity-memory,.scoped-memory,.memory-toggle,.memory-link").count() == 0
                await page.set_viewport_size({"width": 390, "height": 844})
                assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                args.output.parent.mkdir(parents=True, exist_ok=True)
                await page.screenshot(path=str(args.output.with_suffix(".png")), full_page=True)
                await browser.close()
            report["checks"].append("deployed_desktop_mobile_no_memory_generation_panel")
            report["complete"] = True
        finally:
            # Delete source conversations first so in-flight jobs cannot republish temporary data.
            for identifier in identifiers:
                await request("DELETE", f"/api/chat/conversations/{identifier}")
            if owner:
                report["cleanup"] = await asyncio.to_thread(inspect_memory, owner, tenant, identifiers, cleanup=True)
                after = await asyncio.to_thread(inspect_memory, owner, tenant, identifiers)
                assert after["knowledge_count"] == after["entity_count"] == 0
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps({"complete": report["complete"], "checks": report["checks"], "report": str(args.output)}))


if __name__ == "__main__":
    asyncio.run(main())
