"""Deployed UI uploads CSV without technical parameters; verify parsing and original bytes."""
import argparse
import asyncio
import json
import subprocess
from pathlib import Path
from uuid import uuid4

from playwright.async_api import async_playwright, expect

ROOT = Path(__file__).resolve().parents[1]
PROBE = '''import asyncio,json,sys
from sqlalchemy import select
from backend.db import SessionLocal
from backend.retrieval_sources_models import RetrievalSource
async def main():
    user,tenant,conversation=json.loads(sys.argv[1])
    async with SessionLocal() as s:
        s.info['rls_context']={'app.current_user_id':user,'app.current_tenant_id':tenant}
        rows=list(await s.scalars(select(RetrievalSource).where(RetrievalSource.conversation_id==conversation)))
        assert len(rows)==2
        header=next(r for r in rows if r.filename.startswith('header-'))
        plain=next(r for r in rows if r.filename.startswith('plain-'))
        assert '姓名\\n张三' in header.body and '金额\\n120.50' in header.body
        assert '001' in plain.body and '张三' in plain.body and '002' in plain.body and '李四' in plain.body
        assert all(r.parser_options['csv_header'] is None for r in rows)
        print(json.dumps({'header_context_correct':True,'first_record_preserved':True,'automatic_options':True}))
asyncio.run(main())'''
LOCK = '''import asyncio,json,sys
from sqlalchemy import select,text
from backend.db import SessionLocal
from backend.chat_models import ChatConversation
async def main():
    user,tenant,conversation=json.loads(sys.argv[1])
    async with SessionLocal() as s:
        s.info['rls_context']={'app.current_user_id':user,'app.current_tenant_id':tenant}
        assert await s.scalar(select(ChatConversation.id).where(ChatConversation.id==conversation).with_for_update())
        print(await s.scalar(text('SELECT pg_backend_pid()')),flush=True)
        await asyncio.to_thread(sys.stdin.readline)
asyncio.run(main())'''
LOCK_CHECK = '''import asyncio,json,sys
from sqlalchemy import select,text
from sqlalchemy.exc import DBAPIError
from backend.db import SessionLocal
from backend.models import Tenant
async def main():
    user,tenant,pid=json.loads(sys.argv[1])
    async with SessionLocal() as s:
        s.info['rls_context']={'app.current_user_id':user,'app.current_tenant_id':tenant}
        for _ in range(100):
            await s.execute(text('SELECT pg_stat_clear_snapshot()'))
            blocked=await s.scalar(text("SELECT EXISTS(SELECT 1 FROM pg_stat_activity WHERE :pid=ANY(pg_blocking_pids(pid)))"),{'pid':pid})
            if blocked: break
            await asyncio.sleep(.1)
        if not blocked:
            print(json.dumps({'passed':False,'reason':'upload_not_waiting'}))
            return
        # A queued upload must not hold the tenant lock needed by a maintenance FK check.
        try:
            assert await s.scalar(select(Tenant.id).where(Tenant.id==tenant).with_for_update(read=True,key_share=True,nowait=True))
        except DBAPIError as exc:
            print(json.dumps({'passed':False,'sqlstate':exc.orig.sqlstate}))
            return
        print(json.dumps({'passed':True}))
asyncio.run(main())'''


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    account = json.loads((ROOT / ".data/runtime/demo_workspace/credentials.json").read_text(encoding="utf-8"))["admin"]
    report, identifier = {"complete": False}, None
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(channel="msedge")
        context = await browser.new_context(viewport={"width": 1360, "height": 960})
        context.set_default_timeout(90000)
        page = await context.new_page()
        expect.set_options(timeout=90000)
        await page.add_init_script("""const original=window.fetch;window.fetch=function(input,init){
            if(init?.body instanceof FormData)window.uploadFields=Array.from(init.body.keys());
            return original.call(this,input,init);
        };""")
        try:
            await page.goto("http://localhost:8080/login")
            await page.get_by_label("账号", exact=True).fill(account["username"])
            await page.get_by_label("密码", exact=True).fill(account["password"])
            await page.get_by_role("button", name="登录", exact=True).click()
            await page.wait_for_url("**/app")
            csrf = next(c["value"] for c in await context.cookies() if c["name"] == "saas_csrf")
            me = (await (await page.request.get("http://localhost:8080/api/auth/me")).json())["data"]
            created = await page.request.post("http://localhost:8080/api/chat/conversations", data={}, headers={"X-CSRF-Token": csrf})
            assert created.ok
            identifier = (await created.json())["data"]["id"]
            await page.goto("http://localhost:8080/app/chat?conversation=" + identifier)
            await expect(page.get_by_label("输入问题", exact=True)).to_be_visible()
            await expect(page.locator(".document-parser-options")).to_have_count(0)
            await expect(page.get_by_text("表格解析设置（上传前填写）", exact=True)).to_have_count(0)
            for prefix, text in [("header", "编号;姓名;金额\r\n001;张三;120.50\r\n"),
                ("plain", "001;张三;120.50\r\n002;李四;88.00\r\n")]:
                await expect(page.locator("input[type=file]")).to_be_enabled()
                raw = text.encode("gb18030")
                locker = None
                try:
                    if prefix == "header":
                        locker = subprocess.Popen(["docker", "exec", "-i", "saas_agent-api-1", "python", "-c", LOCK,
                            json.dumps([me["id"], me["tenant_id"], identifier])], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                        pid = int(await asyncio.to_thread(locker.stdout.readline))
                    async with page.expect_response(lambda r: r.request.method == "POST" and "/documents?expected_version=" in r.url) as response:
                        await page.locator("input[type=file]").set_input_files({"name": prefix + "-" + uuid4().hex[:8] + ".csv", "mimeType": "text/csv", "buffer": raw})
                        if locker:
                            checked = await asyncio.to_thread(subprocess.run, ["docker", "exec", "saas_agent-api-1", "python", "-c", LOCK_CHECK,
                                json.dumps([me["id"], me["tenant_id"], pid])], capture_output=True, text=True, encoding="utf-8", check=True, timeout=30)
                            report["lock_order_probe"] = json.loads(checked.stdout.strip())
                            assert report["lock_order_probe"]["passed"], report["lock_order_probe"]
                            report["concurrent_upload_lock_order"] = True
                            await asyncio.to_thread(locker.communicate, "release\n", timeout=20)
                finally:
                    if locker and locker.poll() is None:
                        await asyncio.to_thread(locker.communicate, "release\n", timeout=20)
                uploaded = await response.value
                assert uploaded.ok, (uploaded.status, await uploaded.text())
                result = (await uploaded.json())["data"]
                doc = result["documents"][-1]
                assert doc["parse_status"] == "structured" and await page.evaluate("window.uploadFields") == ["file"]
                original = await page.request.get("http://localhost:8080" + doc["download_url"])
                assert original.ok and await original.body() == raw
                await expect(page.get_by_label("输入问题", exact=True)).to_be_enabled()
            checked = await asyncio.to_thread(subprocess.run, ["docker", "exec", "saas_agent-api-1", "python", "-c", PROBE,
                json.dumps([me["id"], me["tenant_id"], identifier])], capture_output=True, text=True, encoding="utf-8", check=True)
            report.update(json.loads(checked.stdout.strip()))
            await page.set_viewport_size({"width": 390, "height": 844})
            assert await page.evaluate("document.documentElement.scrollWidth<=innerWidth")
            args.output.parent.mkdir(parents=True, exist_ok=True)
            await page.screenshot(path=str(args.output.with_suffix(".png")), full_page=True)
            report.update(complete=True, original_bytes_preserved=True, no_manual_parser_ui=True, mobile=True)
        finally:
            if identifier:
                deleted = await page.request.delete("http://localhost:8080/api/chat/conversations/" + identifier, headers={"X-CSRF-Token": csrf})
                assert deleted.ok
                report["temporary_conversation_deleted"] = True
            await browser.close()
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report))


if __name__ == "__main__":
    asyncio.run(main())
