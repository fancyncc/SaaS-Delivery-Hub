"""Memory maintenance has no frontend generation or management panel."""
import asyncio
import os
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from backend.tests.test_api import project
from backend.tests.test_chat import new_chat


@pytest.mark.skipif(os.getenv("RUN_BROWSER_TESTS") != "1", reason="Opt-in browser acceptance")
async def test_memory_panels_absent_on_desktop_and_mobile(client):
    from playwright.async_api import async_playwright, expect

    p = await project(client)
    chat = await new_chat(client, p["id"])
    base = "http://127.0.0.1:18150"
    log_path = Path(".data/tmp/entity-memory-browser.log")
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("w", encoding="utf-8") as log:
        process = subprocess.Popen([sys.executable, "-m", "uvicorn", "backend.tests.browser_host:app",
            "--host", "127.0.0.1", "--port", "18150"], stdout=log, stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), env={**os.environ,
                "CHAT_MEMORY_ITEMS_ENABLED": "true", "CHAT_MEMORY_CANDIDATES_ENABLED": "true",
                "CHAT_CONTEXT_MODE": "on", "CHAT_HISTORY_ENABLED": "true"})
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
                    pytest.fail("entity memory browser host unavailable")
            async with async_playwright() as playwright:
                browser = await playwright.chromium.launch(channel=os.getenv("SAAS_BROWSER_CHANNEL"))
                page = await browser.new_page(viewport={"width": 1360, "height": 1000})
                errors = []
                output = Path(".data/tmp/automatic-memory-browser")
                output.mkdir(parents=True, exist_ok=True)
                page.on("pageerror", lambda exc: errors.append(str(exc)))
                await page.goto(base + "/login")
                await page.get_by_label("账号", exact=True).fill("company-admin@example.com")
                await page.get_by_label("密码", exact=True).fill("CompanyAdmin123")
                await page.get_by_role("button", name="登录", exact=True).click()
                await page.wait_for_url("**/app")
                await page.goto(base + "/app/chat?conversation=" + chat["id"])
                await expect(page.get_by_role("button", name="☷ 管理长期记忆", exact=True)).to_have_count(0)
                await expect(page.locator(".entity-memory, .scoped-memory")).to_have_count(0)
                await expect(page.get_by_role("checkbox", name="长期记忆", exact=True)).to_have_count(0)
                await page.set_viewport_size({"width": 390, "height": 844})
                assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                await page.screenshot(path=str(output / "automatic-memory-mobile.png"), full_page=True)
                await page.set_viewport_size({"width": 1360, "height": 1000})
                await page.screenshot(path=str(output / "automatic-memory-desktop.png"), full_page=True)
                assert not errors
                await browser.close()
        finally:
            process.terminate()
            process.wait(timeout=15)
