import asyncio
import os
import re
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from backend.tests.planning_helpers import create
from backend.tests.test_api import role_client
from backend.tests.test_project_planning import start


@pytest.mark.skipif(os.getenv("RUN_BROWSER_TESTS") != "1", reason="Opt-in browser acceptance")
async def test_workspace_draft_navigation_reconnection_and_revocation(client):
    from playwright.async_api import async_playwright, expect

    project = await create(client)
    run = await start(client, project)
    viewer = await role_client(client, project["id"], "viewer", "workspace-browser-viewer@example.com")
    await viewer.aclose()
    base = "http://127.0.0.1:18138"
    Path(".data/tmp").mkdir(parents=True, exist_ok=True)
    log = Path(".data/tmp/workspace-resilience-browser-host.log").open("w", encoding="utf-8")
    process = subprocess.Popen([sys.executable, "-m", "uvicorn", "browser_host:app", "--app-dir", "backend/tests",
        "--host", "127.0.0.1", "--port", "18138"], stdout=log, stderr=subprocess.STDOUT,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), env={**os.environ, "MODEL_MODE": "deterministic"})
    release = asyncio.Event()
    try:
        async with httpx.AsyncClient(timeout=1, trust_env=False) as probe:
            for _ in range(60):
                try:
                    if (await probe.get(base + "/health")).status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(.25)
            else:
                pytest.fail("workspace resilience host unavailable")
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel=os.getenv("PLAYWRIGHT_CHANNEL") or None)
            context = await browser.new_context()
            page = await context.new_page()
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))

            async def login(target, email, password):
                await target.goto(base + "/login")
                await target.get_by_label("账号", exact=True).fill(email)
                await target.get_by_label("密码", exact=True).fill(password)
                await target.get_by_role("button", name="登录", exact=True).click()
                await target.wait_for_url(base + "/app")
                await target.goto(base + f"/app/projects/{project['id']}?tab=planning&planning_run={run['id']}&view=plan")

            await login(page, "company-admin@example.com", "CompanyAdmin123")
            await page.get_by_role("button", name="编辑实施计划", exact=True).click()
            await page.get_by_label("计划名称", exact=True).fill("保留跨页面未提交的实施计划草案")
            await page.get_by_role("tab", name="资料与分析", exact=True).click()
            await page.get_by_role("tab", name="实施计划", exact=True).click()
            await expect(page.get_by_label("计划名称", exact=True)).to_have_value("保留跨页面未提交的实施计划草案")
            page.once("dialog", lambda dialog: dialog.dismiss())
            await page.locator('.page-crumb').get_by_role("link", name="项目管理", exact=True).click()
            await expect(page.get_by_label("计划名称", exact=True)).to_have_value("保留跨页面未提交的实施计划草案")
            await page.get_by_role("button", name="放弃未保存修改", exact=True).click()
            detail_pattern = re.compile(rf".*/api/planning-runs/{run['id']}$")

            async def offline(route):
                await route.abort()

            await page.route(detail_pattern, offline)
            await expect(page.get_by_role("status").filter(has_text="连接暂时中断")).to_be_visible(timeout=12000)
            await expect(page.get_by_role("heading", name="实施计划草案", exact=True)).to_be_visible()
            await expect(page.get_by_role("button", name="编辑实施计划", exact=True)).to_have_count(0)
            await page.unroute(detail_pattern, offline)
            await expect(page.get_by_role("button", name="编辑实施计划", exact=True)).to_be_visible(timeout=12000)

            viewer_context = await browser.new_context()
            viewer_page = await viewer_context.new_page()
            await login(viewer_page, "workspace-browser-viewer@example.com", "RoleMember123")
            await expect(viewer_page.get_by_role("heading", name="实施计划草案", exact=True)).to_be_visible()
            await expect(viewer_page.get_by_role("button", name="编辑实施计划", exact=True)).to_have_count(0)
            await expect(viewer_page.get_by_role("button", name="提交计划确认", exact=True)).to_have_count(0)
            await viewer_context.close()

            # An authorized evidence request finishing after a 403 must not restore data.
            requested = asyncio.Event()

            async def hold_evidence(route):
                response = await route.fetch()
                requested.set()
                await release.wait()
                await route.fulfill(response=response)

            await page.route(re.compile(rf".*/api/planning-runs/{run['id']}/evidence/[^/?]+$"), hold_evidence)
            await page.locator('#planning-workspace-content').get_by_role("button", name="本轮项目需求与文书", exact=True).click()
            await asyncio.wait_for(requested.wait(), timeout=10)

            async def forbidden(route):
                await route.fulfill(status=403, json={"detail": "项目访问权限已撤销"})

            await page.route(detail_pattern, forbidden)
            await expect(page.get_by_role("alert").filter(has_text="项目访问权限已撤销")).to_be_visible(timeout=12000)
            release.set()
            await expect(page.get_by_role("heading", name="实施计划草案", exact=True)).to_have_count(0)
            await expect(page.get_by_role("dialog", name="计划证据详情")).to_have_count(0)
            assert not errors, errors
            await browser.close()
    finally:
        release.set()
        process.terminate()
        process.wait(timeout=10)
        log.close()
