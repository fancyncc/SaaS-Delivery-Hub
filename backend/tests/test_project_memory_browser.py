"""Opt-in browser acceptance of independent knowledge publication and revision."""
import asyncio
import os
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from backend.tests.planning_helpers import create
from backend.tests.test_api import role_client


@pytest.mark.skipif(os.getenv("RUN_BROWSER_TESTS") != "1", reason="Opt-in browser acceptance")
async def test_shared_knowledge_publish_revise_revoke_and_mobile(client):
    from playwright.async_api import async_playwright, expect
    project = await create(client)
    reviewer = await role_client(client, project["id"], "approver", "memory-browser@example.com")
    await reviewer.aclose()
    base = "http://127.0.0.1:18149"
    log_path = Path(".data/tmp/project-memory-browser.log")
    log_path.parent.mkdir(exist_ok=True)
    with log_path.open("w", encoding="utf-8") as log:
        process = subprocess.Popen([sys.executable, "-m", "uvicorn", "browser_host:app", "--app-dir", "tests",
            "--host", "127.0.0.1", "--port", "18149"], stdout=log, stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), env={**os.environ, "MODEL_MODE": "deterministic"})
        try:
            async with httpx.AsyncClient(timeout=1, trust_env=False) as probe:
                for _ in range(60):
                    try:
                        if (await probe.get(base+"/health")).status_code == 200:
                            break
                    except httpx.HTTPError:
                        pass
                    await asyncio.sleep(.25)
                else:
                    pytest.fail("memory browser host unavailable")
            async with async_playwright() as playwright:
                browser = await playwright.chromium.launch(channel=os.getenv("SAAS_BROWSER_CHANNEL"))
                author = await browser.new_page(viewport={"width": 1360, "height": 1000})
                approver = await browser.new_page(viewport={"width": 1360, "height": 1000})
                errors = []
                author.on("pageerror", lambda exc: errors.append(str(exc)))
                approver.on("pageerror", lambda exc: errors.append(str(exc)))
                async def login(page, email, password):
                    await page.goto(base+"/login")
                    await page.get_by_label("账号", exact=True).fill(email)
                    await page.get_by_label("密码", exact=True).fill(password)
                    await page.get_by_role("button", name="登录", exact=True).click()
                    await page.wait_for_url("**/app")
                    await page.goto(base+f"/app/projects/{project['id']}?tab=memory")
                    await expect(page.get_by_role("heading", name="项目知识", exact=True)).to_be_visible()
                await login(author, "company-admin@example.com", "CompanyAdmin123")
                await author.get_by_label("主题", exact=True).fill("首期范围")
                await author.get_by_label("内容", exact=True).fill("首期仅采购与库存，不包含财务模块。")
                await author.get_by_role("button", name="提交待确认", exact=True).click()
                await expect(author.get_by_role("status")).to_contain_text("已提交待确认")
                await expect(author.get_by_role("button", name="确认发布", exact=True)).to_have_count(0)
                await login(approver, "memory-browser@example.com", "RoleMember123")
                await approver.get_by_role("button", name="确认发布", exact=True).click()
                await expect(approver.get_by_role("status")).to_contain_text("已确认并生效")
                await author.get_by_role("button", name="刷新", exact=True).click()
                await author.get_by_role("button", name="提出修订", exact=True).click()
                await author.get_by_label("内容", exact=True).fill("首期只实施采购，库存放到二期。")
                await author.get_by_role("button", name="提交待确认", exact=True).click()
                await expect(author.get_by_role("status")).to_contain_text("已提交待确认")
                await approver.get_by_role("button", name="刷新", exact=True).click()
                await approver.get_by_role("button", name="确认发布", exact=True).click()
                await expect(approver.get_by_text("版本 2 · 实施约束", exact=True)).to_be_visible()
                await approver.get_by_role("button", name="版本记录", exact=True).click()
                await expect(approver.get_by_role("heading", name="版本 1 · 确认发布", exact=True)).to_be_visible()
                await approver.get_by_role("button", name="撤销", exact=True).click()
                await approver.get_by_label("撤销原因", exact=True).fill("范围重新评估")
                await approver.get_by_role("button", name="确认撤销", exact=True).click()
                await expect(approver.get_by_role("status")).to_contain_text("已撤销")
                await approver.set_viewport_size({"width": 390, "height": 844})
                assert await approver.evaluate("document.documentElement.scrollWidth <= innerWidth")
                output = Path("backend/tests/artifacts")
                output.mkdir(exist_ok=True)
                await approver.screenshot(path=str(output/"project-memory-mobile.png"), full_page=True)
                assert not errors, errors
                await browser.close()
        finally:
            process.terminate()
            process.wait(timeout=10)
