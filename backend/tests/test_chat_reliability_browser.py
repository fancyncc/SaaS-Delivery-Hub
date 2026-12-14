"""Opt-in browser acceptance against an isolated database and actual built UI."""
import asyncio
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import httpx
import pytest


@pytest.mark.skipif(os.getenv("RUN_BROWSER_TESTS") != "1", reason="Opt-in browser acceptance")
async def test_repository_trace_memory_and_confirmed_workflow_in_browser(client, tmp_path, monkeypatch):
    from playwright.async_api import async_playwright, expect

    expect.set_options(timeout=30000)

    from backend.tests.test_api import project
    from backend.tests.test_chat_reliability import configure_repository

    p = await project(client)
    _, grant = await configure_repository(client, tmp_path, monkeypatch, p["id"])
    await client.put("/api/chat/memory", json={"content": "请用中文回答。", "expected_version": 0})
    base = "http://127.0.0.1:18137"
    log = (tmp_path / "browser-host.log").open("w", encoding="utf-8")
    process = subprocess.Popen([sys.executable, "-m", "uvicorn", "backend.main:app", "--host", "127.0.0.1", "--port", "18137"],
        stdout=log, stderr=log, env={**os.environ, "MODEL_MODE": "deterministic", "EMBEDDING_MODEL": "",
            "CHAT_CONTEXT_MODE": "on", "CHAT_HISTORY_ENABLED": "true", "CHAT_REPOSITORIES": json.dumps([grant]),
            "DOCUMENT_STORAGE_ROOT": str(tmp_path / "files"), "DOCUMENT_STORAGE_ID": "test-files-v1",
            "RETRIEVAL_TRACE_STORAGE_ROOT": str(tmp_path / "traces")})
    try:
        async with httpx.AsyncClient(timeout=1, trust_env=False) as probe:
            for _ in range(80):
                try:
                    if (await probe.get(base + "/health")).status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(.25)
            else:
                pytest.fail("Isolated browser host did not start")
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(channel=os.getenv("PLAYWRIGHT_CHANNEL") or None)
            page = await browser.new_page(viewport={"width": 1440, "height": 1000})
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            await page.goto(base + "/login")
            await page.get_by_label("账号", exact=True).fill("company-admin@example.com")
            await page.get_by_label("密码", exact=True).fill("CompanyAdmin123")
            await page.get_by_role("button", name="登录", exact=True).click()
            await page.wait_for_url(base + "/app")
            await page.goto(base + "/app/chat")
            await page.get_by_role("combobox", name="检索范围", exact=True).select_option(p["id"])
            await expect(page.get_by_role("combobox", name="源码仓库")).to_be_visible()
            await page.get_by_role("combobox", name="源码仓库").select_option("repo-a")
            await page.get_by_label("输入问题", exact=True).fill("请读取 handler.py 的源码")
            await page.get_by_role("button", name="发送消息", exact=True).click()
            await expect(page.locator(".result-answer").last).to_contain_text("15")
            await page.get_by_text("查看调用参数、工具返回与停止原因", exact=True).click()
            await expect(page.get_by_text("调用参数", exact=True)).to_have_count(0)
            await page.locator("summary").filter(has_text="read_repository_source").click()
            await expect(page.get_by_text("调用参数", exact=True)).to_be_visible()
            await expect(page.locator(".trace-panel")).to_contain_text("handler.py")
            await expect(page.get_by_role("combobox", name="源码仓库")).to_be_disabled()
            await page.get_by_label("输入问题", exact=True).fill("我之前设置的语言是什么？")
            await page.get_by_role("button", name="发送消息", exact=True).click()
            await expect(page.locator(".result-answer").last).to_contain_text("中文")
            await page.set_viewport_size({"width": 390, "height": 844})
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            await page.set_viewport_size({"width": 1440, "height": 1000})
            await page.get_by_role("button", name="＋ 新建对话", exact=True).click()
            await page.get_by_role("combobox", name="检索范围", exact=True).select_option(p["id"])
            await page.get_by_label("输入问题", exact=True).fill("请制定实施计划")
            await page.get_by_role("button", name="发送消息", exact=True).click()
            await expect(page.get_by_role("region", name="规划操作确认")).to_be_visible()
            output = Path(".data/runtime/acceptance/chat-reliability")
            output.mkdir(parents=True, exist_ok=True)
            await page.screenshot(path=str(output / "workflow-confirmation.png"), full_page=True)
            await page.get_by_role("button", name="确认启动", exact=True).click()
            await page.wait_for_url(re.compile(base + r"/app/runs/[a-f0-9-]+"))
            await expect(page.get_by_text("计划编制", exact=False).first).to_be_visible()
            assert not errors
            await browser.close()
    finally:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=10)
        log.close()
