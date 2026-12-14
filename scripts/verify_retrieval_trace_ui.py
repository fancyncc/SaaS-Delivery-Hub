"""Headless UI acceptance against fixed API fixtures and the production frontend build."""
import argparse
import asyncio
import json
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from playwright.async_api import Error, async_playwright, expect

from backend.retrieval_trace import TraceRecorder, compare_traces, replay_trace


def fixture():
    a = {"id": "release-policy:approval", "document_id": "release-policy", "version": 3,
        "build_id": "fixture-build-v3", "title": "发布与回滚规范", "text": "发布前须完成代码评审、自动化测试与负责人审批。",
        "location": {"page": 2}, "source_chunk_ids": ["release-policy:approval"]}
    b = {**a, "id": "release-policy:overview", "text": "发布管理包括版本、分支与环境管理。", "source_chunk_ids": ["release-policy:overview"]}
    trace = TraceRecorder("发布前需要满足哪些条件？", scope={"entrypoint": "knowledge_inspect", "project_ids": [], "evidence_budget": 1200})
    trace.metadata(pipeline_schema=16, models={"reranker_model": "fixture-qwen3", "reranker_revision": "fixture-v1"})
    trace.stage("bm25_recall", outputs=[{**a, "bm25_rank": 1, "bm25_score": 9.8}], parameters={"backend": "opensearch"})
    trace.stage("vector_recall", outputs=[{**b, "vector_rank": 1}, {**a, "vector_rank": 2}], parameters={"backend": "milvus"})
    a, b = {**a, "score": 1/61+1/62}, {**b, "score": 1/61}
    trace.stage("fusion", [a, b], [a, b], replay="rrf", parameters={"method": "RRF", "k": 60,
        "limit": 2, "authorized_ids": [a["id"], b["id"]], "routes": {"vector": [[b["id"], .9], [a["id"], .8]], "bm25": [[a["id"], 9.8]]}})
    a, b = {**a, "rerank_score": .92, "rerank_mode": "online"}, {**b, "rerank_score": .18, "rerank_mode": "online"}
    trace.stage("rerank", [a, b], [a, b], parameters={"actual_model": "fixture-qwen3", "revision": "fixture-v1"})
    trace.stage("relevance", [a, b], [a], reasons={b["id"]: {"reason": "RELEVANCE_BELOW_THRESHOLD", "value": .18, "threshold": .5}})
    trace.stage("mmr", [a], [a], parameters={"weight": .7})
    trace.stage("context_compression", [a], [a], parameters={"body_retained_ratio": 1, "token_method": "fixture"})
    trace.stage("answer_gate", [a], [a], parameters={"decision": "ANSWER"})
    trace.manifest("retrieval_context", [a], gate={"decision": "ANSWER"})
    trace.finish()
    trace.data["storage"] = "durable"
    return trace.data, a


class Handler(SimpleHTTPRequestHandler):
    def do_GET(self):
        if not (Path(self.directory) / self.path.lstrip("/").split("?")[0]).is_file():
            self.path = "/index.html"
        super().do_GET()

    def log_message(self, *args):
        pass


async def verify(output):
    trace, evidence = fixture()
    traces = {trace["trace_id"]: trace}
    report = {"kind": "fixed_api_fixture_ui", "checks": [], "page_errors": [], "console_errors": []}
    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(Handler, directory=str(Path("frontend/dist").resolve())))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        async with async_playwright() as playwright:
            try:
                browser = await playwright.chromium.launch()
            except Error:
                browser = await playwright.chromium.launch(channel="msedge")
            page = await browser.new_page(viewport={"width": 1440, "height": 1050}, timezone_id="Asia/Shanghai", locale="zh-CN")
            def page_error(error):
                report["page_errors"].append(str(error))
                print("Browser error:", str(error))
            page.on("pageerror", page_error)
            def console_message(message):
                if message.type == "error":
                    report["console_errors"].append(message.text)
                    print("Browser console:", message.text)
            page.on("console", console_message)
            async def api_route(route):
                path = urlparse(route.request.url).path
                value = None
                if path == "/api/auth/me":
                    value = {"id": "fixture-user", "display_name": "查验用户", "tenant_id": "fixture-tenant", "tenant_name": "演示空间",
                        "session_context": "customer", "account_type": "customer", "workspace_kind": "company", "company_role_code": "company_admin", "memberships": []}
                elif path == "/api/projects":
                    value = []
                elif path == "/api/knowledge/inspect":
                    value = {"question": trace["question"], "needs_rag": True, "status": "evidence_found", "retrieval_executed": True,
                        "retrieval_mode": "real", "chunks": [evidence], "evidence_text": evidence["text"], "pending_documents": 0,
                        "diagnostics": {"trace": trace, "candidate_count": 2, "rerank_count": 2, "supplement_count": 0,
                            "candidates": [evidence],
                            "relevant_count": 1, "selected_count": 1, "original_tokens": 120, "final_tokens": 60,
                            "dedup_saved_tokens": 0, "budget": 1200, "tokenizer": "fixture", "routes": {"vector": 2, "bm25": 1}}}
                elif path == "/api/knowledge/traces":
                    value = [trace]
                elif path.startswith("/api/knowledge/traces/"):
                    parts = path.split("/")
                    item = traces.get(parts[4], trace)
                    if path.endswith("/replay"):
                        value = replay_trace(item)
                    elif path.endswith("/candidates"):
                        value = {"matches": [], "note": "需结合索引状态与标注证据检查。", "complete": True}
                    elif "/compare/" in path:
                        value = compare_traces(item, trace)
                    elif path.endswith("/rerun"):
                        # Create a distinct, valid trace through the same frozen fixture.
                        updated, _ = fixture()
                        traces[updated["trace_id"]] = updated
                        value = {"trace": updated}
                    else:
                        value = item
                await route.fulfill(status=200, content_type="application/json", body=json.dumps({"data": value}, ensure_ascii=False))
            await page.route("**/api/**", api_route)
            await page.goto(f"http://127.0.0.1:{server.server_port}/app/rag-check")
            await page.get_by_label("你的问题", exact=True).fill(trace["question"])
            await page.get_by_role("button", name="开始查验").click()
            panel = page.get_by_role("region", name="检索轨迹复盘")
            await expect(panel.get_by_text(trace["trace_id"], exact=True)).to_be_visible()
            await expect(panel.get_by_text("BM25 召回", exact=False).first).to_be_visible()
            await panel.get_by_role("button", name="校验与规则回放").click()
            await expect(panel.get_by_text("已通过记录校验", exact=True)).to_be_visible()
            report["checks"].append("stages_and_replay")
            await panel.get_by_label("筛选候选").fill("overview")
            await expect(panel.locator(".trace-candidate")).to_have_count(1)
            await panel.locator(".trace-candidate > summary").click()
            await expect(panel.locator(".trace-candidate")).to_contain_text("RELEVANCE_BELOW_THRESHOLD")
            report["checks"].append("candidate_filter_and_loss_reason")
            await panel.get_by_label("筛选候选").fill("")
            await panel.get_by_label("定位目标证据").fill("not-in-results")
            await panel.get_by_role("button", name="查找去向").click()
            await expect(panel.get_by_text("本次已记录的召回结果未出现该 Chunk", exact=False)).to_be_visible()
            await panel.get_by_label("与另一条轨迹比较").fill(trace["trace_id"])
            await panel.get_by_role("button", name="比较", exact=True).click()
            await expect(panel.locator("pre").filter(has_text='"candidate_changes"')).to_be_visible()
            report["checks"].append("lookup_and_comparison")
            async with page.expect_download() as download:
                await panel.get_by_role("button", name="导出 JSON").click()
            downloaded = await download.value
            await downloaded.save_as(output / "fixture-export.json")
            assert json.loads((output / "fixture-export.json").read_text(encoding="utf-8"))["trace_id"] == trace["trace_id"]
            report["checks"].append("authorized_export_action")
            await panel.get_by_role("button", name="查看历史").click()
            await panel.get_by_label("选择历史轨迹").select_option(trace["trace_id"])
            await panel.get_by_role("button", name="打开", exact=True).click()
            await panel.get_by_role("button", name="用当前索引对照重跑").click()
            await expect(panel.locator(".trace-meta").first).not_to_contain_text(trace["trace_id"])
            report["checks"].append("history_and_rerun")
            await panel.scroll_into_view_if_needed()
            await page.screenshot(path=str(output / "desktop.png"), full_page=True)
            await page.set_viewport_size({"width": 390, "height": 844})
            await panel.scroll_into_view_if_needed()
            await page.screenshot(path=str(output / "mobile.png"), full_page=True)
            assert await page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), "Mobile horizontal overflow"
            report["checks"].append("desktop_and_mobile_layout")
            assert not report["page_errors"], report["page_errors"]
            assert not report["console_errors"], report["console_errors"]
            await browser.close()
    finally:
        server.shutdown()
        server.server_close()
    report["passed"] = True
    (output / "ui-report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path(".data/retrieval-trace-ui"))
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    asyncio.run(verify(args.output))


if __name__ == "__main__":
    main()
