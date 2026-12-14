import asyncio
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from backend.tests.planning_helpers import create


@pytest.mark.skipif(os.getenv("RUN_BROWSER_TESTS") != "1", reason="Opt-in browser acceptance")
async def test_execution_timeline_live_restore_export_failure_and_revocation(client):
    from playwright.async_api import async_playwright, expect

    project = await create(client)
    base = "http://127.0.0.1:18139"
    output = Path("backend/tests/artifacts")
    output.mkdir(exist_ok=True)
    with Path(".data/tmp/execution-browser-host.log").open("w", encoding="utf-8") as log:
        process = subprocess.Popen([sys.executable, "-m", "uvicorn", "execution_timeline_host:app", "--app-dir", "tests",
            "--host", "127.0.0.1", "--port", "18139"], stdout=log, stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), env={**os.environ, "MODEL_MODE": "deterministic"})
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
                    pytest.fail("execution browser host unavailable")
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
                await page.goto(base + f"/app/projects/{project['id']}?tab=planning")
                await page.get_by_role("button", name="开始编制计划", exact=True).click()
                timeline = page.get_by_role("region", name="执行过程", exact=True)
                await expect(timeline.locator(".et-running").filter(has_text="业务分析 Agent")).to_be_visible(timeout=20000)
                await expect(timeline.locator(".et-list>li").filter(has_text="资源与排期分析 Agent").locator(".et-state")).to_have_text("已完成", timeout=10000)
                await expect(timeline.get_by_text("质量复核通过，等待审阅提交", exact=True)).to_be_visible(timeout=20000)
                async with page.expect_download() as downloading:
                    await timeline.get_by_role("button", name="导出执行记录").click()
                download = await downloading.value
                exported = json.loads(Path(await download.path()).read_text(encoding="utf-8"))
                assert any(e["role"] == "business" and e["status"] == "completed" for e in exported["events"])
                await page.reload()
                await expect(timeline.get_by_text("质量复核通过，等待审阅提交", exact=True)).to_be_visible()
                await timeline.get_by_label("只看需要关注的步骤").check()
                await expect(timeline.get_by_text("暂无需要关注的步骤。", exact=True)).to_be_visible()
                await timeline.get_by_label("只看需要关注的步骤").uncheck()
                run_id = exported["execution_id"]
                pattern = re.compile(rf".*/api/(executions/{run_id}/(events|stream)|runs/{run_id}/execution-events).*")

                async def offline(route):
                    await route.abort()

                await page.route(pattern, offline)
                saved_count = await timeline.locator(".et-list>li").count()
                await timeline.get_by_role("button", name="刷新记录").click()
                await expect(timeline.get_by_role("status").filter(has_text="正在重连")).to_be_visible()
                await expect(timeline.locator(".et-list>li")).to_have_count(saved_count)
                await page.unroute(pattern, offline)
                await timeline.get_by_role("button", name="刷新记录").click()
                await expect(timeline.get_by_role("status").filter(has_text="正在重连")).to_have_count(0)
                await expect(timeline.locator(".et-list>li")).to_have_count(saved_count)
                await timeline.scroll_into_view_if_needed()
                await page.screenshot(path=str(output / "execution-timeline-desktop.png"), full_page=True)
                await page.set_viewport_size({"width": 390, "height": 844})
                assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                await page.screenshot(path=str(output / "execution-timeline-mobile.png"), full_page=True)
                await page.set_viewport_size({"width": 1440, "height": 1000})
                await page.route(re.compile(rf".*/api/(executions/{run_id}/(events|stream)|runs/{run_id}/execution-events).*"),
                    lambda route: route.fulfill(status=403, content_type="application/json", body='{"detail":"执行记录权限已撤销"}'))
                await timeline.get_by_role("button", name="刷新记录").click()
                await expect(timeline.get_by_role("status").filter(has_text="权限已撤销")).to_be_visible()
                await expect(timeline.locator(".et-list>li")).to_have_count(0)
                await page.goto(base + "/app/chat")
                await page.get_by_label("输入问题", exact=True).fill("触发故障")
                await page.get_by_role("button", name="发送消息", exact=True).click()
                failed = page.get_by_role("region", name="未完成回答的执行记录", exact=True)
                await expect(failed.locator(".et-problem").first).to_be_visible(timeout=15000)
                await page.reload()
                await expect(failed.locator(".et-problem").first).to_be_visible()
                await page.get_by_role("button", name="重新填写本次问题", exact=True).click()
                await expect(page.get_by_label("输入问题", exact=True)).to_have_value("触发故障")
                await page.get_by_label("输入问题", exact=True).fill("如何编制实施计划？")
                await page.get_by_role("button", name="发送消息", exact=True).click()
                await expect(page.get_by_role("region", name="执行过程", exact=True).get_by_text("本轮回答已保存", exact=True)).to_be_visible(timeout=15000)
                assert not errors, errors
                await browser.close()
        finally:
            process.terminate()
            process.wait(timeout=10)
