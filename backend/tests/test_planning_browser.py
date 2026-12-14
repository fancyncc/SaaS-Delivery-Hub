import asyncio
import os
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from backend.tests.planning_helpers import create
from backend.tests.test_api import role_client
from backend.tests.test_project_planning import assert_no_implementation


@pytest.mark.skipif(os.getenv("RUN_BROWSER_TESTS") != "1", reason="Opt-in browser acceptance")
async def test_seven_agents_plan_review_delivery_and_human_feedback_revision(client):
    from playwright.async_api import async_playwright, expect

    from backend.db import SessionLocal

    project = await create(client, "为客服系统制定实施计划，配置任务状态和提醒，对接 CRM 接口并迁移历史数据，明确人员、排期和验收标准。")
    approver = await role_client(client, project["id"], "approver", "planning-browser@example.com")
    await approver.aclose()
    base = "http://127.0.0.1:18136"
    Path(".data/tmp").mkdir(parents=True, exist_ok=True)
    server_log = Path(".data/tmp/planning-browser-host.log").open("w", encoding="utf-8")
    process = subprocess.Popen([sys.executable, "-m", "uvicorn", "browser_host:app", "--app-dir", "backend/tests",
        "--host", "127.0.0.1", "--port", "18136"], stdout=server_log, stderr=subprocess.STDOUT,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), env={**os.environ,
        "MODEL_MODE": "deterministic"})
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
                pytest.fail("planning browser host unavailable")
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel=os.getenv("PLAYWRIGHT_CHANNEL") or None)
            author_context, reviewer_context = await browser.new_context(), await browser.new_context()
            page, reviewer = await author_context.new_page(), await reviewer_context.new_page()
            errors = []
            for target in (page, reviewer):
                target.on("pageerror", lambda error: errors.append(str(error)))

            async def login(target, email, password):
                await target.goto(base + "/login")
                await target.get_by_label("账号", exact=True).fill(email)
                await target.get_by_label("密码", exact=True).fill(password)
                await target.get_by_role("button", name="登录", exact=True).click()
                await target.wait_for_url(base + "/app")

            await page.set_viewport_size({"width": 1440, "height": 1000})
            await login(page, "company-admin@example.com", "CompanyAdmin123")
            await page.get_by_role("link", name="定制计划", exact=True).click()
            await page.wait_for_url(base + f"/app/projects/{project['id']}?tab=planning")
            await page.get_by_role("button", name="编辑项目", exact=True).click()
            await page.get_by_label("项目名称", exact=True).fill("客服系统规划项目")
            await page.get_by_role("button", name="保存修改", exact=True).click()
            await expect(page.get_by_text("项目资料已保存，后续计划使用新版本。", exact=True)).to_be_visible()
            await page.get_by_role("button", name="计划编制", exact=False).click()
            await page.get_by_label("使用离线演示模板", exact=False).check()
            await page.get_by_role("button", name="开始编制计划", exact=True).click()
            await expect(page.get_by_role("status").filter(has_text="复核通过，等待审阅")).to_be_visible(timeout=20000)
            await expect(page.locator('.planning-role')).to_have_count(7)
            await expect(page.get_by_label("计划编制进度").get_by_role("listitem")).to_have_count(6)
            await expect(page.get_by_role("button", name="确认并交付计划", exact=True)).to_have_count(0)
            await page.get_by_role("tab", name="实施计划", exact=True).click()
            await page.get_by_role("button", name="编辑实施计划", exact=True).click()
            await page.get_by_label("计划名称", exact=True).fill("客服系统项目实施计划草案")
            await page.get_by_role("tab", name="资料与分析", exact=True).click()
            await page.get_by_role("tab", name="实施计划", exact=True).click()
            await expect(page.get_by_label("计划名称", exact=True)).to_have_value("客服系统项目实施计划草案")
            await expect(page.get_by_role("button", name="提交计划确认", exact=True)).to_be_disabled()
            await page.get_by_label("风险（每行一项）", exact=True).fill("接口限流和人员投入需要项目人员在实施前核实。")
            await page.get_by_role("button", name="保存修改并重新复核", exact=True).click()
            await page.get_by_role("tab", name="复核与确认", exact=True).click()
            await expect(page.get_by_text("当前计划复核通过：", exact=False)).to_be_visible(timeout=15000)
            await page.get_by_role("button", name="提交计划确认", exact=True).click()
            await expect(page.get_by_text("等待有确认权限的其他成员审阅", exact=False)).to_be_visible()
            await login(reviewer, "planning-browser@example.com", "RoleMember123")
            await reviewer.goto(base + f"/app/projects/{project['id']}?tab=planning")
            await reviewer.get_by_role("tab", name="复核与确认", exact=True).click()
            await expect(reviewer.get_by_label("计划问题与修改建议", exact=True)).to_have_count(0)
            await reviewer.get_by_role("button", name="不通过，提出修改意见", exact=True).click()
            await expect(reviewer.get_by_role("button", name="提交建议并修订计划", exact=True)).to_be_disabled()
            await reviewer.get_by_label("计划问题与修改建议", exact=True).fill("请补充客服主管的审核责任和交接安排。")
            await reviewer.get_by_role("button", name="提交建议并修订计划", exact=True).click()
            await expect(reviewer.get_by_role("heading", name="实施计划 Agent 的理解", exact=True)).to_be_visible(timeout=20000)
            await expect(page.get_by_role("button", name="提交计划确认", exact=True)).to_be_visible(timeout=20000)
            await page.get_by_role("button", name="提交计划确认", exact=True).click()
            await reviewer.get_by_role("tab", name="复核与确认", exact=True).click()
            await expect(reviewer.get_by_role("button", name="确认并交付计划", exact=True)).to_be_visible(timeout=15000)
            await reviewer.get_by_role("button", name="确认并交付计划", exact=True).click()
            await expect(page.get_by_role("status").filter(has_text="实施计划已确认并交付")).to_be_visible(timeout=15000)
            await expect(page.locator(".detail-badge")).to_have_text("实施计划已确认并交付")
            await page.get_by_role("tab", name="版本与交付", exact=True).click()
            await page.get_by_role("button", name="并排查看本轮草稿", exact=False).first.click()
            await expect(page.get_by_role("heading", name="所选方案", exact=False)).to_be_visible()
            await page.get_by_role("button", name="关闭比较", exact=True).click()
            download = page.get_by_role("link", name="下载实施计划", exact=True)
            download_url = base + await download.get_attribute('href')
            response = await page.request.get(download_url)
            assert response.status == 200 and "具体实施及实际成果验收由项目人员负责" in await response.text()
            responses = await asyncio.gather(*(page.request.get(download_url) for _ in range(4)))
            assert all(response.status == 200 for response in responses)
            # Preserve the delivered version while creating a new planning run.
            output = Path("backend/tests/artifacts")
            output.mkdir(exist_ok=True)
            await page.screenshot(path=str(output / "planning-delivered-desktop.png"), full_page=True)
            await page.set_viewport_size({"width": 390, "height": 844})
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            await page.screenshot(path=str(output / "planning-delivered-mobile.png"), full_page=True)
            await page.set_viewport_size({"width": 1440, "height": 1000})
            await page.get_by_label("计划修改要求", exact=True).fill("项目人员反馈：可用人员减少，请重新评估排期和责任安排。")
            await page.get_by_role("button", name="创建计划修订版本", exact=True).click()
            await expect(page.get_by_role("status").filter(has_text="复核通过，等待审阅")).to_be_visible(timeout=20000)
            await page.get_by_role("tab", name="实施计划", exact=True).click()
            await expect(page.get_by_role("button", name="提交计划确认", exact=True)).to_be_visible(timeout=20000)
            await expect(page.get_by_role("link", name="下载实施计划", exact=True)).to_have_count(0)
            await page.reload()
            await expect(page.get_by_role("heading", name="实施计划草案", exact=True)).to_be_visible()
            await page.get_by_role("tab", name="资料与分析", exact=True).click()
            content = page.locator('#planning-workspace-content')
            await content.get_by_role("button", name="本轮项目需求与文书", exact=True).first.click()
            await expect(page.get_by_role("dialog", name="计划证据详情")).to_contain_text("客服系统")
            await page.get_by_role("button", name="关闭证据", exact=True).click()
            await page.get_by_role("tab", name="版本与交付", exact=True).click()
            await page.get_by_role("button", name="与当前方案并排查看", exact=True).click()
            await expect(page.get_by_role("heading", name="并排查看已保存方案", exact=True)).to_be_visible()
            await expect(page.get_by_role("heading", name="所选方案", exact=False)).to_be_visible()
            await page.get_by_role("button", name="关闭比较", exact=True).click()
            await page.get_by_role("link", name="查看本轮修订依据的已交付计划", exact=True).click()
            await expect(page.get_by_role("heading", name="已确认实施计划", exact=True)).to_be_visible(timeout=15000)
            await expect(page.get_by_role("button", name="编辑实施计划", exact=True)).to_have_count(0)
            await page.get_by_role("tab", name="版本与交付", exact=True).click()
            await expect(page.get_by_role("link", name="下载实施计划", exact=True)).to_be_visible()
            async with SessionLocal() as session:
                await assert_no_implementation(session, project["id"])
            assert not errors, errors
            await browser.close()
            server_log.flush()
            assert "no active connection" not in Path(server_log.name).read_text(encoding="utf-8")
    finally:
        process.terminate()
        process.wait(timeout=10)
        server_log.close()
