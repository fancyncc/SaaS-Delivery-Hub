import asyncio
import os
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from backend.tests.planning_helpers import create


@pytest.mark.skipif(os.getenv("RUN_BROWSER_TESTS") != "1", reason="Opt-in browser acceptance")
async def test_project_progress_save_supplements_reload_then_continue(client):
    from playwright.async_api import async_playwright, expect

    project = await create(client)
    base = "http://127.0.0.1:18137"
    Path(".data/tmp").mkdir(parents=True, exist_ok=True)
    log = Path(".data/tmp/planning-supplements-browser-host.log").open("w", encoding="utf-8")
    process = subprocess.Popen([sys.executable, "-m", "uvicorn", "planning_pause_host:app", "--app-dir", "backend/tests",
        "--host", "127.0.0.1", "--port", "18137"], stdout=log, stderr=subprocess.STDOUT,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        env={**os.environ, "MODEL_MODE": "deterministic"})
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
                pytest.fail("supplement browser host unavailable")
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel=os.getenv("PLAYWRIGHT_CHANNEL") or None)
            page = await browser.new_page(viewport={"width": 1440, "height": 1000})
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            await page.goto(base + "/login")
            await page.get_by_label("账号", exact=True).fill("company-admin@example.com")
            await page.get_by_label("密码", exact=True).fill("CompanyAdmin123")
            await page.get_by_role("button", name="登录", exact=True).click()
            await page.wait_for_url(base + "/app")
            await page.get_by_role("link", name="定制计划", exact=True).click()
            await page.wait_for_url(base + f"/app/projects/{project['id']}?tab=planning")
            async with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/planning-runs")) as starting:
                await page.get_by_role("button", name="开始编制计划", exact=True).click()
            started = (await (await starting.value).json())["data"]
            assert started["status"] == "pending" and not started["history"]
            await page.wait_for_url(base + f"/app/projects/{project['id']}?tab=planning&planning_run={started['id']}&view=overview")
            await expect(page.get_by_label("计划编制进度").get_by_role("listitem")).to_have_count(6)
            form = page.get_by_role("form", name="项目资料补充")
            await expect(page.get_by_role("status").filter(has_text="待补充 2 项资料")).to_be_visible(timeout=20000)
            await page.get_by_role("tab", name="资料与分析", exact=True).click()
            await expect(form).to_be_visible(timeout=20000)
            await expect(page.get_by_label("风险与停止条件")).to_be_visible()
            await expect(page.get_by_label("风险与停止条件")).to_contain_text("人工补充批次 1 / 6")
            await expect(page.get_by_role("status").filter(has_text="Agent 已暂停")).to_be_visible()
            assert "/chat" not in page.url
            await page.get_by_label("谁负责审核业务流程？", exact=True).fill("客服主管负责审核业务流程。")
            await form.get_by_role("button", name="提交补充信息", exact=True).click()
            await expect(form.get_by_text("仍待补充 1 项 / 本轮 2 项", exact=True)).to_be_visible()
            await expect(form.get_by_role("button", name="继续执行 Agent", exact=True)).to_have_count(0)
            await page.reload()
            await expect(page.get_by_label("谁负责审核业务流程？", exact=True)).to_have_value("客服主管负责审核业务流程。")
            await page.get_by_label("项目人员每周可投入几天？的补充资料", exact=True).set_input_files({
                "name": "人员投入说明.txt", "mimeType": "text/plain", "buffer": "项目人员每周投入两天，由客服主管协调。".encode()})
            await expect(page.get_by_label("项目人员每周可投入几天？", exact=True)).to_have_value("项目人员每周投入两天，由客服主管协调。")
            await form.get_by_role("button", name="提交补充信息", exact=True).click()
            await expect(form.get_by_role("button", name="继续执行 Agent", exact=True)).to_be_enabled()
            await expect(page.get_by_role("status").filter(has_text="Agent 仍暂停")).to_be_visible()
            await page.reload()
            await expect(form.get_by_role("button", name="继续执行 Agent", exact=True)).to_be_enabled()
            snapshot = (await (await page.request.get(base + f"/api/planning-runs/{started['id']}")).json())["data"]
            assert snapshot["status"] == "preparing_materials" and snapshot["awaiting_resume"]
            assert next(r for r in snapshot["roles"] if r["id"] == "planner")["calls"] == 0
            output = Path("backend/tests/artifacts")
            output.mkdir(exist_ok=True)
            await page.screenshot(path=str(output / "planning-supplements-desktop.png"), full_page=True)
            await page.set_viewport_size({"width": 390, "height": 844})
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            await page.screenshot(path=str(output / "planning-supplements-mobile.png"), full_page=True)
            await page.set_viewport_size({"width": 1440, "height": 1000})
            # Unsaved changes cannot be bypassed by the continue button.
            await page.get_by_label("项目人员每周可投入几天？", exact=True).fill("项目人员每周投入三天。")
            await expect(form.get_by_role("button", name="继续执行 Agent", exact=True)).to_be_disabled()
            await form.get_by_role("button", name="提交补充信息", exact=True).click()
            await form.get_by_role("button", name="继续执行 Agent", exact=True).click()
            await expect(page.get_by_role("status").filter(has_text="复核通过，等待审阅")).to_be_visible(timeout=20000)
            await page.get_by_role("tab", name="实施计划", exact=True).click()
            await expect(page.get_by_role("heading", name="实施计划草案", exact=True)).to_be_visible(timeout=20000)
            await expect(page.get_by_role("button", name="提交计划确认", exact=True)).to_be_visible(timeout=15000)
            await expect(form).to_have_count(0)
            await page.get_by_role("tab", name="资料与分析", exact=True).click()
            await expect(page.get_by_text("已提交的补充信息（2 项）", exact=True)).to_be_visible()
            final = (await (await page.request.get(base + f"/api/planning-runs/{started['id']}")).json())["data"]
            assert final["answers"]["resources_detail"] == "项目人员每周投入三天。"
            assert next(r for r in final["roles"] if r["id"] == "product")["calls"] == 1
            assert not errors, errors
            await browser.close()
    finally:
        process.terminate()
        process.wait(timeout=10)
        log.close()
